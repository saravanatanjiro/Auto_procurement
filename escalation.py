"""M07 human-in-the-loop escalations. Effects are applied by owning modules via the bus."""
from __future__ import annotations

import json

from . import case_store
from .foundation import Database, ABZEnterpriseError, emit, next_id, now_iso

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS escalations(
  esc_id TEXT PRIMARY KEY, case_id TEXT NOT NULL, reason_code TEXT NOT NULL,
  options TEXT NOT NULL, payload TEXT NOT NULL, required_role TEXT NOT NULL,
  status TEXT NOT NULL, chosen_option TEXT, resolved_by TEXT, resume_state TEXT,
  created_at TEXT NOT NULL, resolved_at TEXT);
"""

# exception=True: case is parked in ESCALATED. exception=False: caller already set the case state.
CATALOG = {
    "APPROVAL_REQUIRED": {"options": ["APPROVE", "DECLINE"], "role": None, "sod": True, "exception": False},
    "OVER_BUDGET": {"options": ["APPROVE_BUDGET_INCREASE", "CANCEL_REQUEST"], "role": "FINANCE", "sod": True, "exception": True},
    "PARTIAL_DELIVERY": {"options": ["WAIT_REMAINING", "ACCEPT_SHORT"], "role": "REQUESTER", "sod": False, "exception": True},
    "INVOICE_VARIANCE": {"options": ["APPROVE_VARIANCE", "REQUEST_CORRECTED_INVOICE"], "role": "FINANCE", "sod": True, "exception": True},
}
ROLES = {"REQUESTER", "MANAGER", "FINANCE"}


def init(db: Database) -> None:
    db.script(SCHEMA_SQL)


def _row(r: dict) -> dict:
    r["options"] = json.loads(r["options"])
    r["payload"] = json.loads(r["payload"])
    return r


def open_escalation(db: Database, case_id: str, reason_code: str,
                    required_role: str | None = None, payload: dict | None = None) -> str:
    spec = CATALOG.get(reason_code)
    if spec is None:
        raise ABZEnterpriseError("VALIDATION", f"unknown reason {reason_code}")
    role = required_role or spec["role"]
    if role not in ROLES:
        raise ABZEnterpriseError("VALIDATION", f"invalid role {role}")
    with db.tx():
        case = case_store.get_case(db, case_id)
        if db.one("SELECT 1 AS x FROM escalations WHERE case_id=? AND status='OPEN'", (case_id,)):
            raise ABZEnterpriseError("VALIDATION", "an escalation is already open for this case")
        esc_id = next_id(db, "ESC")
        resume = case["state"]
        db.execute(
            "INSERT INTO escalations(esc_id,case_id,reason_code,options,payload,required_role,"
            "status,resume_state,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (esc_id, case_id, reason_code, json.dumps(spec["options"]),
             json.dumps(payload or {}, sort_keys=True), role, "OPEN", resume, now_iso(db)))
        if spec["exception"]:
            case_store.transition(db, case_id, "ESCALATED", "SYSTEM", reason=reason_code)
        case_store.append_event(db, case_id, "SYSTEM", "ESCALATION_OPENED",
                                {"esc_id": esc_id, "reason": reason_code, "role": role})
    return esc_id


def get_escalation(db: Database, esc_id: str) -> dict:
    r = db.one("SELECT * FROM escalations WHERE esc_id=?", (esc_id,))
    if not r:
        raise ABZEnterpriseError("NOT_FOUND", f"escalation {esc_id} not found")
    return _row(r)


def list_escalations(db: Database, status: str | None = None, role: str | None = None,
                     case_id: str | None = None) -> list[dict]:
    sql, params = "SELECT * FROM escalations WHERE 1=1", []
    for col, val in (("status", status), ("required_role", role), ("case_id", case_id)):
        if val:
            sql += f" AND {col}=?"
            params.append(val)
    return [_row(r) for r in db.all(sql + " ORDER BY created_at, esc_id", tuple(params))]


def resolve_escalation(db: Database, esc_id: str, option: str, role: str, user_name: str) -> dict:
    with db.tx():
        esc = get_escalation(db, esc_id)
        if esc["status"] != "OPEN":
            raise ABZEnterpriseError("VALIDATION", "escalation is not open")
        if option not in esc["options"]:
            raise ABZEnterpriseError("VALIDATION", f"option must be one of {esc['options']}")
        if role != esc["required_role"]:
            raise ABZEnterpriseError("POLICY_DENIED", f"requires role {esc['required_role']}")
        case = case_store.get_case(db, esc["case_id"])
        if CATALOG[esc["reason_code"]]["sod"] and user_name == case["requester"]:
            raise ABZEnterpriseError("POLICY_DENIED", "SEGREGATION_OF_DUTIES: requester cannot decide this")
        db.execute("UPDATE escalations SET status='RESOLVED', chosen_option=?, resolved_by=?, "
                   "resolved_at=? WHERE esc_id=?", (option, f"{role}:{user_name}", now_iso(db), esc_id))
        case_store.append_event(db, esc["case_id"], f"HUMAN:{role}", "ESCALATION_RESOLVED",
                                {"esc_id": esc_id, "option": option, "user": user_name})
        emit(db, "ESCALATION_RESOLVED", {
            "esc_id": esc_id, "case_id": esc["case_id"], "reason_code": esc["reason_code"],
            "option": option, "resume_state": esc["resume_state"], "payload": esc["payload"],
            "role": role, "user_name": user_name})
        return get_escalation(db, esc_id)