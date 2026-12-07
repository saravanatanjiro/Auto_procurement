"""M10 purchase order (B6) and goods receipt (B7)."""
from __future__ import annotations

from datetime import timedelta

from pydantic import BaseModel

from . import budget_policy as bp, case_store as cs, catalog, escalation, mailbox, sourcing
from .foundation import Database, ABZEnterpriseError, emit, next_id, now, now_iso, on, pct_of, rupees, to_iso
from .tool_gate import Tool, register_tool

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS purchase_orders(
  po_id TEXT PRIMARY KEY, case_id TEXT NOT NULL, vendor_id TEXT NOT NULL, quote_id TEXT NOT NULL,
  item_id TEXT NOT NULL, qty INTEGER NOT NULL, unit_price_paise INTEGER NOT NULL, tax_bps INTEGER NOT NULL,
  shipping_paise INTEGER NOT NULL, total_paise INTEGER NOT NULL, payment_terms_days INTEGER NOT NULL,
  lead_time_days INTEGER NOT NULL, expected_delivery TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS goods_receipts(
  grn_id TEXT PRIMARY KEY, po_id TEXT NOT NULL, case_id TEXT NOT NULL, qty_received INTEGER NOT NULL,
  condition TEXT NOT NULL, received_at TEXT NOT NULL);
"""


class CaseArgs(BaseModel):
    case_id: str


def init(db: Database) -> None:
    db.script(SCHEMA_SQL)


def po_total(qty: int, unit_price_paise: int, tax_bps: int, shipping_paise: int) -> int:
    """total = qty*unit + tax(qty*unit) + shipping."""
    sub = qty * unit_price_paise
    return sub + pct_of(sub, tax_bps) + shipping_paise


def get_po(db: Database, po_id: str) -> dict:
    po = db.one("SELECT * FROM purchase_orders WHERE po_id=?", (po_id,))
    if not po:
        raise ABZEnterpriseError("NOT_FOUND", f"PO {po_id} not found")
    return po


def received_total(db: Database, po_id: str) -> int:
    return db.one("SELECT COALESCE(SUM(qty_received),0) AS n FROM goods_receipts WHERE po_id=?", (po_id,))["n"]


def _create_po(db: Database, a: CaseArgs) -> dict:
    case = cs.get_case(db, a.case_id)
    q = sourcing.get_quote(db, case["quote_id"])
    item = catalog.get_item(db, case["item_id"])
    total = po_total(case["qty"], q["unit_price_paise"], item["tax_bps"], q["shipping_paise"])
    head = bp.headroom_paise(db, a.case_id)
    if total > head:
        esc = escalation.open_escalation(db, a.case_id, "OVER_BUDGET",
                                         payload={"shortfall_paise": total - head, "stage": "PO"})
        return {"decision": "ESCALATED_OVER_BUDGET", "escalation_id": esc,
                "shortfall_display": rupees(total - head)}
    bp.commit(db, a.case_id, total)
    po_id = next_id(db, "PO")
    expected = to_iso(now(db) + timedelta(days=q["lead_time_days"]))[:10]
    db.execute("INSERT INTO purchase_orders VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (po_id, a.case_id, q["vendor_id"], q["quote_id"], case["item_id"], case["qty"],
                q["unit_price_paise"], item["tax_bps"], q["shipping_paise"], total,
                q["payment_terms_days"], q["lead_time_days"], expected, "ISSUED", now_iso(db)))
    cs.update_case(db, a.case_id, po_id=po_id)
    mailbox.send_message(db, a.case_id, "AGENT", f"vendor:{q['vendor_id']}", f"Purchase Order {po_id}",
                         f"Please supply {case['qty']} x {item['name']} at {rupees(q['unit_price_paise'])} each. "
                         f"PO total {rupees(total)}. Expected delivery {expected}. Payment terms net {q['payment_terms_days']} days.")
    cs.transition(db, a.case_id, "PO_ISSUED", "AGENT")
    emit(db, "PO_ISSUED", {"case_id": a.case_id, "po_id": po_id})
    return {"po_id": po_id, "total_display": rupees(total), "expected_delivery": expected}


def record_vendor_ack(db: Database, po_id: str) -> None:
    po = get_po(db, po_id)
    db.execute("UPDATE purchase_orders SET status='ACKNOWLEDGED' WHERE po_id=?", (po_id,))
    if cs.get_case(db, po["case_id"])["state"] == "PO_ISSUED":
        cs.transition(db, po["case_id"], "PO_ACKNOWLEDGED", "WORLD")


def record_goods_receipt(db: Database, po_id: str, qty_received: int, condition: str = "GOOD") -> str:
    """Called by the world. Full receipt -> GOODS_RECEIVED. Short receipt -> GOODS_PARTIAL + escalation."""
    with db.tx():
        po = get_po(db, po_id)
        if qty_received <= 0:
            raise ABZEnterpriseError("VALIDATION", "qty_received must be positive")
        total = received_total(db, po_id) + qty_received
        if total > po["qty"]:
            raise ABZEnterpriseError("OVER_DELIVERY", f"received {total} > ordered {po['qty']}")
        grn = next_id(db, "GRN")
        db.execute("INSERT INTO goods_receipts VALUES(?,?,?,?,?,?)",
                   (grn, po_id, po["case_id"], qty_received, condition, now_iso(db)))
        if total == po["qty"]:
            cs.transition(db, po["case_id"], "GOODS_RECEIVED", "WORLD")
            emit(db, "GOODS_COMPLETE", {"case_id": po["case_id"], "po_id": po_id})
        else:
            cs.transition(db, po["case_id"], "GOODS_PARTIAL", "WORLD")
            escalation.open_escalation(db, po["case_id"], "PARTIAL_DELIVERY",
                                       payload={"po_id": po_id, "ordered": po["qty"], "received": total,
                                                "remaining": po["qty"] - total})
    return grn


def short_close_po(db: Database, po_id: str) -> int:
    """Reduce PO to the quantity received. Returns the new PO total. Shipping stays in full."""
    po = get_po(db, po_id)
    got = received_total(db, po_id)
    new_total = po_total(got, po["unit_price_paise"], po["tax_bps"], po["shipping_paise"])
    db.execute("UPDATE purchase_orders SET qty=?, total_paise=?, status='SHORT_CLOSED' WHERE po_id=?",
               (got, new_total, po_id))
    bp.shrink_commit(db, po["case_id"], new_total)
    return new_total


def _on_resolved(db: Database, p: dict) -> None:
    if p["reason_code"] != "PARTIAL_DELIVERY":
        return
    who, po_id = f"HUMAN:{p['role']}", p["payload"]["po_id"]
    if p["option"] == "WAIT_REMAINING":
        cs.transition(db, p["case_id"], "GOODS_PARTIAL", who, reason="waiting for remainder")
        emit(db, "REMAINDER_REQUESTED", {"case_id": p["case_id"], "po_id": po_id,
                                         "remaining": p["payload"]["remaining"]})
    else:
        short_close_po(db, po_id)
        cs.transition(db, p["case_id"], "GOODS_RECEIVED", who, reason="short-closed")
        emit(db, "GOODS_COMPLETE", {"case_id": p["case_id"], "po_id": po_id})


def register() -> None:
    register_tool(Tool("create_po", "Create and send the purchase order to the selected vendor.",
                       CaseArgs, _create_po, allowed_states=frozenset({"VENDOR_SELECTED"})))
    on("ESCALATION_RESOLVED", _on_resolved)