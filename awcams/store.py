"""SQLite: cameras (with the guardian's consent flags) and events.

Both per-camera switches -- ``record`` and ``events`` -- default to 0. The only way to
turn one on is ``set_flags`` with a non-empty ``by``, and every change is appended to
``consent_log`` (who, what, when), so "why is the garage camera recording?" has an
answer that is not somebody's memory.

Event rows expire too (``delete_events_before``): a one-line description of household
activity is kept no longer than the retention the operator set, not forever.
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS cameras (
    entity_id   TEXT PRIMARY KEY,
    name        TEXT NOT NULL DEFAULT '',
    source_kind TEXT NOT NULL DEFAULT '',
    record      INTEGER NOT NULL DEFAULT 0,
    events      INTEGER NOT NULL DEFAULT 0,
    last_seen   REAL
);
CREATE TABLE IF NOT EXISTS consent_log (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_id TEXT NOT NULL,
    field     TEXT NOT NULL,
    value     INTEGER NOT NULL,
    by_whom   TEXT NOT NULL,
    at        REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    camera        TEXT NOT NULL,
    started_at    REAL NOT NULL,
    ended_at      REAL,
    trigger       TEXT NOT NULL,
    summary       TEXT NOT NULL DEFAULT '',
    summary_error TEXT NOT NULL DEFAULT '',
    clip_path     TEXT,
    clip_offset_s REAL,
    clip_pruned   INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS events_camera_time ON events (camera, started_at);
CREATE INDEX IF NOT EXISTS events_clip ON events (clip_path);
"""

FLAGS = ("record", "events")
EVENT_FIELDS = ("ended_at", "summary", "summary_error", "clip_path", "clip_offset_s",
                "clip_pruned")


class Store:
    def __init__(self, path):
        self.path = str(path)
        if self.path != ":memory:":
            from .media import private_dir
            private_dir(Path(self.path).parent)
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        if self.path != ":memory:":
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.chmod(self.path + suffix, 0o600)
                except OSError:
                    pass
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            if self.path != ":memory:":
                self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript(SCHEMA)
            self._db.commit()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _rows(self, sql: str, args=()) -> list:
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, args).fetchall()]

    def _write(self, sql: str, args=()) -> int:
        with self._lock:
            cur = self._db.execute(sql, args)
            self._db.commit()
            return cur.lastrowid

    # ── cameras ─────────────────────────────────────────────────────────────

    def upsert_camera(self, entity_id: str, name: str, source_kind: str,
                      now: Optional[float] = None) -> None:
        """Register or refresh a camera. Never touches the consent flags."""
        self._write(
            "INSERT INTO cameras (entity_id, name, source_kind, last_seen) VALUES (?,?,?,?) "
            "ON CONFLICT(entity_id) DO UPDATE SET name=excluded.name, "
            "source_kind=excluded.source_kind, last_seen=excluded.last_seen",
            (entity_id, name, source_kind, now if now is not None else time.time()))

    def set_flags(self, entity_id: str, *, by: str, record: Optional[bool] = None,
                  events: Optional[bool] = None, now: Optional[float] = None) -> dict:
        by = (by or "").strip()
        if not by:
            raise ValueError("a consent change must name the guardian making it (--by)")
        if self.camera(entity_id) is None:
            raise KeyError(f"unknown camera {entity_id} (run `awcams discover` first)")
        now = now if now is not None else time.time()
        changes = [(name, int(bool(value)))
                   for name, value in (("record", record), ("events", events))
                   if value is not None]
        if changes:
            with self._lock:
                with self._db:
                    for name, intval in changes:
                        self._db.execute(f"UPDATE cameras SET {name}=? WHERE entity_id=?",
                                         (intval, entity_id))
                        self._db.execute(
                            "INSERT INTO consent_log (entity_id, field, value, by_whom, at) "
                            "VALUES (?,?,?,?,?)", (entity_id, name, intval, by, now))
        return self.camera(entity_id)

    def camera(self, entity_id: str) -> Optional[dict]:
        rows = self._rows("SELECT * FROM cameras WHERE entity_id=?", (entity_id,))
        return rows[0] if rows else None

    def cameras(self) -> list:
        return self._rows("SELECT * FROM cameras ORDER BY entity_id")

    def consent_log(self, entity_id: Optional[str] = None) -> list:
        if entity_id:
            return self._rows("SELECT * FROM consent_log WHERE entity_id=? ORDER BY id",
                              (entity_id,))
        return self._rows("SELECT * FROM consent_log ORDER BY id")

    # ── events ──────────────────────────────────────────────────────────────

    def add_event(self, camera: str, started_at: float, trigger: str) -> int:
        return self._write("INSERT INTO events (camera, started_at, trigger) VALUES (?,?,?)",
                           (camera, started_at, trigger))

    def update_event(self, event_id: int, **fields) -> None:
        bad = set(fields) - set(EVENT_FIELDS)
        if bad:
            raise ValueError(f"not an event field: {', '.join(sorted(bad))}")
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        self._write(f"UPDATE events SET {cols} WHERE id=?", (*fields.values(), event_id))

    def event(self, event_id: int) -> Optional[dict]:
        rows = self._rows("SELECT * FROM events WHERE id=?", (event_id,))
        return rows[0] if rows else None

    def events(self, camera: Optional[str] = None, since: Optional[float] = None,
               limit: int = 50) -> list:
        where, args = [], []
        if camera:
            where.append("camera=?")
            args.append(camera)
        if since is not None:
            where.append("started_at>=?")
            args.append(since)
        sql = "SELECT * FROM events"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY started_at DESC, id DESC LIMIT ?"
        args.append(max(1, min(int(limit), 1000)))
        return self._rows(sql, args)

    def count_events(self) -> int:
        return self._rows("SELECT COUNT(*) AS n FROM events")[0]["n"]

    def close_orphans(self, now: float) -> int:
        """Events a previous run left behind: still open (it was killed mid-event), or
        closed with the summary still queued. Each gets an error saying so, never a
        quiet blank. Returns how many rows were touched."""
        with self._lock:
            a = self._db.execute(
                "UPDATE events SET ended_at=?, summary_error=? WHERE ended_at IS NULL",
                (now, "daemon stopped mid-event; the end time is when it restarted"))
            b = self._db.execute(
                "UPDATE events SET summary_error=? WHERE summary='' AND summary_error=''",
                ("daemon stopped before this event was summarised",))
            self._db.commit()
            return a.rowcount + b.rowcount

    def delete_events_before(self, cutoff: float) -> int:
        """Drop closed events that started before ``cutoff``. An open event is kept."""
        with self._lock:
            cur = self._db.execute(
                "DELETE FROM events WHERE started_at<? AND ended_at IS NOT NULL", (cutoff,))
            self._db.commit()
            return cur.rowcount

    def mark_clips_pruned(self, rel_paths: list) -> int:
        n = 0
        for rel in rel_paths:
            with self._lock:
                cur = self._db.execute(
                    "UPDATE events SET clip_pruned=1 WHERE clip_path=? AND clip_pruned=0", (rel,))
                self._db.commit()
                n += cur.rowcount
        return n
