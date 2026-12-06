"""P3-M5 Savings Ledger module.

Provides:
- Function `record_savings(db, mandate_id, final_price_paise)` to record negotiated savings
- Function `get_savings_summary(db, dept_id, period_start, period_end)` for savings reports
- Tool `record_savings` for agent to record savings after negotiation
- Tool `get_savings_summary` for management reporting
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from . import foundation as f, mandate
from .foundation import Database, HomingoError
from .tool_gate import Tool, register_tool


def init(db: Database) -> None:
    """Initialize savings_ledger tables."""
    db.script("""
    CREATE TABLE IF NOT EXISTS savings_ledger(
      savings_id TEXT PRIMARY KEY,
      mandate_id TEXT NOT NULL UNIQUE,
      case_id TEXT NOT NULL,
      dept_id TEXT NOT NULL,
      vendor_id TEXT NOT NULL,
      item_id TEXT NOT NULL,
      quantity INTEGER NOT NULL,
      vendor_quote_paise INTEGER NOT NULL,
      target_price_paise INTEGER NOT NULL,
      final_price_paise INTEGER NOT NULL,
      walk_away_paise INTEGER NOT NULL,
      savings_vs_quote_paise INTEGER NOT NULL,
      savings_vs_target_paise INTEGER NOT NULL,
      savings_pct_vs_quote REAL NOT NULL,
      savings_pct_vs_target REAL NOT NULL,
      status TEXT NOT NULL DEFAULT 'RECORDED',  -- RECORDED, VERIFIED, DISPUTED
      recorded_at TEXT NOT NULL,
      verified_at TEXT,
      verified_by TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_savings_ledger_case ON savings_ledger(case_id);
    CREATE INDEX IF NOT EXISTS idx_savings_ledger_dept ON savings_ledger(dept_id);
    CREATE INDEX IF NOT EXISTS idx_savings_ledger_vendor ON savings_ledger(vendor_id);
    CREATE INDEX IF NOT EXISTS idx_savings_ledger_recorded ON savings_ledger(recorded_at);
    """)
    f.emit(db, "savings_ledger.init", {"status": "ok"})


@dataclass
class SavingsRecord:
    """Record of savings from a negotiation."""
    savings_id: str
    mandate_id: str
    case_id: str
    dept_id: str
    vendor_id: str
    item_id: str
    quantity: int
    vendor_quote_paise: int
    target_price_paise: int
    final_price_paise: int
    walk_away_paise: int
    savings_vs_quote_paise: int
    savings_vs_target_paise: int
    savings_pct_vs_quote: float
    savings_pct_vs_target: float
    status: str
    recorded_at: str
    verified_at: str | None = None
    verified_by: str | None = None


@dataclass
class SavingsSummary:
    """Summary of savings for a department/period."""
    dept_id: str
    period_start: str
    period_end: str
    total_cases: int
    total_volume_paise: int
    total_savings_vs_quote_paise: int
    total_savings_vs_target_paise: int
    avg_savings_pct_vs_quote: float
    avg_savings_pct_vs_target: float
    cases: list[dict]


def record_savings(
    db: Database,
    mandate_id: str,
    final_price_paise: int
) -> SavingsRecord:
    """
    Record savings from a completed negotiation.

    Args:
        db: Database connection
        mandate_id: Completed mandate ID
        final_price_paise: Final agreed price per unit in paise

    Returns:
        SavingsRecord with calculated savings
    """
    mand = mandate.get_mandate(db, mandate_id)
    if not mand:
        raise HomingoError("NOT_FOUND", f"Mandate {mandate_id} not found")

    if mand.status != "COMPLETED":
        raise HomingoError("INVALID_STATE", f"Mandate status is {mand.status}, expected COMPLETED")

    # Get case details
    case = db.one("SELECT * FROM cases WHERE case_id=?", (mand.case_id,))
    if not case:
        raise HomingoError("NOT_FOUND", f"Case {mand.case_id} not found")

    # Get quote
    quote = db.one("SELECT * FROM quotes WHERE quote_id=?", (mand.quote_id,))
    if not quote:
        raise HomingoError("NOT_FOUND", f"Quote {mand.quote_id} not found")

    # Calculate savings
    vendor_quote_paise = quote["unit_price_paise"]
    target_price_paise = mand.target_price_paise
    walk_away_paise = mand.walk_away_price_paise
    quantity = case["qty"]

    savings_vs_quote_paise = (vendor_quote_paise - final_price_paise) * quantity
    savings_vs_target_paise = (target_price_paise - final_price_paise) * quantity

    savings_pct_vs_quote = 0.0
    if vendor_quote_paise > 0:
        savings_pct_vs_quote = (vendor_quote_paise - final_price_paise) / vendor_quote_paise * 100

    savings_pct_vs_target = 0.0
    if target_price_paise > 0:
        savings_pct_vs_target = (target_price_paise - final_price_paise) / target_price_paise * 100

    # Save to ledger
    savings_id = f.next_id(db, "SAVE")
    now_iso = f.now_iso(db)

    db.execute("""
        INSERT INTO savings_ledger(
            savings_id, mandate_id, case_id, dept_id, vendor_id, item_id,
            quantity, vendor_quote_paise, target_price_paise, final_price_paise,
            walk_away_paise, savings_vs_quote_paise, savings_vs_target_paise,
            savings_pct_vs_quote, savings_pct_vs_target, status, recorded_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, (
        savings_id, mandate_id, mand.case_id, case["dept_id"], mand.vendor_id,
        case["item_id"], quantity, vendor_quote_paise, target_price_paise,
        final_price_paise, walk_away_paise, savings_vs_quote_paise,
        savings_vs_target_paise, savings_pct_vs_quote, savings_pct_vs_target,
        "RECORDED", now_iso
    ))

    # Emit event
    f.emit(db, "savings_ledger.recorded", {
        "savings_id": savings_id,
        "mandate_id": mandate_id,
        "savings_vs_quote_paise": savings_vs_quote_paise,
        "savings_vs_target_paise": savings_vs_target_paise,
        "savings_pct_vs_quote": savings_pct_vs_quote,
        "savings_pct_vs_target": savings_pct_vs_target
    })

    return SavingsRecord(
        savings_id=savings_id,
        mandate_id=mandate_id,
        case_id=mand.case_id,
        dept_id=case["dept_id"],
        vendor_id=mand.vendor_id,
        item_id=case["item_id"],
        quantity=quantity,
        vendor_quote_paise=vendor_quote_paise,
        target_price_paise=target_price_paise,
        final_price_paise=final_price_paise,
        walk_away_paise=walk_away_paise,
        savings_vs_quote_paise=savings_vs_quote_paise,
        savings_vs_target_paise=savings_vs_target_paise,
        savings_pct_vs_quote=savings_pct_vs_quote,
        savings_pct_vs_target=savings_pct_vs_target,
        status="RECORDED"
    )


def get_savings_summary(
    db: Database,
    dept_id: str | None = None,
    period_start: str | None = None,
    period_end: str | None = None
) -> SavingsSummary:
    """
    Get savings summary for a department and period.

    Args:
        db: Database connection
        dept_id: Optional department filter
        period_start: Optional start date (ISO format)
        period_end: Optional end date (ISO format)

    Returns:
        SavingsSummary with aggregated data
    """
    where_clauses = ["1=1"]
    params = []

    if dept_id:
        where_clauses.append("dept_id = ?")
        params.append(dept_id)

    if period_start:
        where_clauses.append("recorded_at >= ?")
        params.append(period_start)

    if period_end:
        where_clauses.append("recorded_at <= ?")
        params.append(period_end)

    where_sql = " AND ".join(where_clauses)

    # Get aggregate stats
    agg = db.one(f"""
        SELECT
            COUNT(*) as total_cases,
            SUM(vendor_quote_paise * quantity) as total_volume_paise,
            SUM(savings_vs_quote_paise) as total_savings_vs_quote_paise,
            SUM(savings_vs_target_paise) as total_savings_vs_target_paise,
            AVG(savings_pct_vs_quote) as avg_savings_pct_vs_quote,
            AVG(savings_pct_vs_target) as avg_savings_pct_vs_target
        FROM savings_ledger
        WHERE {where_sql}
    """, tuple(params))

    # Get individual cases
    cases = db.all(f"""
        SELECT
            savings_id, mandate_id, case_id, vendor_id, item_id,
            quantity, vendor_quote_paise, target_price_paise, final_price_paise,
            savings_vs_quote_paise, savings_vs_target_paise,
            savings_pct_vs_quote, savings_pct_vs_target, status, recorded_at
        FROM savings_ledger
        WHERE {where_sql}
        ORDER BY recorded_at DESC
    """, tuple(params))

    return SavingsSummary(
        dept_id=dept_id or "ALL",
        period_start=period_start or "BEGINNING",
        period_end=period_end or "NOW",
        total_cases=agg["total_cases"] or 0,
        total_volume_paise=agg["total_volume_paise"] or 0,
        total_savings_vs_quote_paise=agg["total_savings_vs_quote_paise"] or 0,
        total_savings_vs_target_paise=agg["total_savings_vs_target_paise"] or 0,
        avg_savings_pct_vs_quote=agg["avg_savings_pct_vs_quote"] or 0.0,
        avg_savings_pct_vs_target=agg["avg_savings_pct_vs_target"] or 0.0,
        cases=[dict(c) for c in cases]
    )


def get_savings_by_vendor(
    db: Database,
    vendor_id: str,
    period_start: str | None = None,
    period_end: str | None = None
) -> list[dict]:
    """Get savings records for a specific vendor."""
    where_clauses = ["vendor_id = ?"]
    params = [vendor_id]

    if period_start:
        where_clauses.append("recorded_at >= ?")
        params.append(period_start)

    if period_end:
        where_clauses.append("recorded_at <= ?")
        params.append(period_end)

    where_sql = " AND ".join(where_clauses)

    return db.all(f"""
        SELECT * FROM savings_ledger
        WHERE {where_sql}
        ORDER BY recorded_at DESC
    """, tuple(params))


def verify_savings(db: Database, savings_id: str, verifier: str) -> SavingsRecord:
    """Verify a savings record (manager action)."""
    record = db.one("SELECT * FROM savings_ledger WHERE savings_id=?", (savings_id,))
    if not record:
        raise HomingoError("NOT_FOUND", f"Savings record {savings_id} not found")

    now_iso = f.now_iso(db)
    db.execute("""
        UPDATE savings_ledger SET status=?, verified_at=?, verified_by=?
        WHERE savings_id=?
    """, ("VERIFIED", now_iso, verifier, savings_id))

    f.emit(db, "savings_ledger.verified", {
        "savings_id": savings_id,
        "verified_by": verifier
    })

    record_dict = dict(record)
    record_dict["status"] = "VERIFIED"
    return SavingsRecord(**record_dict)


def dispute_savings(db: Database, savings_id: str, reason: str) -> SavingsRecord:
    """Dispute a savings record."""
    record = db.one("SELECT * FROM savings_ledger WHERE savings_id=?", (savings_id,))
    if not record:
        raise HomingoError("NOT_FOUND", f"Savings record {savings_id} not found")

    now_iso = f.now_iso(db)
    db.execute("""
        UPDATE savings_ledger SET status=? WHERE savings_id=?
    """, ("DISPUTED", savings_id))

    f.emit(db, "savings_ledger.disputed", {
        "savings_id": savings_id,
        "reason": reason
    })

    record_dict = dict(record)
    record_dict["status"] = "DISPUTED"
    return SavingsRecord(**record_dict)


# ---------- Tools ----------

class RecordSavingsArgs(BaseModel):
    mandate_id: str
    final_price_paise: int


def _record_savings(db: Database, a: RecordSavingsArgs) -> dict:
    """Tool: Record savings from a completed negotiation."""
    try:
        result = record_savings(db, a.mandate_id, a.final_price_paise)
        return {
            "ok": True,
            "savings_id": result.savings_id,
            "mandate_id": result.mandate_id,
            "savings_vs_quote_paise": result.savings_vs_quote_paise,
            "savings_vs_target_paise": result.savings_vs_target_paise,
            "savings_pct_vs_quote": result.savings_pct_vs_quote,
            "savings_pct_vs_target": result.savings_pct_vs_target,
            "status": result.status
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


class GetSavingsSummaryArgs(BaseModel):
    dept_id: str | None = None
    period_start: str | None = None
    period_end: str | None = None


def _get_savings_summary(db: Database, a: GetSavingsSummaryArgs) -> dict:
    """Tool: Get savings summary for a department and period."""
    try:
        result = get_savings_summary(db, a.dept_id, a.period_start, a.period_end)
        return {
            "ok": True,
            "dept_id": result.dept_id,
            "period_start": result.period_start,
            "period_end": result.period_end,
            "total_cases": result.total_cases,
            "total_volume_paise": result.total_volume_paise,
            "total_savings_vs_quote_paise": result.total_savings_vs_quote_paise,
            "total_savings_vs_target_paise": result.total_savings_vs_target_paise,
            "avg_savings_pct_vs_quote": result.avg_savings_pct_vs_quote,
            "avg_savings_pct_vs_target": result.avg_savings_pct_vs_target,
            "cases": result.cases
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


class VerifySavingsArgs(BaseModel):
    savings_id: str
    verifier: str


def _verify_savings(db: Database, a: VerifySavingsArgs) -> dict:
    """Tool: Verify a savings record (manager action)."""
    try:
        result = verify_savings(db, a.savings_id, a.verifier)
        return {
            "ok": True,
            "savings_id": result.savings_id,
            "status": result.status
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


def register() -> None:
    register_tool(Tool(
        "record_savings",
        "Record savings from a completed negotiation mandate.",
        RecordSavingsArgs,
        _record_savings
    ))
    register_tool(Tool(
        "get_savings_summary",
        "Get aggregated savings summary for a department and period.",
        GetSavingsSummaryArgs,
        _get_savings_summary
    ))
    register_tool(Tool(
        "verify_savings",
        "Verify a savings record (manager action).",
        VerifySavingsArgs,
        _verify_savings
    ))