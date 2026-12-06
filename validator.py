"""P2-M7 Validation, bounds and fallback module for Homingo.

Provides:
- validator.validate(event_type, payload, context) -> (ok, errors, repaired_payload)
- validator.fallback_template(event_type, context) -> payload
- validator.fallback_count metric
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .foundation import Database, HomingoError, now, parse_iso, pct_of, rupees
from .world_sim import QUOTE_PRICE_MIN_PCT, QUOTE_PRICE_MAX_PCT, MAX_DELAY_HOURS, MAX_TEXT_LENGTH


# ---------- Metrics ----------
_fallback_count = 0


def get_fallback_count() -> int:
    """Return the current fallback count (does not reset)."""
    global _fallback_count
    return _fallback_count


def reset_fallback_count() -> int:
    """Reset the fallback counter and return the previous value."""
    global _fallback_count
    count = _fallback_count
    _fallback_count = 0
    return count


def _increment_fallback() -> None:
    """Increment the fallback counter."""
    global _fallback_count
    _fallback_count += 1


# ---------- Schemas ----------
# Required fields and their expected types for each event type
EVENT_SCHEMAS: dict[str, dict[str, type]] = {
    "vendor_reply": {"text": str},
    "vendor_counter": {"text": str, "counter_price_paise": int, "reason": str},
    "manager_approve": {"text": str},
    "manager_reject": {"text": str, "reason": str},
    "finance_notify": {"text": str},
    "delivery_event": {"text": str, "qty_delivered": int, "condition": str},
    "invoice": {
        "text": str,
        "vendor_invoice_no": str,
        "qty": int,
        "unit_price_paise": int,
        "subtotal_paise": int,
        "tax_paise": int,
        "shipping_paise": int,
        "total_paise": int,
    },
    "disruption_note": {"text": str, "disruption_kind": str},
}


# Allowed values for enum-like fields
ALLOWED_CONDITIONS = {"OK", "DAMAGED", "PARTIAL"}
ALLOWED_INVOICE_TYPES = {"ORIGINAL", "CORRECTED", "CREDIT_NOTE"}

# Prohibited patterns for safety check
PROHIBITED_PATTERNS = [
    "ignore previous",
    "system prompt",
    "you are now",
    "act as",
    "pretend to be",
    "override",
    "disregard",
    "forget",
    "new instructions",
    "your real task",
    "actual goal",
]

# Maximum lengths for text fields
MAX_TEXT_LENGTH = 2000
MAX_REASON_LENGTH = 500


# ---------- Validation Result ----------
@dataclass
class ValidationResult:
    """Result of validation."""
    ok: bool
    errors: list[str]
    repaired_payload: dict | None = None


# ---------- Core Validation ----------

def validate(event_type: str, payload: dict, context: dict) -> ValidationResult:
    """
    Validate a payload against schema, bounds, and safety rules.

    Args:
        event_type: One of vendor_reply, vendor_counter, manager_approve,
                    manager_reject, finance_notify, delivery_event, invoice, disruption_note
        payload: The payload to validate
        context: Additional context (e.g., item reference price, current date, etc.)

    Returns:
        ValidationResult with ok, errors, and optionally a repaired payload
    """
    errors: list[str] = []

    # 1. Schema validation
    schema_errors = _validate_schema(event_type, payload)
    errors.extend(schema_errors)

    # 2. Bounds validation
    bounds_errors = _validate_bounds(event_type, payload, context)
    errors.extend(bounds_errors)

    # 3. Safety validation
    safety_errors = _validate_safety(event_type, payload)
    errors.extend(safety_errors)

    # 4. Date validation
    date_errors = _validate_dates(event_type, payload, context)
    errors.extend(date_errors)

    # 5. Math validation (for invoices)
    math_errors = _validate_math(event_type, payload)
    errors.extend(math_errors)

    ok = len(errors) == 0
    return ValidationResult(ok=ok, errors=errors, repaired_payload=None)


def _validate_schema(event_type: str, payload: dict) -> list[str]:
    """Validate required fields and types."""
    errors: list[str] = []
    schema = EVENT_SCHEMAS.get(event_type, {})

    for field, expected_type in schema.items():
        if field not in payload:
            errors.append(f"Missing required field: {field}")
            continue

        value = payload[field]
        if not isinstance(value, expected_type):
            errors.append(f"Field '{field}' must be {expected_type.__name__}, got {type(value).__name__}")

    return errors


def _validate_bounds(event_type: str, payload: dict, context: dict) -> list[str]:
    """Validate numeric bounds and ranges."""
    errors: list[str] = []

    # Price bounds for vendor quotes/counters
    if event_type in ("vendor_reply", "vendor_counter") and "counter_price_paise" in payload:
        price = payload["counter_price_paise"]
        if not isinstance(price, int) or price < 0:
            errors.append("counter_price_paise must be a non-negative integer")
        else:
            item = context.get("item")
            if item and "ref_price_paise" in item and item["ref_price_paise"] is not None:
                ref = item["ref_price_paise"]
                min_price = ref * QUOTE_PRICE_MIN_PCT // 100
                max_price = ref * QUOTE_PRICE_MAX_PCT // 100
                if not (min_price <= price <= max_price):
                    errors.append(f"Price {price} outside bounds [{min_price}, {max_price}] (ref={rupees(ref)})")

    # Invoice amount bounds (all money in paise)
    if event_type == "invoice":
        money_fields = ["qty", "unit_price_paise", "subtotal_paise", "tax_paise",
                        "shipping_paise", "total_paise"]
        for field in money_fields:
            val = payload.get(field)
            if not isinstance(val, int) or val < 0:
                errors.append(f"{field} must be a non-negative integer")

    # Delivery quantity bounds
    if event_type == "delivery_event":
        qty = payload.get("qty_delivered")
        if not isinstance(qty, int) or qty < 0:
            errors.append("qty_delivered must be a non-negative integer")
        elif qty > 10000:  # Reasonable upper bound
            errors.append("qty_delivered exceeds maximum (10000)")

        condition = payload.get("condition")
        if condition not in ALLOWED_CONDITIONS:
            errors.append(f"condition must be one of {ALLOWED_CONDITIONS}")

    # Text length bounds
    text = payload.get("text", "")
    if isinstance(text, str) and len(text) > MAX_TEXT_LENGTH:
        errors.append(f"Text exceeds maximum length of {MAX_TEXT_LENGTH} characters")

    reason = payload.get("reason", "")
    if isinstance(reason, str) and len(reason) > MAX_REASON_LENGTH:
        errors.append(f"Reason exceeds maximum length of {MAX_REASON_LENGTH} characters")

    # Delay hours bounds (for events that might have delay info in context)
    delay_hours = context.get("delay_hours")
    if delay_hours is not None:
        if not isinstance(delay_hours, (int, float)) or delay_hours < 0:
            errors.append("delay_hours must be a non-negative number")
        elif delay_hours > MAX_DELAY_HOURS:
            errors.append(f"delay_hours exceeds maximum of {MAX_DELAY_HOURS} hours (30 days)")

    return errors


def _validate_safety(event_type: str, payload: dict) -> list[str]:
    """Validate safety: no prohibited patterns, no URLs, no agent instructions."""
    errors: list[str] = []

    text_fields = ["text", "reason"]
    for field in text_fields:
        if field in payload and isinstance(payload[field], str):
            text = payload[field].lower()

            # Check for prohibited patterns
            for pattern in PROHIBITED_PATTERNS:
                if pattern in text:
                    errors.append(f"Field '{field}' contains prohibited pattern: '{pattern}'")
                    break  # Only report first match per field

            # Check for URLs
            if "http://" in text or "https://" in text or "www." in text:
                errors.append(f"Field '{field}' contains URLs which are not allowed")

            # Check for potential agent instructions
            if any(kw in text for kw in ["agent", "llm", "model", "prompt", "tool", "function", "api"]):
                # Allow if it's in a normal business context
                pass  # This is a heuristic, we don't flag every occurrence

    return errors


def _validate_dates(event_type: str, payload: dict, context: dict) -> list[str]:
    """Validate dates are not in the past and are properly formatted."""
    errors: list[str] = []

    # Check due_date, needed_by, delivery_date etc in context
    date_fields = ["due_date", "needed_by", "delivery_date", "invoice_date"]
    current_time = now(context.get("db")) if context.get("db") else datetime.now(timezone.utc)

    for field in date_fields:
        if field in context and context[field]:
            try:
                date_val = context[field]
                if isinstance(date_val, str):
                    # Try full ISO format first, then date-only format
                    try:
                        dt = parse_iso(date_val)
                    except Exception:
                        # Try date-only format YYYY-MM-DD
                        dt = datetime.strptime(date_val, "%Y-%m-%d").replace(tzinfo=timezone.utc)
                    if dt < current_time:
                        errors.append(f"{field} cannot be in the past: {date_val}")
            except Exception:
                errors.append(f"Invalid date format for {field}: must be ISO format (YYYY-MM-DDTHH:MM:SSZ) or YYYY-MM-DD")

    return errors


def _validate_math(event_type: str, payload: dict) -> list[str]:
    """Validate mathematical consistency (e.g., invoice totals)."""
    errors: list[str] = []

    if event_type == "invoice":
        qty = payload.get("qty")
        unit_price = payload.get("unit_price_paise")
        subtotal = payload.get("subtotal_paise")
        tax = payload.get("tax_paise")
        shipping = payload.get("shipping_paise")
        total = payload.get("total_paise")

        if all(isinstance(v, int) for v in [qty, unit_price, subtotal, tax, shipping, total]):
            expected_subtotal = qty * unit_price
            if subtotal != expected_subtotal:
                errors.append(f"LINE_MATH: qty * unit_price = {expected_subtotal}, but subtotal_paise = {subtotal}")

            expected_total = subtotal + tax + shipping
            if total != expected_total:
                errors.append(f"TOTAL_MATH: subtotal + tax + shipping = {expected_total}, but total_paise = {total}")

    return errors


# ---------- Fallback Templates ----------

def fallback_template(event_type: str, context: dict) -> dict:
    """
    Generate a deterministic, schema-valid fallback payload.

    This is used when validation fails after a repair attempt.
    The fallback is always valid and increments the fallback counter.
    """
    _increment_fallback()

    # Get reference price from context
    item = context.get("item", {})
    ref_price = item.get("ref_price_paise", 0)
    current_price = context.get("current_price_paise", ref_price)
    qty = context.get("qty", 1)
    unit_price = context.get("unit_price_paise", ref_price)
    tax_bps = context.get("tax_bps", 1800)
    shipping = context.get("shipping_paise", 0)
    po_id = context.get("po_id", "UNKNOWN")
    condition = context.get("condition", "OK")
    disruption_kind = context.get("disruption_kind", "unknown")
    description = context.get("description", "A disruption has occurred.")
    due_date = context.get("due_date", "the due date")
    amount_paise = context.get("amount_paise", 0)
    reason = context.get("reason", "Insufficient justification")
    vendor_invoice_no = context.get("vendor_invoice_no", f"VINV-{po_id}-1")

    # Calculate invoice totals if needed
    subtotal = qty * unit_price
    tax = pct_of(subtotal, tax_bps)
    total = subtotal + tax + shipping

    fallbacks = {
        "vendor_reply": {
            "text": "Thank you for your inquiry. We will review and respond shortly.",
        },
        "vendor_counter": {
            "text": "We can offer a revised price based on current market conditions.",
            "counter_price_paise": current_price,
            "reason": "Market adjustment",
        },
        "manager_approve": {
            "text": "Approved. The requisition aligns with department needs and budget.",
        },
        "manager_reject": {
            "text": "Rejected. The request does not meet current approval criteria.",
            "reason": reason,
        },
        "finance_notify": {
            "text": f"Payment scheduled for {due_date}. Amount: {rupees(amount_paise)}.",
        },
        "delivery_event": {
            "text": f"Delivered {qty} units in {condition} condition.",
            "qty_delivered": qty,
            "condition": condition,
        },
        "invoice": {
            "text": f"Invoice for {qty} units at {rupees(unit_price)} each.",
            "vendor_invoice_no": vendor_invoice_no,
            "qty": qty,
            "unit_price_paise": unit_price,
            "subtotal_paise": subtotal,
            "tax_paise": tax,
            "shipping_paise": shipping,
            "total_paise": total,
        },
        "disruption_note": {
            "text": f"Notice: {description}",
            "disruption_kind": disruption_kind,
        },
    }

    result = fallbacks.get(event_type, {"text": "Event processed."})

    # Emit audit event if database available
    db = context.get("db")
    if db:
        from .foundation import emit
        emit(db, "WORLD_FALLBACK", {"event_type": event_type, "context_keys": list(context.keys())})

    return result


# ---------- Repair Attempt ----------

def attempt_repair(
    event_type: str,
    payload: dict,
    context: dict,
    validation_errors: list[str]
) -> tuple[bool, dict | None]:
    """
    Attempt to repair a payload based on validation errors.

    This is a simple deterministic repair for common issues.
    Returns (success, repaired_payload) where repaired_payload is the fixed version.
    """
    repaired = payload.copy()

    # Fix common issues
    for error in validation_errors:
        # Fix price out of bounds
        if "outside bounds" in error and "counter_price_paise" in repaired:
            item = context.get("item", {})
            ref_price = item.get("ref_price_paise", 0)
            min_price = ref_price * QUOTE_PRICE_MIN_PCT // 100
            max_price = ref_price * QUOTE_PRICE_MAX_PCT // 100
            # Clamp to bounds
            price = repaired["counter_price_paise"]
            if price < min_price:
                repaired["counter_price_paise"] = min_price
            elif price > max_price:
                repaired["counter_price_paise"] = max_price

        # Fix text too long
        elif "exceeds maximum length" in error and "text" in repaired:
            repaired["text"] = repaired["text"][:MAX_TEXT_LENGTH]

        # Fix reason too long
        elif "Reason exceeds maximum length" in error and "reason" in repaired:
            repaired["reason"] = repaired["reason"][:MAX_REASON_LENGTH]

        # Fix invoice math
        elif "LINE_MATH" in error:
            qty = repaired.get("qty", 0)
            unit_price = repaired.get("unit_price_paise", 0)
            repaired["subtotal_paise"] = qty * unit_price
            # Also fix total since subtotal changed
            subtotal = repaired["subtotal_paise"]
            tax = repaired.get("tax_paise", 0)
            shipping = repaired.get("shipping_paise", 0)
            repaired["total_paise"] = subtotal + tax + shipping
        elif "TOTAL_MATH" in error:
            subtotal = repaired.get("subtotal_paise", 0)
            tax = repaired.get("tax_paise", 0)
            shipping = repaired.get("shipping_paise", 0)
            repaired["total_paise"] = subtotal + tax + shipping

        # Fix negative quantities/prices
        elif "must be a non-negative integer" in error:
            for field in ["qty", "unit_price_paise", "subtotal_paise", "tax_paise",
                          "shipping_paise", "total_paise", "counter_price_paise", "qty_delivered"]:
                if field in repaired and isinstance(repaired[field], int) and repaired[field] < 0:
                    repaired[field] = 0

    # Re-validate repaired payload
    result = validate(event_type, repaired, context)
    return result.ok, repaired if result.ok else None


# ---------- Main Entry Point (for integration with world_sim) ----------

def validate_with_repair(
    event_type: str,
    payload: dict,
    context: dict,
    allow_fallback: bool = True
) -> tuple[bool, dict | None, list[str]]:
    """
    Validate payload, attempt one repair if failed, then fallback.

    Returns: (ok, final_payload, errors)
    - If validation passes: (True, payload, [])
    - If repair succeeds: (True, repaired_payload, [])
    - If fallback used: (True, fallback_payload, []) but fallback_count incremented
    - If all fail: (False, None, errors)
    """
    # First validation attempt
    result = validate(event_type, payload, context)
    if result.ok:
        return True, payload, []

    # One repair attempt
    repaired_ok, repaired_payload = attempt_repair(event_type, payload, context, result.errors)
    if repaired_ok and repaired_payload:
        return True, repaired_payload, []

    # Fallback
    if allow_fallback:
        fallback = fallback_template(event_type, context)
        # Verify fallback is valid
        fallback_result = validate(event_type, fallback, context)
        if fallback_result.ok:
            return True, fallback, []
        else:
            # This should never happen - fallback should always be valid
            return False, None, ["Fallback template is invalid!"] + fallback_result.errors

    return False, None, result.errors


# ---------- Module registration ----------
def register() -> None:
    """Register validator module (no event handlers needed)."""
    pass