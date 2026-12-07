"""M08 intake (B1) and approval routing (B2): tools search_catalog, submit_pr, check_policy_and_budget."""
from __future__ import annotations

from datetime import timedelta

from pydantic import BaseModel, Field

from . import budget_policy as bp, case_store as cs, catalog, escalation
from .foundation import (Database, ABZEnterpriseError, get_setting, now, on, pct_of, rupees, to_iso)
from .tool_gate import Tool, register_tool


class SearchArgs(BaseModel):
    query: str = Field(min_length=1, description="free-text item description, e.g. 'laptops'")


class SubmitPRArgs(BaseModel):
    requester: str = Field(min_length=1, description="requester's name, lowercase, e.g. 'alice'")
    dept_id: str = Field(description="ENG, OPS, MKT or HR")
    item_id: str = Field(description="catalog item id from search_catalog, e.g. ITM-001")
    qty: int = Field(ge=1, le=10000)
    needed_by: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$", description="YYYY-MM-DD")
    justification: str = Field(min_length=1)
    confirm_duplicate: bool = False


class CaseArgs(BaseModel):
    case_id: str


def _search(db: Database, a: SearchArgs) -> dict:
    items = catalog.search_items(db, a.query)
    return {"items": [{**i, "ref_price_display": rupees(i["ref_price_paise"])} for i in items]}


def _submit(db: Database, a: SubmitPRArgs) -> dict:
    item = catalog.get_item(db, a.item_id)
    catalog.get_department(db, a.dept_id)
    cutoff = to_iso(now(db) - timedelta(hours=get_setting(db, "dup_window_hours")))
    dup = db.one(
        "SELECT case_id FROM cases WHERE dept_id=? AND item_id=? AND requester=? AND created_at>=? "
        "AND state NOT IN ('CLOSED','CANCELLED','REJECTED') ORDER BY created_at LIMIT 1",
        (a.dept_id, a.item_id, a.requester, cutoff))
    if dup and not a.confirm_duplicate:
        raise ABZEnterpriseError("DUPLICATE_PR", f"open case {dup['case_id']} already exists for the same "
                           "requester, department and item; set confirm_duplicate=true to proceed")
    subtotal = a.qty * item["ref_price_paise"]
    est = subtotal + pct_of(subtotal, item["tax_bps"])
    case_id = cs.create_case(db, a.requester, a.dept_id, a.item_id, a.qty, a.needed_by, a.justification, est)
    cs.transition(db, case_id, "PR_SUBMITTED", "AGENT")
    return {"case_id": case_id, "est_total_paise": est, "est_total_display": rupees(est), "state": "PR_SUBMITTED"}


def _check(db: Database, a: CaseArgs) -> dict:
    case = cs.get_case(db, a.case_id)
    est, dept = case["est_total_paise"], case["dept_id"]
    avail = bp.available_paise(db, dept)
    if est > avail:
        esc = escalation.open_escalation(db, a.case_id, "OVER_BUDGET",
                                         payload={"shortfall_paise": est - avail, "stage": "PR"})
        return {"decision": "ESCALATED_OVER_BUDGET", "escalation_id": esc,
                "shortfall_display": rupees(est - avail)}
    rule = bp.evaluate_approval(db, est)
    bp.reserve(db, a.case_id, dept, est)
    if rule["action"] == "AUTO_APPROVE":
        cs.transition(db, a.case_id, "APPROVED", "AGENT", reason=rule["rule_id"])
        return {"decision": "AUTO_APPROVED", "rule_id": rule["rule_id"]}
    cs.transition(db, a.case_id, "APPROVAL_PENDING", "AGENT", reason=rule["rule_id"])
    esc = escalation.open_escalation(db, a.case_id, "APPROVAL_REQUIRED", required_role=rule["approver_role"],
                                     payload={"rule_id": rule["rule_id"], "amount_paise": est})
    return {"decision": "APPROVAL_REQUIRED", "rule_id": rule["rule_id"],
            "approver_role": rule["approver_role"], "escalation_id": esc}


def _on_resolved(db: Database, p: dict) -> None:
    case_id, opt, who = p["case_id"], p["option"], f"HUMAN:{p['role']}"
    if p["reason_code"] == "APPROVAL_REQUIRED":
        if opt == "APPROVE":
            cs.transition(db, case_id, "APPROVED", who, reason="approved")
        else:
            bp.release(db, case_id)
            cs.transition(db, case_id, "REJECTED", who, reason="declined")
    elif p["reason_code"] == "OVER_BUDGET":
        if opt == "APPROVE_BUDGET_INCREASE":
            bp.increase_budget(db, cs.get_case(db, case_id)["dept_id"], p["payload"]["shortfall_paise"])
            cs.transition(db, case_id, p["resume_state"], who, reason="budget increased")
        else:
            bp.release(db, case_id)
            cs.transition(db, case_id, "CANCELLED", who, reason="cancelled over budget")


def register() -> None:
    register_tool(Tool("search_catalog", "Find catalog items matching a free-text description.", SearchArgs, _search))
    register_tool(Tool("submit_pr", "Create a purchase requisition once item, quantity, department, "
                       "needed-by date and justification are known.", SubmitPRArgs, _submit))
    register_tool(Tool("check_policy_and_budget", "Check budget and approval policy for a submitted requisition.",
                       CaseArgs, _check, allowed_states=frozenset({"PR_SUBMITTED"})))
    on("ESCALATION_RESOLVED", _on_resolved)