"""SQLite persistence layer for the tail-sampling workbench.

All state needed to resume an unfinished window after a restart lives here:
window definitions, per-service quotas, received spans and export records.
The trace-level keep/drop decisions themselves are *derived* from spans and
quotas and therefore do not need a separate table.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from typing import Any, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS windows (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    start_ms        INTEGER NOT NULL,
    collect_ms      INTEGER NOT NULL,
    grace_ms        INTEGER NOT NULL,
    slow_ms         INTEGER NOT NULL,
    default_quota   INTEGER NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('open','closed')),
    finalized_at_ms INTEGER
);

CREATE TABLE IF NOT EXISTS quotas (
    window_id    INTEGER NOT NULL,
    service      TEXT NOT NULL,
    quota        INTEGER NOT NULL,
    PRIMARY KEY (window_id, service),
    FOREIGN KEY (window_id) REFERENCES windows (id)
);

CREATE TABLE IF NOT EXISTS spans (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    span_id       TEXT NOT NULL UNIQUE,
    trace_id      TEXT NOT NULL,
    service       TEXT NOT NULL,
    operation     TEXT NOT NULL,
    start_ms      INTEGER NOT NULL,
    duration_ms   INTEGER NOT NULL,
    status        TEXT NOT NULL,
    received_ms   INTEGER NOT NULL,
    late          INTEGER NOT NULL DEFAULT 0,
    window_id     INTEGER NOT NULL,
    FOREIGN KEY (window_id) REFERENCES windows (id)
);
CREATE INDEX IF NOT EXISTS idx_spans_trace ON spans (window_id, trace_id);
CREATE INDEX IF NOT EXISTS idx_spans_window ON spans (window_id);

CREATE TABLE IF NOT EXISTS exports (
    window_id      INTEGER NOT NULL,
    trace_id       TEXT NOT NULL,
    exported_at_ms INTEGER NOT NULL,
    span_count     INTEGER NOT NULL,
    PRIMARY KEY (window_id, trace_id),
    FOREIGN KEY (window_id) REFERENCES windows (id)
);

-- Optional prerequisite declaration per span. Kept separate from the span
-- measurement row so that back-filling a declaration (re-reporting the same
-- span_id) never rewrites the sampled data or export records.
CREATE TABLE IF NOT EXISTS span_declarations (
    span_id       TEXT PRIMARY KEY,
    prerequisites TEXT NOT NULL,       -- JSON array of span_id strings
    updated_ms    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class Storage:
    """Thin, thread-safe wrapper around a single SQLite database file."""

    def __init__(self, path: str):
        self.path = path
        # check_same_thread=False is safe because every call is guarded by
        # the re-entrant lock; the HTTP server is single threaded anyway.
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._lock = threading.RLock()
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    # ------------------------------------------------------------------ meta
    def get_meta(self, key: str) -> Optional[str]:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM meta WHERE key=?", (key,)
            ).fetchone()
            return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
            self._conn.commit()

    # --------------------------------------------------------------- windows
    def create_window(
        self,
        start_ms: int,
        collect_ms: int,
        grace_ms: int,
        slow_ms: int,
        default_quota: int,
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO windows(start_ms, collect_ms, grace_ms, slow_ms, "
                "default_quota, status) VALUES(?,?,?,?,?,'open')",
                (start_ms, collect_ms, grace_ms, slow_ms, default_quota),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def get_active_window(self) -> Optional[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM windows WHERE status='open' "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()

    def get_window(self, window_id: int) -> Optional[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM windows WHERE id=?", (window_id,)
            ).fetchone()

    def list_windows(self, limit: int = 50) -> list[sqlite3.Row]:
        with self._lock:
            return list(
                self._conn.execute(
                    "SELECT * FROM windows ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
            )

    def close_window(self, window_id: int, finalized_at_ms: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE windows SET status='closed', finalized_at_ms=? WHERE id=?",
                (finalized_at_ms, window_id),
            )
            self._conn.commit()

    # ---------------------------------------------------------------- quotas
    def upsert_quota(self, window_id: int, service: str, quota: int) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO quotas(window_id, service, quota) VALUES(?,?,?) "
                "ON CONFLICT(window_id, service) DO UPDATE SET quota=excluded.quota",
                (window_id, service, quota),
            )
            self._conn.commit()

    def get_quotas(self, window_id: int) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT service, quota FROM quotas WHERE window_id=?",
                (window_id,),
            ).fetchall()
            return {r["service"]: r["quota"] for r in rows}

    # ----------------------------------------------------------------- spans
    def insert_span(self, span: dict[str, Any], window_id: int, now_ms: int,
                    late: bool, declaration: Optional[list[str]] = None,
                    declaration_present: bool = False) -> dict[str, Any]:
        """Insert a span measurement and optionally its prerequisite declaration.

        Returns ``{"inserted": bool, "declaration_saved": bool,
        "declaration_changed": bool}``.  Measurements are insert-only
        (duplicate span_id is idempotent); declarations may be back-filled or
        corrected by re-reporting the same span_id, without touching sampled
        span rows or export records.
        """
        with self._lock:
            exists = self._conn.execute(
                "SELECT * FROM spans WHERE span_id=?", (span["span_id"],)
            ).fetchone()
            inserted = False
            measurement_mismatch = False
            if not exists:
                self._conn.execute(
                    "INSERT INTO spans(span_id, trace_id, service, operation, "
                    "start_ms, duration_ms, status, received_ms, late, window_id) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        span["span_id"], span["trace_id"], span["service"],
                        span["operation"], span["start_ms"], span["duration_ms"],
                        span["status"], now_ms, 1 if late else 0, window_id,
                    ),
                )
                inserted = True
            else:
                # Measurements are immutable. A re-report that also carries a
                # corrected declaration is accepted for the declaration only,
                # and any conflicting measurement is reported back, never
                # silently merged.
                measurement_mismatch = any(
                    exists[field] != span[field]
                    for field in ("trace_id", "service", "operation",
                                  "start_ms", "duration_ms", "status")
                )

            saved = changed = False
            if declaration_present:
                payload = json.dumps(declaration or [], ensure_ascii=False)
                row = self._conn.execute(
                    "SELECT prerequisites FROM span_declarations WHERE span_id=?",
                    (span["span_id"],),
                ).fetchone()
                if row is None:
                    self._conn.execute(
                        "INSERT INTO span_declarations(span_id, prerequisites, "
                        "updated_ms) VALUES(?,?,?)",
                        (span["span_id"], payload, now_ms),
                    )
                    saved = True
                elif row["prerequisites"] != payload:
                    self._conn.execute(
                        "UPDATE span_declarations SET prerequisites=?, updated_ms=? "
                        "WHERE span_id=?",
                        (payload, now_ms, span["span_id"]),
                    )
                    saved = True
                    changed = True
                else:
                    saved = True  # idempotent repeat of the same declaration
            self._conn.commit()
            return {
                "inserted": inserted,
                "declaration_saved": saved,
                "declaration_changed": changed,
                "measurement_mismatch": measurement_mismatch,
            }

    def get_spans(self, window_id: int) -> list[sqlite3.Row]:
        with self._lock:
            return list(
                self._conn.execute(
                    "SELECT s.*, d.prerequisites AS prerequisites "
                    "FROM spans s "
                    "LEFT JOIN span_declarations d ON d.span_id = s.span_id "
                    "WHERE s.window_id=? ORDER BY s.start_ms, s.id",
                    (window_id,),
                ).fetchall()
            )

    def get_spans_for_trace(self, trace_id: str) -> list[sqlite3.Row]:
        """All received copies of one trace, across every window (incl. drops)."""
        with self._lock:
            return list(
                self._conn.execute(
                    "SELECT s.*, d.prerequisites AS prerequisites "
                    "FROM spans s "
                    "LEFT JOIN span_declarations d ON d.span_id = s.span_id "
                    "WHERE s.trace_id=? ORDER BY s.window_id, s.id",
                    (trace_id,),
                ).fetchall()
            )

    def get_trace_ids(self) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT trace_id FROM spans ORDER BY trace_id"
            ).fetchall()
            return [r["trace_id"] for r in rows]

    def get_all_spans(self) -> list[sqlite3.Row]:
        """Every received span row, for the estimator's trace catalogue."""
        with self._lock:
            return list(
                self._conn.execute(
                    "SELECT s.*, d.prerequisites AS prerequisites "
                    "FROM spans s "
                    "LEFT JOIN span_declarations d ON d.span_id = s.span_id "
                    "ORDER BY s.trace_id, s.window_id, s.id"
                ).fetchall()
            )

    def trace_of_span(self, span_id: str) -> Optional[str]:
        with self._lock:
            row = self._conn.execute(
                "SELECT trace_id FROM spans WHERE span_id=? LIMIT 1",
                (span_id,),
            ).fetchone()
            return row["trace_id"] if row else None

    def save_declaration(self, span_id: str, prerequisites: list[str],
                         now_ms: int) -> bool:
        """Insert/update only the prerequisite declaration of a known span.

        Returns True when the stored value changed.  Sampled spans and export
        records are never touched.  The caller must verify the span exists.
        """
        payload = json.dumps(prerequisites, ensure_ascii=False)
        with self._lock:
            row = self._conn.execute(
                "SELECT prerequisites FROM span_declarations WHERE span_id=?",
                (span_id,),
            ).fetchone()
            changed = row is None or row["prerequisites"] != payload
            self._conn.execute(
                "INSERT INTO span_declarations(span_id, prerequisites, updated_ms) "
                "VALUES(?,?,?) ON CONFLICT(span_id) DO UPDATE SET "
                "prerequisites=excluded.prerequisites, updated_ms=excluded.updated_ms",
                (span_id, payload, now_ms),
            )
            self._conn.commit()
            return changed

    def count_window_spans(self, window_id: int) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM spans WHERE window_id=?", (window_id,)
            ).fetchone()
            return int(row["c"])

    # --------------------------------------------------------------- exports
    def save_export(self, window_id: int, trace_id: str, exported_at_ms: int,
                    span_count: int) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO exports(window_id, trace_id, "
                "exported_at_ms, span_count) VALUES(?,?,?,?)",
                (window_id, trace_id, exported_at_ms, span_count),
            )
            self._conn.commit()

    def get_exported_trace_ids(self, window_id: int) -> set[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT trace_id FROM exports WHERE window_id=?", (window_id,)
            ).fetchall()
            return {r["trace_id"] for r in rows}

    def get_exports(self, window_id: int) -> list[sqlite3.Row]:
        with self._lock:
            return list(
                self._conn.execute(
                    "SELECT * FROM exports WHERE window_id=? ORDER BY exported_at_ms",
                    (window_id,),
                ).fetchall()
            )

    # ----------------------------------------------------------------- reset
    def reset(self) -> None:
        with self._lock:
            for table in ("exports", "spans", "span_declarations", "quotas",
                          "windows", "meta"):
                self._conn.execute(f"DELETE FROM {table}")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def export_state(self) -> str:
        """Debug helper: dump the whole database as JSON."""
        with self._lock:
            payload: dict[str, Any] = {}
            for table in ("windows", "quotas", "spans", "span_declarations",
                          "exports", "meta"):
                rows = self._conn.execute(f"SELECT * FROM {table}").fetchall()
                payload[table] = [dict(r) for r in rows]
            return json.dumps(payload, ensure_ascii=False, indent=2)
