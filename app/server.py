"""HTTP server for the local tail-sampling workbench.

Zero third-party dependencies: built on http.server + sqlite3.

Endpoints
---------
GET  /                         single-page UI (static/index.html)
GET  /static/*                 UI assets
GET  /api/health               liveness probe
GET  /api/window/current       full snapshot of the active/last window
GET  /api/traces               trace_ids with received spans (all windows)
GET  /api/traces/estimate      stage catalogue for one trace (?trace_id=)
GET  /api/windows              window history
GET  /api/windows/<id>         one closed/active window with full details
POST /api/windows              create a window (collect/grace/slow/quota)
POST /api/windows/<id>/quotas  upsert per-service retention quota
POST /api/windows/<id>/finalize close the window immediately (run decision)
POST /api/spans                submit one span (timestamps supplied by client)
POST /api/estimates            compare before/after speed-up for one trace
POST /api/demo/<name>          seed a scripted demo scenario
POST /api/simulate-restart     drop in-memory state and reload from SQLite
POST /api/reset                wipe all data (demo convenience)
"""

from __future__ import annotations

import json
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from . import estimate as estimate_mod
from . import sampler
from .storage import Storage

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")

VALID_STATUSES = {"ok", "error", "timeout"}
MAX_BODY_BYTES = 1_000_000
MAX_SAVINGS_ENTRIES = 500


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class AppState:
    """Holds the database and the pluggable clock (real time by default)."""

    def __init__(self, db_path: str):
        self.storage = Storage(db_path)
        self.db_path = db_path
        # now_ms is indirected so tests can drive deterministic scenarios;
        # production simply reads the wall clock.
        self.now_ms = lambda: int(time.time() * 1000)
        self.startup_count = int(self.storage.get_meta("startup_count") or 0) + 1
        self.storage.set_meta("startup_count", str(self.startup_count))

    # ------------------------------------------------------------- windows
    def phase_of(self, w) -> str:
        now = self.now_ms()
        collect_end = w["start_ms"] + w["collect_ms"]
        grace_end = collect_end + w["grace_ms"]
        if w["status"] == "closed":
            return "closed"
        if now < collect_end:
            return "collecting"
        if now <= grace_end:
            # The boundary instant itself still belongs to the grace
            # period, so a span arriving exactly at grace_end is accepted
            # before the window is finalized (matters when grace_ms == 0).
            return "grace"
        return "due"  # open but strictly past grace end: finalize on touch

    def advance(self) -> None:
        """Background/tick work: finalize any open window past its grace."""
        with self.storage.lock:
            w = self.storage.get_active_window()
            if w is not None and self.phase_of(w) == "due":
                self._finalize_locked(w["id"])

    def create_window(self, payload: dict) -> dict:
        collect_ms = int(payload["collect_ms"])
        grace_ms = int(payload["grace_ms"])
        slow_ms = int(payload["slow_ms"])
        default_quota = int(payload["default_quota"])
        if min(collect_ms, grace_ms, slow_ms, default_quota) < 0:
            raise ApiError(400, "窗口时长、阈值和配额不能为负数")
        if collect_ms < 500:
            raise ApiError(400, "收集窗口至少 500ms")
        if default_quota < 0:
            raise ApiError(400, "默认配额不能为负数")
        with self.storage.lock:
            active = self.storage.get_active_window()
            if active is not None:
                raise ApiError(409, f"已有进行中的窗口 #{active['id']}，请先结束它")
            start_ms = (
                int(payload["start_ms"]) if payload.get("start_ms") is not None
                else self.now_ms()
            )
            wid = self.storage.create_window(
                start_ms, collect_ms, grace_ms, slow_ms, default_quota
            )
            for svc, q in (payload.get("quotas") or {}).items():
                q = int(q)
                if q < 0:
                    raise ApiError(400, f"服务 {svc} 配额不能为负数")
                self.storage.upsert_quota(wid, str(svc), q)
            return self._snapshot_locked(self.storage.get_window(wid))

    def set_quota(self, window_id: int, payload: dict) -> dict:
        service = str(payload.get("service") or "").strip()
        if not service:
            raise ApiError(400, "缺少 service")
        quota = int(payload.get("quota"))
        if quota < 0:
            raise ApiError(400, "配额不能为负数")
        with self.storage.lock:
            w = self.storage.get_window(window_id)
            if w is None:
                raise ApiError(404, "窗口不存在")
            if w["status"] != "open":
                raise ApiError(409, "窗口已关闭，不能再修改配额")
            self.storage.upsert_quota(window_id, service, quota)
            return self._snapshot_locked(self.storage.get_window(window_id))

    def finalize(self, window_id: int) -> dict:
        with self.storage.lock:
            w = self.storage.get_window(window_id)
            if w is None:
                raise ApiError(404, "窗口不存在")
            if w["status"] == "closed":
                return self._snapshot_locked(w)  # idempotent
            self._finalize_locked(window_id)
            return self._snapshot_locked(self.storage.get_window(window_id))

    def _finalize_locked(self, window_id: int) -> None:
        """Run the tail decision once and persist exported trace ids.

        The export table has a primary key on (window_id, trace_id), so even
        a duplicate finalize pass can never export a trace twice.
        """
        w = self.storage.get_window(window_id)
        span_rows = self.storage.get_spans(window_id)
        traces = sampler.build_traces(span_rows)
        quotas = self.storage.get_quotas(window_id)
        already = self.storage.get_exported_trace_ids(window_id)
        result = sampler.evaluate_window(
            traces, quotas, w["default_quota"], w["slow_ms"], already
        )
        now = self.now_ms()
        for trace_id, d in result["decisions"].items():
            if d["decision"] == sampler.KEEP and trace_id not in already:
                count = len(traces[trace_id].spans)
                self.storage.save_export(window_id, trace_id, now, count)
        self.storage.close_window(window_id, now)

    # ---------------------------------------------------------------- spans
    def submit_span(self, payload: dict) -> dict:
        required = ("span_id", "trace_id", "service", "operation",
                    "start_ms", "duration_ms", "status")

        # prerequisites is optional: absent means "no declaration supplied".
        # An empty list is an explicit declaration of an independent start.
        declaration_present = "prerequisites" in payload
        declaration: list[str] | None = None
        if declaration_present:
            declaration = self._validate_prerequisites(payload["prerequisites"])

        # A declaration may also be (re)submitted on its own for a span that
        # already arrived, e.g. to repair a missing declaration after the
        # fact.  This touches only the declaration table and never rewrites
        # sampled measurement rows or export records.
        if (declaration_present
                and set(payload) <= {"span_id", "prerequisites"}):
            span_id_probe = str(payload.get("span_id") or "").strip()
            if not span_id_probe:
                raise ApiError(400, "缺少 span_id")
            with self.storage.lock:
                return self._apply_declaration_only(
                    span_id_probe, declaration
                )

        for key in required:
            if payload.get(key) is None:
                raise ApiError(400, f"缺少字段 {key}")
        span = {
            "span_id": str(payload["span_id"]).strip(),
            "trace_id": str(payload["trace_id"]).strip(),
            "service": str(payload["service"]).strip(),
            "operation": str(payload["operation"]).strip(),
            "start_ms": int(payload["start_ms"]),
            "duration_ms": int(payload["duration_ms"]),
            "status": str(payload["status"]).strip().lower(),
        }
        if not all(span[k] for k in ("span_id", "trace_id", "service", "operation")):
            raise ApiError(400, "span_id/trace_id/service/operation 不能为空")
        if span["duration_ms"] < 0:
            raise ApiError(400, "duration_ms 不能为负数")
        if span["status"] not in VALID_STATUSES:
            raise ApiError(400, f"status 必须是 {sorted(VALID_STATUSES)} 之一")
        now = self.now_ms()
        if span["start_ms"] > now + 2000:
            raise ApiError(400, "start_ms 不能是未来时间（容差 2s）")
        with self.storage.lock:
            self.advance()
            w = self.storage.get_active_window()
            if w is None:
                raise ApiError(409, "当前没有进行中的窗口，请先创建窗口")
            collect_end = w["start_ms"] + w["collect_ms"]
            grace_end = collect_end + w["grace_ms"]
            if span["start_ms"] < w["start_ms"]:
                raise ApiError(
                    400,
                    f"span 时间戳 {span['start_ms']} 早于窗口开始 {w['start_ms']}",
                )
            if span["start_ms"] > grace_end:
                raise ApiError(
                    400,
                    "span 时间戳已超过收集窗口+宽限期，该窗口已不可接收新 span",
                )
            late = span["start_ms"] >= collect_end or now >= collect_end
            outcome = self.storage.insert_span(
                span, w["id"], now, late,
                declaration=declaration,
                declaration_present=declaration_present,
            )
            snap = self._snapshot_locked(self.storage.get_window(w["id"]))
            snap["span_accepted"] = outcome["inserted"]
            snap["declaration_saved"] = outcome["declaration_saved"]
            snap["declaration_changed"] = outcome["declaration_changed"]
            if not outcome["inserted"]:
                snap["duplicate"] = True
                if outcome["measurement_mismatch"]:
                    snap["measurement_mismatch"] = True
                    snap["mismatch_warning"] = (
                        "该 span_id 的测量字段与首次收到的副本不一致；"
                        "测量数据不可改写，已忽略本次测量值"
                        + ("，仅保存前置说明" if outcome["declaration_saved"]
                           else "")
                    )
            return snap

    @staticmethod
    def _validate_prerequisites(raw: Any) -> list[str]:
        if not isinstance(raw, list):
            raise ApiError(400, "prerequisites 必须是 span_id 字符串数组")
        cleaned: list[str] = []
        for value in raw:
            if not isinstance(value, str) or not value.strip():
                raise ApiError(400, "prerequisites 中每一项必须是非空 span_id")
            value = value.strip()
            if len(value) > 200:
                raise ApiError(400, "prerequisites 中的 span_id 过长")
            if value not in cleaned:
                cleaned.append(value)
        return cleaned

    def _apply_declaration_only(self, span_id: str,
                                prerequisites: list[str]) -> dict:
        """Attach/repair a prerequisite declaration without a new measurement.

        The payload must contain only span_id + prerequisites (checked by the
        caller), so sampled data and export records stay exactly as they were.
        Only the declaration table is touched.
        """
        trace_id = self.storage.trace_of_span(span_id)
        if trace_id is None:
            raise ApiError(
                404,
                f"span {span_id} 尚未收到，不能只补前置说明；"
                "请携带完整测量字段重新上报",
            )
        outcome = self.storage.save_declaration(
            span_id, prerequisites, self.now_ms()
        )
        return {
            "trace_id": trace_id,
            "span_id": span_id,
            "declaration_saved": True,
            "declaration_changed": outcome,
            "catalogue": self._estimate_snapshot_locked(trace_id),
        }

    # ------------------------------------------------------------ estimation
    def estimate_trace(self, trace_id: str) -> dict:
        """Span catalogue for one trace, used to pre-fill the estimate form."""
        with self.storage.lock:
            return self._estimate_snapshot_locked(trace_id)

    def _estimate_snapshot_locked(self, trace_id: str) -> dict:
        """Span catalogue for the estimate form: services, spans, declarations.

        This is intentionally independent of tail-sampling decisions: spans
        dropped by the sampler are still listed because they were received.
        """
        rows = self.storage.get_spans_for_trace(trace_id)
        spans, duplicates = estimate_mod.aggregate_spans(rows)
        if not spans:
            raise ApiError(404, f"trace {trace_id} 尚未收到任何 span")
        snapshot = estimate_mod.snapshot_meta(
            trace_id, spans, duplicates, self.now_ms()
        )
        return {
            "trace_id": trace_id,
            "snapshot": snapshot,
            "services": sorted({s["service"] for s in spans}),
            "spans": [
                {
                    "span_id": s["span_id"],
                    "service": s["service"],
                    "operation": s["operation"],
                    "start_ms": s["start_ms"],
                    "duration_ms": s["duration_ms"],
                    "status": s["status"],
                    "prerequisites": s["prerequisites"],
                    "prerequisite_error": s["prerequisite_error"],
                    "window_ids": s.get("window_ids", []),
                }
                for s in sorted(spans, key=lambda x: (x["start_ms"], x["span_id"]))
            ],
        }

    def trace_catalogue(self) -> dict:
        with self.storage.lock:
            grouped: dict[str, list] = {}
            for row in self.storage.get_all_spans():
                grouped.setdefault(row["trace_id"], []).append(row)
            out = []
            for trace_id in sorted(grouped):
                spans, duplicates = estimate_mod.aggregate_spans(grouped[trace_id])
                out.append({
                    "trace_id": trace_id,
                    "span_count": len(spans),
                    "window_ids": sorted({
                        wid for s in spans for wid in s.get("window_ids", [])
                    }),
                    "services": sorted({s["service"] for s in spans}),
                    "duplicate_span_ids": sorted(
                        {d["span_id"] for d in duplicates}
                    ),
                })
            return {"traces": out}

    def estimate(self, payload: dict) -> dict:
        trace_id = str(payload.get("trace_id") or "").strip()
        if not trace_id:
            raise ApiError(400, "缺少 trace_id")
        service = str(payload.get("service") or "").strip()
        if not service:
            raise ApiError(400, "缺少 service")
        raw_savings = payload.get("savings")
        if not isinstance(raw_savings, dict) or not raw_savings:
            raise ApiError(400, "savings 必须是非空的 {span_id: 毫秒数} 对象")
        if len(raw_savings) > MAX_SAVINGS_ENTRIES:
            raise ApiError(400, "savings 条目过多")
        tolerance = payload.get("tolerance_ms", 0)
        if isinstance(tolerance, bool) or not isinstance(tolerance, int) \
                or tolerance < 0:
            raise ApiError(400, "tolerance_ms 必须是非负整数")
        savings: dict[str, int] = {}
        for span_id, value in raw_savings.items():
            if not isinstance(span_id, str) or not span_id.strip():
                raise ApiError(400, "savings 的键必须是 span_id")
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ApiError(400, "每个阶段可省的毫秒数必须是非负整数")
            savings[span_id.strip()] = value

        with self.storage.lock:
            rows = self.storage.get_spans_for_trace(trace_id)
            spans, duplicates = estimate_mod.aggregate_spans(rows)
            if not spans:
                raise ApiError(404, f"trace {trace_id} 尚未收到任何 span")
            spans_by_id = {s["span_id"]: s for s in spans}
            for span_id in savings:
                span = spans_by_id.get(span_id)
                if span is None:
                    raise ApiError(
                        404,
                        f"span {span_id} 未在该 trace 的任何窗口被收到，"
                        "无法按它试算节省时间；补传后可重查",
                    )
                if span["service"] != service:
                    raise ApiError(
                        400,
                        f"span {span_id} 属于服务 {span['service']}，"
                        f"与所选服务 {service} 不符",
                    )
            known_elsewhere = {}
            for span in spans:
                for prerequisite in span["prerequisites"] or []:
                    if prerequisite in spans_by_id:
                        continue
                    other = self.storage.trace_of_span(prerequisite)
                    if other is not None and other != trace_id:
                        known_elsewhere[prerequisite] = other
            result = estimate_mod.estimate(
                trace_id, service, savings, spans, duplicates,
                known_elsewhere=known_elsewhere,
                tolerance_ms=tolerance,
                as_of_ms=self.now_ms(),
            )
            result["request"] = {
                "trace_id": trace_id,
                "service": service,
                "savings": dict(sorted(savings.items())),
                "tolerance_ms": tolerance,
            }
            result["available_services"] = sorted(
                {s["service"] for s in spans}
            )
            return result

    # ------------------------------------------------------------ snapshots
    def _snapshot_locked(self, w) -> dict:
        """Build the full JSON representation of one window."""
        span_rows = self.storage.get_spans(w["id"])
        traces = sampler.build_traces(span_rows)
        quotas = self.storage.get_quotas(w["id"])
        exported = self.storage.get_exported_trace_ids(w["id"])
        phase = self.phase_of(w)

        if w["status"] == "closed":
            result = sampler.evaluate_window(
                traces, quotas, w["default_quota"], w["slow_ms"], exported
            )
        else:
            result = sampler.tentative_evaluation(
                traces, quotas, w["default_quota"], w["slow_ms"]
            )

        trace_list = []
        for trace_id in sorted(traces, key=lambda tid: (
                traces[tid].tier(w["slow_ms"]), traces[tid].start_ms, tid)):
            t = traces[trace_id]
            trace_list.append(
                sampler.trace_payload(t, w["slow_ms"], result["decisions"][trace_id])
            )

        collect_end = w["start_ms"] + w["collect_ms"]
        grace_end = collect_end + w["grace_ms"]
        services_seen = sorted({s["service"] for s in span_rows})
        quota_view = []
        for svc in sorted(set(services_seen) | set(quotas)):
            q = quotas.get(svc, w["default_quota"])
            quota_view.append({
                "service": svc,
                "quota": q,
                "explicit": svc in quotas,
                "used": result["occupancy"].get(svc, {"used": 0})["used"],
            })

        return {
            "window": {
                "id": w["id"],
                "start_ms": w["start_ms"],
                "collect_ms": w["collect_ms"],
                "grace_ms": w["grace_ms"],
                "slow_ms": w["slow_ms"],
                "default_quota": w["default_quota"],
                "status": w["status"],
                "phase": phase,
                "collect_end_ms": collect_end,
                "grace_end_ms": grace_end,
                "finalized_at_ms": w["finalized_at_ms"],
                "server_now_ms": self.now_ms(),
            },
            "quotas": quota_view,
            "traces": trace_list,
            "exports": [dict(r) for r in self.storage.get_exports(w["id"])],
            "span_count": len(span_rows),
            "kept_trace_count": sum(1 for t in trace_list
                                    if t["decision"] == sampler.KEEP),
            "dropped_trace_count": sum(
                1 for t in trace_list if t["decision"] == sampler.DROP_QUOTA
            ),
        }

    def current_snapshot(self) -> dict:
        with self.storage.lock:
            self.advance()
            w = self.storage.get_active_window()
            if w is None:
                rows = self.storage.list_windows(limit=1)
                if not rows:
                    return {"window": None, "message": "尚未创建窗口"}
                w = rows[0]
            return self._snapshot_locked(w)

    def window_detail(self, window_id: int) -> dict:
        with self.storage.lock:
            w = self.storage.get_window(window_id)
            if w is None:
                raise ApiError(404, "窗口不存在")
            return self._snapshot_locked(w)

    def history(self) -> dict:
        with self.storage.lock:
            out = []
            for w in self.storage.list_windows():
                out.append({
                    "id": w["id"],
                    "start_ms": w["start_ms"],
                    "status": w["status"],
                    "collect_ms": w["collect_ms"],
                    "grace_ms": w["grace_ms"],
                    "slow_ms": w["slow_ms"],
                    "default_quota": w["default_quota"],
                    "span_count": self.storage.count_window_spans(w["id"]),
                    "export_count": len(self.storage.get_exports(w["id"])),
                })
            return {"windows": out, "startup_count": self.startup_count}

    def reset(self) -> dict:
        with self.storage.lock:
            self.storage.reset()
            self.startup_count = 1
            self.storage.set_meta("startup_count", "1")
        return {"ok": True, "message": "所有数据已清空"}

    def simulate_restart(self) -> dict:
        """Re-open the Storage from the same file to prove resumability."""
        with self.storage.lock:
            self.storage.close()
            self.storage = Storage(self.db_path)
            self.startup_count = int(
                self.storage.get_meta("startup_count") or 0
            ) + 1
            self.storage.set_meta("startup_count", str(self.startup_count))
            return {"ok": True, "startup_count": self.startup_count,
                    "message": "已从 SQLite 重新加载全部状态（模拟进程重启）"}


# --------------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "TailSamplingWorkbench/1.0"

    def log_message(self, fmt, *args):  # quieter logs
        pass

    @property
    def state(self) -> AppState:
        return self.server.state  # type: ignore[attr-defined]

    def _send_json(self, status: int, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > MAX_BODY_BYTES:
            raise ApiError(413, "请求体过大")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ApiError(400, "请求体不是合法 JSON")
        if not isinstance(data, dict):
            raise ApiError(400, "请求体必须是 JSON 对象")
        return data

    def _query_one(self, key: str) -> str:
        values = parse_qs(urlparse(self.path).query).get(key) or []
        value = str(values[0]).strip() if values else ""
        if not value:
            raise ApiError(400, f"缺少查询参数 {key}")
        return value

    def _send_static(self, rel: str) -> None:
        # Prevent path traversal: resolve inside STATIC_DIR.
        safe = os.path.normpath(os.path.join(STATIC_DIR, rel))
        if not safe.startswith(STATIC_DIR + os.sep) and safe != STATIC_DIR:
            self._send_json(403, {"error": "forbidden"})
            return
        if os.path.isdir(safe) or not os.path.isfile(safe):
            self._send_json(404, {"error": "not found"})
            return
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".svg": "image/svg+xml",
        }.get(os.path.splitext(safe)[1], "application/octet-stream")
        with open(safe, "rb") as fh:
            body = fh.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # ------------------------------------------------------------- routing
    def do_GET(self) -> None:
        try:
            path = urlparse(self.path).path
            if path == "/":
                self._send_static("index.html")
            elif path.startswith("/static/"):
                self._send_static(path[len("/static/"):])
            elif path == "/api/health":
                self._send_json(200, {"ok": True,
                                      "startup_count": self.state.startup_count})
            elif path == "/api/window/current":
                self._send_json(200, self.state.current_snapshot())
            elif path == "/api/traces":
                self._send_json(200, self.state.trace_catalogue())
            elif path == "/api/traces/estimate":
                self._send_json(200, self.state.estimate_trace(
                    self._query_one("trace_id")))
            elif path == "/api/windows":
                self._send_json(200, self.state.history())
            elif path.startswith("/api/windows/"):
                wid = int(path.split("/")[3])
                self._send_json(200, self.state.window_detail(wid))
            else:
                self._send_json(404, {"error": "not found"})
        except ApiError as e:
            self._send_json(e.status, {"error": e.message})
        except ValueError:
            self._send_json(400, {"error": "非法的 id 参数"})
        except Exception as e:  # pragma: no cover - defensive
            self._send_json(500, {"error": f"服务器内部错误: {e}"})

    def do_POST(self) -> None:
        try:
            path = urlparse(self.path).path.rstrip("/")
            payload = self._read_json()
            if path == "/api/windows":
                self._send_json(201, self.state.create_window(payload))
            elif path.startswith("/api/windows/") and path.endswith("/quotas"):
                wid = int(path.split("/")[3])
                self._send_json(200, self.state.set_quota(wid, payload))
            elif path.startswith("/api/windows/") and path.endswith("/finalize"):
                wid = int(path.split("/")[3])
                self._send_json(200, self.state.finalize(wid))
            elif path == "/api/spans":
                snap = self.state.submit_span(payload)
                self._send_json(200 if snap.get("span_accepted", True) else 200,
                                snap)
            elif path == "/api/estimates":
                self._send_json(200, self.state.estimate(payload))
            elif path.startswith("/api/demo/"):
                from .demo import run_demo
                name = path[len("/api/demo/"):]
                self._send_json(200, run_demo(self.state, name))
            elif path == "/api/simulate-restart":
                self._send_json(200, self.state.simulate_restart())
            elif path == "/api/reset":
                self._send_json(200, self.state.reset())
            else:
                self._send_json(404, {"error": "not found"})
        except ApiError as e:
            self._send_json(e.status, {"error": e.message})
        except (TypeError, ValueError) as e:
            self._send_json(400, {"error": f"参数类型错误: {e}"})
        except Exception as e:  # pragma: no cover - defensive
            self._send_json(500, {"error": f"服务器内部错误: {e}"})


def create_server(host: str, port: int, db_path: str) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.state = AppState(db_path)  # type: ignore[attr-defined]
    return httpd


def main() -> None:
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8080"))
    db_path = os.environ.get("DB_PATH", "/data/tracing.db")
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    httpd = create_server(host, port, db_path)
    print(f"tail-sampling workbench listening on http://{host}:{port} "
          f"(db={db_path})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.state.storage.close()
        httpd.server_close()


if __name__ == "__main__":
    main()
