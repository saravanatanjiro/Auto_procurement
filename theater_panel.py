"""P3-M6 Theater Panel module.

Provides:
- Function `convene_panel(db, mandate_id)` to create a theater panel review
- Function `submit_panel_vote(db, panel_id, voter_id, vote, rationale)` for panel votes
- Function `finalize_panel(db, panel_id)` to conclude panel and record decision
- Tool `convene_panel` to create a panel review
- Tool `vote_panel` for panel members to vote
- Tool `finalize_panel` to conclude the panel
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from . import foundation as f, mandate, budget_advocacy
from .foundation import Database, HomingoError
from .tool_gate import Tool, register_tool


def init(db: Database) -> None:
    """Initialize theater_panel tables."""
    db.script("""
    CREATE TABLE IF NOT EXISTS theater_panels(
      panel_id TEXT PRIMARY KEY,
      mandate_id TEXT NOT NULL UNIQUE,
      case_id TEXT NOT NULL,
      advocacy_id TEXT,
      status TEXT NOT NULL DEFAULT 'CONVENED',  -- CONVENED, VOTING, DECIDED, CANCELLED
      decision TEXT,  -- APPROVE, REJECT, MODIFY
      convened_at TEXT NOT NULL,
      decided_at TEXT,
      quorum INTEGER NOT NULL DEFAULT 3,
      required_approve INTEGER NOT NULL DEFAULT 2
    );

    CREATE TABLE IF NOT EXISTS panel_votes(
      vote_id TEXT PRIMARY KEY,
      panel_id TEXT NOT NULL,
      voter_id TEXT NOT NULL,
      voter_role TEXT NOT NULL,  -- MANAGER, FINANCE, LEGAL, OPERATIONS, REQUESTER
      vote TEXT NOT NULL,  -- APPROVE, REJECT, MODIFY
      rationale TEXT,
      voted_at TEXT NOT NULL,
      UNIQUE(panel_id, voter_id)
    );

    CREATE INDEX IF NOT EXISTS idx_panel_votes_panel ON panel_votes(panel_id);
    CREATE INDEX IF NOT EXISTS idx_theater_panels_mandate ON theater_panels(mandate_id);
    CREATE INDEX IF NOT EXISTS idx_theater_panels_status ON theater_panels(status);
    """)
    f.emit(db, "theater_panel.init", {"status": "ok"})


PANEL_ROLES = ["MANAGER", "FINANCE", "LEGAL", "OPERATIONS", "REQUESTER"]


@dataclass
class TheaterPanel:
    """A theater panel for procurement review."""
    panel_id: str
    mandate_id: str
    case_id: str
    advocacy_id: str | None
    status: str
    decision: str | None
    convened_at: str
    decided_at: str | None
    quorum: int
    required_approve: int


@dataclass
class PanelVote:
    """A vote from a panel member."""
    vote_id: str
    panel_id: str
    voter_id: str
    voter_role: str
    vote: str
    rationale: str | None
    voted_at: str


@dataclass
class PanelResult:
    """Result of a panel decision."""
    panel_id: str
    mandate_id: str
    decision: str
    total_votes: int
    approve_votes: int
    reject_votes: int
    modify_votes: int
    quorum_met: bool
    passed: bool
    votes: list[PanelVote]


def convene_panel(
    db: Database,
    mandate_id: str,
    quorum: int = 3,
    required_approve: int = 2
) -> TheaterPanel:
    """
    Convene a theater panel for a mandate.

    Args:
        db: Database connection
        mandate_id: Mandate to review
        quorum: Minimum number of votes needed
        required_approve: Minimum APPROVE votes needed to pass

    Returns:
        TheaterPanel with convened status
    """
    mand = mandate.get_mandate(db, mandate_id)
    if not mand:
        raise HomingoError("NOT_FOUND", f"Mandate {mandate_id} not found")

    # Check if advocacy exists and is submitted/approved
    advocacy = budget_advocacy.get_advocacy(db, mandate_id)
    if not advocacy:
        raise HomingoError("PRECONDITION_FAILED", "No budget advocacy document found for mandate")

    if advocacy["status"] not in ("SUBMITTED", "APPROVED"):
        raise HomingoError("INVALID_STATE", f"Advocacy status is {advocacy['status']}, must be SUBMITTED or APPROVED")

    # Check if panel already exists
    existing = db.one("SELECT * FROM theater_panels WHERE mandate_id=?", (mandate_id,))
    if existing:
        raise HomingoError("ALREADY_EXISTS", f"Panel already exists for mandate {mandate_id}")

    panel_id = f.next_id(db, "PANEL")
    now_iso = f.now_iso(db)

    db.execute("""
        INSERT INTO theater_panels(
            panel_id, mandate_id, case_id, advocacy_id, status,
            quorum, required_approve, convened_at
        ) VALUES(?,?,?,?,?,?,?,?)
    """, (panel_id, mandate_id, mand.case_id, advocacy["advocacy_id"], "CONVENED", quorum, required_approve, now_iso))

    f.emit(db, "theater_panel.convened", {
        "panel_id": panel_id,
        "mandate_id": mandate_id,
        "quorum": quorum,
        "required_approve": required_approve
    })

    return TheaterPanel(
        panel_id=panel_id,
        mandate_id=mandate_id,
        case_id=mand.case_id,
        advocacy_id=advocacy["advocacy_id"],
        status="CONVENED",
        decision=None,
        convened_at=now_iso,
        decided_at=None,
        quorum=quorum,
        required_approve=required_approve
    )


def submit_panel_vote(
    db: Database,
    panel_id: str,
    voter_id: str,
    voter_role: str,
    vote: str,
    rationale: str | None = None
) -> PanelVote:
    """
    Submit a vote for a theater panel.

    Args:
        db: Database connection
        panel_id: Panel ID
        voter_id: Voter identifier
        voter_role: Role of voter (MANAGER, FINANCE, LEGAL, OPERATIONS, REQUESTER)
        vote: Vote value (APPROVE, REJECT, MODIFY)
        rationale: Optional rationale for vote

    Returns:
        PanelVote record
    """
    panel = db.one("SELECT * FROM theater_panels WHERE panel_id=?", (panel_id,))
    if not panel:
        raise HomingoError("NOT_FOUND", f"Panel {panel_id} not found")

    if panel["status"] not in ("CONVENED", "VOTING"):
        raise HomingoError("INVALID_STATE", f"Panel status is {panel['status']}, cannot vote")

    if voter_role not in PANEL_ROLES:
        raise HomingoError("INVALID_ARGUMENT", f"Invalid role {voter_role}, must be one of {PANEL_ROLES}")

    if vote not in ("APPROVE", "REJECT", "MODIFY"):
        raise HomingoError("INVALID_ARGUMENT", f"Invalid vote {vote}, must be APPROVE, REJECT, or MODIFY")

    # Check if already voted
    existing = db.one("SELECT * FROM panel_votes WHERE panel_id=? AND voter_id=?", (panel_id, voter_id))
    if existing:
        raise HomingoError("ALREADY_EXISTS", f"Voter {voter_id} already voted on panel {panel_id}")

    vote_id = f.next_id(db, "VOTE")
    now_iso = f.now_iso(db)

    db.execute("""
        INSERT INTO panel_votes(vote_id, panel_id, voter_id, voter_role, vote, rationale, voted_at)
        VALUES(?,?,?,?,?,?,?)
    """, (vote_id, panel_id, voter_id, voter_role, vote, rationale, now_iso))

    # Update panel status to VOTING
    if panel["status"] == "CONVENED":
        db.execute("UPDATE theater_panels SET status=? WHERE panel_id=?", ("VOTING", panel_id))

    f.emit(db, "theater_panel.vote_cast", {
        "panel_id": panel_id,
        "vote_id": vote_id,
        "voter_id": voter_id,
        "voter_role": voter_role,
        "vote": vote
    })

    return PanelVote(
        vote_id=vote_id,
        panel_id=panel_id,
        voter_id=voter_id,
        voter_role=voter_role,
        vote=vote,
        rationale=rationale,
        voted_at=now_iso
    )


def get_panel_votes(db: Database, panel_id: str) -> list[PanelVote]:
    """Get all votes for a panel."""
    rows = db.all("""
        SELECT * FROM panel_votes WHERE panel_id=? ORDER BY voted_at
    """, (panel_id,))
    return [PanelVote(**dict(r)) for r in rows]


def get_panel_status(db: Database, panel_id: str) -> TheaterPanel:
    """Get current panel status."""
    row = db.one("SELECT * FROM theater_panels WHERE panel_id=?", (panel_id,))
    if not row:
        raise HomingoError("NOT_FOUND", f"Panel {panel_id} not found")
    return TheaterPanel(**dict(row))


def can_finalize(db: Database, panel_id: str) -> tuple[bool, str]:
    """Check if panel can be finalized."""
    panel = db.one("SELECT * FROM theater_panels WHERE panel_id=?", (panel_id,))
    if not panel:
        return False, "Panel not found"

    votes = db.all("SELECT vote FROM panel_votes WHERE panel_id=?", (panel_id,))

    if len(votes) < panel["quorum"]:
        return False, f"Quorum not met: {len(votes)}/{panel['quorum']} votes"

    return True, "Ready to finalize"


def finalize_panel(db: Database, panel_id: str) -> PanelResult:
    """
    Finalize a theater panel and record decision.

    Args:
        db: Database connection
        panel_id: Panel to finalize

    Returns:
        PanelResult with decision
    """
    panel = db.one("SELECT * FROM theater_panels WHERE panel_id=?", (panel_id,))
    if not panel:
        raise HomingoError("NOT_FOUND", f"Panel {panel_id} not found")

    if panel["status"] not in ("CONVENED", "VOTING"):
        raise HomingoError("INVALID_STATE", f"Panel status is {panel['status']}, cannot finalize")

    # Check quorum
    votes = db.all("SELECT vote FROM panel_votes WHERE panel_id=?", (panel_id,))
    if len(votes) < panel["quorum"]:
        raise HomingoError("QUORUM_NOT_MET", f"Quorum not met: {len(votes)}/{panel['quorum']} votes")

    # Count votes
    approve_votes = sum(1 for v in votes if v["vote"] == "APPROVE")
    reject_votes = sum(1 for v in votes if v["vote"] == "REJECT")
    modify_votes = sum(1 for v in votes if v["vote"] == "MODIFY")

    # Determine decision
    if approve_votes >= panel["required_approve"] and approve_votes > reject_votes:
        decision = "APPROVE"
        passed = True
    elif reject_votes > approve_votes:
        decision = "REJECT"
        passed = False
    else:
        decision = "MODIFY"
        passed = False

    now_iso = f.now_iso(db)
    db.execute("""
        UPDATE theater_panels SET status=?, decision=?, decided_at=?
        WHERE panel_id=?
    """, ("DECIDED", decision, now_iso, panel_id))

    # Update mandate status based on decision
    mand = mandate.get_mandate(db, panel["mandate_id"])
    if mand:
        if decision == "APPROVE":
            db.execute("UPDATE negotiation_mandates SET status=? WHERE mandate_id=?", ("PANEL_APPROVED", panel["mandate_id"]))
        elif decision == "REJECT":
            db.execute("UPDATE negotiation_mandates SET status=? WHERE mandate_id=?", ("PANEL_REJECTED", panel["mandate_id"]))
        else:
            db.execute("UPDATE negotiation_mandates SET status=? WHERE mandate_id=?", ("PANEL_MODIFY", panel["mandate_id"]))

    # Get full vote details
    vote_details = get_panel_votes(db, panel_id)

    f.emit(db, "theater_panel.decided", {
        "panel_id": panel_id,
        "decision": decision,
        "approve_votes": approve_votes,
        "reject_votes": reject_votes,
        "modify_votes": modify_votes,
        "passed": passed
    })

    return PanelResult(
        panel_id=panel_id,
        mandate_id=panel["mandate_id"],
        decision=decision,
        total_votes=len(votes),
        approve_votes=approve_votes,
        reject_votes=reject_votes,
        modify_votes=modify_votes,
        quorum_met=True,
        passed=passed,
        votes=vote_details
    )


def cancel_panel(db: Database, panel_id: str, reason: str) -> TheaterPanel:
    """Cancel a panel (before decision)."""
    panel = db.one("SELECT * FROM theater_panels WHERE panel_id=?", (panel_id,))
    if not panel:
        raise HomingoError("NOT_FOUND", f"Panel {panel_id} not found")

    if panel["status"] == "DECIDED":
        raise HomingoError("INVALID_STATE", "Cannot cancel decided panel")

    db.execute("UPDATE theater_panels SET status=? WHERE panel_id=?", ("CANCELLED", panel_id))

    f.emit(db, "theater_panel.cancelled", {
        "panel_id": panel_id,
        "reason": reason
    })

    row = db.one("SELECT * FROM theater_panels WHERE panel_id=?", (panel_id,))
    return TheaterPanel(**dict(row))


# ---------- Tools ----------

class ConvenePanelArgs(BaseModel):
    mandate_id: str
    quorum: int = 3
    required_approve: int = 2


def _convene_panel(db: Database, a: ConvenePanelArgs) -> dict:
    """Tool: Convene a theater panel for a mandate."""
    try:
        result = convene_panel(db, a.mandate_id, a.quorum, a.required_approve)
        return {
            "ok": True,
            "panel_id": result.panel_id,
            "mandate_id": result.mandate_id,
            "case_id": result.case_id,
            "status": result.status,
            "quorum": result.quorum,
            "required_approve": result.required_approve
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


class VotePanelArgs(BaseModel):
    panel_id: str
    voter_id: str
    voter_role: str
    vote: str
    rationale: str | None = None


def _vote_panel(db: Database, a: VotePanelArgs) -> dict:
    """Tool: Submit a vote for a theater panel."""
    try:
        result = submit_panel_vote(db, a.panel_id, a.voter_id, a.voter_role, a.vote, a.rationale)
        return {
            "ok": True,
            "vote_id": result.vote_id,
            "panel_id": result.panel_id,
            "voter_id": result.voter_id,
            "voter_role": result.voter_role,
            "vote": result.vote,
            "rationale": result.rationale
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


class FinalizePanelArgs(BaseModel):
    panel_id: str


def _finalize_panel(db: Database, a: FinalizePanelArgs) -> dict:
    """Tool: Finalize a theater panel and record decision."""
    try:
        result = finalize_panel(db, a.panel_id)
        return {
            "ok": True,
            "panel_id": result.panel_id,
            "mandate_id": result.mandate_id,
            "decision": result.decision,
            "total_votes": result.total_votes,
            "approve_votes": result.approve_votes,
            "reject_votes": result.reject_votes,
            "modify_votes": result.modify_votes,
            "quorum_met": result.quorum_met,
            "passed": result.passed
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


def register() -> None:
    register_tool(Tool(
        "convene_panel",
        "Convene a theater panel to review a negotiation mandate with budget advocacy.",
        ConvenePanelArgs,
        _convene_panel
    ))
    register_tool(Tool(
        "vote_panel",
        "Submit a vote for a theater panel (MANAGER, FINANCE, LEGAL, OPERATIONS, REQUESTER).",
        VotePanelArgs,
        _vote_panel
    ))
    register_tool(Tool(
        "finalize_panel",
        "Finalize a theater panel and record the decision (APPROVE, REJECT, MODIFY).",
        FinalizePanelArgs,
        _finalize_panel
    ))