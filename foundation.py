"""M01 foundation: errors, money, time, ids, database, settings, event bus."""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Callable


class ABZEnterpriseError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


# ---------- money (integer paise, 100 paise = 1 rupee) ----------
def pct_of(amount_paise: int, bps: int) -> int:
    """amount * bps / 10000 rounded half up. 1 bps = 0.01 percent."""
    if amount_paise < 0 or bps < 0:
        raise ABZEnterpriseError("VALIDATION", "pct_of needs non-negative inputs")
    return (amount_paise * bps + 5000) // 10000


def rupees(paise: int) -> str:
    """Indian digit grouping: 12345678 -> '₹1,23,456.78'."""
    sign = "-" if paise < 0 else ""
    r, p = divmod(abs(paise), 100)
    s = str(r)
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        parts: list[str] = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        s = ",".join(parts + [tail])
    return f"{sign}₹{s}.{p:02d}"


# ---------- time (UTC ISO strings) ----------
ISO = "%Y-%m-%dT%H:%M:%SZ"


def to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime(ISO)


def parse_iso(s: str) -> datetime:
    return datetime.strptime(s, ISO).replace(tzinfo=timezone.utc)


# ---------- database ----------
class Database:
    def __init__(self, path: str = ":memory:"):
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self._in_tx = False

    @contextmanager
    def tx(self):
        """Atomic block. Nested calls join the outer transaction."""
        with self.lock:
            if self._in_tx:
                yield
                return
            self.conn.execute("BEGIN IMMEDIATE")
            self._in_tx = True
            try:
                yield
                self.conn.execute("COMMIT")
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            finally:
                self._in_tx = False

    def execute(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self.lock:
            return self.conn.execute(sql, params)

    def one(self, sql: str, params: tuple = ()) -> dict | None:
        with self.lock:
            row = self.conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    def all(self, sql: str, params: tuple = ()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def script(self, sql: str) -> None:
        with self.lock:
            self.conn.executescript(sql)


# ---------- settings ----------
DEFAULT_SETTINGS: dict[str, Any] = {
    "clock_mode": "SIM",
    "sim_now": "2026-01-05T09:00:00Z",
    "scenario": "HAPPY",  # HAPPY | PRICE_MISMATCH | PARTIAL_DELIVERY
    "match_tolerance_bps": 200,
    "match_tolerance_abs_paise": 50000,
    "score_weights": {"price": 50, "lead": 25, "terms": 15, "rating": 10},
    "rfq_vendor_count": 3,
    "quote_delay_hours": [24, 36, 48],
    "ack_delay_hours": 12,
    "invoice_delay_hours": 24,
    "remainder_delay_hours": 48,
    "dup_window_hours": 72,
    "max_agent_iterations": 10,
}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS counters(prefix TEXT PRIMARY KEY, n INTEGER NOT NULL);
"""


def init(db: Database) -> None:
    db.script(SCHEMA_SQL)


def get_setting(db: Database, key: str) -> Any:
    row = db.one("SELECT value FROM settings WHERE key=?", (key,))
    if row:
        return json.loads(row["value"])
    if key not in DEFAULT_SETTINGS:
        raise ABZEnterpriseError("NOT_FOUND", f"unknown setting {key}")
    return DEFAULT_SETTINGS[key]


def set_setting(db: Database, key: str, value: Any) -> None:
    if key not in DEFAULT_SETTINGS:
        raise ABZEnterpriseError("NOT_FOUND", f"unknown setting {key}")
    db.execute(
        "INSERT INTO settings(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, json.dumps(value)),
    )


# ---------- clock ----------
def now(db: Database) -> datetime:
    if get_setting(db, "clock_mode") == "REAL":
        return datetime.now(timezone.utc).replace(microsecond=0)
    return parse_iso(get_setting(db, "sim_now"))


def now_iso(db: Database) -> str:
    return to_iso(now(db))


def set_sim_now(db: Database, dt: datetime) -> None:
    if get_setting(db, "clock_mode") != "SIM":
        raise ABZEnterpriseError("VALIDATION", "clock is not in SIM mode")
    if dt < now(db):
        raise ABZEnterpriseError("TIME_BACKWARDS", "simulation time only moves forward")
    set_setting(db, "sim_now", to_iso(dt))


# ---------- ids ----------
def next_id(db: Database, prefix: str) -> str:
    with db.tx():
        db.execute("INSERT OR IGNORE INTO counters(prefix,n) VALUES(?,0)", (prefix,))
        db.execute("UPDATE counters SET n=n+1 WHERE prefix=?", (prefix,))
        n = db.one("SELECT n FROM counters WHERE prefix=?", (prefix,))["n"]
    return f"{prefix}-{n:04d}"


# ---------- event bus (synchronous, in-process) ----------
_HANDLERS: dict[str, list[Callable[[Database, dict], None]]] = {}


def on(name: str, fn: Callable[[Database, dict], None]) -> None:
    lst = _HANDLERS.setdefault(name, [])
    if fn not in lst:
        lst.append(fn)


def emit(db: Database, name: str, payload: dict) -> None:
    for fn in list(_HANDLERS.get(name, [])):
        fn(db, payload)


def clear_handlers() -> None:
    _HANDLERS.clear()