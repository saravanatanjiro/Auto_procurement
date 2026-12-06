"""P3-M1 Negotiation mandate.

Provides:
- Table `negotiation_mandates` with target price T, walk-away W, concession ladder
- Function `mandate.build(case)` to create a mandate from a case
- Tool `start_negotiation(quote_id)` to initialize negotiation
- Tool `lookup_fact(key)` for read-only Oracle access
- Honesty check: agent may only cite numbers that exist in the case or Oracle
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from . import foundation as f, oracle
from .foundation import Database, HomingoError, pct_of
from .seed import stream
from .tool_gate import Tool, register_tool

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS negotiation_mandates(
  mandate_id TEXT PRIMARY KEY,
  case_id TEXT NOT NULL,
  quote_id TEXT NOT NULL,
  vendor_id TEXT NOT NULL,
  target_price_paise INTEGER NOT NULL,
  walk_away_price_paise INTEGER NOT NULL,
  concession_ladder TEXT NOT NULL,  -- JSON array of paise prices
  round_limit INTEGER NOT NULL DEFAULT 4,
  batna_vendor_id TEXT,
  batna_price_paise INTEGER,
  current_round INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'ACTIVE',  -- ACTIVE, COMPLETED, ESCALATED
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS negotiation_rounds(
  round_id TEXT PRIMARY KEY,
  mandate_id TEXT NOT NULL,
  round_num INTEGER NOT NULL,
  agent_offer_paise INTEGER,
  vendor_response TEXT,  -- ACCEPT, COUNTER, REFUSE
  vendor_price_paise INTEGER,
  vendor_text TEXT,
  rationale TEXT,
  created_at TEXT NOT NULL
);
"""

# Negotiation settings
DEFAULT_NEG_SETTINGS: dict[str, Any] = {
    "neg_target_discount_bps": 800,      # 8% target discount from quote
    "neg_max_premium_bps": 300,          # 3% max premium over benchmark
    "neg_round_limit": 4,                # Max negotiation rounds
    "neg_concession_gamma": 2.0,         # Concession curve exponent (slow early, fast late)
    "neg_benchmark_floor_bps": 200,      # Never offer below 98% of benchmark (2% floor)
}


def init(db: Database) -> None:
    """Initialize mandate tables and settings."""
    db.script(SCHEMA_SQL)
    for k, v in DEFAULT_NEG_SETTINGS.items():
        db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (k, json.dumps(v)))


@dataclass
class Mandate:
    """Negotiation mandate data structure."""
    mandate_id: str
    case_id: str
    quote_id: str
    vendor_id: str
    target_price_paise: int
    walk_away_price_paise: int
    concession_ladder: list[int]  # K prices in paise
    round_limit: int
    batna_vendor_id: str | None
    batna_price_paise: int | None
    current_round: int = 0
    status: str = "ACTIVE"
    quantity: int = 0  # From case qty


def _get_benchmark_price(db: Database, item_id: str) -> int | None:
    """Get current benchmark price for an item from Oracle."""
    fact = oracle.get_fact(db, f"benchmark_price.{item_id}", f.now(db))
    if fact and fact.value:
        return int(round(fact.value))
    return None


def _get_best_alternative_quote(db: Database, case_id: str, exclude_vendor_id: str) -> tuple[str | None, int | None]:
    """Find the best alternative quote (BATNA) for this case, excluding the current vendor."""
    case = db.one("SELECT item_id FROM cases WHERE case_id=?", (case_id,))
    if not case:
        return None, None

    # Get all quotes for this case except from the current vendor
    rows = db.all("""
        SELECT vendor_id, unit_price_paise
        FROM quotes
        WHERE case_id = ? AND vendor_id != ?
        ORDER BY unit_price_paise ASC
    """, (case_id, exclude_vendor_id))

    if rows:
        return rows[0]["vendor_id"], rows[0]["unit_price_paise"]
    return None, None


def build_mandate(db: Database, case_id: str, quote_id: str) -> Mandate:
    """
    Build a negotiation mandate for a case and quote.

    Math:
    - Q = vendor's quoted unit price
    - B = benchmark price (Oracle)
    - d = neg_target_discount_bps / 10000 (default 8%)
    - p = neg_max_premium_bps / 10000 (default 3%)
    - T = max(B * 0.98, Q * (1 - d))  -- target price, never below 98% of benchmark
    - W = min(Q, B * (1 + p))  -- walk-away, capped by quote and benchmark+premium
    - If BATNA exists: W = min(W, BATNA_price)
    - Concession ladder: o_k = T + (W - T) * (k/K)^γ for k=1..K, γ=2
    """
    # Get the quote (quotes table has case_id directly)
    quote = db.one("SELECT * FROM quotes WHERE quote_id=?", (quote_id,))
    if not quote:
        raise HomingoError("NOT_FOUND", f"quote {quote_id} not found")

    case_id = quote["case_id"]
    vendor_id = quote["vendor_id"]
    Q = quote["unit_price_paise"]  # vendor's quoted price

    # Get case details for item
    case = db.one("SELECT item_id, qty FROM cases WHERE case_id=?", (case_id,))
    if not case:
        raise HomingoError("NOT_FOUND", f"case {case_id} not found")

    item_id = case["item_id"]

    # Get benchmark price from Oracle
    B = _get_benchmark_price(db, item_id)
    if B is None:
        # Fallback: use item's reference price
        item = db.one("SELECT ref_price_paise FROM catalog_items WHERE item_id=?", (item_id,))
        B = item["ref_price_paise"] if item else Q

    # Get settings
    d = f.get_setting(db, "neg_target_discount_bps") / 10000.0
    p = f.get_setting(db, "neg_max_premium_bps") / 10000.0
    K = f.get_setting(db, "neg_round_limit")
    gamma = f.get_setting(db, "neg_concession_gamma")
    benchmark_floor = f.get_setting(db, "neg_benchmark_floor_bps") / 10000.0

    # Calculate target price T = max(B * 0.98, Q * (1 - d))
    benchmark_floor_price = int(round(B * (1 - benchmark_floor)))  # 98% of benchmark
    target_from_quote = int(round(Q * (1 - d)))
    T = max(benchmark_floor_price, target_from_quote)

    # Calculate walk-away price W = min(Q, B * (1 + p))
    benchmark_premium_price = int(round(B * (1 + p)))
    W = min(Q, benchmark_premium_price)

    # Check BATNA - best alternative quote
    batna_vendor_id, batna_price = _get_best_alternative_quote(db, case_id, vendor_id)
    if batna_price is not None:
        W = min(W, batna_price)

    # Ensure T <= W
    if T > W:
        T = W

    # Build concession ladder: o_k = T + (W - T) * (k/K)^γ
    ladder = []
    for k in range(1, K + 1):
        ratio = (k / K) ** gamma
        offer = T + int(round((W - T) * ratio))
        offer = min(offer, W)  # Never exceed walk-away
        ladder.append(offer)

    # Create mandate
    mandate_id = f.next_id(db, "MANDATE")
    now_iso = f.now_iso(db)

    db.execute("""
        INSERT INTO negotiation_mandates(
            mandate_id, case_id, quote_id, vendor_id,
            target_price_paise, walk_away_price_paise, concession_ladder,
            round_limit, batna_vendor_id, batna_price_paise,
            current_round, status, created_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, (
        mandate_id, case_id, quote_id, vendor_id,
        T, W, json.dumps(ladder),
        K, batna_vendor_id, batna_price,
        0, "ACTIVE", now_iso
    ))

    return Mandate(
        mandate_id=mandate_id,
        case_id=case_id,
        quote_id=quote_id,
        vendor_id=vendor_id,
        target_price_paise=T,
        walk_away_price_paise=W,
        concession_ladder=ladder,
        round_limit=K,
        batna_vendor_id=batna_vendor_id,
        batna_price_paise=batna_price,
        current_round=0,
        status="ACTIVE",
        quantity=case["qty"]
    )


def get_mandate(db: Database, mandate_id: str) -> Mandate | None:
    """Get a mandate by ID."""
    row = db.one("SELECT * FROM negotiation_mandates WHERE mandate_id=?", (mandate_id,))
    if not row:
        return None

    # Get quantity from case
    case = db.one("SELECT qty FROM cases WHERE case_id=?", (row["case_id"],))
    quantity = case["qty"] if case else 0

    return Mandate(
        mandate_id=row["mandate_id"],
        case_id=row["case_id"],
        quote_id=row["quote_id"],
        vendor_id=row["vendor_id"],
        target_price_paise=row["target_price_paise"],
        walk_away_price_paise=row["walk_away_price_paise"],
        concession_ladder=json.loads(row["concession_ladder"]),
        round_limit=row["round_limit"],
        batna_vendor_id=row["batna_vendor_id"],
        batna_price_paise=row["batna_price_paise"],
        current_round=row["current_round"],
        status=row["status"],
        quantity=quantity
    )


def get_mandate_by_case(db: Database, case_id: str) -> Mandate | None:
    """Get the active mandate for a case."""
    row = db.one("""
        SELECT * FROM negotiation_mandates
        WHERE case_id = ? AND status = 'ACTIVE'
        ORDER BY created_at DESC LIMIT 1
    """, (case_id,))
    if not row:
        return None

    # Get quantity from case
    case = db.one("SELECT qty FROM cases WHERE case_id=?", (row["case_id"],))
    quantity = case["qty"] if case else 0

    return Mandate(
        mandate_id=row["mandate_id"],
        case_id=row["case_id"],
        quote_id=row["quote_id"],
        vendor_id=row["vendor_id"],
        target_price_paise=row["target_price_paise"],
        walk_away_price_paise=row["walk_away_price_paise"],
        concession_ladder=json.loads(row["concession_ladder"]),
        round_limit=row["round_limit"],
        batna_vendor_id=row["batna_vendor_id"],
        batna_price_paise=row["batna_price_paise"],
        current_round=row["current_round"],
        status=row["status"],
        quantity=quantity
    )


def record_round(
    db: Database,
    mandate_id: str,
    round_num: int,
    agent_offer_paise: int | None,
    vendor_response: str | None,
    vendor_price_paise: int | None,
    vendor_text: str = "",
    rationale: str = ""
) -> str:
    """Record a negotiation round."""
    round_id = f.next_id(db, "NROUND")
    now_iso = f.now_iso(db)

    db.execute("""
        INSERT INTO negotiation_rounds(
            round_id, mandate_id, round_num, agent_offer_paise,
            vendor_response, vendor_price_paise, vendor_text, rationale, created_at
        ) VALUES(?,?,?,?,?,?,?,?,?)
    """, (round_id, mandate_id, round_num, agent_offer_paise, vendor_response, vendor_price_paise, vendor_text, rationale, now_iso))

    # Update mandate current round
    db.execute("""
        UPDATE negotiation_mandates SET current_round = ? WHERE mandate_id = ?
    """, (round_num, mandate_id))

    return round_id


def get_rounds(db: Database, mandate_id: str) -> list[dict]:
    """Get all rounds for a mandate."""
    return db.all("""
        SELECT * FROM negotiation_rounds WHERE mandate_id=? ORDER BY round_num
    """, (mandate_id,))


def next_agent_offer(db: Database, mandate_id: str) -> int | None:
    """Get the next agent offer from the concession ladder."""
    mandate = get_mandate(db, mandate_id)
    if not mandate or mandate.current_round >= mandate.round_limit:
        return None

    next_round = mandate.current_round + 1
    if next_round <= len(mandate.concession_ladder):
        return mandate.concession_ladder[next_round - 1]
    return None


# ---------- Tools ----------

class StartNegotiationArgs(BaseModel):
    quote_id: str


def _start_negotiation(db: Database, a: StartNegotiationArgs) -> dict:
    """Start a negotiation for a given quote, creating a mandate."""
    mandate = build_mandate(db, "", a.quote_id)  # case_id extracted from quote
    return {
        "ok": True,
        "mandate_id": mandate.mandate_id,
        "target_price_paise": mandate.target_price_paise,
        "walk_away_price_paise": mandate.walk_away_price_paise,
        "concession_ladder": mandate.concession_ladder,
        "round_limit": mandate.round_limit,
        "batna_vendor_id": mandate.batna_vendor_id,
        "batna_price_paise": mandate.batna_price_paise,
    }


class LookupFactArgs(BaseModel):
    key: str


def _lookup_fact(db: Database, a: LookupFactArgs) -> dict:
    """Read-only Oracle fact lookup. Agent may only cite numbers that exist in the case or Oracle."""
    fact = oracle.get_fact(db, a.key, f.now(db))
    if fact:
        return {
            "ok": True,
            "key": fact.key,
            "value": fact.value,
            "unit": fact.unit,
            "effective_from": fact.effective_from,
            "source": fact.source
        }
    return {
        "ok": True,
        "key": a.key,
        "value": None,
        "message": "No fact found for this key"
    }


class MakeCounterOfferArgs(BaseModel):
    mandate_id: str
    price_paise: int


def _make_counter_offer(db: Database, a: MakeCounterOfferArgs) -> dict:
    """Agent makes a counter offer within the mandate."""
    mandate = get_mandate(db, a.mandate_id)
    if not mandate:
        return {"ok": False, "error": "Mandate not found"}

    if mandate.status != "ACTIVE":
        return {"ok": False, "error": f"Mandate status is {mandate.status}"}

    if mandate.current_round >= mandate.round_limit:
        return {"ok": False, "error": "Round limit reached"}

    next_round = mandate.current_round + 1
    expected_offer = mandate.concession_ladder[next_round - 1] if next_round <= len(mandate.concession_ladder) else mandate.walk_away_price_paise

    # Validate: offer must not exceed walk-away and should follow the ladder
    if a.price_paise > mandate.walk_away_price_paise:
        return {"ok": False, "error": f"Offer {a.price_paise} exceeds walk-away {mandate.walk_away_price_paise}"}

    # Check honesty: the offered price must be from the concession ladder or a prior vendor quote
    # For now, allow any price <= walk_away that follows the ladder progression
    # (The ladder is the max agent can offer at each round)
    if a.price_paise > expected_offer:
        return {"ok": False, "error": f"Offer {a.price_paise} exceeds ladder step {expected_offer} for round {next_round}"}

    # Record the round with agent's offer
    record_round(db, a.mandate_id, next_round, a.price_paise, None, None, "", f"Agent counter offer: {f.rupees(a.price_paise)}")

    return {
        "ok": True,
        "mandate_id": a.mandate_id,
        "round": next_round,
        "offer_paise": a.price_paise,
        "expected_ladder_offer": expected_offer,
        "walk_away_paise": mandate.walk_away_price_paise,
        "rounds_remaining": mandate.round_limit - next_round
    }


def register() -> None:
    register_tool(Tool("start_negotiation",
                       "Initialize a negotiation mandate for a vendor quote",
                       StartNegotiationArgs, _start_negotiation))
    register_tool(Tool("lookup_fact",
                       "Read-only Oracle fact lookup. Use to verify vendor claims (fuel, commodity, weather, benchmarks).",
                       LookupFactArgs, _lookup_fact))
    register_tool(Tool("make_counter_offer",
                       "Make a counter offer within the active mandate's concession ladder",
                       MakeCounterOfferArgs, _make_counter_offer))


# ---------- Validation helpers ----------

ALLOWED_NUMBER_SOURCES = {
    "own_offer",
    "vendor_quote",
    "oracle_fact",
    "benchmark",
    "batna"
}


def check_honesty(message_text: str, mandate: Mandate, case_numbers: dict[str, int], oracle_facts: dict[str, float]) -> list[str]:
    """
    Check that any currency amount mentioned in the message equals one of the allowed numbers.
    Returns list of violations (empty if OK).
    """
    import re
    violations = []

    # Find all currency amounts in the message (₹X,XXX.XX or paise numbers)
    # Pattern for rupee format
    rupee_pattern = r'₹([\d,]+\.?\d*)'
    # Pattern for plain paise numbers (less likely in messages)
    paise_pattern = r'\b(\d{5,})\b'  # 5+ digits likely paise

    allowed_numbers = set()
    # Add mandate numbers
    allowed_numbers.add(mandate.target_price_paise)
    allowed_numbers.add(mandate.walk_away_price_paise)
    allowed_numbers.update(mandate.concession_ladder)
    # Add case numbers (quote price, etc.)
    allowed_numbers.update(case_numbers.values())
    # Add oracle facts (converted to paise if needed)
    for key, val in oracle_facts.items():
        if "price" in key.lower() or "benchmark" in key.lower():
            allowed_numbers.add(int(round(val)))

    # Also add rupee equivalents
    allowed_rupees = set()
    for paise in allowed_numbers:
        r, p = divmod(paise, 100)
        allowed_rupees.add(f"₹{r}.{p:02d}")
        allowed_rupees.add(f"₹{r:,}.{p:02d}")

    # Check rupee amounts
    for match in re.finditer(rupee_pattern, message_text):
        amount_str = match.group(1).replace(',', '')
        try:
            amount_val = float(amount_str)
            paise_val = int(round(amount_val * 100))
            # Check if this matches any allowed number (within 1 paise tolerance)
            matched = any(abs(paise_val - allowed) <= 1 for allowed in allowed_numbers)
            if not matched:
                # Check rupee string format
                formatted = f"₹{amount_str}"
                matched = formatted in allowed_rupees
            if not matched:
                violations.append(f"Amount {formatted} in message not found in allowed numbers (mandate, case, or Oracle)")
        except ValueError:
            pass

    return violations


if __name__ == "__main__":
    # Quick test
    db = f.Database()
    f.init(db)
    # Need catalog, vendor_gen, oracle, sourcing for full test
    from . import catalog, vendor_gen, oracle as oracle_mod, sourcing
    for m in [catalog, vendor_gen, oracle_mod, sourcing]:
        m.init(db)
    init(db)

    # Seed oracle
    oracle_mod.seed_world(db, 12345, days=30)

    # Create a case and get to quote stage
    from helpers_flow import make_db, new_case, to_po
    from . import case_store as cs

    test_db = make_db(world=True, agent=True)
    catalog.seed(test_db)
    vendor_gen.init(test_db)
    oracle_mod.init(test_db)
    oracle_mod.seed_world(test_db, 12345, days=30)
    vendor_gen.generate_pool(test_db, stream(12345, "vendor_pool"))
    init(test_db)

    cid = new_case(test_db, item="ITM-002", qty=5, dept="ENG")
    run = lambda name, **kw: __import__('Homingo.tool_gate', fromlist=['execute_tool']).execute_tool(test_db, name, kw, "AGENT")["data"]

    run("check_policy_and_budget", case_id=cid)
    run("send_rfq", case_id=cid)

    # Get quotes
    from Homingo import sourcing as src
    case = cs.get_case(test_db, cid)
    item = catalog.get_item(test_db, case["item_id"])
    for r in test_db.all("SELECT vendor_id FROM rfqs WHERE case_id=? ORDER BY vendor_id", (cid,)):
        v = catalog.get_vendor(test_db, r["vendor_id"])
        unit = f.pct_of(item["ref_price_paise"], v["price_factor_bps"])
        src.record_quote(test_db, cid, v["vendor_id"], unit, v["shipping_fee_paise"], v["lead_time_days"], v["payment_terms_days"])

    best = run("compare_quotes", case_id=cid)["recommended_vendor_id"]
    print(f"Best vendor: {best}")

    # Get quote_id
    quote = test_db.one("SELECT quote_id, unit_price_paise FROM quotes q JOIN rfqs r ON q.rfq_id=r.rfq_id WHERE r.case_id=? AND q.vendor_id=?", (cid, best))
    print(f"Quote: {quote['quote_id']}, price: {f.rupees(quote['unit_price_paise'])}")

    # Build mandate
    mandate = build_mandate(test_db, cid, quote["quote_id"])
    print(f"Mandate: {mandate.mandate_id}")
    print(f"  Target (T): {f.rupees(mandate.target_price_paise)}")
    print(f"  Walk-away (W): {f.rupees(mandate.walk_away_price_paise)}")
    print(f"  Ladder: {[f.rupees(p) for p in mandate.concession_ladder]}")
    print(f"  BATNA: {mandate.batna_vendor_id} at {f.rupees(mandate.batna_price_paise) if mandate.batna_price_paise else 'N/A'}")
    print(f"  Round limit: {mandate.round_limit}")