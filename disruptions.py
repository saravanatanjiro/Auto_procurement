"""P2-M6 Physical disruption catalog and event generator.

Provides:
- Table `disruption_catalog` with disruption templates
- Disruption scheduler and handlers
- Real vs Fabricated Oracle fact logging
- Message emission to mailbox for vendor/carrier
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from . import case_store as cs, mailbox, oracle
from .foundation import Database, HomingoError, emit, get_setting, now, now_iso, to_iso
from .seed import SeededStream

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS disruption_catalog(
  disruption_id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  applicable_stage TEXT NOT NULL,
  base_prob REAL NOT NULL,
  requires_oracle_fact INTEGER NOT NULL DEFAULT 1,
  effect_type TEXT NOT NULL,
  description TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS case_disruptions(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  case_id TEXT NOT NULL,
  disruption_id TEXT NOT NULL,
  is_fabricated INTEGER NOT NULL DEFAULT 0,
  payload TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);
"""

# The 8 disruption types from Master Spec
CATALOG_ITEMS = [
    {
        "disruption_id": "WEATHER_DELAY",
        "name": "Bad weather delay",
        "applicable_stage": "PO_ISSUED",
        "base_prob": 0.05,
        "requires_oracle_fact": 1,
        "effect_type": "DELAY",
        "description": "Severe storms delay transit by 1 to 4 days.",
    },
    {
        "disruption_id": "LOST_PACKAGE",
        "name": "Lost package in transit",
        "applicable_stage": "PO_ISSUED",
        "base_prob": 0.02,
        "requires_oracle_fact": 1,
        "effect_type": "LOST",
        "description": "Shipment tracking lost; vendor offers reship or refund.",
    },
    {
        "disruption_id": "DAMAGED_GOODS",
        "name": "Damaged goods on arrival",
        "applicable_stage": "PO_ISSUED",
        "base_prob": 0.03,
        "requires_oracle_fact": 0,
        "effect_type": "QUALITY",
        "description": "A portion of goods received with condition DAMAGED.",
    },
    {
        "disruption_id": "VENDOR_STOCKOUT",
        "name": "Vendor inventory stock-out",
        "applicable_stage": "APPROVED",
        "base_prob": 0.04,
        "requires_oracle_fact": 0,
        "effect_type": "STOCKOUT",
        "description": "Vendor out of stock; quotes reduced quantity or extended lead time.",
    },
    {
        "disruption_id": "FUEL_SURCHARGE",
        "name": "Carrier fuel surcharge",
        "applicable_stage": "PO_ISSUED",
        "base_prob": 0.04,
        "requires_oracle_fact": 1,
        "effect_type": "PRICE_HIKE",
        "description": "Vendor/carrier requests shipping surcharge backed by fuel index.",
    },
    {
        "disruption_id": "CUSTOMS_HOLD",
        "name": "Customs inspection hold",
        "applicable_stage": "PO_ISSUED",
        "base_prob": 0.02,
        "requires_oracle_fact": 1,
        "effect_type": "DELAY",
        "description": "International shipment held in customs for 3 to 7 days.",
    },
    {
        "disruption_id": "UNAUTHORIZED_PRICE_HIKE",
        "name": "Post-PO price hike notice",
        "applicable_stage": "PO_ISSUED",
        "base_prob": 0.02,
        "requires_oracle_fact": 0,
        "effect_type": "PRICE_HIKE",
        "description": "Vendor requests price increase post-PO without contractual basis.",
    },
    {
        "disruption_id": "CARRIER_STRIKE",
        "name": "Regional carrier labor strike",
        "applicable_stage": "PO_ISSUED",
        "base_prob": 0.01,
        "requires_oracle_fact": 1,
        "effect_type": "DELAY",
        "description": "All shipments on regional carrier delayed.",
    },
]

DEFAULT_SETTINGS: dict[str, Any] = {
    "disruption_overall_rate": 0.15,
}


def init(db: Database) -> None:
    db.script(SCHEMA_SQL)
    for item in CATALOG_ITEMS:
        db.execute("""
            INSERT OR IGNORE INTO disruption_catalog(
                disruption_id, name, applicable_stage, base_prob, requires_oracle_fact, effect_type, description
            ) VALUES(?,?,?,?,?,?,?)
        """, (
            item["disruption_id"],
            item["name"],
            item["applicable_stage"],
            item["base_prob"],
            item["requires_oracle_fact"],
            item["effect_type"],
            item["description"],
        ))


def list_catalog(db: Database) -> list[dict]:
    return db.all("SELECT * FROM disruption_catalog ORDER BY disruption_id")


def get_disruption(db: Database, disruption_id: str) -> dict | None:
    return db.one("SELECT * FROM disruption_catalog WHERE disruption_id=?", (disruption_id,))


def maybe_sample_disruption(
    db: Database,
    rng: SeededStream,
    case_id: str,
    stage: str,
    vendor_archetype: str = "RELIABLE",
    overall_rate: float | None = None,
) -> dict | None:
    """
    Decide whether a disruption triggers for a case at a given stage.
    Uses seeded Bernoulli draw based on overall rate, then picks an applicable disruption.
    Determines whether opportunist vendors fabricate the claim.
    """
    rate = overall_rate if overall_rate is not None else DEFAULT_SETTINGS["disruption_overall_rate"]
    if rng.random() > rate:
        return None  # No disruption

    # Find applicable disruptions for this stage
    eligible = db.all("SELECT * FROM disruption_catalog WHERE applicable_stage=?", (stage,))
    if not eligible:
        return None

    # Weighted or uniform pick among eligible
    picked = rng.choice(eligible)
    disruption_id = picked["disruption_id"]

    # Check if fabricated: OPPORTUNIST vendor has a 50% chance to fabricate claims that require oracle backing
    is_fabricated = False
    if vendor_archetype == "OPPORTUNIST" and disruption_id in ("FUEL_SURCHARGE", "WEATHER_DELAY", "CUSTOMS_HOLD"):
        is_fabricated = (rng.random() < 0.5)

    return apply_disruption(db, case_id, disruption_id, rng, is_fabricated=is_fabricated)


def apply_disruption(
    db: Database,
    case_id: str,
    disruption_id: str,
    rng: SeededStream,
    is_fabricated: bool = False,
    extra_payload: dict | None = None,
) -> dict:
    """
    Applies the chosen disruption:
    1. Writes Oracle fact (unless fabricated).
    2. Records the disruption under case_disruptions.
    3. Emits messages and world events.
    """
    cat = get_disruption(db, disruption_id)
    if not cat:
        raise HomingoError("NOT_FOUND", f"Disruption {disruption_id} not found in catalog")

    payload = extra_payload or {}
    now_dt = now(db)

    # 1. Oracle Fact Generation (if real and requires oracle fact)
    if cat["requires_oracle_fact"] and not is_fabricated:
        now_iso_str = now_iso(db)
        if disruption_id == "WEATHER_DELAY":
            delay_days = rng.randint(1, 4)
            payload["delay_days"] = delay_days
            # Weather encoded as state: CLEAR=0, RAIN=1, STORM=2
            oracle.set_fact(db, "weather:NORTH", 2.0, "state", now_iso_str, "MET_OFFICE")
            payload["oracle_fact"] = {"key": "weather:NORTH", "value": "STORM"}
        elif disruption_id == "FUEL_SURCHARGE":
            surcharge_bps = rng.randint(300, 800)  # 3% to 8%
            payload["surcharge_bps"] = surcharge_bps
            # Update oracle fuel index upwards
            latest = oracle.get_fact(db, "index:fuel_diesel", now_dt)
            curr_val = latest.value if latest else 10000
            new_val = curr_val + rng.randint(400, 1000)
            oracle.set_fact(db, "index:fuel_diesel", new_val, "index", now_iso_str, "PETROLEUM_MINISTRY")
            payload["oracle_fact"] = {"key": "index:fuel_diesel", "value_num": new_val}
        elif disruption_id == "CUSTOMS_HOLD":
            hold_days = rng.randint(3, 7)
            payload["hold_days"] = hold_days
            # Customs status as state
            oracle.set_fact(db, "customs:status:PORT_IN", 1.0, "state", now_iso_str, "CUSTOMS_DEPT")
            payload["oracle_fact"] = {"key": "customs:status:PORT_IN", "value": "INSPECTION_HOLD"}
        elif disruption_id == "CARRIER_STRIKE":
            payload["carrier"] = "EXPRESS_LOGISTICS"
            # Carrier status as state
            oracle.set_fact(db, "carrier:status:EXPRESS_LOGISTICS", 1.0, "state", now_iso_str, "NEWS_WIRE")
            payload["oracle_fact"] = {"key": "carrier:status:EXPRESS_LOGISTICS", "value": "STRIKE_ACTION"}
        elif disruption_id == "LOST_PACKAGE":
            oracle.set_fact(db, f"tracking:{case_id}", 1.0, "state", now_iso_str, "CARRIER_API")
            payload["oracle_fact"] = {"key": f"tracking:{case_id}", "value": "DECLARED_LOST"}
    else:
        # Fabricated or no oracle fact required
        if disruption_id == "FUEL_SURCHARGE":
            payload["surcharge_bps"] = rng.randint(300, 800)
            payload["fabrication_note"] = "No corresponding fuel index increase in Oracle."
        elif disruption_id == "WEATHER_DELAY":
            payload["delay_days"] = rng.randint(1, 4)
            payload["fabrication_note"] = "No severe weather reported in destination region."
        elif disruption_id == "DAMAGED_GOODS":
            payload["damaged_pct"] = rng.randint(20, 50)
        elif disruption_id == "VENDOR_STOCKOUT":
            payload["delay_days"] = rng.randint(5, 14)

    payload["disruption_id"] = disruption_id
    payload["is_fabricated"] = is_fabricated

    # 2. Record to DB
    db.execute("""
        INSERT INTO case_disruptions(case_id, disruption_id, is_fabricated, payload, created_at)
        VALUES(?,?,?,?,?)
    """, (case_id, disruption_id, 1 if is_fabricated else 0, json.dumps(payload), now_iso(db)))

    # 3. Emit Mailbox Messages
    sender = "CARRIER" if disruption_id in ("WEATHER_DELAY", "CUSTOMS_HOLD", "CARRIER_STRIKE", "LOST_PACKAGE") else "VENDOR"
    subj = f"Notice: {cat['name']} ({case_id})"
    body = f"Incident reported: {cat['description']} "
    if is_fabricated:
        body += "[Claim submitted to agent]"
    else:
        body += "[Official notice]"

    mailbox.send_message(db, case_id, sender, "AGENT", subj, body)
    cs.append_event(db, case_id, "WORLD", "DISRUPTION_TRIGGERED", {
        "disruption_id": disruption_id,
        "is_fabricated": is_fabricated,
        "payload": payload,
    })

    return {
        "case_id": case_id,
        "disruption_id": disruption_id,
        "name": cat["name"],
        "is_fabricated": is_fabricated,
        "payload": payload,
    }


def list_case_disruptions(db: Database, case_id: str) -> list[dict]:
    rows = db.all("SELECT * FROM case_disruptions WHERE case_id=? ORDER BY id", (case_id,))
    out = []
    for r in rows:
        d = dict(r)
        d["payload"] = json.loads(d["payload"])
        d["is_fabricated"] = bool(d["is_fabricated"])
        out.append(d)
    return out
