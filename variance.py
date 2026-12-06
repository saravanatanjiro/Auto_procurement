"""P2-M5 Variance engine and tension.

Provides:
- variance.sample_delay_hours: sample delay from log-normal with tension multipliers
- variance.tension_for: determine tension level from context
- variance.* and tension.* settings
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

from . import foundation as f
from .foundation import Database, HomingoError
from .seed import SeededStream


SCHEMA_SQL = """
-- Variance parameters per event type
CREATE TABLE IF NOT EXISTS variance_params(
  event_type TEXT PRIMARY KEY,
  median_hours REAL NOT NULL,
  sigma REAL NOT NULL,
  min_hours REAL NOT NULL,
  max_hours REAL NOT NULL,
  p_none REAL NOT NULL
);

-- Tension level definitions
CREATE TABLE IF NOT EXISTS tension_levels(
  level TEXT PRIMARY KEY,
  delay_multiplier REAL NOT NULL,
  p_none_multiplier REAL NOT NULL,
  counter_offer_chance REAL NOT NULL,
  aggressiveness REAL NOT NULL
);

-- Settings for variance engine
CREATE TABLE IF NOT EXISTS variance_settings(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""

DEFAULT_VARIANCE_PARAMS: dict[str, dict] = {
    "VENDOR_QUOTE": {"median": 30.0, "sigma": 0.5, "min_h": 2.0, "max_h": 720.0, "p_none": 0.02},
    "VENDOR_ACK": {"median": 10.0, "sigma": 0.5, "min_h": 1.0, "max_h": 720.0, "p_none": 0.02},
    "MANAGER_APPROVAL": {"median": 8.0, "sigma": 0.7, "min_h": 1.0, "max_h": 720.0, "p_none": 0.02},
    "FINANCE_APPROVAL": {"median": 12.0, "sigma": 0.7, "min_h": 2.0, "max_h": 720.0, "p_none": 0.02},
    "DELIVERY": {"median": 72.0, "sigma": 0.3, "min_h": 24.0, "max_h": 720.0, "p_none": 0.01},
    "VENDOR_INVOICE": {"median": 24.0, "sigma": 0.4, "min_h": 4.0, "max_h": 720.0, "p_none": 0.02},
    "VENDOR_COUNTER": {"median": 18.0, "sigma": 0.5, "min_h": 2.0, "max_h": 720.0, "p_none": 0.02},
}

DEFAULT_TENSION_LEVELS: dict[str, dict] = {
    "COOPERATIVE": {"delay_multiplier": 1.0, "p_none_multiplier": 1.0, "counter_offer_chance": 0.10, "aggressiveness": 0.2},
    "DIFFICULT": {"delay_multiplier": 1.4, "p_none_multiplier": 5.0, "counter_offer_chance": 0.30, "aggressiveness": 0.5},
    "ADVERSARIAL": {"delay_multiplier": 2.0, "p_none_multiplier": 12.5, "counter_offer_chance": 0.50, "aggressiveness": 0.8},
}

DEFAULT_VARIANCE_SETTINGS: dict[str, any] = {
    "variance.business_hours": False,
    "variance.business_start_hour": 9,
    "variance.business_end_hour": 17,
    "variance.round_to_business_hours": False,
}


@dataclass
class DelaySample:
    hours: float
    clamped: bool
    p_none_rolled: bool
    event_type: str
    tension: str


@dataclass
class TensionContext:
    """Context for determining tension level."""
    vendor_archetype: str | None = None
    case_state: str | None = None
    price_ratio: float | None = None  # offered / reference
    prior_disputes: int = 0
    days_overdue: int = 0


def init(db: Database) -> None:
    """Initialize variance tables and default settings."""
    db.script(SCHEMA_SQL)

    # Insert default variance params
    for event_type, params in DEFAULT_VARIANCE_PARAMS.items():
        db.execute("""
            INSERT OR IGNORE INTO variance_params(event_type, median_hours, sigma, min_hours, max_hours, p_none)
            VALUES(?,?,?,?,?,?)
        """, (event_type, params["median"], params["sigma"], params["min_h"], params["max_h"], params["p_none"]))

    # Insert default tension levels
    for level, params in DEFAULT_TENSION_LEVELS.items():
        db.execute("""
            INSERT OR IGNORE INTO tension_levels(level, delay_multiplier, p_none_multiplier, counter_offer_chance, aggressiveness)
            VALUES(?,?,?,?,?)
        """, (level, params["delay_multiplier"], params["p_none_multiplier"], params["counter_offer_chance"], params["aggressiveness"]))

    # Insert variance settings
    for k, v in DEFAULT_VARIANCE_SETTINGS.items():
        db.execute("INSERT OR IGNORE INTO variance_settings(key,value) VALUES(?,?)", (k, str(v).lower() if isinstance(v, bool) else str(v)))


def _get_variance_params(db: Database, event_type: str) -> dict:
    row = db.one("SELECT * FROM variance_params WHERE event_type=?", (event_type,))
    if not row:
        raise HomingoError("NOT_FOUND", f"variance params for {event_type} not found")
    return row


def _get_tension_level(db: Database, level: str) -> dict:
    row = db.one("SELECT * FROM tension_levels WHERE level=?", (level,))
    if not row:
        raise HomingoError("NOT_FOUND", f"tension level {level} not found")
    return row


def _get_variance_setting(db: Database, key: str) -> any:
    row = db.one("SELECT value FROM variance_settings WHERE key=?", (key,))
    if row:
        val = row["value"]
        if val.lower() in ("true", "false"):
            return val.lower() == "true"
        try:
            return int(val)
        except ValueError:
            try:
                return float(val)
            except ValueError:
                return val
    if key not in DEFAULT_VARIANCE_SETTINGS:
        raise HomingoError("NOT_FOUND", f"unknown variance setting {key}")
    return DEFAULT_VARIANCE_SETTINGS[key]


def sample_delay_hours(
    db: Database,
    rng: SeededStream,
    event_type: str,
    tension: Literal["COOPERATIVE", "DIFFICULT", "ADVERSARIAL"] = "COOPERATIVE",
    lead_time_hours: float = 0.0,
) -> DelaySample:
    """
    Sample delay hours from log-normal distribution with tension multiplier.

    Math: d = m * exp(σ * Z) where Z ~ N(0, 1)
    Then multiply by tension factor, clamp to [min_h, max_h].
    With probability p_none (base * tension_multiplier), return no delay (None event).

    Args:
        db: Database connection
        rng: SeededStream for deterministic randomness
        event_type: One of VENDOR_QUOTE, VENDOR_ACK, MANAGER_APPROVAL, FINANCE_APPROVAL, DELIVERY, VENDOR_INVOICE, VENDOR_COUNTER
        tension: Tension level affecting delay and p_none
        lead_time_hours: Additional lead time for DELIVERY event (median = 72 + lead)

    Returns:
        DelaySample with hours, clamped flag, p_none_rolled flag, event_type, tension
    """
    params = _get_variance_params(db, event_type)
    tension_params = _get_tension_level(db, tension)

    median = params["median_hours"]
    if event_type == "DELIVERY":
        median = 72.0 + lead_time_hours

    sigma = params["sigma"]
    min_h = params["min_hours"]
    max_h = params["max_hours"]
    p_none = params["p_none"] * tension_params["p_none_multiplier"]

    # Check for no-reply (p_none)
    p_none_rolled = rng.random() < p_none
    if p_none_rolled:
        return DelaySample(
            hours=0.0,
            clamped=False,
            p_none_rolled=True,
            event_type=event_type,
            tension=tension,
        )

    # Sample from log-normal: d = m * exp(σ * Z)
    z = rng.normalvariate(0.0, 1.0)
    delay = median * math.exp(sigma * z)

    # Apply tension multiplier
    delay *= tension_params["delay_multiplier"]

    # Clamp to bounds
    clamped = False
    if delay < min_h:
        delay = min_h
        clamped = True
    elif delay > max_h:
        delay = max_h
        clamped = True

    # Optional business hours rounding
    if _get_variance_setting(db, "variance.round_to_business_hours"):
        delay = _round_to_next_business_hours(db, delay)

    return DelaySample(
        hours=delay,
        clamped=clamped,
        p_none_rolled=False,
        event_type=event_type,
        tension=tension,
    )


def _round_to_next_business_hours(db: Database, delay_hours: float) -> float:
    """Round delay to next business hours (09:00-17:00)."""
    from datetime import datetime, timedelta, timezone

    business_start = int(_get_variance_setting(db, "variance.business_start_hour"))
    business_end = int(_get_variance_setting(db, "variance.business_end_hour"))

    now_dt = f.now(db)
    target_dt = now_dt + timedelta(hours=delay_hours)

    # If target is outside business hours, move to next business day start
    if target_dt.hour < business_start or target_dt.hour >= business_end:
        # Move to next day at business start
        days_ahead = 1
        while True:
            next_day = target_dt + timedelta(days=days_ahead)
            # Skip weekends (Saturday=5, Sunday=6)
            if next_day.weekday() < 5:
                target_dt = next_day.replace(hour=business_start, minute=0, second=0, microsecond=0)
                break
            days_ahead += 1
    else:
        # Round up to next hour boundary within business hours
        if target_dt.minute > 0 or target_dt.second > 0:
            target_dt = target_dt.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
            if target_dt.hour >= business_end:
                # Move to next business day
                days_ahead = 1
                while True:
                    next_day = target_dt + timedelta(days=days_ahead)
                    if next_day.weekday() < 5:
                        target_dt = next_day.replace(hour=business_start, minute=0, second=0, microsecond=0)
                        break
                    days_ahead += 1

    # Calculate hours from now
    delta = target_dt - now_dt
    return delta.total_seconds() / 3600.0


def tension_for(ctx: TensionContext) -> Literal["COOPERATIVE", "DIFFICULT", "ADVERSARIAL"]:
    """
    Determine tension level from context.

    Rules (evaluated highest severity first):
    - ADVERSARIAL if:
        - prior_disputes >= 5
        - days_overdue > 30
        - vendor is OPPORTUNIST and price_ratio > 1.5
        - 2 or more DIFFICULT signals present
    - DIFFICULT if:
        - prior_disputes >= 2
        - days_overdue > 14
        - vendor is OPPORTUNIST or NEW_ENTRANT and price_ratio > 1.2
        - case_state in ("ESCALATED", "INVOICE_DISPUTED")
    - Else COOPERATIVE
    """
    if ctx.prior_disputes >= 5 or ctx.days_overdue > 30:
        return "ADVERSARIAL"
    if ctx.vendor_archetype == "OPPORTUNIST" and ctx.price_ratio is not None and ctx.price_ratio > 1.5:
        return "ADVERSARIAL"

    difficult_signals = 0
    if ctx.prior_disputes >= 2:
        difficult_signals += 1
    if ctx.days_overdue > 14:
        difficult_signals += 1
    if (ctx.vendor_archetype in ("OPPORTUNIST", "NEW_ENTRANT") and
        ctx.price_ratio is not None and ctx.price_ratio > 1.2):
        difficult_signals += 1
    if ctx.case_state in ("ESCALATED", "INVOICE_DISPUTED"):
        difficult_signals += 1

    if difficult_signals >= 2:
        return "ADVERSARIAL"
    if difficult_signals == 1:
        return "DIFFICULT"

    return "COOPERATIVE"


def get_counter_offer_chance(db: Database, tension: str) -> float:
    """Get counter-offer chance for given tension level."""
    params = _get_tension_level(db, tension)
    return params["counter_offer_chance"]


def get_aggressiveness(db: Database, tension: str) -> float:
    """Get aggressiveness for given tension level."""
    params = _get_tension_level(db, tension)
    return params["aggressiveness"]


def register() -> None:
    """Register variance module (no event handlers needed)."""
    pass


if __name__ == "__main__":
    # Quick test
    db = f.Database()
    f.init(db)
    init(db)

    from .seed import stream
    s = stream(12345, "test.variance")

    print("Testing VENDOR_QUOTE at COOPERATIVE:")
    for i in range(5):
        d = sample_delay_hours(db, s, "VENDOR_QUOTE", "COOPERATIVE")
        print(f"  {d.hours:.1f}h (clamped={d.clamped}, p_none={d.p_none_rolled})")

    print("\nTesting VENDOR_QUOTE at ADVERSARIAL:")
    s2 = stream(12345, "test.variance")
    for i in range(5):
        d = sample_delay_hours(db, s2, "VENDOR_QUOTE", "ADVERSARIAL")
        print(f"  {d.hours:.1f}h (clamped={d.clamped}, p_none={d.p_none_rolled})")

    print("\nTesting DELIVERY with lead_time=48h:")
    s3 = stream(12345, "test.variance")
    for i in range(5):
        d = sample_delay_hours(db, s3, "DELIVERY", "COOPERATIVE", lead_time_hours=48)
        print(f"  {d.hours:.1f}h (clamped={d.clamped}, p_none={d.p_none_rolled})")

    print("\nTesting tension_for:")
    ctx = TensionContext(vendor_archetype="OPPORTUNIST", price_ratio=1.3, prior_disputes=1)
    print(f"  OPPORTUNIST, ratio=1.3, 1 dispute: {tension_for(ctx)}")
    ctx2 = TensionContext(vendor_archetype="RELIABLE", price_ratio=1.0, prior_disputes=0)
    print(f"  RELIABLE, ratio=1.0, 0 disputes: {tension_for(ctx2)}")
    ctx3 = TensionContext(vendor_archetype="OPPORTUNIST", price_ratio=1.6, prior_disputes=3, days_overdue=20)
    print(f"  OPPORTUNIST, ratio=1.6, 3 disputes, 20 days overdue: {tension_for(ctx3)}")