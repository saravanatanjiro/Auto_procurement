"""P2-M3 Vendor generator: a fresh, believable vendor pool with hidden personalities.

Fog of war: `vendor_traits` holds the hidden trait values. Nothing in the agent-facing
tool surface ever reads it. The agent sees only `vendor_history`, which holds noisy
observed statistics that correlate with (but do not reveal) the traits.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from pydantic import BaseModel

from . import foundation as f, seed
from .foundation import Database, HomingoError
from .seed import stream, SeededStream
from .tool_gate import Tool, register_tool

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS vendor_traits(
  vendor_id TEXT PRIMARY KEY,
  price INTEGER NOT NULL,
  reliability INTEGER NOT NULL,
  responsiveness INTEGER NOT NULL,
  honesty INTEGER NOT NULL,
  flexibility INTEGER NOT NULL,
  quality INTEGER NOT NULL,
  archetype TEXT NOT NULL,
  price_factor_bps INTEGER NOT NULL,
  name TEXT NOT NULL,
  blurb TEXT NOT NULL,
  comm_style TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS vendor_history(
  vendor_id TEXT PRIMARY KEY,
  order_count INTEGER NOT NULL,
  ontime_count INTEGER NOT NULL,
  ontime_rate REAL NOT NULL,
  price_position REAL NOT NULL,
  review_snippets TEXT NOT NULL
);
"""

# Trait order is fixed so the virtue budget and sampling are deterministic.
TRAIT_KEYS = ("price", "reliability", "responsiveness", "honesty", "flexibility", "quality")

VIRTUE_BUDGET = 4.2
TRAIT_SCALE = 1000  # traits stored as integers in [0, 1000]

ARCHETYPE_PROBS = {
    "BUDGET": 0.25,
    "PREMIUM": 0.15,
    "RELIABLE": 0.25,
    "OPPORTUNIST": 0.10,
    "SLOW_BUT_CHEAP": 0.15,
    "NEW_ENTRANT": 0.10,
}

DEFAULT_SETTINGS = {
    "vendor_gen_per_category": 3,
    "vendor_gen_lambda": 12.0,
    "vendor_gen_new_entrant_lambda": 2.0,
    "vendor_gen_price_noise_sigma": 0.1,
    "vendor_gen_archetype_probs": ARCHETYPE_PROBS,
}

DEFAULT_NAME_PARTS_A = ["Orbit", "Byte", "Nimbus", "Paper", "Desk", "Urban", "Vertex",
                        "Cobalt", "Silver", "North", "Delta", "Pioneer"]
DEFAULT_NAME_PARTS_B = ["Tech", "Bazaar", "Systems", "Trail", "Craft", "Nest", "Works",
                        "Supply", "Traders", "Industries", "Partners", "Co."]
DEFAULT_BLURBS = {
    "BUDGET": "Low prices, limited stock, best for cost-sensitive bulk buys.",
    "PREMIUM": "Top-tier quality and service at a premium price.",
    "RELIABLE": "Steady, dependable delivery with balanced pricing.",
    "OPPORTUNIST": "Aggressive quotes; verify claims carefully.",
    "SLOW_BUT_CHEAP": "Cheap and cheerful, but lead times run long.",
    "NEW_ENTRANT": "New vendor, little track record yet.",
}


def init(db: Database) -> None:
    db.script(SCHEMA_SQL)
    for k, v in DEFAULT_SETTINGS.items():
        db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)",
                   (k, json.dumps(v)))


# ---------- pure math ----------
def _draw_traits(s: SeededStream) -> dict[str, float]:
    """Six Beta(2,2) draws on [0, 1]."""
    return {k: s.beta(2.0, 2.0) for k in TRAIT_KEYS}


def _apply_virtue_budget(traits: dict[str, float]) -> dict[str, float]:
    """If the sum exceeds VIRTUE_BUDGET, scale down the highest traits proportionally."""
    total = sum(traits.values())
    if total <= VIRTUE_BUDGET:
        return dict(traits)
    # Work on copies so the caller's dict is untouched.
    out = dict(traits)
    excess = total - VIRTUE_BUDGET
    # Repeatedly trim the current highest trait until the excess is absorbed.
    while excess > 1e-12:
        top = max(out, key=lambda k: out[k])
        if out[top] <= 1e-12:
            break
        take = min(out[top], excess)
        out[top] -= take
        excess -= take
    return out


def _archetype_for(traits: dict[str, float], s: SeededStream,
                   probs: dict[str, float]) -> str:
    """Pick an archetype by threshold with the given sampling probabilities."""
    r = s.random()
    cum = 0.0
    for name in ("BUDGET", "PREMIUM", "RELIABLE", "OPPORTUNIST", "SLOW_BUT_CHEAP", "NEW_ENTRANT"):
        cum += probs.get(name, 0.0)
        if r <= cum:
            return name
    return "RELIABLE"


def price_factor_bps(price_trait: float) -> int:
    """10000 + round((0.5 - price_trait) * 2 * 1500): +/-15% at the extremes."""
    return 10000 + round((0.5 - price_trait) * 2 * 1500)


def _identity(s: SeededStream, archetype: str) -> tuple[str, str, str]:
    """Deterministic fallback identity text from a template list."""
    a = s.choice(DEFAULT_NAME_PARTS_A)
    b = s.choice(DEFAULT_NAME_PARTS_B)
    name = f"{a} {b}"
    blurb = DEFAULT_BLURBS[archetype]
    comm_style = {
        "BUDGET": "terse, price-first",
        "PREMIUM": "formal, detailed",
        "RELIABLE": "friendly, factual",
        "OPPORTUNIST": "pushy, urgent",
        "SLOW_BUT_CHEAP": "relaxed, apologetic about lead times",
        "NEW_ENTRANT": "eager, over-explaining",
    }.get(archetype, "neutral")
    return name, blurb, comm_style


def _observed_history(s: SeededStream, archetype: str, traits: dict[str, float],
                      settings: dict) -> dict:
    """Noisy observed stats that correlate with traits but never expose them."""
    lam = (settings["vendor_gen_new_entrant_lambda"] if archetype == "NEW_ENTRANT"
           else settings["vendor_gen_lambda"])
    n = s.poisson(lam)
    reliability = traits["reliability"]
    k = s.binomial(n, reliability)
    ontime_rate = (k / n) if n > 0 else 0.0
    sigma = settings["vendor_gen_price_noise_sigma"]
    price_position = traits["price"] + s.normalvariate(0.0, sigma)
    price_position = max(0.0, min(1.0, price_position))
    snippets = _review_snippets(s, archetype, traits)
    return {
        "order_count": n,
        "ontime_count": k,
        "ontime_rate": round(ontime_rate, 4),
        "price_position": round(price_position, 4),
        "review_snippets": snippets,
    }


def _review_snippets(s: SeededStream, archetype: str, traits: dict[str, float]) -> list[str]:
    """A couple of short, noisy review strings (observed, never trait values)."""
    pool = {
        "BUDGET": ["Cheap and cheerful.", "Prices beat the rest."],
        "PREMIUM": ["Faultless quality.", "Costs a bit more but worth it."],
        "RELIABLE": ["Always on time.", "No surprises."],
        "OPPORTUNIST": ["Watch the fine print.", "Quote changed after PO."],
        "SLOW_BUT_CHEAP": ["Long wait, low price.", "Patience required."],
        "NEW_ENTRANT": ["New on the scene.", "No history to go on."],
    }[archetype]
    n = 1 + (1 if s.random() < 0.5 else 0)
    return s.choices(pool, k=n)


def _generate_vendor(db: Database, s: SeededStream, vendor_id: str, settings: dict) -> None:
    traits = _apply_virtue_budget(_draw_traits(s))
    archetype = _archetype_for(traits, s, settings["vendor_gen_archetype_probs"])
    pf = price_factor_bps(traits["price"])
    name, blurb, comm_style = _identity(s, archetype)

    db.execute("""
        INSERT INTO vendor_traits(vendor_id, price, reliability, responsiveness, honesty,
                                  flexibility, quality, archetype, price_factor_bps, name, blurb, comm_style)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
    """, (
        vendor_id,
        round(traits["price"] * TRAIT_SCALE),
        round(traits["reliability"] * TRAIT_SCALE),
        round(traits["responsiveness"] * TRAIT_SCALE),
        round(traits["honesty"] * TRAIT_SCALE),
        round(traits["flexibility"] * TRAIT_SCALE),
        round(traits["quality"] * TRAIT_SCALE),
        archetype,
        pf,
        name,
        blurb,
        comm_style,
    ))

    hist = _observed_history(s, archetype, traits, settings)
    db.execute("""
        INSERT INTO vendor_history(vendor_id, order_count, ontime_count, ontime_rate,
                                   price_position, review_snippets)
        VALUES(?,?,?,?,?,?)
    """, (
        vendor_id,
        hist["order_count"],
        hist["ontime_count"],
        hist["ontime_rate"],
        hist["price_position"],
        json.dumps(hist["review_snippets"]),
    ))


def _catalog_categories(db: Database) -> list[str]:
    rows = db.all("SELECT DISTINCT category FROM catalog_items ORDER BY category")
    return [r["category"] for r in rows]


def _category_of_item(db: Database, item_id: str) -> str:
    row = db.one("SELECT category FROM catalog_items WHERE item_id=?", (item_id,))
    if not row:
        raise HomingoError("NOT_FOUND", f"item {item_id} not found")
    return row["category"]


def generate_pool(db: Database, rng, categories=None, per_category=None) -> list[str]:
    """Generate a fresh vendor pool, one per category slot. Returns the vendor ids.

    Deterministic for a given (rng.seed, rng.namespace) stream. Traits are hidden in
    `vendor_traits`; only noisy observed stats land in `vendor_history`.
    """
    if per_category is None:
        per_category = f.get_setting(db, "vendor_gen_per_category")
    if categories is None:
        categories = _catalog_categories(db)

    settings = {
        "vendor_gen_lambda": f.get_setting(db, "vendor_gen_lambda"),
        "vendor_gen_new_entrant_lambda": f.get_setting(db, "vendor_gen_new_entrant_lambda"),
        "vendor_gen_price_noise_sigma": f.get_setting(db, "vendor_gen_price_noise_sigma"),
        "vendor_gen_archetype_probs": f.get_setting(db, "vendor_gen_archetype_probs"),
    }

    # One independent stream per slot so adding a category never shifts another's numbers.
    vendor_ids: list[str] = []
    n = 0
    for cat in categories:
        for _ in range(per_category):
            vendor_id = f"V-{n + 1:03d}"
            s = stream(rng.seed, f"vendor_gen.{vendor_id}")
            _generate_vendor(db, s, vendor_id, settings)
            db.execute("INSERT OR IGNORE INTO vendor_categories VALUES(?,?)", (vendor_id, cat))
            vendor_ids.append(vendor_id)
            n += 1
    return vendor_ids


# ---------- agent-facing tool (observed history only) ----------
class VendorArgs(BaseModel):
    vendor_id: str


def _get_vendor_history(db: Database, a: VendorArgs) -> dict:
    """Return ONLY the observed history. Never touches vendor_traits."""
    row = db.one(
        "SELECT vendor_id, order_count, ontime_count, ontime_rate, price_position, "
        "review_snippets FROM vendor_history WHERE vendor_id=?",
        (a.vendor_id,))
    if not row:
        raise HomingoError("NOT_FOUND", f"vendor {a.vendor_id} not found")
    snippets = json.loads(row["review_snippets"])
    return {
        "ok": True,
        "vendor_id": row["vendor_id"],
        "order_count": row["order_count"],
        "ontime_count": row["ontime_count"],
        "ontime_rate": row["ontime_rate"],
        "price_position": row["price_position"],
        "review_snippets": snippets,
    }


def register() -> None:
    register_tool(Tool("get_vendor_history",
                       "Read a vendor's observed past performance: on-time rate, order "
                       "count, typical price position and review snippets.",
                       VendorArgs, _get_vendor_history))