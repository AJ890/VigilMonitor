"""SQLite storage: one connection, WAL mode, guarded by a lock. All times are unix seconds (UTC)."""
from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable

from .models import Camera, Settings, Target

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL COLLATE NOCASE, pwhash TEXT NOT NULL,
  role TEXT NOT NULL CHECK(role IN ('admin','viewer')), created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(
  token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created REAL NOT NULL, expires REAL NOT NULL, agent TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS cameras(id TEXT PRIMARY KEY, json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS targets(id TEXT PRIMARY KEY, json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS segments(
  id INTEGER PRIMARY KEY AUTOINCREMENT,                  -- never reused: it is in URLs and in uploads under way
  camera TEXT NOT NULL,                                  -- '' = deleted by the user, its files are still to be removed
  start REAL NOT NULL, end REAL NOT NULL,
  size INTEGER NOT NULL, path TEXT UNIQUE NOT NULL,      -- relative, '/' separated; also the key on every target
  mime TEXT NOT NULL,                                    -- full MSE type incl. codecs
  event INTEGER NOT NULL DEFAULT 0,                      -- 1 = overlaps an event (longer retention)
  keep INTEGER NOT NULL DEFAULT 0,                       -- 1 = overlaps a starred event, never expires
  local INTEGER NOT NULL DEFAULT 1);                     -- 1 = file is still under <data>/recordings
CREATE INDEX IF NOT EXISTS segments_time ON segments(camera, start);
CREATE INDEX IF NOT EXISTS segments_age ON segments(local, start);
CREATE TABLE IF NOT EXISTS copies(
  segment_id INTEGER NOT NULL REFERENCES segments(id) ON DELETE CASCADE, target TEXT NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('done','failed','expired')), attempts INTEGER NOT NULL DEFAULT 0,
  next_try REAL NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '', at REAL NOT NULL,
  PRIMARY KEY(segment_id, target));
CREATE INDEX IF NOT EXISTS copies_state ON copies(target, state);
CREATE TABLE IF NOT EXISTS events(
  id TEXT PRIMARY KEY, camera TEXT NOT NULL,
  kind TEXT NOT NULL,                                    -- object motion line loiter tamper offline
  label TEXT NOT NULL DEFAULT '', score REAL NOT NULL DEFAULT 0,
  start REAL NOT NULL, end REAL,                         -- end NULL while in progress
  zones TEXT NOT NULL DEFAULT '[]',                      -- JSON list of zone names entered
  box TEXT, track INTEGER,                               -- best box [x,y,w,h] normalised; tracker id
  thumb TEXT NOT NULL DEFAULT '',                        -- path relative to <data>/thumbs, '' = none
  description TEXT NOT NULL DEFAULT '',
  reviewed INTEGER NOT NULL DEFAULT 0, starred INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS events_time ON events(start);
CREATE INDEX IF NOT EXISTS events_camera ON events(camera, start);
CREATE TABLE IF NOT EXISTS activity(                     -- motion level for the timeline, 10 s buckets
  camera TEXT NOT NULL, t INTEGER NOT NULL, level REAL NOT NULL, PRIMARY KEY(camera, t)) WITHOUT ROWID;
"""


def _make_private(path: str) -> None:
    """The passwords of cameras and targets are in there as plain text, so only the owner may read it."""
    with contextlib.suppress(FileExistsError):
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
    for name in (path, path + "-wal", path + "-shm"):  # SQLite creates the last two with the mode of the first
        with contextlib.suppress(OSError):  # absent, somebody else's, or a file system without modes
            os.chmod(name, 0o600)


class DB:
    def __init__(self, path: Path | str) -> None:
        self.lock = threading.RLock()
        if os.name == "posix" and str(path) != ":memory:":
            _make_private(str(path))
        self._c = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._c.row_factory = sqlite3.Row
        for pragma in ("journal_mode=WAL", "synchronous=NORMAL", "busy_timeout=5000", "temp_store=MEMORY",
                       "foreign_keys=OFF"):  # off until the old tables are replaced, which must not empty others
            self._c.execute(f"PRAGMA {pragma}")
        for table in ("users", "segments"):
            self._stop_reusing_ids(table)
        self._c.executescript(SCHEMA)
        self._c.execute("PRAGMA foreign_keys=ON")

    def _stop_reusing_ids(self, table: str) -> None:
        """Rebuild a table made before its id was AUTOINCREMENT; SQLite cannot change that in place."""
        old = self.one("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,))
        if not old or "AUTOINCREMENT" in old["sql"]:
            return
        create = re.search(rf"CREATE TABLE IF NOT EXISTS {table}(\(.*?\);)", SCHEMA, re.S)[1]
        self._c.execute("BEGIN IMMEDIATE")
        try:
            self._c.execute(f"CREATE TABLE {table}_new{create}")
            self._c.execute(f"INSERT INTO {table}_new SELECT * FROM {table}")
            self._c.execute(f"DROP TABLE {table}")  # with its indexes, which SCHEMA creates again
            self._c.execute(f"ALTER TABLE {table}_new RENAME TO {table}")
            self._c.execute("COMMIT")
        except BaseException:
            self._c.execute("ROLLBACK")
            raise

    def close(self) -> None:
        with self.lock:
            self._c.close()

    def execute(self, sql: str, args: Iterable[Any] = ()) -> int:
        """Run one write. Returns lastrowid for INSERT, otherwise the affected row count."""
        with self.lock:
            cur = self._c.execute(sql, tuple(args))
            return cur.lastrowid if sql.lstrip()[:6].upper() == "INSERT" else cur.rowcount

    def executemany(self, sql: str, rows: Iterable[Iterable[Any]]) -> None:
        with self.lock:
            self._c.execute("BEGIN IMMEDIATE")
            try:
                self._c.executemany(sql, rows)
                self._c.execute("COMMIT")
            except BaseException:
                self._c.execute("ROLLBACK")
                raise

    def all(self, sql: str, args: Iterable[Any] = ()) -> list[dict[str, Any]]:
        with self.lock:
            return [dict(r) for r in self._c.execute(sql, tuple(args)).fetchall()]

    def one(self, sql: str, args: Iterable[Any] = ()) -> dict[str, Any] | None:
        with self.lock:
            r = self._c.execute(sql, tuple(args)).fetchone()
            return dict(r) if r else None

    # --- typed configuration -------------------------------------------------
    def cameras(self) -> list[Camera]:
        cams = [Camera.model_validate_json(r["json"]) for r in self.all("SELECT json FROM cameras")]
        return sorted(cams, key=lambda c: (c.order, c.name.lower()))

    def camera(self, id: str) -> Camera | None:
        r = self.one("SELECT json FROM cameras WHERE id=?", (id,))
        return Camera.model_validate_json(r["json"]) if r else None

    def save_camera(self, cam: Camera) -> None:
        self.execute("INSERT INTO cameras VALUES(?,?) ON CONFLICT(id) DO UPDATE SET json=excluded.json",
                     (cam.id, cam.model_dump_json()))

    def targets(self) -> list[Target]:
        return [Target.model_validate_json(r["json"]) for r in self.all("SELECT json FROM targets ORDER BY rowid")]

    def target(self, id: str) -> Target | None:
        r = self.one("SELECT json FROM targets WHERE id=?", (id,))
        return Target.model_validate_json(r["json"]) if r else None

    def save_target(self, t: Target) -> None:
        self.execute("INSERT INTO targets VALUES(?,?) ON CONFLICT(id) DO UPDATE SET json=excluded.json",
                     (t.id, t.model_dump_json()))

    def settings(self) -> Settings:
        r = self.one("SELECT json FROM kv WHERE key='settings'")
        return Settings.model_validate_json(r["json"]) if r else Settings()

    def save_settings(self, s: Settings) -> None:
        self.put("settings", json.loads(s.model_dump_json()))

    def get(self, key: str, default: Any = None) -> Any:
        r = self.one("SELECT json FROM kv WHERE key=?", (key,))
        return json.loads(r["json"]) if r else default

    def put(self, key: str, value: Any) -> None:
        self.execute("INSERT INTO kv VALUES(?,?) ON CONFLICT(key) DO UPDATE SET json=excluded.json",
                     (key, json.dumps(value)))
