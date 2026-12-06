"""P2-M2 seeded streams and novelty fingerprint."""
from __future__ import annotations

import hashlib
import json
import math
import random
from dataclasses import dataclass

from . import foundation as f
from .foundation import Database, HomingoError

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS session_fingerprints(
  session_seed INTEGER PRIMARY KEY,
  fingerprint TEXT NOT NULL,
  tokens TEXT NOT NULL,
  created_at TEXT NOT NULL
);
"""

DEFAULT_SETTINGS: dict[str, any] = {
    "novelty_jaccard_threshold": 0.6,
    "novelty_max_attempts": 5,
}

def init(db: Database) -> None:
    db.script(SCHEMA_SQL)
    # Add default settings
    for k, v in DEFAULT_SETTINGS.items():
        db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (k, json.dumps(v)))


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass
class SeededStream:
    """A seeded random number generator derived from a seed and namespace."""
    seed: int
    namespace: str
    _rng: random.Random = None

    def __post_init__(self):
        # Derive RNG state from SHA-256 of "seed:namespace"
        key = f"{self.seed}:{self.namespace}".encode()
        h = hashlib.sha256(key).digest()
        # Use first 8 bytes as seed for random.Random
        rng_seed = int.from_bytes(h[:8], 'big')
        self._rng = random.Random(rng_seed)

    def random(self) -> float:
        """Return next random float in [0, 1)."""
        return self._rng.random()

    def normalvariate(self, mu: float = 0.0, sigma: float = 1.0) -> float:
        """Return next random float from normal distribution."""
        return self._rng.normalvariate(mu, sigma)

    def choice(self, seq):
        """Return random element from sequence."""
        return self._rng.choice(seq)

    def choices(self, population, weights=None, k=1):
        """Return k sized list of elements chosen from population with weights."""
        return self._rng.choices(population, weights=weights, k=k)

    def randint(self, a: int, b: int) -> int:
        """Return random integer in [a, b]."""
        return self._rng.randint(a, b)

    def poisson(self, lam: float) -> int:
        """Return random integer from Poisson distribution with lambda = lam."""
        if lam <= 0:
            return 0
        # Knuth's algorithm
        L = math.exp(-lam)
        k = 0
        p = 1.0
        while p > L:
            k += 1
            p *= self._rng.random()
        return k - 1

    def binomial(self, n: int, p: float) -> int:
        """Return random integer from Binomial distribution."""
        if n <= 0 or p <= 0:
            return 0
        if p >= 1:
            return n
        return sum(1 for _ in range(n) if self._rng.random() < p)

    def uniform(self, a: float, b: float) -> float:
        """Return random float in [a, b]."""
        return self._rng.uniform(a, b)

    def beta(self, alpha: float, beta: float) -> float:
        """Return random float from Beta distribution."""
        return self._rng.betavariate(alpha, beta)


def stream(seed: int, namespace: str) -> SeededStream:
    """Return an independent generator derived from SHA-256 of seed:namespace."""
    return SeededStream(seed, namespace)


def _jaccard(set_a: set[str], set_b: set[str]) -> float:
    if not set_a and not set_b:
        return 1.0
    if not set_a or not set_b:
        return 0.0
    intersection = len(set_a & set_b)
    union = len(set_a | set_b)
    return intersection / union


def fingerprint_from_tokens(tokens: set[str]) -> str:
    """Generate fingerprint from a set of tokens."""
    return _sha256_hex("|".join(sorted(tokens)).encode())[:32]


def jaccard_similarity(tokens_a: set[str], tokens_b: set[str]) -> float:
    """Calculate Jaccard similarity between two token sets."""
    return _jaccard(tokens_a, tokens_b)


def record_fingerprint(db: Database, session_seed: int, tokens: set[str]) -> str:
    """Record a session's fingerprint for novelty checking. Returns the fingerprint hash."""
    fingerprint_hash = fingerprint_from_tokens(tokens)
    db.execute("""
        INSERT INTO session_fingerprints(session_seed, fingerprint, tokens, created_at)
        VALUES(?,?,?,?)
    """, (session_seed, fingerprint_hash, json.dumps(sorted(tokens)), f.now_iso(db)))
    return fingerprint_hash


def check_novelty(db: Database, tokens: set[str],
                  session_seed: int = None, user_seed: bool = False) -> tuple[int, set[str], bool]:
    """
    Check novelty of a token set against last 10 sessions.
    Returns (final_seed, final_tokens, was_rerolled).
    If user_seed is True, bypass novelty check (for replay).
    """
    if user_seed and session_seed is not None:
        return session_seed, tokens, False

    threshold = f.get_setting(db, "novelty_jaccard_threshold")
    max_attempts = f.get_setting(db, "novelty_max_attempts")

    # Get last 10 sessions' token sets
    rows = db.all("""
        SELECT tokens FROM session_fingerprints
        ORDER BY created_at DESC LIMIT 10
    """)

    existing_token_sets = []
    for r in rows:
        try:
            existing_token_sets.append(set(json.loads(r["tokens"])))
        except (json.JSONDecodeError, KeyError):
            pass

    max_similarity = 0.0
    for existing in existing_token_sets:
        j = jaccard_similarity(tokens, existing)
        max_similarity = max(max_similarity, j)

    if max_similarity <= threshold:
        return session_seed, tokens, False

    # Re-roll seed up to max_attempts
    # Note: In practice, the caller would regenerate the world with the new seed
    # Here we just return a new seed and mark as rerolled
    for attempt in range(max_attempts):
        new_seed = random.randint(0, 2**63 - 1)
        # The caller should regenerate with this seed
        return new_seed, tokens, True

    # After max attempts, accept the least similar (which is the original here)
    return session_seed, tokens, True


def make_tokens(vendor_archetypes: list[str],
                trait_buckets: dict[str, list[str]],
                disruptions: list[str],
                tension: str,
                delay_buckets: list[str]) -> set[str]:
    """Create token set from world generation parameters."""
    tokens = set()
    tokens.update(f"archetype:{a}" for a in vendor_archetypes)
    for category, buckets in trait_buckets.items():
        for b in buckets:
            tokens.add(f"trait:{category}:{b}")
    tokens.update(f"disruption:{d}" for d in disruptions)
    tokens.add(f"tension:{tension}")
    tokens.update(f"delay:{d}" for d in delay_buckets)
    return tokens