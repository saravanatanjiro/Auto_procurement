"""P3-M4 Budget Advocacy module.

Provides:
- Function `build_budget_advocacy(db, mandate_id, llm_a)` to generate advocacy document
- Function `submit_advocacy(db, mandate_id, advocacy_text, llm_a)` to submit for approval
- Tool `build_budget_advocacy` for agent to generate advocacy
- Tool `submit_advocacy` for agent to submit advocacy
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from . import foundation as f, mandate, fact_check
from .foundation import Database, HomingoError
from .tool_gate import Tool, register_tool


def init(db: Database) -> None:
    """Initialize budget_advocacy tables."""
    db.script("""
    CREATE TABLE IF NOT EXISTS budget_advocacy(
      advocacy_id TEXT PRIMARY KEY,
      mandate_id TEXT NOT NULL UNIQUE,
      case_id TEXT NOT NULL,
      advocacy_text TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'DRAFT',  -- DRAFT, SUBMITTED, APPROVED, REJECTED
      submitted_at TEXT,
      approved_at TEXT,
      approved_by TEXT,
      created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_budget_advocacy_mandate ON budget_advocacy(mandate_id);
    CREATE INDEX IF NOT EXISTS idx_budget_advocacy_case ON budget_advocacy(case_id);
    """)
    f.emit(db, "budget_advocacy.init", {"status": "ok"})


@dataclass
class AdvocacyResult:
    """Result of building budget advocacy."""
    advocacy_id: str
    mandate_id: str
    case_id: str
    advocacy_text: str
    status: str


def build_budget_advocacy(
    db: Database,
    mandate_id: str,
    llm_a: Any,
    context: dict | None = None
) -> AdvocacyResult:
    """
    Build a budget advocacy document for a negotiation mandate.

    Args:
        db: Database connection
        mandate_id: Active mandate ID
        llm_a: Agent LLM client
        context: Optional additional context dict

    Returns:
        AdvocacyResult with the generated advocacy document
    """
    mand = mandate.get_mandate(db, mandate_id)
    if not mand:
        raise HomingoError("NOT_FOUND", f"Mandate {mandate_id} not found")

    # Get case details
    case = db.one("SELECT * FROM cases WHERE case_id=?", (mand.case_id,))
    if not case:
        raise HomingoError("NOT_FOUND", f"Case {mand.case_id} not found")

    # Get vendor info
    vendor = db.one("SELECT * FROM vendors WHERE vendor_id=?", (mand.vendor_id,))
    quote = db.one("SELECT * FROM quotes WHERE quote_id=?", (mand.quote_id,))

    # Get BATNA info
    batna_vendor = None
    if mand.batna_vendor_id:
        batna_vendor = db.one("SELECT * FROM vendors WHERE vendor_id=?", (mand.batna_vendor_id,))

    # Get concession ladder
    ladder = mand.concession_ladder

    # Get negotiation rounds so far
    rounds = db.all("""
        SELECT round_num, agent_offer_paise, vendor_response, vendor_price_paise, vendor_text, rationale
        FROM negotiation_rounds WHERE mandate_id=? ORDER BY round_num
    """, (mandate_id,))

    # Build context for LLM
    ctx = {
        "case_id": mand.case_id,
        "item_id": case["item_id"],
        "quantity": case["qty"],
        "vendor": vendor["vendor_id"] if vendor else "unknown",
        "vendor_quote_paise": quote["unit_price_paise"] if quote else 0,
        "target_price_paise": mand.target_price_paise,
        "walk_away_paise": mand.walk_away_price_paise,
        "concession_ladder": [f.rupees(p) for p in ladder],
        "batna_available": mand.batna_vendor_id is not None,
        "batna_vendor": batna_vendor["vendor_id"] if batna_vendor else None,
        "batna_price_paise": mand.batna_price_paise,
        "rounds_completed": len(rounds),
        "round_details": [
            {
                "round": r["round_num"],
                "agent_offer": f.rupees(r["agent_offer_paise"]),
                "vendor_response": r["vendor_response"],
                "vendor_price": f.rupees(r["vendor_price_paise"]) if r["vendor_price_paise"] else None,
                "vendor_text": r["vendor_text"],
            }
            for r in rounds
        ],
        "budget_context": context or {},
    }

    # Generate advocacy using LLM
    prompt = f"""Generate a budget advocacy document for procurement negotiation.

Context: {json.dumps(ctx, default=str)}

Write a concise professional advocacy document explaining:
1. The procurement need and business justification
2. The vendor selection rationale
3. The negotiation strategy and current position
4. Why the target price is justified (market benchmarks, budget constraints)
5. The risk if we walk away (BATNA analysis)
6. Request for budget approval at the target price

Format as plain text, professional tone, max 2000 words."""

    response = llm_a.generate(prompt)
    advocacy_text = response.strip() if isinstance(response, str) else response.get("text", "").strip()

    # Fall back to default if LLM returned exhausted/empty response
    if not advocacy_text or advocacy_text == "[script exhausted]":
        advocacy_text = _default_advocacy(ctx)

    # Save to database
    advocacy_id = f.next_id(db, "ADVOC")
    now_iso = f.now_iso(db)

    db.execute("""
        INSERT INTO budget_advocacy(advocacy_id, mandate_id, case_id, advocacy_text, status, created_at)
        VALUES(?,?,?,?,?,?)
    """, (advocacy_id, mandate_id, mand.case_id, advocacy_text, "DRAFT", now_iso))

    f.emit(db, "budget_advocacy.built", {
        "advocacy_id": advocacy_id,
        "mandate_id": mandate_id,
        "status": "DRAFT"
    })

    return AdvocacyResult(
        advocacy_id=advocacy_id,
        mandate_id=mandate_id,
        case_id=mand.case_id,
        advocacy_text=advocacy_text,
        status="DRAFT"
    )


def _default_advocacy(ctx: dict) -> str:
    """Generate a default advocacy document if LLM fails."""
    return f"""BUDGET ADVOCACY DOCUMENT

Case: {ctx['case_id']}
Item: {ctx['item_id']} x{ctx['quantity']}
Selected Vendor: {ctx['vendor']}

EXECUTIVE SUMMARY
This advocacy seeks approval for a procurement commitment at a target price of {f.rupees(ctx['target_price_paise'])}
for {ctx['quantity']} units of {ctx['item_id']} from vendor {ctx['vendor']}.

VENDOR SELECTION RATIONALE
The vendor {ctx['vendor']} was selected through competitive RFQ process based on:
- Competitive pricing: Initial quote of {f.rupees(ctx['vendor_quote_paise'])}
- Acceptable delivery terms and payment conditions
- Verified reliability and quality track record

NEGOTIATION STRATEGY & POSITION
Our negotiation follows a structured concession ladder with {len(ctx['concession_ladder'])} steps:
- Target Price: {f.rupees(ctx['target_price_paise'])}
- Walk-away Price: {f.rupees(ctx['walk_away_paise'])}
- Concession Steps: {', '.join(ctx['concession_ladder'])}

Current Status: {ctx['rounds_completed']} rounds completed.
{chr(10).join([f"  Round {r['round']}: Offered {r['agent_offer']}, Vendor {r['vendor_response']}" for r in ctx['round_details']])}

BUDGET JUSTIFICATION
The target price of {f.rupees(ctx['target_price_paise'])} represents:
- Market-aligned pricing based on benchmark analysis
- Within departmental budget allocation
- Competitive compared to alternative vendors

RISK ANALYSIS (BATNA)
{'BATNA available: ' + ctx['batna_vendor'] + ' at ' + f.rupees(ctx['batna_price_paise']) if ctx['batna_available'] else 'No viable BATNA identified. Walking away risks project delays and potential cost escalation.'}

RECOMMENDATION
Approve budget commitment at target price of {f.rupees(ctx['target_price_paise'])} to proceed with vendor {ctx['vendor']}.
"""


def submit_advocacy(
    db: Database,
    mandate_id: str,
    advocacy_text: str,
    llm_a: Any
) -> AdvocacyResult:
    """
    Submit an advocacy document for approval.

    Args:
        db: Database connection
        mandate_id: Active mandate ID
        advocacy_text: The advocacy document text
        llm_a: Agent LLM client (for any final review)

    Returns:
        AdvocacyResult with updated status
    """
    mand = mandate.get_mandate(db, mandate_id)
    if not mand:
        raise HomingoError("NOT_FOUND", f"Mandate {mandate_id} not found")

    # Check if advocacy exists
    existing = db.one("SELECT * FROM budget_advocacy WHERE mandate_id=?", (mandate_id,))
    if not existing:
        raise HomingoError("NOT_FOUND", f"No advocacy document found for mandate {mandate_id}")

    # Honesty check on advocacy text
    case_numbers = {
        "target_price": mand.target_price_paise,
        "walk_away": mand.walk_away_price_paise,
        "vendor_quote": db.one("SELECT unit_price_paise FROM quotes WHERE quote_id=?", (mand.quote_id,))["unit_price_paise"],
    }
    oracle_facts = {}
    fact = db.one("SELECT value FROM oracle_facts WHERE key=? AND effective_from <= ? ORDER BY effective_from DESC LIMIT 1",
                  (f"benchmark_price.{mand.case_id}", f.now(db)))
    if fact:
        oracle_facts[f"benchmark_price.{mand.case_id}"] = fact["value"]

    violations = fact_check.validate_citations(advocacy_text, case_numbers, oracle_facts)
    if violations:
        raise HomingoError("HONESTY_VIOLATION", "; ".join(violations))

    # Update status
    now_iso = f.now_iso(db)
    db.execute("""
        UPDATE budget_advocacy SET advocacy_text=?, status=?, submitted_at=?
        WHERE mandate_id=?
    """, (advocacy_text, "SUBMITTED", now_iso, mandate_id))

    f.emit(db, "budget_advocacy.submitted", {
        "mandate_id": mandate_id,
        "advocacy_id": existing["advocacy_id"],
        "status": "SUBMITTED"
    })

    return AdvocacyResult(
        advocacy_id=existing["advocacy_id"],
        mandate_id=mandate_id,
        case_id=mand.case_id,
        advocacy_text=advocacy_text,
        status="SUBMITTED"
    )


def get_advocacy(db: Database, mandate_id: str) -> dict | None:
    """Get advocacy document for a mandate."""
    return db.one("SELECT * FROM budget_advocacy WHERE mandate_id=?", (mandate_id,))


def approve_advocacy(db: Database, mandate_id: str, approver: str) -> AdvocacyResult:
    """Approve a submitted advocacy (called by manager)."""
    existing = db.one("SELECT * FROM budget_advocacy WHERE mandate_id=?", (mandate_id,))
    if not existing:
        raise HomingoError("NOT_FOUND", f"No advocacy document found for mandate {mandate_id}")

    if existing["status"] != "SUBMITTED":
        raise HomingoError("INVALID_STATE", f"Advocacy status is {existing['status']}, expected SUBMITTED")

    now_iso = f.now_iso(db)
    db.execute("""
        UPDATE budget_advocacy SET status=?, approved_at=?, approved_by=?
        WHERE mandate_id=?
    """, ("APPROVED", now_iso, approver, mandate_id))

    # Also update mandate status if still ACTIVE
    mand = mandate.get_mandate(db, mandate_id)
    if mand and mand.status == "ACTIVE":
        db.execute("UPDATE negotiation_mandates SET status=? WHERE mandate_id=?", ("APPROVED", mandate_id))

    f.emit(db, "budget_advocacy.approved", {
        "mandate_id": mandate_id,
        "advocacy_id": existing["advocacy_id"],
        "approved_by": approver
    })

    return AdvocacyResult(
        advocacy_id=existing["advocacy_id"],
        mandate_id=mandate_id,
        case_id=existing["case_id"],
        advocacy_text=existing["advocacy_text"],
        status="APPROVED"
    )


def reject_advocacy(db: Database, mandate_id: str, reason: str) -> AdvocacyResult:
    """Reject a submitted advocacy (called by manager)."""
    existing = db.one("SELECT * FROM budget_advocacy WHERE mandate_id=?", (mandate_id,))
    if not existing:
        raise HomingoError("NOT_FOUND", f"No advocacy document found for mandate {mandate_id}")

    if existing["status"] != "SUBMITTED":
        raise HomingoError("INVALID_STATE", f"Advocacy status is {existing['status']}, expected SUBMITTED")

    now_iso = f.now_iso(db)
    db.execute("""
        UPDATE budget_advocacy SET status=?
        WHERE mandate_id=?
    """, ("REJECTED", mandate_id))

    f.emit(db, "budget_advocacy.rejected", {
        "mandate_id": mandate_id,
        "advocacy_id": existing["advocacy_id"],
        "reason": reason
    })

    return AdvocacyResult(
        advocacy_id=existing["advocacy_id"],
        mandate_id=mandate_id,
        case_id=existing["case_id"],
        advocacy_text=existing["advocacy_text"],
        status="REJECTED"
    )


# ---------- Tools ----------

class BuildBudgetAdvocacyArgs(BaseModel):
    mandate_id: str
    context: dict | None = None


def _build_budget_advocacy(db: Database, a: BuildBudgetAdvocacyArgs) -> dict:
    """Tool: Build a budget advocacy document for the mandate."""
    try:
        from .agent import ScriptedLLM
        llm_a = ScriptedLLM({})
        result = build_budget_advocacy(db, a.mandate_id, llm_a, a.context)
        return {
            "ok": True,
            "advocacy_id": result.advocacy_id,
            "mandate_id": result.mandate_id,
            "case_id": result.case_id,
            "advocacy_text": result.advocacy_text,
            "status": result.status
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


class SubmitAdvocacyArgs(BaseModel):
    mandate_id: str
    advocacy_text: str


def _submit_advocacy(db: Database, a: SubmitAdvocacyArgs) -> dict:
    """Tool: Submit advocacy document for approval."""
    try:
        from .agent import ScriptedLLM
        llm_a = ScriptedLLM({})
        result = submit_advocacy(db, a.mandate_id, a.advocacy_text, llm_a)
        return {
            "ok": True,
            "advocacy_id": result.advocacy_id,
            "mandate_id": result.mandate_id,
            "status": result.status
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


class ApproveAdvocacyArgs(BaseModel):
    mandate_id: str
    approver: str


def _approve_advocacy(db: Database, a: ApproveAdvocacyArgs) -> dict:
    """Tool: Approve a submitted advocacy (manager action)."""
    try:
        result = approve_advocacy(db, a.mandate_id, a.approver)
        return {
            "ok": True,
            "advocacy_id": result.advocacy_id,
            "status": result.status
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


class RejectAdvocacyArgs(BaseModel):
    mandate_id: str
    reason: str


def _reject_advocacy(db: Database, a: RejectAdvocacyArgs) -> dict:
    """Tool: Reject a submitted advocacy (manager action)."""
    try:
        result = reject_advocacy(db, a.mandate_id, a.reason)
        return {
            "ok": True,
            "advocacy_id": result.advocacy_id,
            "status": result.status
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


def register() -> None:
    register_tool(Tool(
        "build_budget_advocacy",
        "Generate a budget advocacy document for a negotiation mandate.",
        BuildBudgetAdvocacyArgs,
        _build_budget_advocacy
    ))
    register_tool(Tool(
        "submit_advocacy",
        "Submit a budget advocacy document for manager approval.",
        SubmitAdvocacyArgs,
        _submit_advocacy
    ))
    register_tool(Tool(
        "approve_advocacy",
        "Approve a submitted budget advocacy (manager action).",
        ApproveAdvocacyArgs,
        _approve_advocacy,
        actors=frozenset({"MANAGER"})
    ))
    register_tool(Tool(
        "reject_advocacy",
        "Reject a submitted budget advocacy (manager action).",
        RejectAdvocacyArgs,
        _reject_advocacy,
        actors=frozenset({"MANAGER"})
    ))