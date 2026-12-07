"""M14 wiring: create tables, seed data, register tools and event handlers for every module."""
from __future__ import annotations

from . import (agent, budget_policy, case_store, catalog, escalation, foundation, fulfillment, intake,
               invoicing, mailbox, sourcing, tool_gate, world)
from .foundation import Database, ABZEnterpriseError


def bootstrap(db: Database) -> Database:
    for m in (foundation, case_store, mailbox, budget_policy, catalog, escalation, sourcing,
              fulfillment, invoicing, world, agent):
        m.init(db)
    budget_policy.seed(db)
    catalog.seed(db)
    foundation.clear_handlers()
    tool_gate.clear_registry()
    for m in (intake, sourcing, fulfillment, invoicing, world, agent):
        m.register()
    return db