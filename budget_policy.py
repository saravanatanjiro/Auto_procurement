"""M04 approval policy tiers and budget encumbrance ledger."""
from __future__ import annotations

from .foundation import Database, ABZEnterpriseError

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS policy_rules(
  rule_id TEXT PRIMARY KEY, min_paise INTEGER NOT NULL, max_paise INTEGER,
  action TEXT NOT NULL, approver_role TEXT, description TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS budgets(dept_id TEXT PRIMARY KEY, total_paise INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS encumbrances(
  case_id TEXT PRIMARY KEY, dept_id TEXT NOT NULL,
  reserved_paise INTEGER NOT NULL DEFAULT 0, committed_paise INTEGER NOT NULL DEFAULT 0,
  spent_paise INTEGER NOT NULL DEFAULT 0);
"""

SEED_RULES = [
    ("P-001", 0, 5_000_000, "AUTO_APPROVE", None, "Below Rs 50,000: auto-approve"),
    ("P-002", 5_000_000, 50_000_000, "REQUIRE_APPROVAL", "MANAGER", "Rs 50,000 to below Rs 5,00,000: manager approval"),
    ("P-003", 50_000_000, None, "REQUIRE_APPROVAL", "FINANCE", "Rs 5,00,000 and above: finance approval"),
]
SEED_BUDGETS = [("ENG", 150_000_000), ("OPS", 80_000_000), ("MKT", 50_000_000), ("HR", 25_000_000)]


def init(db: Database) -> None:
    db.script(SCHEMA_SQL)


def seed(db: Database) -> None:
    for r in SEED_RULES:
        db.execute("INSERT OR IGNORE INTO policy_rules VALUES(?,?,?,?,?,?)", r)
    for b in SEED_BUDGETS:
        db.execute("INSERT OR IGNORE INTO budgets VALUES(?,?)", b)


def evaluate_approval(db: Database, amount_paise: int) -> dict:
    row = db.one(
        "SELECT * FROM policy_rules WHERE min_paise<=? AND (max_paise IS NULL OR ?<max_paise) "
        "ORDER BY min_paise DESC LIMIT 1", (amount_paise, amount_paise))
    if not row:
        raise ABZEnterpriseError("POLICY_DENIED", "no approval rule matches amount")
    return {"action": row["action"], "rule_id": row["rule_id"], "approver_role": row["approver_role"]}


def available_paise(db: Database, dept_id: str) -> int:
    """available = total - SUM(reserved + committed + spent). May go negative only by approved variance."""
    b = db.one("SELECT total_paise FROM budgets WHERE dept_id=?", (dept_id,))
    if not b:
        raise ABZEnterpriseError("NOT_FOUND", f"no budget for {dept_id}")
    used = db.one(
        "SELECT COALESCE(SUM(reserved_paise+committed_paise+spent_paise),0) AS u "
        "FROM encumbrances WHERE dept_id=?", (dept_id,))["u"]
    return b["total_paise"] - used


def _enc(db: Database, case_id: str) -> dict:
    row = db.one("SELECT * FROM encumbrances WHERE case_id=?", (case_id,))
    if not row:
        raise ABZEnterpriseError("NOT_FOUND", f"no encumbrance for {case_id}")
    return row


def headroom_paise(db: Database, case_id: str) -> int:
    """Money this case may commit: department available + its own reservation."""
    e = _enc(db, case_id)
    return available_paise(db, e["dept_id"]) + e["reserved_paise"]


def reserve(db: Database, case_id: str, dept_id: str, amount: int) -> None:
    if amount <= 0:
        raise ABZEnterpriseError("VALIDATION", "amount must be positive")
    if db.one("SELECT 1 AS x FROM encumbrances WHERE case_id=?", (case_id,)):
        raise ABZEnterpriseError("VALIDATION", "already reserved")
    avail = available_paise(db, dept_id)
    if amount > avail:
        raise ABZEnterpriseError("INSUFFICIENT_BUDGET", f"short by {amount - avail} paise")
    db.execute("INSERT INTO encumbrances(case_id,dept_id,reserved_paise) VALUES(?,?,?)",
               (case_id, dept_id, amount))


def commit(db: Database, case_id: str, amount: int) -> None:
    e = _enc(db, case_id)
    if e["committed_paise"] > 0:
        raise ABZEnterpriseError("VALIDATION", "already committed")
    head = headroom_paise(db, case_id)
    if amount > head:
        raise ABZEnterpriseError("INSUFFICIENT_BUDGET", f"short by {amount - head} paise")
    db.execute("UPDATE encumbrances SET committed_paise=?, reserved_paise=0 WHERE case_id=?",
               (amount, case_id))


def shrink_commit(db: Database, case_id: str, new_amount: int) -> None:
    e = _enc(db, case_id)
    if new_amount > e["committed_paise"]:
        raise ABZEnterpriseError("VALIDATION", "shrink_commit cannot increase")
    db.execute("UPDATE encumbrances SET committed_paise=? WHERE case_id=?", (new_amount, case_id))


def spend(db: Database, case_id: str, amount: int) -> int:
    """Record payment. Returns overrun = max(0, amount - committed). No limit check."""
    e = _enc(db, case_id)
    db.execute("UPDATE encumbrances SET spent_paise=?, committed_paise=0, reserved_paise=0 "
               "WHERE case_id=?", (amount, case_id))
    return max(0, amount - e["committed_paise"])


def release(db: Database, case_id: str) -> None:
    if db.one("SELECT 1 AS x FROM encumbrances WHERE case_id=?", (case_id,)):
        db.execute("UPDATE encumbrances SET reserved_paise=0, committed_paise=0 WHERE case_id=?",
                   (case_id,))


def increase_budget(db: Database, dept_id: str, amount: int) -> None:
    if amount <= 0:
        raise ABZEnterpriseError("VALIDATION", "amount must be positive")
    available_paise(db, dept_id)
    db.execute("UPDATE budgets SET total_paise=total_paise+? WHERE dept_id=?", (amount, dept_id))