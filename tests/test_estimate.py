"""End-to-end tests for the speed-up estimator.

Run:  python3 -I tests/test_estimate.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.server import AppState, create_server


class FakeClock:
    def __init__(self, start_ms: int):
        self.now = start_ms

    def __call__(self) -> int:
        return self.now

    def advance(self, ms: int) -> None:
        self.now += ms


class Harness:
    def __init__(self):
        self.tmpdir = tempfile.mkdtemp(prefix="tsest-")
        self.db = os.path.join(self.tmpdir, "test.db")
        self.httpd: ThreadingHTTPServer = create_server("127.0.0.1", 0, self.db)
        self.clock = FakeClock(int(time.time() * 1000))
        self.httpd.state.now_ms = self.clock
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.httpd.state.storage.close()

    def request(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    def window(self, collect=4000, grace=2000, slow=500, default_quota=5,
               quotas=None):
        return self.request("POST", "/api/windows", {
            "collect_ms": collect, "grace_ms": grace, "slow_ms": slow,
            "default_quota": default_quota, "quotas": quotas or {},
        })[1]["window"]

    def span(self, span_id, trace_id, service, start, duration,
             prerequisites=None, status="ok", operation="op"):
        body = {
            "span_id": span_id, "trace_id": trace_id, "service": service,
            "operation": operation, "start_ms": start,
            "duration_ms": duration, "status": status,
        }
        if prerequisites is not None:
            body["prerequisites"] = prerequisites
        return self.request("POST", "/api/spans", body)

    def estimate(self, trace_id, service, savings, tolerance=None):
        body = {"trace_id": trace_id, "service": service, "savings": savings}
        if tolerance is not None:
            body["tolerance_ms"] = tolerance
        return self.request("POST", "/api/estimates", body)

    def finalize(self, window_id):
        return self.request("POST", f"/api/windows/{window_id}/finalize", {})

    def catalogue(self, trace_id):
        return self.request(
            "GET", f"/api/traces/estimate?trace_id={trace_id}")


class EstimateTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.w = self.h.window(collect=10000, grace=5000)
        self.base = self.w["start_ms"]

    def tearDown(self):
        self.h.stop()

    def seed_diamond(self):
        b = self.base
        # A and B start independently and run in parallel; C joins both.
        self.h.span("A", "T", "gateway", b, 100, [])
        self.h.span("B", "T", "gateway", b + 50, 150, [])
        self.h.span("C", "T", "orders", b + 250, 400, ["A", "B"])
        self.h.span("D", "T", "payment", b + 700, 100, ["C"])
        return b

    # ------------------------------------------------------- 1 basic compare
    def test_01_speedup_and_before_after_chains(self):
        b = self.seed_diamond()
        status, r = self.h.estimate("T", "orders", {"C": 300})
        self.assertEqual(status, 200, r)
        self.assertEqual(r["status"], "estimated")
        self.assertEqual(r["before"]["start_ms"], b)
        self.assertEqual(r["before"]["end_ms"], b + 800)
        self.assertEqual(r["before"]["makespan_ms"], 800)
        # C: 250..650 -> 250..350; D starts after the same 50ms slack.
        self.assertEqual(r["after"]["makespan_ms"], 500)
        self.assertEqual(r["improvement_ms"], 300)
        # B ends at b+200, the later of the two parallel branches, so it is on
        # the chain that decides when C can start and when the trace finishes.
        self.assertEqual(r["before"]["critical_chain"], ["B", "C", "D"])
        self.assertEqual(r["after"]["critical_chain"], ["B", "C", "D"])
        self.assertEqual(r["before"]["critical_span_id"], "D")
        self.assertEqual(r["after"]["critical_span_id"], "D")
        self.assertEqual(r["before"]["snapshot_fingerprint"],
                         r["after"]["snapshot_fingerprint"])
        # Per-stage before/after numbers are present for every span.
        self.assertEqual(
            [s["span_id"] for s in r["before"]["spans"]], ["A", "B", "C", "D"])

    # ------------------------------------ 2 parallel join pulls in both sides
    def test_02_shortening_parallel_branch_pulls_join_earlier(self):
        b = self.seed_diamond()
        _, r = self.h.estimate("T", "gateway", {"B": 100})
        self.assertEqual(r["status"], "estimated")
        # B now ends at b+100 (same as A) -> C starts at b+150, not b+250.
        c_after = next(s for s in r["after"]["spans"] if s["span_id"] == "C")
        self.assertEqual(c_after["start_ms"], b + 150)
        self.assertEqual(c_after["gap_ms"], 50, "前置结束到启动的间隔必须保留")
        self.assertEqual(r["improvement_ms"], 100)
        # A is independent: its measured start must not move.
        a_after = next(s for s in r["after"]["spans"] if s["span_id"] == "A")
        self.assertEqual(a_after["start_ms"], b)

    # ------------------------------------------- 3 clamp target at zero
    def test_03_saving_clamped_to_zero(self):
        self.seed_diamond()
        _, r = self.h.estimate("T", "payment", {"D": 999})
        self.assertEqual(r["status"], "estimated")
        d_after = next(s for s in r["after"]["spans"] if s["span_id"] == "D")
        self.assertEqual(d_after["duration_ms"], 0)
        self.assertEqual(r["savings"]["applied"]["D"], 100)
        self.assertTrue(any(w["code"] == "saving_clamped"
                            for w in r["warnings"]))
        self.assertEqual(r["improvement_ms"], 100)

    # ------------------------------------------ 4 non-critical stage saving
    def test_04_saving_non_critical_stage_does_not_move_finish(self):
        self.seed_diamond()
        _, r = self.h.estimate("T", "gateway", {"A": 90})
        # A ends earlier than B while C still waits for B: no makespan change.
        self.assertEqual(r["improvement_ms"], 0)
        a_after = next(s for s in r["after"]["spans"] if s["span_id"] == "A")
        self.assertEqual(a_after["duration_ms"], 10)
        self.assertEqual(a_after["start_ms"], self.base)

    # ------------------------------------- 5 missing declaration pauses
    def test_05_missing_declaration_pauses_and_names_span(self):
        b = self.base
        self.h.span("A", "T", "gateway", b, 100, [])
        self.h.span("B", "T", "gateway", b + 100, 100)  # no declaration
        _, r = self.h.estimate("T", "gateway", {"A": 10})
        self.assertEqual(r["status"], "paused")
        self.assertIsNone(r["before"])
        codes = {e["code"]: e for e in r["errors"]}
        self.assertIn("missing_declaration", codes)
        self.assertEqual(codes["missing_declaration"]["span_ids"], ["B"])
        self.assertEqual(r["snapshot"]["fingerprint"],
                         r["snapshot"]["fingerprint"])

    # ------------------------ 6 missing prerequisite + backfill via 只补说明
    def test_06_missing_prerequisite_backfill_then_requery(self):
        b = self.base
        self.h.span("A", "T", "gateway", b, 100, [])
        self.h.span("C", "T", "orders", b + 500, 100, ["A", "B-missing"])
        _, r = self.h.estimate("T", "orders", {"C": 50})
        self.assertEqual(r["status"], "paused")
        err = next(e for e in r["errors"] if e["code"] == "missing_prerequisite")
        self.assertIn("B-missing", err["span_ids"])
        self.assertIn("C", err["span_ids"])
        self.assertEqual(err["details"]["missing_span_id"], "B-missing")

        # The prerequisite is back-filled later while the same window is
        # still open; re-querying the same trace must now succeed.
        code, _ = self.h.span("B-missing", "T", "gateway", b + 300, 100, [])
        self.assertEqual(code, 200)
        _, r2 = self.h.estimate("T", "orders", {"C": 50})
        self.assertEqual(r2["status"], "estimated", r2)
        self.assertEqual(r2["improvement_ms"], 50)
        self.assertIn("B-missing", [s["span_id"] for s in r2["before"]["spans"]])

    # ------------------------- 6b cross-window continuation of one trace
    def test_06b_trace_spans_across_two_windows_are_combined(self):
        b = self.base
        self.h.span("A", "T-x", "gateway", b, 100, [])
        self.h.finalize(self.w["id"])
        self.h.clock.advance(10500)
        w2 = self.h.window(collect=10000, grace=5000)
        self.h.span("B", "T-x", "orders", w2["start_ms"] + 10, 200, ["A"])
        self.h.span("C", "T-x", "orders", w2["start_ms"] + 210, 100, ["B"])
        _, r = self.h.estimate("T-x", "orders", {"B": 150})
        self.assertEqual(r["status"], "estimated", r)
        self.assertEqual(r["snapshot"]["window_ids"], [self.w["id"], w2["id"]])
        self.assertEqual(r["improvement_ms"], 150)
        # Returned spans still carry where each copy was received.
        windows = {s["span_id"]: s["window_ids"] for s in r["before"]["spans"]}
        self.assertEqual(windows["A"], [self.w["id"]])
        self.assertEqual(windows["B"], [w2["id"]])

    # ----------------------------------------------- 7 cycle pauses
    def test_07_dependency_cycle_pauses(self):
        b = self.base
        self.h.span("A", "T", "gateway", b + 10, 10, ["C"])
        self.h.span("B", "T", "gateway", b + 30, 10, ["A"])
        self.h.span("C", "T", "gateway", b + 50, 10, ["B"])
        _, r = self.h.estimate("T", "gateway", {"A": 5})
        self.assertEqual(r["status"], "paused")
        cycle = next(e for e in r["errors"] if e["code"] == "dependency_cycle")
        self.assertEqual(set(cycle["span_ids"]), {"A", "B", "C"})
        self.assertIsNone(r["after"])

    # ------------------------------- 8 timing conflict pauses, tolerance helps
    def test_08_timing_conflict_and_tolerance(self):
        b = self.base
        self.h.span("A", "T", "gateway", b, 100, [])
        # C starts before A (its prerequisite) ends -> impossible timeline.
        self.h.span("C", "T", "gateway", b + 50, 20, ["A"])
        _, r = self.h.estimate("T", "gateway", {"A": 10})
        self.assertEqual(r["status"], "paused")
        conflict = next(e for e in r["errors"] if e["code"] == "timing_conflict")
        self.assertEqual(conflict["span_ids"], ["A", "C"])
        self.assertEqual(conflict["details"]["dependent_span_id"], "C")
        # Allowing 50ms of clock skew makes the same data estimable.
        _, ok = self.h.estimate("T", "gateway", {"A": 10}, tolerance=50)
        self.assertEqual(ok["status"], "estimated", ok)

    # --------------------------- 9 dropped trace still estimable (all windows)
    def test_09_sampling_drop_does_not_hide_spans(self):
        self.h.stop()
        self.h = Harness()
        self.w = self.h.window(collect=3000, grace=1000, slow=500,
                               default_quota=1, quotas={"orders": 0})
        self.base = self.w["start_ms"]
        b = self.base
        self.h.span("A", "T-drop", "gateway", b, 100, [])
        self.h.span("B", "T-drop", "orders", b + 100, 400, ["A"])
        self.h.clock.advance(4100)
        self.h.request("GET", "/api/window/current")
        _, snap = self.h.request("GET", f"/api/windows/{self.w['id']}")
        drop = next(t for t in snap["traces"] if t["trace_id"] == "T-drop")
        self.assertEqual(drop["decision"], "drop_quota")
        # The estimator still uses the received spans of the dropped trace.
        _, r = self.h.estimate("T-drop", "orders", {"B": 300})
        self.assertEqual(r["status"], "estimated", r)
        self.assertEqual(r["improvement_ms"], 300)
        cat = self.h.catalogue("T-drop")[1]
        self.assertEqual(cat["snapshot"]["span_count"], 2)

    # ---------------------- 10 trial is read-only; spans may arrive meanwhile
    def test_10_trial_read_only_and_requery_after_new_span(self):
        b = self.seed_diamond()
        _, first = self.h.estimate("T", "orders", {"C": 100})
        fingerprint_before = first["snapshot"]["fingerprint"]
        # While the estimate is on screen the operator keeps reporting.
        self.h.span("E", "T", "search", b + 800, 200, ["D"])
        _, second = self.h.estimate("T", "orders", {"C": 100})
        self.assertEqual(second["snapshot"]["span_count"], 5)
        self.assertNotEqual(second["snapshot"]["fingerprint"],
                            fingerprint_before)
        # The before/after pair inside one response always shares one snapshot.
        self.assertEqual(second["before"]["snapshot_fingerprint"],
                         second["after"]["snapshot_fingerprint"])
        self.assertEqual(second["snapshot"]["fingerprint"],
                         second["before"]["snapshot_fingerprint"])
        # Sampling decisions/exports are untouched by estimating.
        _, snap = self.h.request("GET", "/api/window/current")
        self.assertEqual(snap["span_count"], 5)

    # ------------------------------------- 11 declaration-only repair path
    def test_11_declaration_only_backfill_never_rewrites_measurement(self):
        b = self.base
        self.h.span("A", "T", "gateway", b, 100, [])
        self.h.span("B", "T", "gateway", b + 100, 50)  # missing declaration
        _, r = self.h.estimate("T", "gateway", {"B": 10})
        self.assertEqual(r["status"], "paused")

        status, body = self.h.request("POST", "/api/spans",
                                      {"span_id": "B", "prerequisites": ["A"]})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["declaration_saved"])
        self.assertTrue(body["declaration_changed"])
        _, r2 = self.h.estimate("T", "gateway", {"B": 10})
        self.assertEqual(r2["status"], "estimated", r2)
        self.assertEqual(r2["improvement_ms"], 10)

        # Measurement fields are immutable through this path.
        status, body = self.h.request("POST", "/api/spans", {
            "span_id": "B", "prerequisites": ["A"], "duration_ms": 999})
        self.assertEqual(status, 400)
        cat = self.h.catalogue("T")[1]
        b_row = next(s for s in cat["spans"] if s["span_id"] == "B")
        self.assertEqual(b_row["duration_ms"], 50)

        # Unknown span: cannot invent a declaration.
        status, _ = self.h.request("POST", "/api/spans",
                                   {"span_id": "nope", "prerequisites": []})
        self.assertEqual(status, 404)

    # ------------------------------------------- 12 request validation
    def test_12_estimate_request_validation(self):
        self.seed_diamond()
        status, _ = self.h.estimate("T", "payment", {"C": 10})
        self.assertEqual(status, 400, "阶段所属服务不符必须拒绝")
        status, _ = self.h.estimate("T", "orders", {"nope": 10})
        self.assertEqual(status, 404, "未收到的 span 不能试算")
        status, _ = self.h.estimate("T", "orders", {"C": -1})
        self.assertEqual(status, 400)
        status, _ = self.h.estimate("T", "orders", {})
        self.assertEqual(status, 400)
        status, _ = self.h.estimate("unknown", "orders", {"C": 1})
        self.assertEqual(status, 404)

    # ------------------------------------------ 13 empty list means independent
    def test_13_empty_prerequisite_list_is_independent(self):
        b = self.base
        self.h.span("A", "T", "gateway", b, 100, [])
        self.h.span("B", "T", "gateway", b + 40, 60, [])
        _, r = self.h.estimate("T", "gateway", {"A": 100})
        self.assertEqual(r["status"], "estimated", r)
        b_after = next(s for s in r["after"]["spans"] if s["span_id"] == "B")
        self.assertEqual(b_after["start_ms"], b + 40,
                         "独立阶段必须保留实际启动时刻")

    # ---------------------------- 14 catalogue reports missing declarations
    def test_14_catalogue_surfaces_declaration_state(self):
        b = self.base
        self.h.span("A", "T", "gateway", b, 100, [])
        self.h.span("B", "T", "gateway", b + 100, 50)
        cat = self.h.catalogue("T")[1]
        rows = {s["span_id"]: s for s in cat["spans"]}
        self.assertEqual(rows["A"]["prerequisites"], [])
        self.assertIsNone(rows["B"]["prerequisites"])
        self.assertEqual(rows["B"]["prerequisite_error"], "missing")
        status, _ = self.h.catalogue("no-such-trace")
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
