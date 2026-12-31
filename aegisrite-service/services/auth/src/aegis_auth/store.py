"""SQLite store: profiles (with photos) and the sign-in audit.

The tokens this service issues are stateless JWTs (the format the Aegis backend verifies), so there is no session table.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  email TEXT PRIMARY KEY, object_id TEXT NOT NULL, display_name TEXT NOT NULL,
  given_name TEXT, surname TEXT, job_title TEXT, department TEXT, company TEXT,
  office_location TEXT, city TEXT, country TEXT, mobile_phone TEXT, business_phone TEXT,
  employee_id TEXT, employee_type TEXT, manager_name TEXT, manager_email TEXT,
  photo BLOB, photo_type TEXT, photo_synced_at REAL, photo_checked_at REAL,
  created_at REAL NOT NULL, last_login_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sign_ins (
  id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, email TEXT, outcome TEXT NOT NULL, reason TEXT, ip TEXT
);
"""

PROFILE_FIELDS = (
    "object_id",
    "display_name",
    "given_name",
    "surname",
    "job_title",
    "department",
    "company",
    "office_location",
    "city",
    "country",
    "mobile_phone",
    "business_phone",
    "employee_id",
    "employee_type",
    "manager_name",
    "manager_email",
)


class Store:
    def __init__(self, path: Path | str) -> None:
        self.path = str(path)
        self._lock = threading.Lock()
        self._memory: sqlite3.Connection | None = None
        if self.path == ":memory:":
            self._memory = sqlite3.connect(":memory:", check_same_thread=False)
        else:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if self._memory is not None:
                yield self._memory
                self._memory.commit()
                return
            db = sqlite3.connect(self.path, timeout=10)
            try:
                db.execute("PRAGMA journal_mode=WAL")
                yield db
                db.commit()
            finally:
                db.close()

    @staticmethod
    def _rows(db: sqlite3.Connection, sql: str, args: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        cur = db.execute(sql, args)
        cols = [c[0] for c in cur.description or []]
        return [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]

    # ------------------------------------------------------------------ users

    def upsert_user(self, email: str, profile: dict[str, Any]) -> None:
        now = time.time()
        cols = ", ".join(PROFILE_FIELDS)
        marks = ", ".join("?" for _ in PROFILE_FIELDS)
        updates = ", ".join(f"{k}=excluded.{k}" for k in PROFILE_FIELDS)
        with self._db() as db:
            db.execute(
                f"INSERT INTO users (email, {cols}, created_at, last_login_at) VALUES (?, {marks}, ?, ?) "  # noqa: S608
                f"ON CONFLICT(email) DO UPDATE SET {updates}, last_login_at=excluded.last_login_at",
                (email, *(profile.get(k) for k in PROFILE_FIELDS), now, now),
            )

    def get_user(self, email: str) -> dict[str, Any] | None:
        with self._db() as db:
            rows = self._rows(db, "SELECT * FROM users WHERE email = ?", (email,))
        return rows[0] if rows else None

    def set_photo(self, email: str, photo: tuple[bytes, str] | None) -> None:
        now = time.time()
        with self._db() as db:
            if photo:
                db.execute(
                    "UPDATE users SET photo=?, photo_type=?, photo_synced_at=?, photo_checked_at=? WHERE email=?",
                    (photo[0], photo[1], now, now, email),
                )
            else:  # checked and none came back: keep an older photo (a failed fetch is not "removed"), note the check
                db.execute("UPDATE users SET photo_checked_at=? WHERE email=?", (now, email))

    def photo_is_stale(self, email: str, refresh_hours: int) -> bool:
        u = self.get_user(email)
        if not u:
            return False
        checked = u["photo_checked_at"]
        return checked is None or time.time() - checked >= refresh_hours * 3600

    # ------------------------------------------------------------------ audit

    def log_sign_in(self, email: str | None, outcome: str, reason: str | None, ip: str | None) -> None:
        with self._db() as db:
            db.execute(
                "INSERT INTO sign_ins (at, email, outcome, reason, ip) VALUES (?,?,?,?,?)",
                (time.time(), email, outcome, reason, ip),
            )

    def sign_ins(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._db() as db:
            return self._rows(
                db, "SELECT at, email, outcome, reason, ip FROM sign_ins ORDER BY id DESC LIMIT ?", (limit,)
            )
