"""M03 simulated mailbox (the only channel in Phase 1)."""
from __future__ import annotations

from .foundation import Database, next_id, now_iso

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS messages(
  msg_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, case_id TEXT,
  sender TEXT NOT NULL, recipient TEXT NOT NULL, subject TEXT NOT NULL,
  body TEXT NOT NULL, sent_at TEXT NOT NULL);
"""


def init(db: Database) -> None:
    db.script(SCHEMA_SQL)


def send_message(db: Database, case_id: str | None, sender: str, recipient: str,
                 subject: str, body: str, thread_id: str | None = None) -> str:
    """Actors are plain strings: 'AGENT', 'WORLD', 'user:alice', 'vendor:V-001'."""
    msg_id = next_id(db, "MSG")
    db.execute(
        "INSERT INTO messages(msg_id,thread_id,case_id,sender,recipient,subject,body,sent_at)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (msg_id, thread_id or msg_id, case_id, sender, recipient, subject, body, now_iso(db)),
    )
    return msg_id


def list_messages(db: Database, case_id: str | None = None, party: str | None = None,
                  limit: int = 100) -> list[dict]:
    sql, params = "SELECT * FROM messages WHERE 1=1", []
    if case_id:
        sql += " AND case_id=?"
        params.append(case_id)
    if party:
        sql += " AND (sender=? OR recipient=?)"
        params += [party, party]
    sql += " ORDER BY sent_at DESC, msg_id DESC LIMIT ?"
    params.append(limit)
    return db.all(sql, tuple(params))