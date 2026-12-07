"""M09 sourcing (B3): RFQ dispatch, quote capture, deterministic scoring, vendor selection."""
from __future__ import annotations

from pydantic import BaseModel

from . import case_store as cs, catalog, mailbox
from .foundation import Database, ABZEnterpriseError, emit, get_setting, next_id, now_iso, pct_of, rupees
from .tool_gate import Tool, register_tool

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS rfqs(case_id TEXT NOT NULL, vendor_id TEXT NOT NULL, sent_at TEXT NOT NULL,
  PRIMARY KEY(case_id, vendor_id));
CREATE TABLE IF NOT EXISTS quotes(
  quote_id TEXT PRIMARY KEY, case_id TEXT NOT NULL, vendor_id TEXT NOT NULL,
  unit_price_paise INTEGER NOT NULL, shipping_paise INTEGER NOT NULL,
  lead_time_days INTEGER NOT NULL, payment_terms_days INTEGER NOT NULL, created_at TEXT NOT NULL,
  UNIQUE(case_id, vendor_id));
"""


class CaseArgs(BaseModel):
    case_id: str


class SelectArgs(BaseModel):
    case_id: str
    vendor_id: str


def init(db: Database) -> None:
    db.script(SCHEMA_SQL)


# ---------- pure math ----------
def landed_cost(qty: int, unit_price_paise: int, shipping_paise: int, tax_bps: int) -> int:
    """landed = qty*unit + tax(qty*unit) + shipping."""
    sub = qty * unit_price_paise
    return sub + pct_of(sub, tax_bps) + shipping_paise


def _norm(values: list[int], higher_is_better: bool) -> list[int]:
    """Min-max normalise to 0..10000 with integer floor division. All equal -> 10000."""
    lo, hi = min(values), max(values)
    if hi == lo:
        return [10000] * len(values)
    if higher_is_better:
        return [((v - lo) * 10000) // (hi - lo) for v in values]
    return [((hi - v) * 10000) // (hi - lo) for v in values]


def rank_quotes(quotes: list[dict], qty: int, tax_bps: int, weights: dict) -> list[dict]:
    """total = (w_price*S_price + w_lead*S_lead + w_terms*S_terms + w_rating*S_rating) // 100.
    S_price from landed cost (lower better), S_lead (lower better), S_terms (higher better),
    S_rating = rating_x10 * 10000 // 50 (absolute scale, 5.0 stars = 10000).
    Sort: total desc, landed asc, vendor_id asc."""
    if not quotes:
        return []
    landed = [landed_cost(qty, q["unit_price_paise"], q["shipping_paise"], tax_bps) for q in quotes]
    s_price = _norm(landed, False)
    s_lead = _norm([q["lead_time_days"] for q in quotes], False)
    s_terms = _norm([q["payment_terms_days"] for q in quotes], True)
    out = []
    for i, q in enumerate(quotes):
        s_rating = q["rating_x10"] * 10000 // 50
        total = (weights["price"] * s_price[i] + weights["lead"] * s_lead[i]
                 + weights["terms"] * s_terms[i] + weights["rating"] * s_rating) // 100
        out.append({**q, "landed_paise": landed[i], "total_score": total,
                    "scores": {"price": s_price[i], "lead": s_lead[i], "terms": s_terms[i], "rating": s_rating}})
    out.sort(key=lambda r: (-r["total_score"], r["landed_paise"], r["vendor_id"]))
    for n, r in enumerate(out, 1):
        r["rank"] = n
    return out


# ---------- data access ----------
def get_quote(db: Database, quote_id: str) -> dict:
    q = db.one("SELECT * FROM quotes WHERE quote_id=?", (quote_id,))
    if not q:
        raise HomingoError("NOT_FOUND", f"quote {quote_id} not found")
    return q


def record_quote(db: Database, case_id: str, vendor_id: str, unit_price_paise: int,
                 shipping_paise: int, lead_time_days: int, payment_terms_days: int) -> str:
    """Called by the world. When every RFQ'd vendor has quoted, the case moves to QUOTES_RECEIVED."""
    with db.tx():
        if not db.one("SELECT 1 AS x FROM rfqs WHERE case_id=? AND vendor_id=?", (case_id, vendor_id)):
            raise HomingoError("VALIDATION", f"{vendor_id} was not sent an RFQ for {case_id}")
        if db.one("SELECT 1 AS x FROM quotes WHERE case_id=? AND vendor_id=?", (case_id, vendor_id)):
            raise HomingoError("VALIDATION", "vendor already quoted")
        qid = next_id(db, "QUO")
        db.execute("INSERT INTO quotes VALUES(?,?,?,?,?,?,?,?)", (qid, case_id, vendor_id, unit_price_paise,
                   shipping_paise, lead_time_days, payment_terms_days, now_iso(db)))
        n_rfq = db.one("SELECT COUNT(*) AS n FROM rfqs WHERE case_id=?", (case_id,))["n"]
        n_quo = db.one("SELECT COUNT(*) AS n FROM quotes WHERE case_id=?", (case_id,))["n"]
        if n_quo == n_rfq:
            cs.transition(db, case_id, "QUOTES_RECEIVED", "WORLD", reason="all quotes in")
            emit(db, "QUOTES_COMPLETE", {"case_id": case_id})
    return qid


def _quotes_with_vendor(db: Database, case_id: str) -> list[dict]:
    return db.all("SELECT q.*, v.name AS vendor_name, v.rating_x10 FROM quotes q "
                  "JOIN vendors v ON v.vendor_id=q.vendor_id WHERE q.case_id=? ORDER BY q.vendor_id", (case_id,))


# ---------- tools ----------
def _send_rfq(db: Database, a: CaseArgs) -> dict:
    case = cs.get_case(db, a.case_id)
    item = catalog.get_item(db, case["item_id"])
    vendors = catalog.vendors_for_category(db, item["category"], get_setting(db, "rfq_vendor_count"))
    if not vendors:
        raise HomingoError("NOT_FOUND", f"no vendors for category {item['category']}")
    for v in vendors:
        db.execute("INSERT INTO rfqs VALUES(?,?,?)", (a.case_id, v["vendor_id"], now_iso(db)))
        mailbox.send_message(db, a.case_id, "AGENT", f"vendor:{v['vendor_id']}",
                             f"RFQ {a.case_id}: {item['name']} x {case['qty']}",
                             f"Dear {v['name']},\nPlease quote unit price, shipping, lead time and payment terms for "
                             f"{case['qty']} x {item['name']} ({item['item_id']}), needed by {case['needed_by']}.\nRegards,\nHomingo Procurement")
    cs.transition(db, a.case_id, "RFQ_SENT", "AGENT")
    ids = [v["vendor_id"] for v in vendors]
    emit(db, "RFQ_SENT", {"case_id": a.case_id, "vendor_ids": ids})
    return {"rfq_sent_to": ids}


def _compare(db: Database, a: CaseArgs) -> dict:
    case = cs.get_case(db, a.case_id)
    item = catalog.get_item(db, case["item_id"])
    ranked = rank_quotes(_quotes_with_vendor(db, a.case_id), case["qty"], item["tax_bps"],
                         get_setting(db, "score_weights"))
    rows = [{"rank": r["rank"], "vendor_id": r["vendor_id"], "vendor_name": r["vendor_name"],
             "unit_price_display": rupees(r["unit_price_paise"]), "landed_display": rupees(r["landed_paise"]),
             "lead_time_days": r["lead_time_days"], "payment_terms_days": r["payment_terms_days"],
             "total_score": r["total_score"]} for r in ranked]
    return {"ranking": rows, "recommended_vendor_id": rows[0]["vendor_id"]}


def _select(db: Database, a: SelectArgs) -> dict:
    q = db.one("SELECT * FROM quotes WHERE case_id=? AND vendor_id=?", (a.case_id, a.vendor_id))
    if not q:
        raise HomingoError("NOT_FOUND", f"no quote from {a.vendor_id} on {a.case_id}")
    cs.update_case(db, a.case_id, vendor_id=a.vendor_id, quote_id=q["quote_id"])
    cs.transition(db, a.case_id, "VENDOR_SELECTED", "AGENT")
    return {"vendor_id": a.vendor_id, "quote_id": q["quote_id"]}


def register() -> None:
    register_tool(Tool("send_rfq", "Send requests for quotation to vendors for an approved requisition.",
                       CaseArgs, _send_rfq, allowed_states=frozenset({"APPROVED"})))
    register_tool(Tool("compare_quotes", "Rank received vendor quotes by landed cost, lead time, terms and rating.",
                       CaseArgs, _compare, allowed_states=frozenset({"QUOTES_RECEIVED"})))
    register_tool(Tool("select_vendor", "Select the vendor whose quote will become the purchase order.",
                       SelectArgs, _select, allowed_states=frozenset({"QUOTES_RECEIVED"})))