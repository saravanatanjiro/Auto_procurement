"""P2-M1 World Facts Oracle."""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from . import foundation as f, seed
from .foundation import Database, HomingoError, now, now_iso, parse_iso, pct_of
from .seed import stream, SeededStream

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS oracle_facts(
  key TEXT NOT NULL,
  value REAL NOT NULL,
  unit TEXT NOT NULL,
  effective_from TEXT NOT NULL,
  source TEXT NOT NULL,
  PRIMARY KEY(key, effective_from)
);
CREATE INDEX IF NOT EXISTS idx_oracle_facts_key_time ON oracle_facts(key, effective_from);
CREATE TABLE IF NOT EXISTS oracle_disruptions(
  disruption_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  fact_key TEXT NOT NULL,
  old_value REAL,
  new_value REAL,
  effective_from TEXT NOT NULL,
  description TEXT
);
"""

# Default settings for oracle
DEFAULT_SETTINGS: dict[str, Any] = {
    "oracle_fuel_index_mu": 0.0,
    "oracle_fuel_index_sigma": 0.008,  # 0.8% per day
    "oracle_fuel_index_initial": 100.0,
    "oracle_commodity_sigma": 0.003,  # 0.3% per day
    "oracle_weather_transition": json.dumps({
        "CLEAR": {"CLEAR": 0.85, "RAIN": 0.12, "STORM": 0.03},
        "RAIN": {"CLEAR": 0.35, "RAIN": 0.50, "STORM": 0.15},
        "STORM": {"CLEAR": 0.30, "RAIN": 0.45, "STORM": 0.25}
    }),
    "oracle_seasonal_tilt_max": 0.10,
    "oracle_seed_world_days": 365,
}


def init(db: Database) -> None:
    db.script(SCHEMA_SQL)
    for k, v in DEFAULT_SETTINGS.items():
        db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (k, json.dumps(v)))


@dataclass
class Fact:
    key: str
    value: float
    unit: str
    effective_from: str
    source: str


def set_fact(db: Database, key: str, value: float, unit: str, effective_from: str, source: str) -> None:
    """Set a fact (only world side may call this)."""
    db.execute("""
        INSERT OR REPLACE INTO oracle_facts(key, value, unit, effective_from, source)
        VALUES(?,?,?,?,?)
    """, (key, value, unit, effective_from, source))


def get_fact(db: Database, key: str, as_of: str | datetime) -> Fact | None:
    """
    Get the latest fact whose effective_from <= as_of.
    Returns None if no such fact exists.
    Never returns future values.
    """
    if isinstance(as_of, datetime):
        as_of_iso = as_of.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        as_of_iso = as_of

    row = db.one("""
        SELECT key, value, unit, effective_from, source
        FROM oracle_facts
        WHERE key = ? AND effective_from <= ?
        ORDER BY effective_from DESC LIMIT 1
    """, (key, as_of_iso))

    if row:
        return Fact(**row)
    return None


def _generate_fuel_series(db: Database, session_seed: int, days: int) -> None:
    """Generate fuel index series for the next N days."""
    s = stream(session_seed, "oracle.fuel_index")
    mu = f.get_setting(db, "oracle_fuel_index_mu")
    sigma = f.get_setting(db, "oracle_fuel_index_sigma")
    initial = f.get_setting(db, "oracle_fuel_index_initial")

    base_date = now(db).date()
    current = initial

    # Insert initial value
    set_fact(db, "fuel_index", current, "index",
             base_date.isoformat() + "T00:00:00Z", "seed")

    for day in range(1, days):
        z = s.normalvariate(0, 1)
        current = current * math.exp(mu + sigma * z)
        eff_date = base_date + timedelta(days=day)
        set_fact(db, "fuel_index", current, "index",
                 eff_date.isoformat() + "T00:00:00Z", "seed")


def _generate_commodity_series(db: Database, session_seed: int, category: str, days: int) -> None:
    """Generate commodity index series for a category."""
    s = stream(session_seed, f"oracle.commodity.{category}")
    sigma = f.get_setting(db, "oracle_commodity_sigma")
    initial = 100.0

    base_date = now(db).date()
    current = initial

    set_fact(db, f"commodity_index.{category}", current, "index",
             base_date.isoformat() + "T00:00:00Z", "seed")

    for day in range(1, days):
        z = s.normalvariate(0, 1)
        current = current * math.exp(sigma * z)
        eff_date = base_date + timedelta(days=day)
        set_fact(db, f"commodity_index.{category}", current, "index",
                 eff_date.isoformat() + "T00:00:00Z", "seed")


def _generate_weather_series(db: Database, session_seed: int, region: str, days: int) -> None:
    """Generate weather series for a region using Markov chain."""
    s = stream(session_seed, f"oracle.weather.{region}")

    transition = json.loads(f.get_setting(db, "oracle_weather_transition"))
    seasonal_tilt = f.get_setting(db, "oracle_seasonal_tilt_max")

    base_date = now(db).date()
    states = ["CLEAR", "RAIN", "STORM"]

    # Start with CLEAR
    current_state = "CLEAR"
    set_fact(db, f"weather.{region}", 0.0, "state",  # encode CLEAR as 0, RAIN as 1, STORM as 2
             base_date.isoformat() + "T00:00:00Z", "seed")

    for day in range(1, days):
        # Get transition probabilities
        probs = transition[current_state].copy()

        # Apply seasonal tilt (simplified: just adjust CLEAR->RAIN slightly)
        # In a real implementation, this would depend on the season
        if current_state == "CLEAR" and seasonal_tilt > 0:
            # Shift some probability from CLEAR to RAIN
            shift = min(seasonal_tilt, probs["CLEAR"] * 0.5)
            probs["CLEAR"] -= shift
            probs["RAIN"] += shift

        # Sample next state
        r = s.random()
        cum = 0.0
        for state, prob in probs.items():
            cum += prob
            if r <= cum:
                current_state = state
                break

        # Encode state as numeric value
        state_value = {"CLEAR": 0.0, "RAIN": 1.0, "STORM": 2.0}[current_state]
        eff_date = base_date + timedelta(days=day)
        set_fact(db, f"weather.{region}", state_value, "state",
                 eff_date.isoformat() + "T00:00:00Z", "seed")


def _generate_benchmark_prices(db: Database, session_seed: int, days: int) -> None:
    """Generate benchmark prices for catalog items."""
    from . import catalog

    items = catalog.list_items(db)
    for item in items:
        s = stream(session_seed, f"oracle.benchmark.{item['item_id']}")
        sigma = f.get_setting(db, "oracle_commodity_sigma")
        ref_price = item["ref_price_paise"]
        current = float(ref_price)

        base_date = now(db).date()
        set_fact(db, f"benchmark_price.{item['item_id']}", current, "paise",
                 base_date.isoformat() + "T00:00:00Z", "seed")

        for day in range(1, days):
            z = s.normalvariate(0, 1)
            # Small random walk around reference price
            change_pct = sigma * z
            current = ref_price * (1 + change_pct)
            eff_date = base_date + timedelta(days=day)
            set_fact(db, f"benchmark_price.{item['item_id']}", current, "paise",
                     eff_date.isoformat() + "T00:00:00Z", "seed")


def seed_world(db: Database, session_seed: int, days: int = None) -> None:
    """
    Create the session's series for the next N simulated days.
    Generates fuel index, commodity indices, weather, and benchmark prices.
    """
    if days is None:
        days = f.get_setting(db, "oracle_seed_world_days")

    # Get regions from catalog or use defaults
    regions = ["NORTH", "SOUTH", "EAST", "WEST", "CENTRAL"]

    # Generate series
    _generate_fuel_series(db, session_seed, days)

    # Commodity categories
    categories = ["STEEL", "PLASTICS", "ELECTRONICS", "CHEMICALS", "TEXTILES"]
    for cat in categories:
        _generate_commodity_series(db, session_seed, cat, days)

    for region in regions:
        _generate_weather_series(db, session_seed, region, days)

    _generate_benchmark_prices(db, session_seed, days)


def apply_disruption(db: Database, disruption_id: str, kind: str,
                     fact_key: str, new_value: float, effective_from: str,
                     description: str = "") -> None:
    """
    Apply a disruption: write the fact change and a disruption row.
    """
    with db.tx():
        # Get old value
        old_fact = get_fact(db, fact_key, effective_from)
        old_value = old_fact.value if old_fact else None

        # Set new fact
        unit = old_fact.unit if old_fact else ""
        source = "disruption"
        set_fact(db, fact_key, new_value, unit, effective_from, source)

        # Record disruption
        db.execute("""
            INSERT INTO oracle_disruptions(disruption_id, kind, fact_key, old_value, new_value, effective_from, description)
            VALUES(?,?,?,?,?,?,?)
        """, (disruption_id, kind, fact_key, old_value, new_value, effective_from, description))


def get_fuel_index(db: Database, as_of: str | datetime) -> float | None:
    """Convenience: get fuel index value."""
    fact = get_fact(db, "fuel_index", as_of)
    return fact.value if fact else None


def get_commodity_index(db: Database, category: str, as_of: str | datetime) -> float | None:
    """Convenience: get commodity index value."""
    fact = get_fact(db, f"commodity_index.{category}", as_of)
    return fact.value if fact else None


def get_weather(db: Database, region: str, as_of: str | datetime) -> str | None:
    """Convenience: get weather state as string."""
    fact = get_fact(db, f"weather.{region}", as_of)
    if not fact:
        return None
    states = {0.0: "CLEAR", 1.0: "RAIN", 2.0: "STORM"}
    return states.get(fact.value, "UNKNOWN")


def get_benchmark_price(db: Database, item_id: str, as_of: str | datetime) -> float | None:
    """Convenience: get benchmark price for an item."""
    fact = get_fact(db, f"benchmark_price.{item_id}", as_of)
    return fact.value if fact else None


def calculate_index_change(db: Database, key: str, from_date: str | datetime, to_date: str | datetime) -> float:
    """
    Calculate percentage change in an index between two dates.
    Returns change in basis points (e.g., 400 = 4%).
    """
    from_fact = get_fact(db, key, from_date)
    to_fact = get_fact(db, key, to_date)

    if not from_fact or not to_fact or from_fact.value == 0:
        return 0.0

    change = (to_fact.value - from_fact.value) / from_fact.value
    return change * 10000  # basis points


def register() -> None:
    """Register the seed_world function for world initialization."""
    pass