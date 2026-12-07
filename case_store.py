"""M02 case store, audit log and lifecycle state machine."""
from __future__ import annotations

import json

from .foundation import Database, ABZEnterpriseError, next_id, now_iso

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS cases(
  case_id TEXT PRIMARY KEY, state TEXT NOT NULL, requester TEXT NOT NULL,
  dept_id TEXT NOT NULL, item_id TEXT NOT NULL, qty INTEGER NOT NULL,
  needed_by TEXT, justification TEXT, est_total_paise INTEGER NOT NULL,
  vendor_id TEXT, quote_id TEXT, po_id TEXT, resume_state TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS case_events(
  event_id INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT, ts TEXT NOT NULL,
  actor TEXT NOT NULL, kind TEXT NOT NULL, from_state TEXT, to_state TEXT,
  payload TEXT NOT NULL DEFAULT '{}', voided INTEGER NOT NULL DEFAULT 0, idem_key TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS ux_case_idem ON case_events(case_id, idem_key)
  WHERE idem_key IS NOT NULL;
"""

TERMINAL = {"CLOSED", "CANCELLED", "REJECTED"}
FLOW: dict[str, set[str]] = {
    "INTAKE": {"PR_SUBMITTED"},
    "PR_SUBMITTED": {"APPROVAL_PENDING", "APPROVED", "REJECTED"},
    "APPROVAL_PENDING": {"APPROVED", "REJECTED"},
    "APPROVED": {"RFQ_SENT"},
    "RFQ_SENT": {"QUOTES_RECEIVED", "CANCELLED"},
    "QUOTES_RECEIVED": {"VENDOR_SELECTED", "CANCELLED"},
    "VENDOR_SELECTED": {"PO_ISSUED", "CANCELLED"},
    "PO_ISSUED": {"PO_ACKNOWLEDGED", "GOODS_PARTIAL", "GOODS_RECEIVED", "CANCELLED"},
    "PO_ACKNOWLEDGED": {"GOODS_PARTIAL", "GOODS_RECEIVED"},
    "GOODS_PARTIAL": {"GOODS_PARTIAL", "GOODS_RECEIVED"},
    "GOODS_RECEIVED": {"INVOICE_RECEIVED"},
    "INVOICE_RECEIVED": {"MATCHED"},
    "MATCHED": {"PAYMENT_SCHEDULED"},
    "PAYMENT_SCHEDULED": {"PAID"},
    "PAID": {"CLOSED"},
}
ALL_STATES = set(FLOW) | TERMINAL | {"ESCALATED"}
UPDATABLE = {"vendor_id", "quote_id", "po_id", "est_total_paise"}


def init(db: Database) -> None:
    db.script(SCHEMA_SQL)


def is_allowed(frm: str, to: str) -> bool:
    if frm in TERMINAL or to not in ALL_STATES:
        return False
    if to == "ESCALATED":
        return frm != "ESCALATED"
    if frm == "ESCALATED":
        return to != "INTAKE"
    return to in FLOW.get(frm, set())


def append_event(db: Database, case_id: str | None, actor: str, kind: str,
                 payload: dict | None = None, from_state: str | None = None,
                 to_state: str | None = None, idem_key: str | None = None) -> None:
    db.execute(
        "INSERT INTO case_events(case_id,ts,actor,kind,from_state,to_state,payload,idem_key)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (case_id, now_iso(db), actor, kind, from_state, to_state,
         json.dumps(payload or {}, sort_keys=True), idem_key),
    )


def get_case(db: Database, case_id: str) -> dict:
    row = db.one("SELECT * FROM cases WHERE case_id=?", (case_id,))
    if not row:
        raise ABZEnterpriseError("NOT_FOUND", f"case {case_id} not found")
    return row


def list_cases(db: Database) -> list[dict]:
    return db.all("SELECT * FROM cases ORDER BY created_at, case_id")


def create_case(db: Database, requester: str, dept_id: str, item_id: str, qty: int,
                needed_by: str, justification: str, est_total_paise: int) -> str:
    with db.tx():
        case_id = next_id(db, "CASE")
        ts = now_iso(db)
        db.execute(
            "INSERT INTO cases(case_id,state,requester,dept_id,item_id,qty,needed_by,"
            "justification,est_total_paise,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (case_id, "INTAKE", requester, dept_id, item_id, qty, needed_by,
             justification, est_total_paise, ts, ts),
        )
        append_event(db, case_id, "SYSTEM", "CASE_CREATED", {"requester": requester})
    return case_id


def update_case(db: Database, case_id: str, **fields) -> None:
    bad = set(fields) - UPDATABLE
    if bad:
        raise ABZEnterpriseError("VALIDATION", f"fields not updatable: {sorted(bad)}")
    get_case(db, case_id)
    for k, v in fields.items():
        db.execute(f"UPDATE cases SET {k}=?, updated_at=? WHERE case_id=?", (v, now_iso(db), case_id))


def transition(db: Database, case_id: str, to_state: str, actor: str,
               idem_key: str | None = None, reason: str = "") -> dict:
    with db.tx():
        case = get_case(db, case_id)
        if idem_key and db.one(
            "SELECT 1 AS x FROM case_events WHERE case_id=? AND idem_key=?", (case_id, idem_key)
        ):
            return case
        frm = case["state"]
        if not is_allowed(frm, to_state):
            raise ABZEnterpriseError("ILLEGAL_TRANSITION", f"{frm} -> {to_state}")
        resume = frm if to_state == "ESCALATED" else None
        db.execute(
            "UPDATE cases SET state=?, resume_state=?, updated_at=? WHERE case_id=?",
            (to_state, resume, now_iso(db), case_id),
        )
        append_event(db, case_id, actor, "TRANSITION", {"reason": reason}, frm, to_state, idem_key)
        return get_case(db, case_id)


def list_events(db: Database, case_id: str) -> list[dict]:
    rows = db.all("SELECT * FROM case_events WHERE case_id=? ORDER BY event_id", (case_id,))
    for r in rows:
        r["payload"] = json.loads(r["payload"])
    return rows