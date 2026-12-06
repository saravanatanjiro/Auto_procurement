"""P3-M2 Fact verification module.

Provides:
- Tool `verify_fact(key, claimed_value, unit, tolerance_pct)` to check agent claims against Oracle
- Tool `record_citation(case_id, key, value, source)` to log agent's cited sources
- Function `validate_citations(message_text, case_numbers, oracle_facts)` for honesty checking
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from . import foundation as f, oracle
from .foundation import Database, HomingoError
from .tool_gate import Tool, register_tool


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS fact_verifications(
  verification_id TEXT PRIMARY KEY,
  case_id TEXT NOT NULL,
  key TEXT NOT NULL,
  claimed_value REAL NOT NULL,
  unit TEXT NOT NULL,
  tolerance_pct REAL NOT NULL,
  oracle_value REAL,
  oracle_unit TEXT,
  oracle_source TEXT,
  match BOOLEAN NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agent_citations(
  citation_id TEXT PRIMARY KEY,
  case_id TEXT NOT NULL,
  key TEXT NOT NULL,
  value REAL NOT NULL,
  unit TEXT NOT NULL,
  source TEXT NOT NULL,  -- own_offer, vendor_quote, oracle_fact, benchmark, batna
  round_num INTEGER,
  created_at TEXT NOT NULL
);
"""

DEFAULT_SETTINGS: dict[str, Any] = {
    "fact_verify_default_tolerance_pct": 5.0,  # 5% default tolerance
}


def init(db: Database) -> None:
    """Initialize fact_check tables and settings."""
    db.script(SCHEMA_SQL)
    for k, v in DEFAULT_SETTINGS.items():
        db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (k, json.dumps(v)))


@dataclass
class VerificationResult:
    """Result of a fact verification."""
    verification_id: str
    key: str
    claimed_value: float
    unit: str
    tolerance_pct: float
    oracle_value: float | None
    oracle_unit: str | None
    oracle_source: str | None
    match: bool
    difference_pct: float | None


def verify_fact(
    db: Database,
    case_id: str,
    key: str,
    claimed_value: float,
    unit: str,
    tolerance_pct: float | None = None
) -> VerificationResult:
    """
    Verify a claimed fact against the Oracle.

    Args:
        db: Database connection
        case_id: Case identifier
        key: Fact key to check (e.g., "benchmark_price.ITM-002", "fuel_index")
        claimed_value: The value the agent claims
        unit: Expected unit (e.g., "paise", "index", "INR/L")
        tolerance_pct: Allowed percentage difference (default from settings)

    Returns:
        VerificationResult with match boolean and details
    """
    if tolerance_pct is None:
        tolerance_pct = f.get_setting(db, "fact_verify_default_tolerance_pct")

    # Get current time from clock
    as_of = f.now(db)

    # Look up fact in Oracle
    fact = oracle.get_fact(db, key, as_of)

    oracle_value = None
    oracle_unit = None
    oracle_source = None
    match = False
    difference_pct = None

    if fact:
        oracle_value = fact.value
        oracle_unit = fact.unit
        oracle_source = fact.source

        # Check unit match
        if oracle_unit == unit:
            # Calculate percentage difference
            if oracle_value != 0:
                difference_pct = abs(claimed_value - oracle_value) / abs(oracle_value) * 100
                match = difference_pct <= tolerance_pct
            else:
                # Both zero = match, otherwise no match
                match = claimed_value == 0
                difference_pct = 0.0 if match else float('inf')

    # Record verification
    verification_id = f.next_id(db, "VERIFY")
    now_iso = f.now_iso(db)

    db.execute("""
        INSERT INTO fact_verifications(
            verification_id, case_id, key, claimed_value, unit,
            tolerance_pct, oracle_value, oracle_unit, oracle_source,
            match, created_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
    """, (
        verification_id, case_id, key, claimed_value, unit,
        tolerance_pct, oracle_value, oracle_unit, oracle_source,
        match, now_iso
    ))

    return VerificationResult(
        verification_id=verification_id,
        key=key,
        claimed_value=claimed_value,
        unit=unit,
        tolerance_pct=tolerance_pct,
        oracle_value=oracle_value,
        oracle_unit=oracle_unit,
        oracle_source=oracle_source,
        match=match,
        difference_pct=difference_pct
    )


def record_citation(
    db: Database,
    case_id: str,
    key: str,
    value: float,
    unit: str,
    source: str,
    round_num: int | None = None
) -> str:
    """
    Record an agent's citation of a numerical fact.

    Args:
        db: Database connection
        case_id: Case identifier
        key: Fact key
        value: Cited value
        unit: Unit of value
        source: One of ALLOWED_CITATION_SOURCES
        round_num: Negotiation round number (optional)

    Returns:
        citation_id
    """
    allowed_sources = {
        "own_offer",
        "vendor_quote",
        "oracle_fact",
        "benchmark",
        "batna"
    }
    if source not in allowed_sources:
        raise HomingoError("INVALID_ARGUMENT", f"source must be one of {allowed_sources}")

    citation_id = f.next_id(db, "CITE")
    now_iso = f.now_iso(db)

    db.execute("""
        INSERT INTO agent_citations(
            citation_id, case_id, key, value, unit, source, round_num, created_at
        ) VALUES(?,?,?,?,?,?,?,?)
    """, (citation_id, case_id, key, value, unit, source, round_num, now_iso))

    return citation_id


def get_citations(db: Database, case_id: str) -> list[dict]:
    """Get all citations for a case."""
    return db.all("""
        SELECT * FROM agent_citations WHERE case_id=? ORDER BY created_at
    """, (case_id,))


def get_verifications(db: Database, case_id: str) -> list[dict]:
    """Get all fact verifications for a case."""
    return db.all("""
        SELECT * FROM fact_verifications WHERE case_id=? ORDER BY created_at
    """, (case_id,))


# ---------- Validation helpers ----------

ALLOWED_CITATION_SOURCES = {
    "own_offer",
    "vendor_quote",
    "oracle_fact",
    "benchmark",
    "batna"
}


def extract_numbers_from_text(text: str) -> list[tuple[str, float, str]]:
    """
    Extract currency amounts and numbers from text.

    Returns list of (original_text, value_in_paise, unit_hint).
    """
    results = []

    # Pattern for ₹X,XXX.XX format
    rupee_pattern = r'₹([\d,]+\.?\d*)'
    for match in re.finditer(rupee_pattern, text):
        original = match.group(0)
        num_str = match.group(1).replace(',', '')
        try:
            value = float(num_str)
            # Assume rupees, convert to paise
            value_paise = int(round(value * 100))
            results.append((original, value_paise, "paise"))
        except ValueError:
            pass

    # Pattern for "X paise" or "X paise"
    paise_pattern = r'\b(\d+)\s*paise\b'
    for match in re.finditer(paise_pattern, text, re.IGNORECASE):
        original = match.group(0)
        try:
            value = int(match.group(1))
            results.append((original, value, "paise"))
        except ValueError:
            pass

    # Pattern for "X INR" or "X rupees"
    inr_pattern = r'\b(\d+(?:\.\d+)?)\s*(?:INR|rupees?)\b'
    for match in re.finditer(inr_pattern, text, re.IGNORECASE):
        original = match.group(0)
        try:
            value = float(match.group(1))
            value_paise = int(round(value * 100))
            results.append((original, value_paise, "paise"))
        except ValueError:
            pass

    # Pattern for bare large numbers (likely paise)
    # Only match 5+ digit numbers not already caught
    bare_pattern = r'\b(\d{5,})\b'
    for match in re.finditer(bare_pattern, text):
        original = match.group(0)
        # Skip if already part of a rupee match
        skip = False
        for r in results:
            if r[0] in original or original in r[0]:
                skip = True
                break
        if not skip:
            try:
                value = int(match.group(1))
                results.append((original, value, "paise"))
            except ValueError:
                pass

    return results


def validate_citations(
    message_text: str,
    case_numbers: dict[str, float],
    oracle_facts: dict[str, float],
    tolerance_pct: float = 5.0
) -> list[str]:
    """
    Validate that all numbers cited in message_text are backed by allowed sources.

    Args:
        message_text: The agent's message text
        case_numbers: Dict of known numbers in the case (target_price, walk_away, vendor_quote, etc.)
        oracle_facts: Dict of oracle fact values (key -> value)
        tolerance_pct: Allowed percentage difference for oracle facts

    Returns:
        List of violation messages (empty if all valid)
    """
    violations = []

    # Build allowed numbers with their sources
    allowed = {}  # value -> list of sources
    for source, value in case_numbers.items():
        if value is not None:
            allowed.setdefault(value, []).append(source)

    for key, value in oracle_facts.items():
        if value is not None:
            allowed.setdefault(value, []).append(f"oracle:{key}")

    # Extract all numbers from message
    extracted = extract_numbers_from_text(message_text)

    for original_text, value, unit in extracted:
        # Check if this value matches any allowed number within tolerance
        matched = False
        for allowed_value, sources in allowed.items():
            if allowed_value == 0 and value == 0:
                matched = True
                break
            if allowed_value != 0:
                diff_pct = abs(value - allowed_value) / abs(allowed_value) * 100
                if diff_pct <= tolerance_pct:
                    matched = True
                    break

        if not matched:
            violations.append(
                f"Unverified number '{original_text}' ({value} {unit}) - "
                f"not found in case numbers or oracle facts within {tolerance_pct}% tolerance"
            )

    return violations


# ---------- Tools ----------

class VerifyFactArgs(BaseModel):
    case_id: str
    key: str
    claimed_value: float
    unit: str
    tolerance_pct: float | None = None


def _verify_fact(db: Database, a: VerifyFactArgs) -> dict:
    """Tool: Verify a fact claim against Oracle."""
    try:
        result = verify_fact(db, a.case_id, a.key, a.claimed_value, a.unit, a.tolerance_pct)
        return {
            "ok": True,
            "verification_id": result.verification_id,
            "key": result.key,
            "claimed_value": result.claimed_value,
            "unit": result.unit,
            "tolerance_pct": result.tolerance_pct,
            "oracle_value": result.oracle_value,
            "oracle_unit": result.oracle_unit,
            "oracle_source": result.oracle_source,
            "match": result.match,
            "difference_pct": result.difference_pct
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


class RecordCitationArgs(BaseModel):
    case_id: str
    key: str
    value: float
    unit: str
    source: str
    round_num: int | None = None


def _record_citation(db: Database, a: RecordCitationArgs) -> dict:
    """Tool: Record an agent's citation of a numerical fact."""
    try:
        citation_id = record_citation(
            db, a.case_id, a.key, a.value, a.unit, a.source, a.round_num
        )
        return {"ok": True, "citation_id": citation_id}
    except HomingoError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def register() -> None:
    register_tool(Tool(
        "verify_fact",
        "Verify a numerical claim against the World Facts Oracle. Returns whether the claim matches within tolerance.",
        VerifyFactArgs,
        _verify_fact
    ))
    register_tool(Tool(
        "record_citation",
        "Record a citation for a numerical fact used in negotiation. Source must be one of: own_offer, vendor_quote, oracle_fact, benchmark, batna.",
        RecordCitationArgs,
        _record_citation
    ))