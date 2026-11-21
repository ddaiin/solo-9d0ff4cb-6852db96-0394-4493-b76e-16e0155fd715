"""Manual HTTP smoke test against a running server (default :8091).

Mirrors what an operator does in the browser, using only the stdlib.
"""
import json
import sys
import time
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8091"
PASS, FAIL = 0, 0


def call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


print("== static assets ==")
html = urllib.request.urlopen(BASE + "/", timeout=5).read().decode()
check("index.html served", "尾部采样" in html)
js = urllib.request.urlopen(BASE + "/static/app.js", timeout=5).read().decode()
check("app.js served", "renderWindow" in js)
css = urllib.request.urlopen(BASE + "/static/styles.css", timeout=5).status
check("styles.css 200", css == 200)

print("== reset & create window ==")
call("POST", "/api/reset", {})
st, w = call("POST", "/api/windows", {
    "collect_ms": 2000, "grace_ms": 2000, "slow_ms": 400,
    "default_quota": 1, "quotas": {"gateway": 2, "payment": 1, "inventory": 0}})
check("window created", st == 201, str(st))
wid = w["window"]["id"]
base = w["window"]["start_ms"]
check("phase collecting", w["window"]["phase"] == "collecting", w["window"]["phase"])

print("== out-of-order spans ==")
for s in [
    ("s3", "T1", "gateway", base + 300, 100, "ok"),
    ("s1", "T1", "gateway", base, 200, "ok"),
    ("s2", "T1", "payment", base + 100, 80, "ok"),
]:
    st, _ = call("POST", "/api/spans", dict(
        span_id=s[0], trace_id=s[1], service=s[2], operation="op",
        start_ms=s[3], duration_ms=s[4], status=s[5]))
    check(f"span {s[0]} accepted", st == 200)
st, dup = call("POST", "/api/spans", dict(
    span_id="s1", trace_id="T1", service="gateway", operation="op",
    start_ms=base, duration_ms=200, status="ok"))
check("duplicate span flagged", dup.get("duplicate") is True)

print("== multi-service trace blocked by inventory quota 0 ==")
for sid, svc, off in (("m1", "gateway", 0), ("m2", "orders", 20),
                      ("m3", "inventory", 40)):
    call("POST", "/api/spans", dict(span_id=sid, trace_id="T-multi",
         service=svc, operation="op", start_ms=base + off,
         duration_ms=50, status="ok"))

print("== normal competitor for payment quota ==")
call("POST", "/api/spans", dict(span_id="c1", trace_id="T-comp",
     service="payment", operation="op", start_ms=base + 50,
     duration_ms=30, status="ok"))

print("== enter grace period, late error arrives ==")
time.sleep(2.2)
st, snap = call("GET", "/api/window/current")
check("phase grace", snap["window"]["phase"] == "grace", snap["window"]["phase"])
st, late = call("POST", "/api/spans", dict(
    span_id="late-err", trace_id="T1", service="payment", operation="settle",
    start_ms=base + 1500, duration_ms=120, status="error"))
check("late span accepted in grace", st == 200, str(st))
check("late flag set", any(sp["late"] for sp in
      next(t for t in late["traces"] if t["trace_id"] == "T1")["spans"]))

print("== wait for auto finalize ==")
deadline = time.time() + 6
while time.time() < deadline:
    st, snap = call("GET", "/api/window/current")
    if snap["window"]["status"] == "closed":
        break
    time.sleep(0.5)
check("window auto-closed", snap["window"]["status"] == "closed")
dec = {t["trace_id"]: t for t in snap["traces"]}
check("T1 kept (late error priority)", dec["T1"]["decision"] == "keep",
      dec["T1"]["reason"])
check("T-comp dropped (payment quota full)",
      dec["T-comp"]["decision"] == "drop_quota", dec["T-comp"]["reason"])
check("T-multi dropped (inventory=0, whole trace)",
      dec["T-multi"]["decision"] == "drop_quota", dec["T-multi"]["reason"])
check("T-multi blocked_service=inventory",
      dec["T-multi"]["blocked_service"] == "inventory")
exports = {e["trace_id"] for e in snap["exports"]}
check("only T1 exported, no partial spans", exports == {"T1"}, str(exports))
pay = next(q for q in snap["quotas"] if q["service"] == "payment")
check("payment quota not exceeded", pay["used"] <= pay["quota"] == 1,
      str(pay))

print("== idempotent re-finalize ==")
st, again = call("POST", f"/api/windows/{wid}/finalize", {})
check("re-finalize 200", st == 200)
check("no duplicate export", len(again["exports"]) == 1)

print("== reject span after close ==")
st, err = call("POST", "/api/spans", dict(
    span_id="x", trace_id="Tx", service="gateway", operation="op",
    start_ms=base + 10, duration_ms=5, status="ok"))
check("post-close span rejected 409", st == 409, str(st))

print("== history ==")
st, hist = call("GET", "/api/windows")
check("history lists window", any(x["id"] == wid for x in hist["windows"]))

print("== speed-up estimate (new window, parallel join) ==")
st, w2 = call("POST", "/api/windows", {
    "collect_ms": 20000, "grace_ms": 2000, "slow_ms": 500,
    "default_quota": 5, "quotas": {}})
check("second window created", st == 201, str(st))
b2 = w2["window"]["start_ms"]
for body in [
    dict(span_id="E-a", trace_id="T-est", service="gateway", operation="auth",
         start_ms=b2, duration_ms=200, status="ok", prerequisites=[]),
    dict(span_id="E-b", trace_id="T-est", service="gateway", operation="profile",
         start_ms=b2 + 40, duration_ms=200, status="ok", prerequisites=[]),
    dict(span_id="E-c", trace_id="T-est", service="orders", operation="create",
         start_ms=b2 + 240, duration_ms=400, status="ok",
         prerequisites=["E-a", "E-b"]),
]:
    st, _ = call("POST", "/api/spans", body)
    check(f"span {body['span_id']} accepted", st == 200, str(st))

st, est = call("POST", "/api/estimates", {
    "trace_id": "T-est", "service": "orders", "savings": {"E-c": 300}})
check("estimate ok", st == 200 and est["status"] == "estimated", str(est)[:200])
check("makespan before 640", est["before"]["makespan_ms"] == 640,
      str(est["before"]["makespan_ms"]))
check("makespan after 340", est["after"]["makespan_ms"] == 340,
      str(est["after"]["makespan_ms"]))
check("improvement 300", est["improvement_ms"] == 300)
check("before chain ends at E-c", est["before"]["critical_chain"][-1] == "E-c",
      str(est["before"]["critical_chain"]))
check("after chain present", bool(est["after"]["critical_chain"]))
check("same snapshot fingerprint",
      est["before"]["snapshot_fingerprint"] == est["after"]["snapshot_fingerprint"])
e_after = next(s for s in est["after"]["spans"] if s["span_id"] == "E-c")
check("dependent gap preserved (join starts when last prereq ends)",
      e_after["gap_ms"] == 0, str(e_after["gap_ms"]))
e_b = next(s for s in est["after"]["spans"] if s["span_id"] == "E-b")
check("independent start preserved", e_b["start_ms"] == b2 + 40)

print("== estimate pauses when a declaration is missing ==")
st, _ = call("POST", "/api/spans", dict(
    span_id="E-x", trace_id="T-est", service="search", operation="q",
    start_ms=b2 + 900, duration_ms=10, status="ok"))
st, paused = call("POST", "/api/estimates", {
    "trace_id": "T-est", "service": "orders", "savings": {"E-c": 10}})
check("estimation paused", paused["status"] == "paused")
codes = {e["code"] for e in paused["errors"]}
check("missing declaration named", "missing_declaration" in codes, str(codes))
check("offending span listed",
      any("E-x" in e["span_ids"] for e in paused["errors"]
          if e["code"] == "missing_declaration"))

print("== declaration back-fill then re-query ==")
st, fixed = call("POST", "/api/spans", {
    "span_id": "E-x", "prerequisites": []})
check("declaration-only back-fill 200", st == 200, str(st))
st, est2 = call("POST", "/api/estimates", {
    "trace_id": "T-est", "service": "orders", "savings": {"E-c": 10}})
check("estimate works after back-fill", est2["status"] == "estimated",
      str(est2)[:200])
st, cat = call("GET", "/api/traces/estimate?trace_id=T-est")
check("catalogue lists services", "orders" in cat["services"], str(cat)[:200])

print("== simulate restart (reload from SQLite) ==")
st, r = call("POST", "/api/simulate-restart", {})
check("restart endpoint ok", st == 200 and r["startup_count"] == 2, str(r))
st, snap2 = call("GET", f"/api/windows/{wid}")
check("closed window restored after restart",
      snap2["window"]["status"] == "closed" and len(snap2["exports"]) == 1)

print(f"\nSMOKE RESULT: {PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
