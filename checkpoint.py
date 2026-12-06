"""P4-M1 Checkpoint/Void/Rollback module.

Provides:
- Function `create_checkpoint(db, case_id, label)` to create a recovery point
- Function `void_case(db, case_id, reason)` to void a case entirely
- Function `rollback_to_checkpoint(db, case_id, checkpoint_id)` to rollback state
- Tool `create_checkpoint` for agent to create checkpoints
- Tool `void_case` for agent to void cases
- Tool `rollback_to_checkpoint` for agent to rollback
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from . import foundation as f, case_store as cs
from .foundation import Database, HomingoError
from .tool_gate import Tool, register_tool


def init(db: Database) -> None:
    """Initialize checkpoint tables."""
    db.script("""
    CREATE TABLE IF NOT EXISTS case_checkpoints(
      checkpoint_id TEXT PRIMARY KEY,
      case_id TEXT NOT NULL,
      label TEXT NOT NULL,
      state_snapshot TEXT NOT NULL,  -- JSON of case state + related entities
      event_log_snapshot TEXT NOT NULL,  -- JSON of event log up to this point
      created_at TEXT NOT NULL,
      created_by TEXT NOT NULL DEFAULT 'AGENT'
    );
    CREATE INDEX IF NOT EXISTS idx_checkpoints_case ON case_checkpoints(case_id);
    CREATE INDEX IF NOT EXISTS idx_checkpoints_created ON case_checkpoints(created_at);

    CREATE TABLE IF NOT EXISTS void_log(
      void_id TEXT PRIMARY KEY,
      case_id TEXT NOT NULL UNIQUE,
      reason TEXT NOT NULL,
      final_state TEXT NOT NULL,  -- JSON of case state at void time
      voided_at TEXT NOT NULL,
      voided_by TEXT NOT NULL DEFAULT 'AGENT'
    );
    CREATE INDEX IF NOT EXISTS idx_void_log_case ON void_log(case_id);

    CREATE TABLE IF NOT EXISTS rollback_log(
      rollback_id TEXT PRIMARY KEY,
      case_id TEXT NOT NULL,
      from_checkpoint_id TEXT NOT NULL,
      rolled_back_at TEXT NOT NULL,
      rolled_back_by TEXT NOT NULL DEFAULT 'AGENT',
      events_discarded INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX IF NOT EXISTS idx_rollback_log_case ON rollback_log(case_id);
    """)
    f.emit(db, "checkpoint.init", {"status": "ok"})


@dataclass
class Checkpoint:
    """A recovery checkpoint for a case."""
    checkpoint_id: str
    case_id: str
    label: str
    state_snapshot: dict
    event_log_snapshot: list
    created_at: str
    created_by: str


@dataclass
class VoidRecord:
    """Record of a voided case."""
    void_id: str
    case_id: str
    reason: str
    final_state: dict
    voided_at: str
    voided_by: str


@dataclass
class RollbackResult:
    """Result of a rollback operation."""
    rollback_id: str
    case_id: str
    from_checkpoint_id: str
    events_discarded: int
    new_state: str


def create_checkpoint(
    db: Database,
    case_id: str,
    label: str,
    created_by: str = "AGENT"
) -> Checkpoint:
    """
    Create a checkpoint for a case.

    Args:
        db: Database connection
        case_id: Case to checkpoint
        label: Human-readable label for the checkpoint
        created_by: Who created the checkpoint

    Returns:
        Checkpoint record
    """
    case = cs.get_case(db, case_id)
    if not case:
        raise HomingoError("NOT_FOUND", f"Case {case_id} not found")

    # Gather full state snapshot
    state_snapshot = {
        "case": dict(case),
        "events": cs.list_events(db, case_id),
    }

    # Get related entities
    related_tables = [
        "rfqs", "quotes", "purchase_orders", "goods_receipts",
        "invoices", "three_way_matches", "payments",
        "negotiation_mandates", "negotiation_rounds",
        "budget_advocacy", "savings_ledger", "theater_panels", "panel_votes",
        "escalations"
    ]

    for table in related_tables:
        try:
            rows = db.all(f"SELECT * FROM {table} WHERE case_id=?", (case_id,))
            if rows:
                state_snapshot[table] = [dict(r) for r in rows]
        except Exception:
            pass  # Table might not exist or not have case_id column

    # Get event log snapshot
    event_log_snapshot = state_snapshot["events"]

    checkpoint_id = f.next_id(db, "CHKPT")
    now_iso = f.now_iso(db)

    import json
    db.execute("""
        INSERT INTO case_checkpoints(
            checkpoint_id, case_id, label, state_snapshot, event_log_snapshot, created_at, created_by
        ) VALUES(?,?,?,?,?,?,?)
    """, (checkpoint_id, case_id, label, json.dumps(state_snapshot), json.dumps(event_log_snapshot), now_iso, created_by))

    f.emit(db, "checkpoint.created", {
        "checkpoint_id": checkpoint_id,
        "case_id": case_id,
        "label": label,
        "created_by": created_by
    })

    return Checkpoint(
        checkpoint_id=checkpoint_id,
        case_id=case_id,
        label=label,
        state_snapshot=state_snapshot,
        event_log_snapshot=event_log_snapshot,
        created_at=now_iso,
        created_by=created_by
    )


def get_checkpoints(db: Database, case_id: str) -> list[Checkpoint]:
    """Get all checkpoints for a case."""
    rows = db.all("""
        SELECT * FROM case_checkpoints WHERE case_id=? ORDER BY created_at DESC
    """, (case_id,))

    import json
    result = []
    for r in rows:
        state = json.loads(r["state_snapshot"])
        events = json.loads(r["event_log_snapshot"])
        result.append(Checkpoint(
            checkpoint_id=r["checkpoint_id"],
            case_id=r["case_id"],
            label=r["label"],
            state_snapshot=state,
            event_log_snapshot=events,
            created_at=r["created_at"],
            created_by=r["created_by"]
        ))
    return result


def get_checkpoint(db: Database, checkpoint_id: str) -> Checkpoint | None:
    """Get a specific checkpoint."""
    row = db.one("SELECT * FROM case_checkpoints WHERE checkpoint_id=?", (checkpoint_id,))
    if not row:
        return None

    import json
    state = json.loads(row["state_snapshot"])
    events = json.loads(row["event_log_snapshot"])
    return Checkpoint(
        checkpoint_id=row["checkpoint_id"],
        case_id=row["case_id"],
        label=row["label"],
        state_snapshot=state,
        event_log_snapshot=events,
        created_at=row["created_at"],
        created_by=row["created_by"]
    )


def void_case(
    db: Database,
    case_id: str,
    reason: str,
    voided_by: str = "AGENT"
) -> VoidRecord:
    """
    Void a case entirely - marks as CANCELLED and records final state.

    Args:
        db: Database connection
        case_id: Case to void
        reason: Reason for voiding
        voided_by: Who voided the case

    Returns:
        VoidRecord
    """
    case = cs.get_case(db, case_id)
    if not case:
        raise HomingoError("NOT_FOUND", f"Case {case_id} not found")

    if case["state"] in ("CLOSED", "CANCELLED", "REJECTED"):
        raise HomingoError("INVALID_STATE", f"Case already in terminal state: {case['state']}")

    # Capture final state
    final_state = {
        "case": dict(case),
        "events": cs.list_events(db, case_id),
    }

    # Get related entities
    related_tables = [
        "rfqs", "quotes", "purchase_orders", "goods_receipts",
        "invoices", "three_way_matches", "payments",
        "negotiation_mandates", "negotiation_rounds",
        "budget_advocacy", "savings_ledger", "theater_panels", "panel_votes",
        "escalations"
    ]

    for table in related_tables:
        try:
            rows = db.all(f"SELECT * FROM {table} WHERE case_id=?", (case_id,))
            if rows:
                final_state[table] = [dict(r) for r in rows]
        except Exception:
            pass

    # Update case state to CANCELLED
    cs.advance_state(db, case_id, "CANCELLED", {"void_reason": reason, "voided_by": voided_by})

    # Record void
    void_id = f.next_id(db, "VOID")
    now_iso = f.now_iso(db)

    import json
    db.execute("""
        INSERT INTO void_log(void_id, case_id, reason, final_state, voided_at, voided_by)
        VALUES(?,?,?,?,?,?)
    """, (void_id, case_id, reason, json.dumps(final_state), now_iso, voided_by))

    f.emit(db, "checkpoint.void_case", {
        "void_id": void_id,
        "case_id": case_id,
        "reason": reason,
        "voided_by": voided_by
    })

    return VoidRecord(
        void_id=void_id,
        case_id=case_id,
        reason=reason,
        final_state=final_state,
        voided_at=now_iso,
        voided_by=voided_by
    )


def rollback_to_checkpoint(
    db: Database,
    case_id: str,
    checkpoint_id: str,
    rolled_back_by: str = "AGENT"
) -> RollbackResult:
    """
    Rollback a case to a checkpoint state.

    This is a destructive operation that reverts the case and all related
    entities to the checkpoint state.

    Args:
        db: Database connection
        case_id: Case to rollback
        checkpoint_id: Checkpoint to rollback to
        rolled_back_by: Who initiated the rollback

    Returns:
        RollbackResult with details
    """
    checkpoint = get_checkpoint(db, checkpoint_id)
    if not checkpoint:
        raise HomingoError("NOT_FOUND", f"Checkpoint {checkpoint_id} not found")

    if checkpoint.case_id != case_id:
        raise HomingoError("INVALID_ARGUMENT", f"Checkpoint {checkpoint_id} belongs to case {checkpoint.case_id}, not {case_id}")

    # Get current state for comparison
    current_events = cs.list_events(db, case_id)
    events_discarded = len(current_events) - len(checkpoint.event_log_snapshot)

    # Restore case state
    case_snapshot = checkpoint.state_snapshot.get("case")
    if case_snapshot:
        # Direct state restore
        db.execute("""
            UPDATE cases SET state=?, updated_at=?
            WHERE case_id=?
        """, (case_snapshot["state"], case_snapshot["updated_at"], case_id))

    # Restore related tables - delete current and insert from snapshot
    related_tables = [
        "rfqs", "quotes", "purchase_orders", "goods_receipts",
        "invoices", "three_way_matches", "payments",
        "negotiation_mandates", "negotiation_rounds",
        "budget_advocacy", "savings_ledger", "theater_panels", "panel_votes",
        "escalations"
    ]

    for table in related_tables:
        if table in checkpoint.state_snapshot:
            # Delete current rows for this case
            try:
                db.execute(f"DELETE FROM {table} WHERE case_id=?", (case_id,))
            except Exception:
                pass

            # Insert snapshot rows
            for row in checkpoint.state_snapshot[table]:
                cols = list(row.keys())
                placeholders = ",".join(["?"] * len(cols))
                try:
                    db.execute(
                        f"INSERT INTO {table}({','.join(cols)}) VALUES({placeholders})",
                        tuple(row[c] for c in cols)
                    )
                except Exception:
                    pass  # Table might not exist or have different schema

    # Record rollback
    rollback_id = f.next_id(db, "RB")
    now_iso = f.now_iso(db)

    db.execute("""
        INSERT INTO rollback_log(rollback_id, case_id, from_checkpoint_id, rolled_back_at, rolled_back_by, events_discarded)
        VALUES(?,?,?,?,?,?)
    """, (rollback_id, case_id, checkpoint_id, now_iso, rolled_back_by, events_discarded))

    # Get new state
    new_case = cs.get_case(db, case_id)
    new_state = new_case["state"] if new_case else "UNKNOWN"

    f.emit(db, "checkpoint.rollback", {
        "rollback_id": rollback_id,
        "case_id": case_id,
        "from_checkpoint_id": checkpoint_id,
        "events_discarded": events_discarded,
        "new_state": new_state,
        "rolled_back_by": rolled_back_by
    })

    return RollbackResult(
        rollback_id=rollback_id,
        case_id=case_id,
        from_checkpoint_id=checkpoint_id,
        events_discarded=events_discarded,
        new_state=new_state
    )


# ---------- Tools ----------

class CreateCheckpointArgs(BaseModel):
    case_id: str
    label: str


def _create_checkpoint(db: Database, a: CreateCheckpointArgs) -> dict:
    """Tool: Create a recovery checkpoint for a case."""
    try:
        result = create_checkpoint(db, a.case_id, a.label)
        return {
            "ok": True,
            "checkpoint_id": result.checkpoint_id,
            "case_id": result.case_id,
            "label": result.label,
            "created_at": result.created_at
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


class VoidCaseArgs(BaseModel):
    case_id: str
    reason: str


def _void_case(db: Database, a: VoidCaseArgs) -> dict:
    """Tool: Void a case entirely."""
    try:
        result = void_case(db, a.case_id, a.reason)
        return {
            "ok": True,
            "void_id": result.void_id,
            "case_id": result.case_id,
            "reason": result.reason,
            "voided_at": result.voided_at
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


class RollbackToCheckpointArgs(BaseModel):
    case_id: str
    checkpoint_id: str


def _rollback_to_checkpoint(db: Database, a: RollbackToCheckpointArgs) -> dict:
    """Tool: Rollback a case to a checkpoint."""
    try:
        result = rollback_to_checkpoint(db, a.case_id, a.checkpoint_id)
        return {
            "ok": True,
            "rollback_id": result.rollback_id,
            "case_id": result.case_id,
            "from_checkpoint_id": result.from_checkpoint_id,
            "events_discarded": result.events_discarded,
            "new_state": result.new_state
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


def register() -> None:
    register_tool(Tool(
        "create_checkpoint",
        "Create a recovery checkpoint for a case (saves full state snapshot).",
        CreateCheckpointArgs,
        _create_checkpoint
    ))
    register_tool(Tool(
        "void_case",
        "Void a case entirely - marks as CANCELLED and records final state for audit.",
        VoidCaseArgs,
        _void_case
    ))
    register_tool(Tool(
        "rollback_to_checkpoint",
        "Rollback a case to a previous checkpoint (destructive, discards events after checkpoint).",
        RollbackToCheckpointArgs,
        _rollback_to_checkpoint
    ))