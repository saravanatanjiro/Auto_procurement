"""M12 event scheduler, time control and the template (static, deterministic) world."""
from __future__ import annotations

import json
from datetime import timedelta

from . import case_store as cs, catalog, fulfillment, invoicing, mailbox, sourcing
from .foundation import (Database, ABZEnterpriseError, get_setting, now, now_iso, on, parse_iso, pct_of,
                         rupees, set_sim_now, to_iso)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sim_events(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, due_at TEXT NOT NULL, kind TEXT NOT NULL,
  case_id TEXT, payload TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT 'PENDING');
"""

WORLD_ERROR_CODE = "WORLD_ERROR"


def init(db: Database) -> None:
    db.script(SCHEMA_SQL)


# ---------- scheduler ----------
def schedule_at(db: Database, kind: str, case_id: str | None, due_at_iso: str, payload: dict | None = None) -> None:
    due = max(due_at_iso, now_iso(db))  # ISO strings sort chronologically; never schedule in the past
    db.execute("INSERT INTO sim_events(due_at,kind,case_id,payload) VALUES(?,?,?,?)",
               (due, kind, case_id, json.dumps(payload or {}, sort_keys=True)))


def schedule_in(db: Database, kind: str, case_id: str | None, hours: int, payload: dict | None = None) -> None:
    schedule_at(db, kind, case_id, to_iso(now(db) + timedelta(hours=hours)), payload)


def pending_events(db: Database) -> list[dict]:
    return db.all("SELECT seq,due_at,kind,case_id FROM sim_events WHERE status='PENDING' ORDER BY due_at, seq")


def _advance_to(db: Database, target) -> dict:
    if target < now(db):
        raise HomingoError("TIME_BACKWARDS", "simulation time only moves forward")
    processed: list[dict] = []
    while True:
        ev = db.one("SELECT * FROM sim_events WHERE status='PENDING' AND due_at<=? ORDER BY due_at, seq LIMIT 1",
                    (to_iso(target),))
        if not ev:
            break
        ok, err = True, None
        try:
            with db.tx():
                set_sim_now(db, max(parse_iso(ev["due_at"]), now(db)))
                db.execute("UPDATE sim_events SET status='DONE' WHERE seq=?", (ev["seq"],))
                handler = HANDLERS.get(ev["kind"])
                if handler is None:
                    raise HomingoError("NOT_FOUND", f"no handler for {ev['kind']}")
                handler(db, ev["case_id"], json.loads(ev["payload"]))
        except HomingoError as e:
            ok, err = False, str(e)
            db.execute("UPDATE sim_events SET status='FAILED' WHERE seq=?", (ev["seq"],))
            cs.append_event(db, ev["case_id"], "WORLD", WORLD_ERROR_CODE, {"kind": ev["kind"], "error": err})
        processed.append({"seq": ev["seq"], "kind": ev["kind"], "case_id": ev["case_id"], "ok": ok, "error": err})
    set_sim_now(db, max(target, now(db)))
    case_ids = sorted({p["case_id"] for p in processed if p["case_id"]})
    return {"now": now_iso(db), "processed": processed, "case_ids": case_ids}


def advance_time(db: Database, hours: int) -> dict:
    if hours <= 0:
        raise ABZEnterpriseError("VALIDATION", "hours must be positive")
    return _advance_to(db, now(db) + timedelta(hours=hours))


def advance_to_next_event(db: Database) -> dict:
    nxt = db.one("SELECT MIN(due_at) AS d FROM sim_events WHERE status='PENDING'")["d"]
    if nxt is None:
        return {"now": now_iso(db), "processed": [], "case_ids": []}
    return _advance_to(db, max(parse_iso(nxt), now(db)))


# ---------- world behaviour (scenario = HAPPY | PRICE_MISMATCH | PARTIAL_DELIVERY) ----------
def _live(db: Database, case_id: str) -> bool:
    return cs.get_case(db, case_id)["state"] not in cs.TERMINAL


def _h_quote(db, case_id, p):
    if not _live(db, case_id):
        return
    case = cs.get_case(db, case_id)
    item = catalog.get_item(db, case["item_id"])
    v = catalog.get_vendor(db, p["vendor_id"])
    unit = pct_of(item["ref_price_paise"], v["price_factor_bps"])
    sourcing.record_quote(db, case_id, v["vendor_id"], unit, v["shipping_fee_paise"],
                          v["lead_time_days"], v["payment_terms_days"])
    mailbox.send_message(db, case_id, f"vendor:{v['vendor_id']}", "AGENT", f"Quote for {case_id}",
                         f"{v['name']} quotes {rupees(unit)} per unit, shipping {rupees(v['shipping_fee_paise'])}, "
                         f"lead time {v['lead_time_days']} days, payment net {v['payment_terms_days']} days.")


def _h_ack(db, case_id, p):
    if _live(db, case_id):
        fulfillment.record_vendor_ack(db, p["po_id"])


def _h_delivery(db, case_id, p):
    if not _live(db, case_id):
        return
    po = fulfillment.get_po(db, p["po_id"])
    qty = po["qty"]
    if get_setting(db, "scenario") == "PARTIAL_DELIVERY" and qty >= 2:
        qty = max(1, qty * 60 // 100)  # first delivery carries 60 percent, rounded down
    fulfillment.record_goods_receipt(db, po["po_id"], qty)
    mailbox.send_message(db, case_id, f"vendor:{po['vendor_id']}", "AGENT", f"Delivery note {po['po_id']}",
                         f"Delivered {qty} of {po['qty']} units.")


def _h_remainder(db, case_id, p):
    if not _live(db, case_id):
        return
    po = fulfillment.get_po(db, p["po_id"])
    remaining = po["qty"] - fulfillment.received_total(db, po["po_id"])
    if remaining > 0:
        fulfillment.record_goods_receipt(db, po["po_id"], remaining)


def _h_invoice(db, case_id, p):
    if not _live(db, case_id):
        return
    po = fulfillment.get_po(db, p["po_id"])
    qty = fulfillment.received_total(db, po["po_id"])
    unit = po["unit_price_paise"]
    if get_setting(db, "scenario") == "PRICE_MISMATCH" and not p.get("corrected"):
        unit = pct_of(unit, 10500)  # vendor bills 5 percent above the PO price
    sub = qty * unit
    tax = pct_of(sub, po["tax_bps"])
    n = db.one("SELECT COUNT(*) AS n FROM invoices WHERE po_id=?", (po["po_id"],))["n"] + 1
    invoicing.record_invoice(db, po["po_id"], f"VINV-{po['po_id']}-{n}", qty, unit, sub, tax,
                             po["shipping_paise"], sub + tax + po["shipping_paise"])


def _h_payment_due(db, case_id, p):
    invoicing.execute_payment(db, p["payment_id"])


HANDLERS = {"VENDOR_QUOTE": _h_quote, "VENDOR_ACK": _h_ack, "DELIVERY": _h_delivery,
            "DELIVERY_REMAINDER": _h_remainder, "VENDOR_INVOICE": _h_invoice, "PAYMENT_DUE": _h_payment_due}


def _on_rfq_sent(db, p):
    delays = get_setting(db, "quote_delay_hours")
    for i, vid in enumerate(p["vendor_ids"]):
        schedule_in(db, "VENDOR_QUOTE", p["case_id"], delays[i % len(delays)], {"vendor_id": vid})


def _on_po_issued(db, p):
    po = fulfillment.get_po(db, p["po_id"])
    schedule_in(db, "VENDOR_ACK", p["case_id"], get_setting(db, "ack_delay_hours"), {"po_id": po["po_id"]})
    schedule_in(db, "DELIVERY", p["case_id"], po["lead_time_days"] * 24, {"po_id": po["po_id"]})


def _on_goods_complete(db, p):
    schedule_in(db, "VENDOR_INVOICE", p["case_id"], get_setting(db, "invoice_delay_hours"), {"po_id": p["po_id"]})


def _on_correction(db, p):
    schedule_in(db, "VENDOR_INVOICE", p["case_id"], get_setting(db, "invoice_delay_hours"),
                {"po_id": p["po_id"], "corrected": True})


def _on_remainder(db, p):
    schedule_in(db, "DELIVERY_REMAINDER", p["case_id"], get_setting(db, "remainder_delay_hours"), {"po_id": p["po_id"]})


def _on_payment_scheduled(db, p):
    schedule_at(db, "PAYMENT_DUE", p["case_id"], p["due_at"], {"payment_id": p["payment_id"]})


def register() -> None:
    on("RFQ_SENT", _on_rfq_sent)
    on("PO_ISSUED", _on_po_issued)
    on("GOODS_COMPLETE", _on_goods_complete)
    on("INVOICE_CORRECTION_REQUESTED", _on_correction)
    on("REMAINDER_REQUESTED", _on_remainder)
    on("PAYMENT_SCHEDULED", _on_payment_scheduled)
