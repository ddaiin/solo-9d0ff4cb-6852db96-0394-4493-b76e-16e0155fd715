"""Speed-up estimation over the spans already committed for one trace.

The estimator is deliberately **read-only** and independent of tail-sampling:
it looks at every span row received for a trace_id in *all* windows, including
traces that were dropped by the sampler, and answers "how much earlier would
this trace finish if stages of service X were faster?".

Rules implemented here
----------------------
* A span may declare a list of prerequisite span_ids.  The stage can only
  start after *all* prerequisites have finished; an empty list means the stage
  starts independently.
* The target service's stage durations are reduced by the requested number of
  milliseconds, clamped at zero.  Stages of other services keep their
  durations.
* Independent stages keep their measured start time.  Every dependent stage
  keeps its measured *slack* (``start - max(prerequisite ends)``), so after a
  speed-up it starts once its (possibly earlier) prerequisites finish plus
  that same slack.
* Before and after schedules are derived from one immutable span snapshot.
* Estimation is paused (and the involved spans are named) when a declaration
  is missing/malformed, a prerequisite was never received, the dependency
  graph contains a cycle, or the measured timestamps contradict a declared
  dependency.

Everything in this module is pure Python (stdlib only); the server feeds in
rows read under the SQLite lock.
"""

from __future__ import annotations

import hashlib
import heapq
import json
from typing import Any, Iterable

# Error codes surfaced to the API / UI.
MISSING_DECLARATION = "missing_declaration"
MISSING_PREREQUISITE = "missing_prerequisite"
DEPENDENCY_CYCLE = "dependency_cycle"
TIMING_CONFLICT = "timing_conflict"

# Fields that must agree when the same span_id is received in several windows.
_DUPLICATE_FIELDS = ("trace_id", "service", "operation", "start_ms",
                     "duration_ms", "status")


def decode_prerequisites(raw: Any) -> tuple[list[str] | None, str | None]:
    """Decode a persisted prerequisites value.

    Returns ``(list_of_span_ids, None)`` for a valid declaration and
    ``(None, reason)`` when the declaration is absent (legacy row, NULL) or
    malformed.  A present-but-empty list is a valid "independent" declaration.
    """
    if raw is None:
        return None, "missing"
    if isinstance(raw, list):
        values: Any = raw
    elif isinstance(raw, str):
        try:
            values = json.loads(raw)
        except (TypeError, ValueError):
            return None, "malformed"
    else:
        return None, "malformed"
    if not isinstance(values, list):
        return None, "malformed"
    out: list[str] = []
    for value in values:
        if not isinstance(value, str):
            return None, "malformed"
        value = value.strip()
        if not value or len(value) > 200:
            return None, "malformed"
        if value not in out:
            out.append(value)
    return out, None


def aggregate_spans(rows: Iterable[Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Group span rows for one trace_id, de-duplicating by span_id.

    Rows are ordered by (window_id, insertion id), so the first copy of a
    duplicated span_id wins deterministically.  All windows that contained a
    copy are recorded on the span; differing duplicate copies are reported to
    the caller as a warning (they are not silently averaged or merged).
    """
    ordered_rows = sorted(
        (dict(r) for r in rows),
        key=lambda r: (r.get("window_id") or 0, r.get("id") or 0),
    )
    spans_by_id: dict[str, dict[str, Any]] = {}
    windows_by_id: dict[str, set[int]] = {}
    duplicates: list[dict[str, Any]] = []

    for row in ordered_rows:
        span_id = str(row["span_id"])
        window_id = row.get("window_id")
        prerequisites, declaration_error = decode_prerequisites(
            row.get("prerequisites")
        )
        if span_id in spans_by_id:
            if window_id is not None:
                windows_by_id[span_id].add(int(window_id))
            first = spans_by_id[span_id]
            differs = any(
                first.get(field) != row.get(field) for field in _DUPLICATE_FIELDS
            ) or first["prerequisites"] != prerequisites
            duplicates.append({
                "span_id": span_id,
                "window_id": window_id,
                "differs": differs,
            })
            continue

        span = {
            "span_id": span_id,
            "trace_id": str(row["trace_id"]),
            "service": str(row["service"]),
            "operation": str(row["operation"]),
            "start_ms": int(row["start_ms"]),
            "duration_ms": int(row["duration_ms"]),
            "status": str(row["status"]),
            "prerequisites": prerequisites,
            "prerequisite_error": declaration_error,
        }
        span["end_ms"] = span["start_ms"] + span["duration_ms"]
        spans_by_id[span_id] = span
        windows_by_id[span_id] = set()
        if window_id is not None:
            windows_by_id[span_id].add(int(window_id))

    for span_id, windows in windows_by_id.items():
        spans_by_id[span_id]["window_ids"] = sorted(windows)
    return list(spans_by_id.values()), duplicates


def snapshot_fingerprint(spans: list[dict[str, Any]]) -> str:
    """Stable hash of the exact span snapshot used for before/after."""
    canonical = [
        {
            "span_id": s["span_id"],
            "service": s["service"],
            "operation": s["operation"],
            "start_ms": s["start_ms"],
            "duration_ms": s["duration_ms"],
            "status": s["status"],
            "prerequisites": s["prerequisites"],
            "prerequisite_error": s["prerequisite_error"],
        }
        for s in sorted(spans, key=lambda x: x["span_id"])
    ]
    payload = json.dumps(canonical, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def snapshot_meta(
    trace_id: str,
    spans: list[dict[str, Any]],
    duplicates: list[dict[str, Any]],
    as_of_ms: int,
) -> dict[str, Any]:
    duplicate_ids = sorted({d["span_id"] for d in duplicates})
    mismatch_ids = sorted({d["span_id"] for d in duplicates if d["differs"]})
    window_ids = sorted({
        window_id
        for span in spans
        for window_id in span.get("window_ids", [])
    })
    return {
        "trace_id": trace_id,
        "span_count": len(spans),
        "window_ids": window_ids,
        "duplicate_span_ids": duplicate_ids,
        "duplicate_mismatch_span_ids": mismatch_ids,
        "as_of_ms": as_of_ms,
        "fingerprint": snapshot_fingerprint(spans),
    }


def _warnings(
    snapshot: dict[str, Any], clamped: dict[str, int]
) -> list[dict[str, Any]]:
    warnings: list[dict[str, Any]] = []
    if snapshot["duplicate_span_ids"]:
        warnings.append({
            "code": "duplicate_span",
            "message": (
                "同一 span_id 在多个窗口被重复上报，估算按首次收到的副本去重"
            ),
            "span_ids": snapshot["duplicate_span_ids"],
        })
    if snapshot["duplicate_mismatch_span_ids"]:
        warnings.append({
            "code": "duplicate_mismatch",
            "message": (
                "重复上报的 span 副本内容不一致，估算使用首次收到的副本；"
                "差异不会被合并"
            ),
            "span_ids": snapshot["duplicate_mismatch_span_ids"],
        })
    if clamped:
        warnings.append({
            "code": "saving_clamped",
            "message": "部分阶段的节省毫秒数超过原耗时，已按最低 0ms 截断",
            "span_ids": sorted(clamped),
            "details": clamped,
        })
    return warnings


def _strongly_connected_components(
    graph: dict[str, list[str]]
) -> list[list[str]]:
    """Iterative Tarjan SCC (no recursion limit on long dependency chains)."""
    index = 0
    indices: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    components: list[list[str]] = []

    for root in sorted(graph):
        if root in indices:
            continue
        # Each work item is (node, iterator over its yet-unvisited edges).
        work: list[tuple[str, int]] = [(root, 0)]
        while work:
            node, edge_index = work[-1]
            if edge_index == 0:
                indices[node] = low[node] = index
                index += 1
                stack.append(node)
                on_stack.add(node)
            neighbours = graph[node]
            if edge_index < len(neighbours):
                work[-1] = (node, edge_index + 1)
                neighbour = neighbours[edge_index]
                if neighbour not in indices:
                    work.append((neighbour, 0))
                elif neighbour in on_stack:
                    low[node] = min(low[node], indices[neighbour])
                continue
            # All edges explored: close this node.
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == indices[node]:
                component: list[str] = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    component.append(member)
                    if member == node:
                        break
                components.append(sorted(component))
    return components


def _find_cycles(graph: dict[str, list[str]]) -> list[list[str]]:
    cycles: list[list[str]] = []
    for component in _strongly_connected_components(graph):
        if len(component) > 1 or component[0] in graph[component[0]]:
            cycles.append(component)
    cycles.sort(key=lambda c: (len(c), c))
    return cycles


def _chain_ids(
    critical_id: str,
    spans_by_id: dict[str, dict[str, Any]],
    end_by_id: dict[str, int],
) -> list[str]:
    """One deterministic chain ending at the span that sets the makespan."""
    chain: list[str] = []
    current: str | None = critical_id
    seen: set[str] = set()
    while current is not None and current not in seen:
        seen.add(current)
        chain.append(current)
        prerequisites = [
            p for p in (spans_by_id[current]["prerequisites"] or [])
            if p in spans_by_id
        ]
        if not prerequisites:
            break
        current = max(prerequisites, key=lambda p: (end_by_id[p], p))
    chain.reverse()
    return chain


def _summary(
    spans_by_id: dict[str, dict[str, Any]],
    times: dict[str, dict[str, int]],
    fingerprint: str,
    savings: dict[str, int],
    clamped: dict[str, int],
) -> dict[str, Any]:
    start_ms = min(t["start_ms"] for t in times.values())
    end_ms = max(t["end_ms"] for t in times.values())
    critical_id = max(times, key=lambda sid: (
        times[sid]["end_ms"],
        spans_by_id[sid]["start_ms"],
        sid,
    ))
    chain = _chain_ids(critical_id, spans_by_id, {
        sid: t["end_ms"] for sid, t in times.items()
    })
    chain_set = set(chain)

    rows: list[dict[str, Any]] = []
    for span in sorted(
        spans_by_id.values(), key=lambda s: (times[s["span_id"]]["start_ms"],
                                             s["span_id"])
    ):
        sid = span["span_id"]
        row = {
            "span_id": sid,
            "service": span["service"],
            "operation": span["operation"],
            "prerequisites": span["prerequisites"],
            "start_ms": times[sid]["start_ms"],
            "end_ms": times[sid]["end_ms"],
            "duration_ms": times[sid]["duration_ms"],
            "gap_ms": times[sid]["gap_ms"],
            "window_ids": span.get("window_ids", []),
            "saving_ms": savings.get(sid, 0),
            "saving_clamped": sid in clamped,
            "on_critical_chain": sid in chain_set,
        }
        rows.append(row)
    return {
        "start_ms": start_ms,
        "end_ms": end_ms,
        "makespan_ms": end_ms - start_ms,
        "critical_span_id": critical_id,
        "critical_chain": chain,
        "snapshot_fingerprint": fingerprint,
        "spans": rows,
    }


def estimate(
    trace_id: str,
    service: str,
    savings: dict[str, int],
    spans: list[dict[str, Any]],
    duplicates: list[dict[str, Any]],
    *,
    known_elsewhere: dict[str, str] | None = None,
    tolerance_ms: int = 0,
    as_of_ms: int = 0,
) -> dict[str, Any]:
    """Validate dependencies and, when consistent, compare before/after.

    ``savings`` must already be validated by the caller (known span ids, all
    belonging to ``service``, non-negative integer values).  The result has
    ``status == "paused"`` with populated ``errors`` when estimation cannot
    proceed; no partial before/after schedule is returned in that case.
    """
    known_elsewhere = known_elsewhere or {}
    spans_by_id = {s["span_id"]: s for s in spans}
    snapshot = snapshot_meta(trace_id, spans, duplicates, as_of_ms)
    errors: list[dict[str, Any]] = []
    cycle_nodes: set[str] = set()

    # 1. Missing / malformed prerequisite declarations ----------------------
    for span in sorted(spans, key=lambda s: s["span_id"]):
        reason = span["prerequisite_error"]
        if reason is None:
            continue
        errors.append({
            "code": MISSING_DECLARATION,
            "message": (
                f"span {span['span_id']} 缺少可用的前置说明（{reason}）："
                "无法判断它是独立启动还是依赖其他阶段，已暂停估算；"
                "可重新上报该 span_id 并补上 prerequisites 声明"
            ),
            "span_ids": [span["span_id"]],
            "details": {"reason": reason},
        })

    # 2. Declared prerequisites that were never received --------------------
    missing: dict[str, list[str]] = {}
    for span in spans:
        if span["prerequisites"] is None:
            continue
        for prerequisite in span["prerequisites"]:
            if prerequisite not in spans_by_id:
                missing.setdefault(prerequisite, []).append(span["span_id"])
    for prerequisite, dependents in sorted(missing.items()):
        detail: dict[str, Any] = {"missing_span_id": prerequisite}
        if prerequisite in known_elsewhere:
            detail["found_in_trace"] = known_elsewhere[prerequisite]
            why = f"它只在 trace {known_elsewhere[prerequisite]} 中出现"
        else:
            why = "它还没有在任何窗口被收到"
        errors.append({
            "code": MISSING_PREREQUISITE,
            "message": (
                f"span {', '.join(sorted(dependents))} 声明的前置 "
                f"{prerequisite} 未被收到（{why}），已暂停估算；补传后可重查"
            ),
            "span_ids": sorted(set(dependents) | {prerequisite}),
            "details": detail,
        })

    # 3. Dependency cycles --------------------------------------------------
    graph = {
        span["span_id"]: [
            p for p in (span["prerequisites"] or []) if p in spans_by_id
        ]
        for span in spans
    }
    for cycle in _find_cycles(graph):
        cycle_nodes.update(cycle)
        errors.append({
            "code": DEPENDENCY_CYCLE,
            "message": (
                "检测到前置依赖成环，涉及 span "
                f"{', '.join(cycle)}，已暂停估算"
            ),
            "span_ids": cycle,
            "details": {"cycle": cycle},
        })

    # 4. Measured timestamps contradicting a dependency --------------------
    for span in sorted(spans, key=lambda s: s["span_id"]):
        sid = span["span_id"]
        prerequisites = [
            p for p in (span["prerequisites"] or []) if p in spans_by_id
        ]
        if not prerequisites or sid in cycle_nodes:
            continue
        offending = [
            p for p in prerequisites
            if spans_by_id[p]["end_ms"] > span["start_ms"] + tolerance_ms
        ]
        if not offending:
            continue
        details = {
            "dependent_span_id": sid,
            "dependent_start_ms": span["start_ms"],
            "prerequisite_end_ms": {
                p: spans_by_id[p]["end_ms"] for p in sorted(offending)
            },
            "tolerance_ms": tolerance_ms,
        }
        errors.append({
            "code": TIMING_CONFLICT,
            "message": (
                f"span {sid} 在 {span['start_ms']}ms 启动，但前置 "
                f"{', '.join(sorted(offending))} 尚未结束"
                f"（结束于 {max(spans_by_id[p]['end_ms'] for p in offending)}ms），"
                "与实测时序冲突，已暂停估算"
            ),
            "span_ids": sorted(set(offending) | {sid}),
            "details": details,
        })

    if errors:
        return {
            "status": "paused",
            "trace_id": trace_id,
            "service": service,
            "snapshot": snapshot,
            "errors": errors,
            "warnings": _warnings(snapshot, {}),
            "savings": {
                "requested": dict(sorted(savings.items())),
                "applied": {},
                "clamped": {},
            },
            "before": None,
            "after": None,
            "improvement_ms": None,
        }

    # Schedules ------------------------------------------------------------
    applied: dict[str, int] = {}
    clamped: dict[str, int] = {}
    for sid, requested in savings.items():
        original = spans_by_id[sid]["duration_ms"]
        applied[sid] = min(requested, original)
        if requested > original:
            clamped[sid] = requested - original

    # Kahn topological order (graph is acyclic at this point).
    indegree = {sid: len(deps) for sid, deps in graph.items()}
    dependents: dict[str, list[str]] = {sid: [] for sid in graph}
    for sid, deps in graph.items():
        for dependency in deps:
            dependents[dependency].append(sid)
    ready = [
        (spans_by_id[sid]["start_ms"], sid)
        for sid, degree in indegree.items() if degree == 0
    ]
    heapq.heapify(ready)
    topo: list[str] = []
    while ready:
        _, sid = heapq.heappop(ready)
        topo.append(sid)
        for child in sorted(dependents[sid]):
            indegree[child] -= 1
            if indegree[child] == 0:
                heapq.heappush(
                    ready, (spans_by_id[child]["start_ms"], child)
                )

    after_times: dict[str, dict[str, int]] = {}
    for sid in topo:
        span = spans_by_id[sid]
        prerequisites = graph[sid]
        new_duration = span["duration_ms"] - applied.get(sid, 0)
        if prerequisites:
            latest_original_end = max(
                spans_by_id[p]["end_ms"] for p in prerequisites
            )
            gap = span["start_ms"] - latest_original_end
            new_start = max(
                after_times[p]["end_ms"] for p in prerequisites
            ) + gap
        else:
            gap = 0
            new_start = span["start_ms"]
        after_times[sid] = {
            "start_ms": new_start,
            "end_ms": new_start + new_duration,
            "duration_ms": new_duration,
            "gap_ms": gap,
        }

    before_times = {
        sid: {
            "start_ms": span["start_ms"],
            "end_ms": span["end_ms"],
            "duration_ms": span["duration_ms"],
            "gap_ms": (
                span["start_ms"] - max(
                    spans_by_id[p]["end_ms"]
                    for p in graph[sid]
                )
                if graph[sid] else 0
            ),
        }
        for sid, span in spans_by_id.items()
    }

    fingerprint = snapshot["fingerprint"]
    before = _summary(spans_by_id, before_times, fingerprint, {}, {})
    after = _summary(spans_by_id, after_times, fingerprint, applied, clamped)
    return {
        "status": "estimated",
        "trace_id": trace_id,
        "service": service,
        "snapshot": snapshot,
        "errors": [],
        "warnings": _warnings(snapshot, clamped),
        "savings": {
            "requested": dict(sorted(savings.items())),
            "applied": dict(sorted(applied.items())),
            "clamped": dict(sorted(clamped.items())),
        },
        "before": before,
        "after": after,
        "improvement_ms": before["makespan_ms"] - after["makespan_ms"],
    }
