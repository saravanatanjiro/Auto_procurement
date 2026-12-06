"""P3-M3 Negotiation loop module.

Provides:
- Function `run_negotiation_round(db, mandate_id, llm_a, llm_b, agent_message)` to execute one negotiation round
- Function `run_full_negotiation(db, mandate_id, llm_a, llm_b)` to run until agreement or walk-away
- Tool `run_negotiation_round` for agent-driven negotiation
- Tool `run_full_negotiation` for automated negotiation
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from . import foundation as f, mandate, world_sim, fact_check
from .foundation import Database, HomingoError
from .tool_gate import Tool, register_tool


def init(db: Database) -> None:
    """Initialize negotiation_loop - no additional tables needed (uses mandate tables)."""
    # Negotiation loop uses tables from mandate module
    # This function exists for API consistency with other modules
    pass


@dataclass
class NegotiationRoundResult:
    """Result of a single negotiation round."""
    round_num: int
    agent_offer_paise: int
    vendor_response: str  # ACCEPT, COUNTER, REFUSE
    vendor_price_paise: int | None
    vendor_text: str
    mandate_status: str  # ACTIVE, COMPLETED, ESCALATED, WALKED_AWAY
    agreement_price_paise: int | None


@dataclass
class NegotiationResult:
    """Result of full negotiation."""
    mandate_id: str
    status: str  # COMPLETED, WALKED_AWAY, ESCALATED, ROUND_LIMIT
    final_price_paise: int | None
    rounds: list[NegotiationRoundResult]
    total_rounds: int


def run_negotiation_round(
    db: Database,
    mandate_id: str,
    llm_a: Any,  # LLMClient for agent
    llm_b: Any,  # LLMClient for world simulator
    agent_message: str
) -> NegotiationRoundResult:
    """
    Execute a single negotiation round.

    Args:
        db: Database connection
        mandate_id: Active mandate ID
        llm_a: Agent LLM client
        llm_b: World simulator LLM client
        agent_message: The agent's message text for this round

    Returns:
        NegotiationRoundResult with round outcome
    """
    mand = mandate.get_mandate(db, mandate_id)
    if not mand:
        raise HomingoError("NOT_FOUND", f"Mandate {mandate_id} not found")

    if mand.status != "ACTIVE":
        raise HomingoError("INVALID_STATE", f"Mandate status is {mand.status}")

    if mand.current_round >= mand.round_limit:
        raise HomingoError("ROUND_LIMIT", "Round limit reached")

    next_round = mand.current_round + 1

    # Get the next agent offer from concession ladder
    agent_offer = mandate.next_agent_offer(db, mandate_id)
    if agent_offer is None:
        # No more ladder steps, use walk-away
        agent_offer = mand.walk_away_price_paise

    # Honesty check on agent message
    case_numbers = _build_case_numbers(db, mand.case_id, mand, agent_offer)
    oracle_facts = _get_relevant_oracle_facts(db, mand.case_id)
    violations = fact_check.validate_citations(agent_message, case_numbers, oracle_facts)
    if violations:
        raise HomingoError("HONESTY_VIOLATION", "; ".join(violations))

    # Build vendor traits hint for LLM-B
    vendor_traits = db.one("SELECT * FROM vendor_traits WHERE vendor_id=?", (mand.vendor_id,))
    if vendor_traits:
        vendor_traits_hint = {
            "price": vendor_traits["price"] / 1000.0,
            "reliability": vendor_traits["reliability"] / 1000.0,
            "flexibility": vendor_traits["flexibility"] / 1000.0,
            "archetype": vendor_traits["archetype"],
        }
    else:
        # Default traits hint when vendor not in pool (e.g., tests without vendor_gen)
        vendor_traits_hint = {
            "price": 0.5,
            "reliability": 0.5,
            "flexibility": 0.5,
            "archetype": "RELIABLE",
        }

    # Get current offer dict for world_sim
    current_offer = {
        "unit_price_paise": agent_offer,
        "round": next_round,
    }

    # Call world simulator for vendor counter
    from .world_sim import VendorCounterNegotiateArgs
    vendor_args = VendorCounterNegotiateArgs(
        case_id=mand.case_id,
        vendor_id=mand.vendor_id,
        current_offer=current_offer,
        vendor_traits_hint=vendor_traits_hint,
    )
    vendor_result = world_sim.world_vendor_counter_negotiate(db, llm_b, vendor_args)

    vendor_text = vendor_result.get("text", "")
    vendor_price = vendor_result.get("counter_price_paise")
    vendor_reason = vendor_result.get("reason", "")

    # Determine vendor response type
    # ACCEPT check first: vendor accepts our offer or beats it
    if vendor_price is not None and vendor_price <= agent_offer:
        vendor_response = "ACCEPT"
    # COUNTER check: vendor counters within our walk-away but above our offer
    elif vendor_price is not None and vendor_price <= mand.walk_away_price_paise:
        vendor_response = "COUNTER"
    else:
        # Vendor price exceeds walk-away or refuses
        vendor_response = "REFUSE"

    # Handle responses
    mandate_status = mand.status
    agreement_price = None
    rationale = f"Agent offer: {f.rupees(agent_offer)}"

    if vendor_response == "ACCEPT":
        agreement_price = vendor_price if vendor_price is not None else agent_offer
        mandate_status = "COMPLETED"
        rationale += f" | Vendor accepted at {f.rupees(agreement_price)}"

    elif vendor_response == "COUNTER":
        # Vendor countered within walk-away - continue negotiation
        mandate_status = "ACTIVE"
        rationale += f" | Vendor counter: {f.rupees(vendor_price)} - {vendor_reason}"

    elif vendor_response == "REFUSE":
        # Vendor refuses or exceeds walk-away - check BATNA
        if mand.batna_vendor_id and mand.batna_price_paise:
            mandate_status = "ESCALATED"
        else:
            mandate_status = "WALKED_AWAY"
        rationale += f" | Vendor refused: {vendor_text}"

    # Record the round once with complete info
    mandate.record_round(
        db, mandate_id, next_round, agent_offer, vendor_response, vendor_price, vendor_text, rationale
    )

    # Update mandate current round and status
    db.execute("UPDATE negotiation_mandates SET current_round = ?, status = ? WHERE mandate_id = ?",
               (next_round, mandate_status, mandate_id))

    return NegotiationRoundResult(
        round_num=next_round,
        agent_offer_paise=agent_offer,
        vendor_response=vendor_response,
        vendor_price_paise=vendor_price,
        vendor_text=vendor_text,
        mandate_status=mandate_status,
        agreement_price_paise=agreement_price,
    )


def run_full_negotiation(
    db: Database,
    mandate_id: str,
    llm_a: Any,
    llm_b: Any,
    agent_message_generator: callable = None
) -> NegotiationResult:
    """
    Run full negotiation until agreement, walk-away, or round limit.

    Args:
        db: Database connection
        mandate_id: Active mandate ID
        llm_a: Agent LLM client
        llm_b: World simulator LLM client
        agent_message_generator: Optional function(round_num, mandate, agent_offer) -> str
                                 If None, uses a default template message.

    Returns:
        NegotiationResult with full negotiation outcome
    """
    mand = mandate.get_mandate(db, mandate_id)
    if not mand:
        raise HomingoError("NOT_FOUND", f"Mandate {mandate_id} not found")

    rounds = []
    final_price = None
    status = mand.status

    # Default message generator
    if agent_message_generator is None:
        def agent_message_generator(round_num, mand, offer):
            return f"Based on market analysis and our budget constraints, I can offer {f.rupees(offer)} for this order."

    while mand.current_round < mand.round_limit and mand.status == "ACTIVE":
        agent_offer = mandate.next_agent_offer(db, mandate_id)
        if agent_offer is None:
            agent_offer = mand.walk_away_price_paise

        agent_msg = agent_message_generator(mand.current_round + 1, mand, agent_offer)

        try:
            result = run_negotiation_round(db, mandate_id, llm_a, llm_b, agent_msg)
            rounds.append(result)

            if result.mandate_status == "COMPLETED":
                final_price = result.agreement_price_paise
                status = "COMPLETED"
                break
            elif result.mandate_status in ("WALKED_AWAY", "ESCALATED"):
                status = result.mandate_status
                break

        except HomingoError as e:
            # Honesty violation or other error
            if "HONESTY_VIOLATION" in str(e):
                status = "ESCALATED"
                db.execute("UPDATE negotiation_mandates SET status = ? WHERE mandate_id = ?", ("ESCALATED", mandate_id))
                break
            raise

        # Refresh mandate
        mand = mandate.get_mandate(db, mandate_id)
        if not mand:
            break

    if status == "ACTIVE" and mand.current_round >= mand.round_limit:
        status = "ROUND_LIMIT"
        db.execute("UPDATE negotiation_mandates SET status = ? WHERE mandate_id = ?", ("ROUND_LIMIT", mandate_id))

    return NegotiationResult(
        mandate_id=mandate_id,
        status=status,
        final_price_paise=final_price,
        rounds=rounds,
        total_rounds=len(rounds),
    )


def _build_case_numbers(db: Database, case_id: str, mand: mandate.Mandate, agent_offer: int) -> dict[str, float]:
    """Build dict of known case numbers for honesty checking."""
    numbers = {
        "target_price": mand.target_price_paise,
        "walk_away": mand.walk_away_price_paise,
        "agent_offer": agent_offer,
    }

    # Add concession ladder
    for i, price in enumerate(mand.concession_ladder):
        numbers[f"ladder_step_{i+1}"] = price

    # Add BATNA if available
    if mand.batna_price_paise:
        numbers["batna_price"] = mand.batna_price_paise

    # Add quote price
    quote = db.one("SELECT unit_price_paise FROM quotes WHERE quote_id=?", (mand.quote_id,))
    if quote:
        numbers["quote_price"] = quote["unit_price_paise"]

    return numbers


def _get_relevant_oracle_facts(db: Database, case_id: str) -> dict[str, float]:
    """Get Oracle facts relevant to this case."""
    case = db.one("SELECT item_id FROM cases WHERE case_id=?", (case_id,))
    if not case:
        return {}

    item_id = case["item_id"]
    facts = {}

    # Benchmark price - query oracle_facts table
    fact = db.one("SELECT value FROM oracle_facts WHERE key=? AND effective_from <= ? ORDER BY effective_from DESC LIMIT 1",
                  (f"benchmark_price.{item_id}", f.now(db)))
    if fact:
        facts[f"benchmark_price.{item_id}"] = fact["value"]

    # Fuel index (affects shipping) - query oracle_facts table
    fact = db.one("SELECT value FROM oracle_facts WHERE key=? AND effective_from <= ? ORDER BY effective_from DESC LIMIT 1",
                  ("fuel_index", f.now(db)))
    if fact:
        facts["fuel_index"] = fact["value"]

    return facts


# ---------- Tools ----------

class RunNegotiationRoundArgs(BaseModel):
    mandate_id: str
    agent_message: str


def _run_negotiation_round(db: Database, a: RunNegotiationRoundArgs) -> dict:
    """Tool: Run a single negotiation round with the given agent message."""
    try:
        # For tool use, we need a mock LLM or the actual ScriptedLLM
        # The agent would provide the message, and the tool runs the vendor response
        # This is a simplified version - in real use, LLM-A generates message, LLM-B responds
        from .agent import ScriptedLLM
        llm_a = ScriptedLLM({})
        llm_b = ScriptedLLM({})

        result = run_negotiation_round(db, a.mandate_id, llm_a, llm_b, a.agent_message)

        return {
            "ok": True,
            "round_num": result.round_num,
            "agent_offer_paise": result.agent_offer_paise,
            "vendor_response": result.vendor_response,
            "vendor_price_paise": result.vendor_price_paise,
            "vendor_text": result.vendor_text,
            "mandate_status": result.mandate_status,
            "agreement_price_paise": result.agreement_price_paise,
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


class RunFullNegotiationArgs(BaseModel):
    mandate_id: str


def _run_full_negotiation(db: Database, a: RunFullNegotiationArgs) -> dict:
    """Tool: Run full negotiation to completion (for testing/simulation)."""
    try:
        from .agent import ScriptedLLM
        llm_a = ScriptedLLM({})
        llm_b = ScriptedLLM({})

        result = run_full_negotiation(db, a.mandate_id, llm_a, llm_b)

        return {
            "ok": True,
            "mandate_id": result.mandate_id,
            "status": result.status,
            "final_price_paise": result.final_price_paise,
            "total_rounds": result.total_rounds,
            "rounds": [
                {
                    "round_num": r.round_num,
                    "agent_offer_paise": r.agent_offer_paise,
                    "vendor_response": r.vendor_response,
                    "vendor_price_paise": r.vendor_price_paise,
                    "vendor_text": r.vendor_text,
                    "mandate_status": r.mandate_status,
                    "agreement_price_paise": r.agreement_price_paise,
                }
                for r in result.rounds
            ],
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


def register() -> None:
    register_tool(Tool(
        "run_negotiation_round",
        "Execute a single negotiation round with the given agent message. Returns vendor response.",
        RunNegotiationRoundArgs,
        _run_negotiation_round
    ))
    register_tool(Tool(
        "run_full_negotiation",
        "Run full automated negotiation to completion (for testing/simulation).",
        RunFullNegotiationArgs,
        _run_full_negotiation
    ))