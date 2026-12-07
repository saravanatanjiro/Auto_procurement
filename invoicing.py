"""M11 invoice capture, three-way match (B8, B9) and payment (B10)."""
from __future__ import annotations

from datetime import datetime, timedelta

from pydantic import BaseModel

from . import budget_policy as bp, case_store as cs, escalation, fulfillment, mailbox
from .foundation import Database, ABZEnterpriseError, emit, get_setting, next_id, now_iso, on, pct_of, rupees
from .tool_gate import Tool, register_tool

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS invoices(
  invoice_id TEXT PRIMARY KEY, case_id TEXT NOT NULL, po_id TEXT NOT NULL, vendor_invoice_no TEXT NOT NULL,
  qty INTEGER NOT NULL, unit_price_paise INTEGER NOT NULL, subtotal_paise INTEGER NOT NULL,
  tax_paise INTEGER NOT NULL, shipping_paise INTEGER NOT NULL, total_paise INTEGER NOT NULL,
  invoice_date TEXT NOT NULL, status TEXT NOT NULL, match_result TEXT);
CREATE TABLE IF NOT EXISTS payments(
  payment_id TEXT PRIMARY KEY, case_id TEXT NOT NULL, invoice_id TEXT NOT NULL, amount_paise INTEGER NOT NULL,
  due_date TEXT NOT NULL, status TEXT NOT NULL, paid_at TEXT);
"""


class CaseArgs(BaseModel):
    case_id: str


def init(db: Database) -> None:
    db.script(SCHEMA_SQL)


def three_way_match(po: dict, received_qty: int, inv: dict, tol_bps: int, tol_abs_paise: int) -> dict:
    """Pure function. Reasons: LINE_MATH, TOTAL_MATH, TAX_MISMATCH, QTY_OVERBILLED, QTY_UNDERBILLED, PRICE_VARIANCE.
    expected_total = received*po_unit + tax(received*po_unit) + po_shipping
    variance = invoice_total - expected_total
    tolerance = min(pct_of(expected_total, tol_bps), tol_abs_paise)
    PRICE_VARIANCE when |variance| > tolerance. Tax must equal pct_of(inv_subtotal, tax_bps) within 1 paisa."""
    reasons: list[str] = []
    if inv["qty"] * inv["unit_price_paise"] != inv["subtotal_paise"]:
        reasons.append("LINE_MATH")
    if inv["subtotal_paise"] + inv["tax_paise"] + inv["shipping_paise"] != inv["total_paise"]:
        reasons.append("TOTAL_MATH")
    # Tax check: invoice tax should match tax on invoice subtotal at PO's tax rate (within 1 paisa)
    expected_inv_tax = pct_of(inv["subtotal_paise"], po["tax_bps"])
    if abs(inv["tax_paise"] - expected_inv_tax) > 1:
        reasons.append("TAX_MISMATCH")
    if inv["qty"] > received_qty:
        reasons.append("QTY_OVERBILLED")
    elif inv["qty"] < received_qty:
        reasons.append("QTY_UNDERBILLED")
    exp_sub = received_qty * po["unit_price_paise"]
    expected = exp_sub + pct_of(exp_sub, po["tax_bps"]) + po["shipping_paise"]
    variance = inv["total_paise"] - expected
    tolerance = min(pct_of(expected, tol_bps), tol_abs_paise)
    if abs(variance) > tolerance:
        reasons.append("PRICE_VARIANCE")
    status = "MISMATCH" if reasons else ("MATCH" if variance == 0 else "WITHIN_TOLERANCE")
    return {"status": status, "reasons": reasons, "expected_total_paise": expected,
            "invoice_total_paise": inv["total_paise"], "variance_paise": variance, "tolerance_paise": tolerance}


def record_invoice(db: Database, po_id: str, vendor_invoice_no: str, qty: int, unit_price_paise: int,
                   subtotal_paise: int, tax_paise: int, shipping_paise: int, total_paise: int) -> str:
    """Called by the world with the vendor's own figures (which may be wrong)."""
    with db.tx():
        po = fulfillment.get_po(db, po_id)
        iid = next_id(db, "INV")
        db.execute("INSERT INTO invoices VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (iid, po["case_id"], po_id, vendor_invoice_no, qty, unit_price_paise, subtotal_paise,
                    tax_paise, shipping_paise, total_paise, now_iso(db)[:10], "RECEIVED", None))
        cs.transition(db, po["case_id"], "INVOICE_RECEIVED", "WORLD")
        mailbox.send_message(db, po["case_id"], f"vendor:{po['vendor_id']}", "AGENT",
                             f"Invoice {vendor_invoice_no} for {po_id}",
                             f"{qty} x {rupees(unit_price_paise)} = {rupees(subtotal_paise)}; tax {rupees(tax_paise)}; "
                             f"shipping {rupees(shipping_paise)}; total {rupees(total_paise)}.")
    return iid


def _latest_invoice(db: Database, case_id: str, status: str) -> dict:
    inv = db.one("SELECT * FROM invoices WHERE case_id=? AND status=? ORDER BY invoice_id DESC LIMIT 1",
                 (case_id, status))
    if not inv:
        raise ABZEnterpriseError("NOT_FOUND", f"no {status} invoice for {case_id}")
    return inv


def _match(db: Database, a: CaseArgs) -> dict:
    inv = _latest_invoice(db, a.case_id, "RECEIVED")
    po = fulfillment.get_po(db, inv["po_id"])
    res = three_way_match(po, fulfillment.received_total(db, po["po_id"]), inv,
                          get_setting(db, "match_tolerance_bps"), get_setting(db, "match_tolerance_abs_paise"))
    db.execute("UPDATE invoices SET match_result=? WHERE invoice_id=?", (res["status"], inv["invoice_id"]))
    if res["status"] == "MISMATCH":
        esc = escalation.open_escalation(db, a.case_id, "INVOICE_VARIANCE",
                                         payload={"invoice_id": inv["invoice_id"], "reasons": res["reasons"],
                                                  "variance_paise": res["variance_paise"]})
        return {**res, "escalation_id": esc, "variance_display": rupees(res["variance_paise"])}
    db.execute("UPDATE invoices SET status='MATCHED' WHERE invoice_id=?", (inv["invoice_id"],))
    cs.transition(db, a.case_id, "MATCHED", "AGENT", reason=res["status"])
    return {**res, "variance_display": rupees(res["variance_paise"])}


def _schedule(db: Database, a: CaseArgs) -> dict:
    inv = _latest_invoice(db, a.case_id, "MATCHED")
    po = fulfillment.get_po(db, inv["po_id"])
    due = (datetime.strptime(inv["invoice_date"], "%Y-%m-%d") + timedelta(days=po["payment_terms_days"])).date().isoformat()
    pid = next_id(db, "PAY")
    db.execute("INSERT INTO payments VALUES(?,?,?,?,?,?,?)",
               (pid, a.case_id, inv["invoice_id"], inv["total_paise"], due, "SCHEDULED", None))
    cs.transition(db, a.case_id, "PAYMENT_SCHEDULED", "AGENT")
    emit(db, "PAYMENT_SCHEDULED", {"case_id": a.case_id, "payment_id": pid, "due_at": f"{due}T09:00:00Z"})
    return {"payment_id": pid, "amount_display": rupees(inv["total_paise"]), "due_date": due}


def execute_payment(db: Database, payment_id: str) -> dict:
    """Called by the world when the due date arrives."""
    with db.tx():
        pay = db.one("SELECT * FROM payments WHERE payment_id=?", (payment_id,))
        if not pay or pay["status"] != "SCHEDULED":
            raise HomingoError("VALIDATION", "payment not scheduled")
        overrun = bp.spend(db, pay["case_id"], pay["amount_paise"])
        db.execute("UPDATE payments SET status='PAID', paid_at=? WHERE payment_id=?", (now_iso(db), payment_id))
        db.execute("UPDATE invoices SET status='PAID' WHERE invoice_id=?", (pay["invoice_id"],))
        cs.transition(db, pay["case_id"], "PAID", "WORLD")
        cs.transition(db, pay["case_id"], "CLOSED", "WORLD")
        case = cs.get_case(db, pay["case_id"])
        mailbox.send_message(db, pay["case_id"], "AGENT", f"vendor:{case['vendor_id']}", f"Remittance {payment_id}",
                             f"Paid {rupees(pay['amount_paise'])} against {pay['invoice_id']}.")
    return {"payment_id": payment_id, "overrun_paise": overrun}


def _on_resolved(db: Database, p: dict) -> None:
    if p["reason_code"] != "INVOICE_VARIANCE":
        return
    who, iid = f"HUMAN:{p['role']}", p["payload"]["invoice_id"]
    if p["option"] == "APPROVE_VARIANCE":
        db.execute("UPDATE invoices SET status='MATCHED' WHERE invoice_id=?", (iid,))
        cs.transition(db, p["case_id"], "MATCHED", who, reason="variance approved")
    else:
        db.execute("UPDATE invoices SET status='DISPUTED' WHERE invoice_id=?", (iid,))
        cs.transition(db, p["case_id"], "GOODS_RECEIVED", who, reason="corrected invoice requested")
        emit(db, "INVOICE_CORRECTION_REQUESTED", {"case_id": p["case_id"], "po_id": fulfillment.get_po(
            db, db.one("SELECT po_id FROM invoices WHERE invoice_id=?", (iid,))["po_id"])["po_id"]})


def register() -> None:
    register_tool(Tool("run_three_way_match", "Compare the invoice with the PO and goods receipts.",
                       CaseArgs, _match, allowed_states=frozenset({"INVOICE_RECEIVED"})))
    register_tool(Tool("schedule_payment", "Schedule payment of the matched invoice per the PO payment terms.",
                       CaseArgs, _schedule, allowed_states=frozenset({"MATCHED"})))
    on("ESCALATION_RESOLVED", _on_resolved)