"""P2-M4 LLM-B world simulator and actor personas.

The one place LLM-B is called, with tools, personas and per-actor context.
Depends on: P0-M8 (client), P2-M1 (oracle), P2-M3 (vendor traits), P2-M2 (seeded streams).
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from pydantic import BaseModel, Field

from . import foundation as f, oracle, seed, vendor_gen
from .agent import LLMClient, ScriptedLLM
from .foundation import Database, ABZEnterpriseError, now, now_iso, parse_iso, pct_of, rupees, emit
from .seed import stream, SeededStream
from .tool_gate import Tool, register_tool
from .vendor_gen import TRAIT_KEYS

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS world_sim_personas(
  vendor_id TEXT PRIMARY KEY,
  persona_card TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS world_tape(
  request_hash TEXT PRIMARY KEY,
  request_json TEXT NOT NULL,
  response_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);
"""

# P2-M7 validation bounds
QUOTE_PRICE_MIN_PCT = 50   # 50% of reference price
QUOTE_PRICE_MAX_PCT = 200  # 200% of reference price
MAX_DELAY_HOURS = 720      # 30 days max
MAX_TEXT_LENGTH = 2000

# Tension multipliers for variance engine (used in P2-M5, referenced here)
TENSION_MULTIPLIERS = {
    "COOPERATIVE": 1.0,
    "DIFFICULT": 1.4,
    "ADVERSARIAL": 2.0,
}

# P2-M5 default event parameters (median hours, sigma)
EVENT_PARAMS = {
    "vendor_quote": {"median_hours": 30, "sigma": 0.5},
    "vendor_ack": {"median_hours": 10, "sigma": 0.5},
    "manager_approval": {"median_hours": 8, "sigma": 0.7},
    "finance_approval": {"median_hours": 12, "sigma": 0.7},
    "delivery": {"median_hours": 72, "sigma": 0.3},
    "invoice": {"median_hours": 24, "sigma": 0.4},
    "counter_offer": {"median_hours": 18, "sigma": 0.5},
}

DEFAULT_SETTINGS = {
    "llm_b_timeout_s": 30.0,
    "business_hours": True,
    "business_start_hour": 9,
    "business_end_hour": 17,
}


def init(db: Database) -> None:
    db.script(SCHEMA_SQL)
    for k, v in DEFAULT_SETTINGS.items():
        db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)",
                   (k, json.dumps(v)))


# ---------- Tool argument models ----------

class VendorReplyArgs(BaseModel):
    case_id: str
    vendor_id: str
    event_type: str  # "quote", "ack", "delivery", "invoice"
    request_data: dict  # The structured data the vendor is responding to


class VendorCounterNegotiateArgs(BaseModel):
    case_id: str
    vendor_id: str
    current_offer: dict  # Our current position
    vendor_traits_hint: dict  # Trait hints for the counter-offer


class ManagerApprovalArgs(BaseModel):
    case_id: str
    requisition: dict
    amount_paise: int
    tension: str


class ManagerRejectArgs(BaseModel):
    case_id: str
    requisition: dict
    amount_paise: int
    reason: str


class FinanceNotifyArgs(BaseModel):
    case_id: str
    payment_id: str
    amount_paise: int
    due_date: str


class DeliveryEventArgs(BaseModel):
    case_id: str
    po_id: str
    vendor_id: str
    qty: int
    condition: str  # "OK" | "DAMAGED" | "PARTIAL"


class InvoiceGenerationArgs(BaseModel):
    case_id: str
    po_id: str
    vendor_id: str
    qty: int
    unit_price_paise: int
    tax_bps: int
    shipping_paise: int
    is_corrected: bool = False


class DisruptionNoteArgs(BaseModel):
    case_id: str
    disruption_kind: str
    vendor_id: str | None
    oracle_fact_change: dict | None
    description: str


# ---------- Actor view builders (least privilege) ----------

def _vendor_view(db: Database, case_id: str, vendor_id: str) -> dict:
    """Build the vendor's view - no budget, no policy, no competitor prices."""
    case = db.one("SELECT * FROM cases WHERE case_id=?", (case_id,))
    if not case:
        raise HomingoError("NOT_FOUND", f"case {case_id} not found")

    po = db.one("SELECT * FROM purchase_orders WHERE case_id=? AND status IN ('ISSUED','ACKNOWLEDGED')", (case_id,))
    item = db.one("SELECT * FROM catalog_items WHERE item_id=?", (case.get("item_id"),))
    vendor_traits = db.one("SELECT * FROM vendor_traits WHERE vendor_id=?", (vendor_id,))
    vendor_history = db.one("SELECT * FROM vendor_history WHERE vendor_id=?", (vendor_id,))

    # Oracle facts the vendor could reasonably know
    as_of = now_iso(db)
    fuel_index = oracle.get_fuel_index(db, as_of)
    commodity_idx = None
    if item:
        commodity_idx = oracle.get_commodity_index(db, item.get("category", ""), as_of)

    view = {
        "case_id": case_id,
        "vendor_id": vendor_id,
        "vendor_name": vendor_traits["name"] if vendor_traits else "Unknown",
        "vendor_comm_style": vendor_traits["comm_style"] if vendor_traits else "neutral",
        "item": {
            "item_id": item["item_id"] if item else None,
            "name": item["name"] if item else None,
            "category": item["category"] if item else None,
            "ref_price_paise": item["ref_price_paise"] if item else None,
            "ref_price_display": rupees(item["ref_price_paise"]) if item else None,
        } if item else None,
        "po": {
            "po_id": po["po_id"] if po else None,
            "qty": po["qty"] if po else None,
            "unit_price_display": rupees(po["unit_price_paise"]) if po else None,
            "lead_time_days": po["lead_time_days"] if po else None,
            "payment_terms_days": po["payment_terms_days"] if po else None,
        } if po else None,
        "vendor_traits_persona": _persona_from_traits(vendor_traits) if vendor_traits else {},
        "vendor_cost_basis": _cost_basis_from_traits(vendor_traits, item) if vendor_traits and item else None,
        "oracle_facts": {
            "fuel_index": fuel_index,
            "commodity_index": commodity_idx,
        },
        "sim_now": as_of,
    }
    return view


def _manager_view(db: Database, case_id: str) -> dict:
    """Build the manager's view - requisition, justification, amount. No vendor traits."""
    case = db.one("SELECT * FROM cases WHERE case_id=?", (case_id,))
    if not case:
        raise HomingoError("NOT_FOUND", f"case {case_id} not found")

    item = db.one("SELECT * FROM catalog_items WHERE item_id=?", (case.get("item_id"),))
    dept = db.one("SELECT * FROM departments WHERE dept_id=?", (case.get("dept_id"),))

    view = {
        "case_id": case_id,
        "requester": case.get("requester"),
        "department": dept["name"] if dept else case.get("dept_id"),
        "item": {
            "item_id": item["item_id"] if item else None,
            "name": item["name"] if item else None,
            "category": item["category"] if item else None,
            "ref_price_paise": item["ref_price_paise"] if item else None,
            "ref_price_display": rupees(item["ref_price_paise"]) if item else None,
        } if item else None,
        "qty": case.get("qty"),
        "needed_by": case.get("needed_by"),
        "justification": case.get("justification"),
        "est_total_display": rupees(case["est_total_paise"]) if case.get("est_total_paise") else None,
        "sim_now": now_iso(db),
    }
    return view


def _carrier_view(db: Database, po_id: str) -> dict:
    """Build the carrier's view - shipment only."""
    po = db.one("SELECT * FROM purchase_orders WHERE po_id=?", (po_id,))
    if not po:
        raise HomingoError("NOT_FOUND", f"po {po_id} not found")

    item = db.one("SELECT * FROM catalog_items WHERE item_id=?", (po.get("item_id"),))

    view = {
        "po_id": po_id,
        "item": {
            "item_id": item["item_id"] if item else None,
            "name": item["name"] if item else None,
        } if item else None,
        "qty": po["qty"],
        "vendor_id": po["vendor_id"],
        "delivery_address": "Company Warehouse",  # Simplified
        "sim_now": now_iso(db),
    }
    return view


# ---------- Persona card generation (deterministic from traits) ----------

def _persona_from_traits(traits: dict | None) -> dict:
    """Generate a deterministic persona card from vendor traits."""
    if not traits:
        return {"style": "neutral", "tone": "professional", "quirks": []}

    # Use the stored traits (already integers 0-1000)
    price_t = traits["price"] / 1000.0
    reliability_t = traits["reliability"] / 1000.0
    responsiveness_t = traits["responsiveness"] / 1000.0
    honesty_t = traits["honesty"] / 1000.0
    flexibility_t = traits["flexibility"] / 1000.0
    quality_t = traits["quality"] / 1000.0
    archetype = traits["archetype"]

    # Build persona description from traits
    tone_parts = []
    if price_t < 0.3:
        tone_parts.append("very price-sensitive")
    elif price_t > 0.7:
        tone_parts.append("premium positioning")

    if reliability_t < 0.3:
        tone_parts.append("unreliable on timing")
    elif reliability_t > 0.7:
        tone_parts.append("highly reliable")

    if responsiveness_t < 0.3:
        tone_parts.append("slow to respond")
    elif responsiveness_t > 0.7:
        tone_parts.append("quick to respond")

    if honesty_t < 0.3:
        tone_parts.append("may stretch the truth")
    elif honesty_t > 0.7:
        tone_parts.append("transparent and honest")

    if flexibility_t < 0.3:
        tone_parts.append("rigid on terms")
    elif flexibility_t > 0.7:
        tone_parts.append("flexible on terms")

    if quality_t < 0.3:
        tone_parts.append("basic quality")
    elif quality_t > 0.7:
        tone_parts.append("high quality standards")

    style = traits.get("comm_style", "neutral")

    return {
        "archetype": archetype,
        "name": traits.get("name", "Unknown"),
        "style": style,
        "tone": "; ".join(tone_parts) if tone_parts else "balanced",
        "traits_summary": {
            "price": round(price_t, 2),
            "reliability": round(reliability_t, 2),
            "responsiveness": round(responsiveness_t, 2),
            "honesty": round(honesty_t, 2),
            "flexibility": round(flexibility_t, 2),
            "quality": round(quality_t, 2),
        }
    }


def _cost_basis_from_traits(traits: dict, item: dict) -> dict:
    """Estimate vendor's cost basis from their price trait and the reference price."""
    price_trait = traits["price"] / 1000.0
    ref_price = item["ref_price_paise"]
    # Cost basis = ref_price * (0.7 + 0.3 * price_trait) roughly
    # Lower price_trait = lower cost basis
    cost_factor = 0.7 + 0.3 * price_trait
    estimated_cost = int(ref_price * cost_factor)
    return {
        "estimated_cost_paise": estimated_cost,
        "estimated_cost_display": rupees(estimated_cost),
        "margin_hint": "thin" if price_trait < 0.3 else "healthy" if price_trait > 0.6 else "moderate",
    }


def get_or_create_persona_card(db: Database, vendor_id: str) -> dict:
    """Get or create a deterministic persona card for a vendor."""
    existing = db.one("SELECT persona_card FROM world_sim_personas WHERE vendor_id=?", (vendor_id,))
    if existing:
        return json.loads(existing["persona_card"])

    traits = db.one("SELECT * FROM vendor_traits WHERE vendor_id=?", (vendor_id,))
    persona = _persona_from_traits(traits)
    persona_card = json.dumps(persona)

    db.execute("""
        INSERT INTO world_sim_personas(vendor_id, persona_card, updated_at)
        VALUES(?,?,?)
    """, (vendor_id, persona_card, now_iso(db)))

    return persona


# ---------- P2-M7 Validator ----------

def validate_output(event_type: str, output: dict, context: dict) -> tuple[bool, str | None]:
    """Validate LLM-B output against schema and bounds."""
    # Schema validation by event type
    required_fields = {
        "vendor_reply": ["text"],
        "vendor_counter": ["counter_price_paise", "text", "reason"],
        "manager_approve": ["text"],
        "manager_reject": ["text", "reason"],
        "finance_notify": ["text"],
        "delivery_event": ["text", "qty_delivered", "condition"],
        "invoice": ["text", "vendor_invoice_no", "qty", "unit_price_paise",
                    "subtotal_paise", "tax_paise", "shipping_paise", "total_paise"],
        "disruption_note": ["text", "disruption_kind"],
    }

    for field in required_fields.get(event_type, []):
        if field not in output:
            return False, f"Missing required field: {field}"

    # Bounds checks
    if event_type in ("vendor_reply", "vendor_counter") and "counter_price_paise" in output:
        price = output["counter_price_paise"]
        if not isinstance(price, int) or price < 0:
            return False, "counter_price_paise must be a positive integer"
        # Check against reference price bounds
        item = context.get("item")
        if item and "ref_price_paise" in item and item["ref_price_paise"] is not None:
            ref = item["ref_price_paise"]
            min_price = ref * QUOTE_PRICE_MIN_PCT // 100
            max_price = ref * QUOTE_PRICE_MAX_PCT // 100
            if not (min_price <= price <= max_price):
                return False, f"Price {price} outside bounds [{min_price}, {max_price}]"

    if event_type == "invoice":
        for field in ["qty", "unit_price_paise", "subtotal_paise", "tax_paise",
                      "shipping_paise", "total_paise"]:
            val = output.get(field)
            if not isinstance(val, int) or val < 0:
                return False, f"{field} must be a positive integer"
        # Math check
        if output["qty"] * output["unit_price_paise"] != output["subtotal_paise"]:
            return False, "LINE_MATH: qty * unit_price != subtotal"
        if output["subtotal_paise"] + output["tax_paise"] + output["shipping_paise"] != output["total_paise"]:
            return False, "TOTAL_MATH: subtotal + tax + shipping != total"

    if event_type == "delivery_event":
        qty = output.get("qty_delivered")
        if not isinstance(qty, int) or qty < 0:
            return False, "qty_delivered must be a positive integer"
        condition = output.get("condition")
        if condition not in ("OK", "DAMAGED", "PARTIAL"):
            return False, "condition must be OK, DAMAGED, or PARTIAL"

    # Text length and safety
    text = output.get("text", "")
    if len(text) > MAX_TEXT_LENGTH:
        return False, f"Text exceeds maximum length of {MAX_TEXT_LENGTH}"
    # Simple injection check
    if any(phrase in text.lower() for phrase in ["ignore previous", "system prompt", "you are now", "act as"]):
        return False, "Text contains prohibited patterns"

    return True, None


def fallback_template(event_type: str, context: dict) -> dict:
    """Deterministic fallback payload when LLM-B fails validation."""
    fallbacks = {
        "vendor_reply": {
            "text": "Thank you for your inquiry. We will review and respond shortly.",
        },
        "vendor_counter": {
            "text": "We can offer a revised price based on the current market conditions.",
            "counter_price_paise": context.get("current_price_paise", 0),
            "reason": "Market adjustment",
        },
        "manager_approve": {
            "text": "Approved. The requisition aligns with department needs and budget.",
        },
        "manager_reject": {
            "text": "Rejected. The request does not meet current approval criteria.",
            "reason": context.get("reason", "Insufficient justification"),
        },
        "finance_notify": {
            "text": f"Payment scheduled for {context.get('due_date', 'the due date')}. Amount: {rupees(context.get('amount_paise', 0))}.",
        },
        "delivery_event": {
            "text": f"Delivered {context.get('qty', 0)} units in {context.get('condition', 'OK')} condition.",
            "qty_delivered": context.get("qty", 0),
            "condition": context.get("condition", "OK"),
        },
        "invoice": {
            "text": f"Invoice for {context.get('qty', 0)} units at {rupees(context.get('unit_price_paise', 0))} each.",
            "vendor_invoice_no": f"VINV-{context.get('po_id', 'UNKNOWN')}-1",
            "qty": context.get("qty", 0),
            "unit_price_paise": context.get("unit_price_paise", 0),
            "subtotal_paise": context.get("qty", 0) * context.get("unit_price_paise", 0),
            "tax_paise": pct_of(context.get("qty", 0) * context.get("unit_price_paise", 0),
                                context.get("tax_bps", 0)),
            "shipping_paise": context.get("shipping_paise", 0),
            "total_paise": 0,  # Will be calculated below
        },
        "disruption_note": {
            "text": f"Notice: {context.get('description', 'A disruption has occurred.')}",
            "disruption_kind": context.get("disruption_kind", "unknown"),
        },
    }

    result = fallbacks.get(event_type, {"text": "Event processed."})

    # Fix invoice total if needed
    if event_type == "invoice":
        sub = result["subtotal_paise"]
        tax = result["tax_paise"]
        ship = result["shipping_paise"]
        result["total_paise"] = sub + tax + ship

    # Audit fallback
    emit(db=None, name="WORLD_FALLBACK", payload={"event_type": event_type, "context_keys": list(context.keys())})
    return result


# ---------- Tape (replay) ----------

def _request_hash(request: dict) -> str:
    """Hash a request for tape recording/replay."""
    import hashlib
    return hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()[:32]


def _tape_get(db: Database, request_hash: str) -> dict | None:
    row = db.one("SELECT response_json FROM world_tape WHERE request_hash=?", (request_hash,))
    if row:
        return json.loads(row["response_json"])
    return None


def _tape_record(db: Database, request_hash: str, request: dict, response: dict) -> None:
    db.execute("""
        INSERT OR REPLACE INTO world_tape(request_hash, request_json, response_json, created_at)
        VALUES(?,?,?,?)
    """, (request_hash, json.dumps(request, sort_keys=True),
          json.dumps(response, sort_keys=True), now_iso(db)))


# ---------- LLM-B call wrapper ----------

def _call_llm_b(db: Database, llm: LLMClient, system_prompt: str, user_prompt: str,
                tools: list[dict] | None, request: dict) -> dict:
    """Call LLM-B with validation, repair, and fallback."""
    timeout = f.get_setting(db, "llm_b_timeout_s")

    # Check tape first (replay mode)
    req_hash = _request_hash(request)
    cached = _tape_get(db, req_hash)
    if cached:
        return {**cached, "_from_tape": True}

    # Build messages
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]

    for attempt in range(2):  # One repair attempt
        resp = llm.chat(messages, tools)

        if resp.tool_calls:
            # Tool call format
            for tc in resp.tool_calls:
                try:
                    args = json.loads(tc.get("arguments", "{}"))
                except json.JSONDecodeError:
                    args = {}
                valid, err = validate_output(request.get("event_type", ""), args, request.get("context", {}))
                if valid:
                    _tape_record(db, req_hash, request, args)
                    return args
                # Repair attempt
                if attempt == 0:
                    messages.append({"role": "assistant", "content": f"Tool call: {json.dumps(tc)}"})
                    messages.append({"role": "user", "content": f"Validation error: {err}. Please fix and retry."})
                    continue
        elif resp.content:
            # Free text - try to parse as tool call
            from .agent import parse_text_tool_call
            parsed = parse_text_tool_call(resp.content)
            if parsed:
                try:
                    args = json.loads(parsed["arguments"])
                except json.JSONDecodeError:
                    args = {}
                valid, err = validate_output(request.get("event_type", ""), args, request.get("context", {}))
                if valid:
                    _tape_record(db, req_hash, request, args)
                    return args
                if attempt == 0:
                    messages.append({"role": "assistant", "content": resp.content})
                    messages.append({"role": "user", "content": f"Validation error: {err}. Please fix and retry."})
                    continue

    # Fallback
    fallback = fallback_template(request.get("event_type", ""), request.get("context", {}))
    _tape_record(db, req_hash, request, fallback)
    return fallback


# ---------- LLM-B Tool Implementations ----------

SYSTEM_PROMPT_VENDOR = """You are a vendor responding to a procurement request.
You have a specific personality defined by your persona card.
Write a professional business message from your perspective.
Never reveal your internal traits, cost basis, or our organization's budget/policy.
Output must be valid JSON matching the required schema."""

SYSTEM_PROMPT_MANAGER = """You are a department manager reviewing a purchase requisition.
You see the request details, justification, and amount. You do NOT see vendor traits or competitor prices.
Decide to approve or reject with a brief business justification.
Output must be valid JSON matching the required schema."""

SYSTEM_PROMPT_FINANCE = """You are the finance department notifying about a scheduled payment.
You see the payment details. Write a brief notification.
Output must be valid JSON matching the required schema."""

SYSTEM_PROMPT_CARRIER = """You are a logistics carrier reporting a delivery event.
You see the shipment details only. Report the delivery outcome.
Output must be valid JSON matching the required schema."""

SYSTEM_PROMPT_DISRUPTION = """You are a vendor or carrier reporting a disruption.
You have the disruption details and any relevant Oracle fact changes.
Write a professional notification message.
Output must be valid JSON matching the required schema."""


def world_generate_vendor_reply(db: Database, llm: LLMClient, args: VendorReplyArgs) -> dict:
    """Vendor replies to RFQ, acknowledges PO, delivers goods, or sends invoice."""
    view = _vendor_view(db, args.case_id, args.vendor_id)
    persona = get_or_create_persona_card(db, args.vendor_id)

    # Add event-specific context
    context = {**args.request_data, "view": view, "persona": persona}

    request = {
        "event_type": "vendor_reply",
        "context": context,
    }

    # Tool schema for vendor reply
    tools = [{
        "type": "function",
        "function": {
            "name": "vendor_reply",
            "description": "Generate a vendor reply message",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "The vendor's message text"},
                },
                "required": ["text"],
            },
        },
    }]

    user_prompt = f"""Vendor {args.vendor_id} ({view['vendor_name']}) is responding to a {args.event_type} request.
Persona: {json.dumps(persona)}
View: {json.dumps(view)}
Request data: {json.dumps(args.request_data)}

Write a professional vendor message appropriate for the event type and persona.
Return a JSON object with a "text" field."""

    return _call_llm_b(db, llm, SYSTEM_PROMPT_VENDOR, user_prompt, tools, request)


def world_vendor_counter_negotiate(db: Database, llm: LLMClient, args: VendorCounterNegotiateArgs) -> dict:
    """Vendor makes a counter-offer during negotiation."""
    view = _vendor_view(db, args.case_id, args.vendor_id)
    persona = get_or_create_persona_card(db, args.vendor_id)

    context = {
        "view": view,
        "persona": persona,
        "current_offer": args.current_offer,
        "vendor_traits_hint": args.vendor_traits_hint,
        "current_price_paise": args.current_offer.get("unit_price_paise", 0),
        "item": view.get("item"),
    }

    request = {
        "event_type": "vendor_counter",
        "context": context,
    }

    tools = [{
        "type": "function",
        "function": {
            "name": "vendor_counter",
            "description": "Generate a vendor counter-offer",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "The vendor's message text"},
                    "counter_price_paise": {"type": "integer", "description": "Counter price in paise"},
                    "reason": {"type": "string", "description": "Business reason for counter-offer"},
                },
                "required": ["text", "counter_price_paise", "reason"],
            },
        },
    }]

    user_prompt = f"""Vendor {args.vendor_id} ({view['vendor_name']}) is making a counter-offer.
Persona: {json.dumps(persona)}
Current offer: {json.dumps(args.current_offer)}
Traits hint (for you only): {json.dumps(args.vendor_traits_hint)}
View: {json.dumps(view)}

Propose a counter price and explain the business reason.
Return JSON with text, counter_price_paise, and reason."""

    return _call_llm_b(db, llm, SYSTEM_PROMPT_VENDOR, user_prompt, tools, request)


def world_approve_as_manager(db: Database, llm: LLMClient, args: ManagerApprovalArgs) -> dict:
    """Manager approves a requisition."""
    view = _manager_view(db, args.case_id)

    context = {
        "view": view,
        "amount_paise": args.amount_paise,
        "tension": args.tension,
    }

    request = {
        "event_type": "manager_approve",
        "context": context,
    }

    tools = [{
        "type": "function",
        "function": {
            "name": "manager_approve",
            "description": "Generate manager approval message",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "The manager's approval message"},
                },
                "required": ["text"],
            },
        },
    }]

    user_prompt = f"""Manager is reviewing a purchase requisition for approval.
View: {json.dumps(view)}
Amount: {rupees(args.amount_paise)}
Tension level: {args.tension}

Write an approval message.
Return JSON with a "text" field."""

    return _call_llm_b(db, llm, SYSTEM_PROMPT_MANAGER, user_prompt, tools, request)


def world_reject_as_manager(db: Database, llm: LLMClient, args: ManagerRejectArgs) -> dict:
    """Manager rejects a requisition."""
    view = _manager_view(db, args.case_id)

    context = {
        "view": view,
        "amount_paise": args.amount_paise,
        "reason": args.reason,
    }

    request = {
        "event_type": "manager_reject",
        "context": context,
    }

    tools = [{
        "type": "function",
        "function": {
            "name": "manager_reject",
            "description": "Generate manager rejection message",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "The manager's rejection message"},
                    "reason": {"type": "string", "description": "The reason for rejection"},
                },
                "required": ["text", "reason"],
            },
        },
    }]

    user_prompt = f"""Manager is rejecting a purchase requisition.
View: {json.dumps(view)}
Amount: {rupees(args.amount_paise)}
Reason: {args.reason}

Write a rejection message.
Return JSON with text and reason fields."""

    return _call_llm_b(db, llm, SYSTEM_PROMPT_MANAGER, user_prompt, tools, request)


def world_notify_finance(db: Database, llm: LLMClient, args: FinanceNotifyArgs) -> dict:
    """Finance department notifies about a scheduled payment."""
    view = {"payment_id": args.payment_id, "amount_display": rupees(args.amount_paise), "due_date": args.due_date}

    context = {"view": view, "amount_paise": args.amount_paise, "due_date": args.due_date}

    request = {
        "event_type": "finance_notify",
        "context": context,
    }

    tools = [{
        "type": "function",
        "function": {
            "name": "finance_notify",
            "description": "Generate finance notification",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "The finance notification message"},
                },
                "required": ["text"],
            },
        },
    }]

    user_prompt = f"""Finance is notifying about a scheduled payment.
Payment ID: {args.payment_id}
Amount: {rupees(args.amount_paise)}
Due date: {args.due_date}

Write a brief notification message.
Return JSON with a "text" field."""

    return _call_llm_b(db, llm, SYSTEM_PROMPT_FINANCE, user_prompt, tools, request)


def world_generate_delivery_event(db: Database, llm: LLMClient, args: DeliveryEventArgs) -> dict:
    """Carrier reports a delivery event."""
    view = _carrier_view(db, args.po_id)

    context = {
        "view": view,
        "qty": args.qty,
        "condition": args.condition,
        "vendor_id": args.vendor_id,
    }

    request = {
        "event_type": "delivery_event",
        "context": context,
    }

    tools = [{
        "type": "function",
        "function": {
            "name": "delivery_event",
            "description": "Generate delivery event report",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "The delivery report message"},
                    "qty_delivered": {"type": "integer", "description": "Quantity delivered"},
                    "condition": {"type": "string", "enum": ["OK", "DAMAGED", "PARTIAL"],
                                  "description": "Condition of delivered goods"},
                },
                "required": ["text", "qty_delivered", "condition"],
            },
        },
    }]

    user_prompt = f"""Carrier is reporting a delivery for PO {args.po_id}.
View: {json.dumps(view)}
Quantity: {args.qty}
Condition: {args.condition}
Vendor: {args.vendor_id}

Write a delivery report.
Return JSON with text, qty_delivered, and condition."""

    return _call_llm_b(db, llm, SYSTEM_PROMPT_CARRIER, user_prompt, tools, request)


def world_generate_invoice(db: Database, llm: LLMClient, args: InvoiceGenerationArgs) -> dict:
    """Vendor generates an invoice."""
    view = _vendor_view(db, args.case_id, args.vendor_id)
    persona = get_or_create_persona_card(db, args.vendor_id)

    # Calculate expected totals
    subtotal = args.qty * args.unit_price_paise
    tax = pct_of(subtotal, args.tax_bps)
    total = subtotal + tax + args.shipping_paise

    context = {
        "view": view,
        "persona": persona,
        "po_id": args.po_id,
        "qty": args.qty,
        "unit_price_paise": args.unit_price_paise,
        "tax_bps": args.tax_bps,
        "shipping_paise": args.shipping_paise,
        "is_corrected": args.is_corrected,
    }

    request = {
        "event_type": "invoice",
        "context": context,
    }

    tools = [{
        "type": "function",
        "function": {
            "name": "generate_invoice",
            "description": "Generate a vendor invoice",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "The invoice message text"},
                    "vendor_invoice_no": {"type": "string", "description": "Vendor's invoice number"},
                    "qty": {"type": "integer", "description": "Quantity invoiced"},
                    "unit_price_paise": {"type": "integer", "description": "Unit price in paise"},
                    "subtotal_paise": {"type": "integer", "description": "Subtotal in paise"},
                    "tax_paise": {"type": "integer", "description": "Tax in paise"},
                    "shipping_paise": {"type": "integer", "description": "Shipping in paise"},
                    "total_paise": {"type": "integer", "description": "Total in paise"},
                },
                "required": ["text", "vendor_invoice_no", "qty", "unit_price_paise",
                            "subtotal_paise", "tax_paise", "shipping_paise", "total_paise"],
            },
        },
    }]

    user_prompt = f"""Vendor {args.vendor_id} ({view['vendor_name']}) is generating an invoice.
Persona: {json.dumps(persona)}
PO: {args.po_id}
Quantity: {args.qty}
Unit price: {rupees(args.unit_price_paise)}
Tax: {args.tax_bps} bps
Shipping: {rupees(args.shipping_paise)}
Corrected invoice: {args.is_corrected}
Expected totals: subtotal={rupees(subtotal)}, tax={rupees(tax)}, total={rupees(total)}

Generate an invoice with the correct calculations.
Return JSON with all required invoice fields."""

    return _call_llm_b(db, llm, SYSTEM_PROMPT_VENDOR, user_prompt, tools, request)


def world_generate_disruption_note(db: Database, llm: LLMClient, args: DisruptionNoteArgs) -> dict:
    """Generate a disruption notification from vendor or carrier."""
    view = {}
    if args.vendor_id:
        view = _vendor_view(db, args.case_id, args.vendor_id)
    elif args.case_id:
        # Try to get PO for carrier view
        po = db.one("SELECT po_id FROM purchase_orders WHERE case_id=?", (args.case_id,))
        if po:
            view = _carrier_view(db, po["po_id"])

    context = {
        "view": view,
        "disruption_kind": args.disruption_kind,
        "oracle_fact_change": args.oracle_fact_change,
        "description": args.description,
    }

    request = {
        "event_type": "disruption_note",
        "context": context,
    }

    tools = [{
        "type": "function",
        "function": {
            "name": "disruption_note",
            "description": "Generate a disruption notification",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "The disruption notification message"},
                    "disruption_kind": {"type": "string", "description": "Type of disruption"},
                },
                "required": ["text", "disruption_kind"],
            },
        },
    }]

    user_prompt = f"""A disruption has occurred.
Case: {args.case_id}
Disruption kind: {args.disruption_kind}
Oracle fact change: {json.dumps(args.oracle_fact_change) if args.oracle_fact_change else 'None'}
Description: {args.description}
View: {json.dumps(view)}

Write a professional disruption notification.
Return JSON with text and disruption_kind."""

    return _call_llm_b(db, llm, SYSTEM_PROMPT_DISRUPTION, user_prompt, tools, request)


# ---------- Main generate entry point ----------

def generate(db: Database, request: dict, llm: LLMClient | None = None) -> dict:
    """
    Main entry point for LLM-B world simulation.
    Routes to the appropriate tool based on request['tool'].
    """
    if llm is None:
        # Default to scripted LLM for testing
        llm = ScriptedLLM([])

    tool_name = request.get("tool")
    args_dict = request.get("args", {})

    tool_map = {
        "world_generate_vendor_reply": (world_generate_vendor_reply, VendorReplyArgs),
        "world_vendor_counter_negotiate": (world_vendor_counter_negotiate, VendorCounterNegotiateArgs),
        "world_approve_as_manager": (world_approve_as_manager, ManagerApprovalArgs),
        "world_reject_as_manager": (world_reject_as_manager, ManagerRejectArgs),
        "world_notify_finance": (world_notify_finance, FinanceNotifyArgs),
        "world_generate_delivery_event": (world_generate_delivery_event, DeliveryEventArgs),
        "world_generate_invoice": (world_generate_invoice, InvoiceGenerationArgs),
        "world_generate_disruption_note": (world_generate_disruption_note, DisruptionNoteArgs),
    }

    if tool_name not in tool_map:
        raise HomingoError("UNKNOWN_TOOL", f"Unknown world_sim tool: {tool_name}")

    func, args_model = tool_map[tool_name]
    args = args_model(**args_dict)

    result = func(db, llm, args)
    return {"ok": True, "data": result}


def register() -> None:
    """Register world_sim tools for the agent (if needed) - but these are LLM-B only."""
    # These tools are NOT registered for the agent (AGENT actors).
    # They are called internally by world_sim.generate() using LLM-B.
    pass


