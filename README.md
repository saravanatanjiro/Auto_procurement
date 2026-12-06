# Homingo: Phase 1 Build Pack

Autonomous procure-to-pay agent, Phase 1: the kernel (old P0) and the first end-to-end workflow (old P1) in simulation mode with a deterministic template world. LLM-B, negotiation, rollback, real email and the advanced features come in later phases and plug into the extension points listed below.

Every module file is self-contained: purpose, imported contracts, math, complete code and tests. Hand one module file to one agent. Its only requirement is that the modules it lists under "Must already exist" are already in the project (paste their files in first). Each module's tests were also run with only those prerequisites present. All code in these files was executed: **120 tests pass**.

## 1. What Phase 1 delivers

A user types "I need 2 monitors for Engineering". The agent finds the item, creates the requisition, checks budget and policy, asks the right human to approve when needed, sends RFQs to three vendors, ranks the quotes, issues the PO, receives goods (including partial deliveries), matches the invoice against PO and receipt, pays on the due date, and keeps a full audit trail. Time is controlled from the UI. Five scenarios are covered: happy path, manager approval, over budget, partial delivery, invoice price mismatch.

## 2. Build order

| Wave | Modules (can be built in parallel within a wave) | Test-time prerequisites |
|---|---|---|
| 1 | M01 foundation | none |
| 2 | M02 case_store, M03 mailbox, M04 budget_policy, M05 catalog | M01 |
| 3 | M06 tool_gate, M07 escalation | M01, M02 |
| 4 | M08 intake | M01, M02, M04 to M07 |
| 5 | M09 sourcing | M01 to M08 |
| 6 | M10 fulfillment | M01 to M09 |
| 7 | M11 invoicing | M01 to M10 |
| 8 | M12 world | M01 to M11 |
| 9 | M13 agent | M01 to M12 |
| 10 | M14 api_ui | M01 to M13 |
| 11 | M15 acceptance | M01 to M14 |


The prerequisite column lists what must exist for the module's tests to run. Production imports are narrower; each module's "Imported contracts" section is exact.

| ID | Module | Must already exist |
|---|---|---|
| M01 | [Foundation](modules/M01_foundation.md) | none |
| M02 | [Case Store, Audit Log and State Machine](modules/M02_case_store.md) | M01 |
| M03 | [Simulated Mailbox](modules/M03_mailbox.md) | M01 |
| M04 | [Approval Policy and Budget Ledger](modules/M04_budget_policy.md) | M01 |
| M05 | [Catalog, Vendors and Seed Data](modules/M05_catalog.md) | M01 |
| M06 | [Tool Registry and Policy Gate](modules/M06_tool_gate.md) | M01, M02 |
| M07 | [Human-in-the-Loop Escalations](modules/M07_escalation.md) | M01, M02 |
| M08 | [Intake and Approval Routing](modules/M08_intake.md) | M01, M02, M04 to M07 |
| M09 | [Sourcing: RFQ, Quotes and Scoring](modules/M09_sourcing.md) | M01 to M08 |
| M10 | [Purchase Order and Goods Receipt](modules/M10_fulfillment.md) | M01 to M09 |
| M11 | [Invoice, Three-Way Match and Payment](modules/M11_invoicing.md) | M01 to M10 |
| M12 | [Scheduler, Time Control and Template World](modules/M12_world.md) | M01 to M11 |
| M13 | [LLM-A Agent Loop](modules/M13_agent.md) | M01 to M12 |
| M14 | [Bootstrap, HTTP API and Minimal UI](modules/M14_api_ui.md) | M01 to M13 |
| M15 | [Phase 1 Acceptance and Tool-Call Evaluation](modules/M15_acceptance.md) | M01 to M14 |

## 3. Project layout

```
Homingo/
  requirements.txt              pydantic>=2, fastapi, uvicorn, httpx, pytest
  homingo/
    __init__.py  foundation.py  case_store.py  mailbox.py  budget_policy.py  catalog.py
    tool_gate.py  escalation.py  intake.py  sourcing.py  fulfillment.py  invoicing.py
    world.py  agent.py  bootstrap.py  api.py  evalkit.py
    static/index.html
  tests/
    helpers_flow.py   test_m01_foundation.py ... test_m15_acceptance.py
```

Run tests from the project root: `python -m pytest -q`. Expected final result: `120 passed`.

## 4. Event bus (in-process, synchronous)

| Event | Emitted by | Handled by |
|---|---|---|
| RFQ_SENT | M09 | M12 schedules vendor quotes |
| QUOTES_COMPLETE | M09 | nobody yet (extension point) |
| PO_ISSUED | M10 | M12 schedules acknowledgement and delivery |
| GOODS_COMPLETE | M10 | M12 schedules the invoice |
| REMAINDER_REQUESTED | M10 | M12 schedules the remaining delivery |
| PAYMENT_SCHEDULED | M11 | M12 schedules the payment |
| INVOICE_CORRECTION_REQUESTED | M11 | M12 schedules a corrected invoice |
| ESCALATION_RESOLVED | M07 | M08 (approval, over budget), M10 (partial delivery), M11 (invoice variance) |

## 5. Tools the agent can call

`search_catalog`, `submit_pr`, `check_policy_and_budget` (M08) | `send_rfq`, `compare_quotes`, `select_vendor` (M09) | `create_po` (M10) | `run_three_way_match`, `schedule_payment` (M11) | `get_case_status` (M13). The agent cannot approve, decline or override anything; humans do that through the API or UI.

## 6. Shared test helper

Create this file as `tests/helpers_flow.py` before running the tests of M09, M10, M11, M12, M13 and M15. It is test code only.

### FILE: `tests/helpers_flow.py`

```python
"""Shared test helper: build a database with the modules that exist and drive a case through tools."""
import importlib

from homingo import (foundation as f, case_store as cs, budget_policy as bp, catalog,
                     escalation as es, tool_gate as tg)


def _opt(name):
    """Import homingo.<name> if that module file exists; skip it quietly if not."""
    try:
        return importlib.import_module(f"homingo.{name}")
    except ModuleNotFoundError as e:
        if e.name == f"homingo.{name}":
            return None
        raise


def make_db(world=False, agent=False):
    """Fresh in-memory DB wired with every available module M01-M11. world=True adds M12, agent=True adds M13."""
    d = f.Database()
    names = ["mailbox", "intake", "sourcing", "fulfillment", "invoicing"] + (["world"] if world else []) + (["agent"] if agent else [])
    opt = [m for m in (_opt(n) for n in names) if m]
    for m in [f, cs, bp, catalog, es] + opt:
        if hasattr(m, "init"):
            m.init(d)
    bp.seed(d)
    catalog.seed(d)
    f.clear_handlers()
    tg.clear_registry()
    for m in opt:
        if hasattr(m, "register"):
            m.register()
    return d


def run_until(db, case_id, state, max_steps=60):
    """Advance simulated time event by event until the case reaches `state`."""
    from homingo import world as w
    for _ in range(max_steps):
        if cs.get_case(db, case_id)["state"] == state:
            return
        if not w.advance_to_next_event(db)["processed"]:
            break
    assert cs.get_case(db, case_id)["state"] == state, cs.get_case(db, case_id)["state"]


def run(db, name, **kw):
    r = tg.execute_tool(db, name, kw, "AGENT")
    assert r["ok"], r
    return r["data"]


def new_case(db, item="ITM-002", qty=2, dept="ENG"):
    return run(db, "submit_pr", requester="alice", dept_id=dept, item_id=item, qty=qty,
               needed_by="2026-02-01", justification="need")["case_id"]


def quote_all(db, cid, prices=None):
    """Act as the world: every RFQ'd vendor quotes its price-factor price."""
    from homingo import sourcing
    case = cs.get_case(db, cid)
    item = catalog.get_item(db, case["item_id"])
    for r in db.all("SELECT vendor_id FROM rfqs WHERE case_id=? ORDER BY vendor_id", (cid,)):
        v = catalog.get_vendor(db, r["vendor_id"])
        unit = (prices or {}).get(v["vendor_id"], f.pct_of(item["ref_price_paise"], v["price_factor_bps"]))
        sourcing.record_quote(db, cid, v["vendor_id"], unit, v["shipping_fee_paise"],
                              v["lead_time_days"], v["payment_terms_days"])


def to_po(db, item="ITM-002", qty=2, dept="ENG"):
    cid = new_case(db, item, qty, dept)
    assert run(db, "check_policy_and_budget", case_id=cid)["decision"] == "AUTO_APPROVED"
    run(db, "send_rfq", case_id=cid)
    quote_all(db, cid)
    best = run(db, "compare_quotes", case_id=cid)["recommended_vendor_id"]
    run(db, "select_vendor", case_id=cid, vendor_id=best)
    po = run(db, "create_po", case_id=cid)
    return cid, po["po_id"]


def drive(db, cid, max_steps=80):
    """Act like a perfect LLM-A plus the clock: stop when a human is needed or the case is finished."""
    from homingo import world as w
    for _ in range(max_steps):
        st = cs.get_case(db, cid)["state"]
        if st in ("CLOSED", "REJECTED", "CANCELLED", "ESCALATED", "APPROVAL_PENDING"):
            return st
        if st == "PR_SUBMITTED":
            run(db, "check_policy_and_budget", case_id=cid)
        elif st == "APPROVED":
            run(db, "send_rfq", case_id=cid)
        elif st == "QUOTES_RECEIVED":
            best = run(db, "compare_quotes", case_id=cid)["recommended_vendor_id"]
            run(db, "select_vendor", case_id=cid, vendor_id=best)
        elif st == "VENDOR_SELECTED":
            run(db, "create_po", case_id=cid)
        elif st == "INVOICE_RECEIVED":
            run(db, "run_three_way_match", case_id=cid)
        elif st == "MATCHED":
            run(db, "schedule_payment", case_id=cid)
        elif not w.advance_to_next_event(db)["processed"]:
            return st
    raise AssertionError("drive did not finish")


def resolve(db, option, role, user):
    """Resolve the single open escalation."""
    e = es.list_escalations(db, status="OPEN")[0]
    return es.resolve_escalation(db, e["esc_id"], option, role, user)
```

## 7. Extension points left ready for later phases

| Later feature | Plugs in where |
|---|---|
| LLM-B world simulator, vendor generator, oracle, disruptions | replaces `homingo/world.py` handlers; same bus events and same `record_*` functions |
| Real email | replaces `mailbox.send_message` with the same signature |
| Vision invoice extraction | new function that ends by calling `invoicing.record_invoice` |
| Negotiation, budget advocacy | new tools registered through `tool_gate.register_tool`; new escalation reasons in `escalation.CATALOG` |
| Checkpoint, void, branch and compare | wraps `case_store` and `foundation.Database`; settings and events are already plain data |
| Real-time mode | set `clock_mode` to REAL; replace `world.advance_*` triggers with manual triggers |
| Plain-language layer, role dashboards | new API routes and UI panels reading `agent.build_context` |
