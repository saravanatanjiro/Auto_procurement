"""M14 HTTP API (FastAPI) and static UI host. Run: uvicorn abz_enterprise.api:create_app --factory --port 8000"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import agent, case_store as cs, escalation, mailbox, world
from .bootstrap import bootstrap
from .foundation import Database, ABZEnterpriseError, get_setting, now_iso, set_setting


ALLOWED_SETTINGS = ["scenario", "match_tolerance_bps", "match_tolerance_abs_paise", "quote_delay_hours",
                    "ack_delay_hours", "invoice_delay_hours", "remainder_delay_hours", "rfq_vendor_count",
                    "max_agent_iterations"]
SCENARIOS = ["HAPPY", "PRICE_MISMATCH", "PARTIAL_DELIVERY"]
USER_NAMES = {"REQUESTER": "alice", "MANAGER": "meera", "FINANCE": "farhan"}


class ChatIn(BaseModel):
    text: str = Field(min_length=1)
    case_id: str | None = None
    role: str = "REQUESTER"


class ResolveIn(BaseModel):
    option: str
    role: str
    user_name: str | None = None


class AdvanceIn(BaseModel):
    hours: int = Field(gt=0, le=24 * 365)


class SettingIn(BaseModel):
    key: str
    value: Any


class SmartScriptedLLM(agent.LLMClient):
    """Scripted LLM that adapts to the actual case state and available tools.

    Now actually reads and responds to user messages instead of running a fixed script.
    """

    def __init__(self):
        self._call_count = 0

    def chat(self, messages: list[dict], tools: list[dict] | None = None) -> agent.LLMResponse:
        self._call_count += 1

        # Extract case info from messages
        case_id = None
        case_state = None
        for msg in messages:
            if msg.get("role") == "system" and "CONTEXT:" in msg.get("content", ""):
                try:
                    ctx_str = msg["content"].split("CONTEXT:")[1].strip()
                    ctx = json.loads(ctx_str)
                    case_id = ctx.get("case_id")
                    case_state = ctx.get("state")
                except:
                    pass

        # Get the most recent user message
        user_message = ""
        for msg in reversed(messages):
            if msg.get("role") == "user":
                user_message = msg.get("content", "")
                break

        # Build tool name map
        tool_names = []
        if tools:
            for t in tools:
                fname = t.get("function", {}).get("name", "")
                tool_names.append(fname)

        # ---- NEW: Actually respond to user messages ----

        # If no case_id yet, parse the user's intent from their message
        if not case_id:
            text_lower = user_message.lower().strip()

            # If user asks about status/check, tell them no case is open
            if any(kw in text_lower for kw in ["status", "check", "what", "how", "where", "case", "progress"]):
                return agent.LLMResponse(
                    content="You don't have any active procurement cases. Type what you need (e.g., 'I need 2 laptops for Engineering') to start a new request.",
                    tool_calls=None
                )

            # If user mentions specific items they want to procure
            if any(kw in text_lower for kw in ["laptop", "computer", "pc", "monitor", "printer", "server"]):
                # Start catalog search
                return agent.LLMResponse(
                    content=None,
                    tool_calls=[{"id": f"call-{self._call_count}", "name": "search_catalog", "arguments": '{"query": "laptop"}'}]
                )

            # If user mentions budget, approval, or other questions about existing process
            if any(kw in text_lower for kw in ["budget", "approve", "escalation", "vendor", "order", "payment"]):
                # No case open - explain what we can do
                return agent.LLMResponse(
                    content="I can help you procure items through our P2P process. Type what you need (e.g., 'I need 2 laptops for Engineering') to start, or ask 'What cases do I have?' to see existing requests.",
                    tool_calls=None
                )

            # Default: ask what they need
            return agent.LLMResponse(
                content="I can help you procure items through our P2P process. What do you need? (e.g., 'I need 2 laptops for Engineering')",
                tool_calls=None
            )

        # ---- WITH case_id: use state-based flow as before ----
        # State-based decisions
        if case_state == "INTAKE" or case_state is None:
            if "search_catalog" in tool_names:
                return agent.LLMResponse(content=None, tool_calls=[{"id": f"call-{self._call_count}", "name": "search_catalog", "arguments": '{"query": "laptop"}'}])
            if "submit_pr" in tool_names:
                return agent.LLMResponse(content=None, tool_calls=[{"id": f"call-{self._call_count}", "name": "submit_pr", "arguments": '{"requester": "alice", "item_id": "ITM-001", "qty": 2, "dept_id": "ENG", "needed_by": "2026-01-15", "justification": "New hires need laptops"}'}])
            return agent.LLMResponse(content="Please specify what you need to procure.", tool_calls=None)

        elif case_state == "PR_SUBMITTED":
            if "check_policy_and_budget" in tool_names:
                return agent.LLMResponse(content=None, tool_calls=[{"id": f"call-{self._call_count}", "name": "check_policy_and_budget", "arguments": f'{"case_id": "{case_id}"}'}])
            return agent.LLMResponse(content="PR submitted. Waiting for budget check.", tool_calls=None)

        elif case_state == "APPROVAL_PENDING":
            return agent.LLMResponse(content="Waiting for manager approval. An escalation has been created.", tool_calls=None)

        elif case_state == "APPROVED":
            if "send_rfq" in tool_names:
                return agent.LLMResponse(content=None, tool_calls=[{"id": f"call-{self._call_count}", "name": "send_rfq", "arguments": f'{"case_id": "{case_id}"}'}])
            return agent.LLMResponse(content="PR approved. Sending RFQ to vendors.", tool_calls=None)

        elif case_state == "RFQ_SENT":
            return agent.LLMResponse(content="RFQ sent. Waiting for vendor quotes.", tool_calls=None)

        elif case_state == "QUOTES_RECEIVED":
            has_compared = False
            for msg in reversed(messages):
                if "compare_quotes" in msg.get("content", ""):
                    has_compared = True
                    break

            if has_compared and "select_vendor" in tool_names:
                return agent.LLMResponse(content=None, tool_calls=[{"id": f"call-{self._call_count}", "name": "select_vendor", "arguments": f'{"case_id": "{case_id}", "vendor_id": "V-002"}'}])
            elif "compare_quotes" in tool_names:
                return agent.LLMResponse(content=None, tool_calls=[{"id": f"call-{self._call_count}", "name": "compare_quotes", "arguments": f'{"case_id": "{case_id}"}'}])
            return agent.LLMResponse(content="Quotes received. Selecting vendor.", tool_calls=None)

        elif case_state == "VENDOR_SELECTED":
            if "create_po" in tool_names:
                return agent.LLMResponse(content=None, tool_calls=[{"id": f"call-{self._call_count}", "name": "create_po", "arguments": f'{"case_id": "{case_id}"}'}])
            return agent.LLMResponse(content="Vendor selected. Creating purchase order.", tool_calls=None)

        elif case_state in ["PO_ISSUED", "PO_ACKNOWLEDGED", "PARTIAL_RECEIVED"]:
            return agent.LLMResponse(content="Purchase order acknowledged. Waiting for delivery. Use time advance to progress.", tool_calls=None)

        elif case_state in ["GOODS_RECEIVED", "GOODS_COMPLETE"]:
            return agent.LLMResponse(content="Goods received. Waiting for vendor invoice.", tool_calls=None)

        elif case_state == "INVOICE_RECEIVED":
            if "run_three_way_match" in tool_names:
                return agent.LLMResponse(content=None, tool_calls=[{"id": f"call-{self._call_count}", "name": "run_three_way_match", "arguments": f'{"case_id": "{case_id}"}'}])
            return agent.LLMResponse(content="Invoice received. Running three-way match.", tool_calls=None)

        elif case_state == "MATCHED":
            if "schedule_payment" in tool_names:
                return agent.LLMResponse(content=None, tool_calls=[{"id": f"call-{self._call_count}", "name": "schedule_payment", "arguments": f'{"case_id": "{case_id}"}'}])
            return agent.LLMResponse(content="Three-way match passed. Scheduling payment.", tool_calls=None)

        elif case_state == "PAYMENT_SCHEDULED":
            return agent.LLMResponse(content="Payment scheduled. Waiting for payment execution.", tool_calls=None)

        elif case_state in ["CLOSED", "REJECTED", "CANCELLED"]:
            return agent.LLMResponse(content=f"Case is {case_state}.", tool_calls=None)

        # Default
        if "run_three_way_match" in tool_names:
            return agent.LLMResponse(content=None, tool_calls=[{"id": f"call-{self._call_count}", "name": "run_three_way_match", "arguments": f'{"case_id": "{case_id}"}'}])
        if "schedule_payment" in tool_names:
            return agent.LLMResponse(content=None, tool_calls=[{"id": f"call-{self._call_count}", "name": "schedule_payment", "arguments": f'{"case_id": "{case_id}"}'}])

        return agent.LLMResponse(content="I'm not sure what to do next. Please check the case status.", tool_calls=None)


    def generate(self, prompt: str) -> str:
        return "Scripted response for: " + prompt[:50]


def create_app(db: Database | None = None, llm: Any = None) -> FastAPI:
    db = bootstrap(db or Database(os.environ.get("ABZ_ENTERPRISE_DB", "abz_enterprise.db")))
    if llm is None and os.environ.get("ABZ_ENTERPRISE_LLM_BASE_URL"):
        llm = agent.OpenAICompatClient(os.environ["ABZ_ENTERPRISE_LLM_BASE_URL"], os.environ.get("ABZ_ENTERPRISE_LLM_MODEL", "local"),
                                       os.environ.get("ABZ_ENTERPRISE_LLM_API_KEY", ""))
    # Fallback: use a smart scripted LLM for demo purposes if no external LLM configured
    if llm is None:
        llm = SmartScriptedLLM()
    app = FastAPI(title="ABZ Enterprise")

    def guard(fn):
        try:
            return fn()
        except HomingoError as e:
            status = {"NOT_FOUND": 404, "POLICY_DENIED": 403}.get(e.code, 400)
            raise HTTPException(status, {"code": e.code, "message": e.message})

    def agent_turns(case_ids: list[str], text: str) -> list[dict]:
        out = []
        if llm is None:
            return out
        for cid in case_ids:
            try:
                out.append(agent.run_agent_turn(db, llm, cid, text, source="SYSTEM"))
            except Exception as e:  # network or model failure must not break the API call
                out.append({"case_id": cid, "reply": "", "trace": [], "error": str(e)})
        return out

    @app.get("/")
    def index():
        return FileResponse(Path(__file__).parent / "static" / "index.html")

    @app.get("/api/state")
    def state():
        return {"now": now_iso(db), "llm_configured": llm is not None, "scenarios": SCENARIOS,
                "settings": {k: get_setting(db, k) for k in ALLOWED_SETTINGS},
                "pending_events": world.pending_events(db)[:10]}

    @app.post("/api/settings")
    def settings(body: SettingIn):
        if body.key not in ALLOWED_SETTINGS:
            raise HTTPException(400, {"code": "VALIDATION", "message": "setting not editable"})
        if body.key == "scenario" and body.value not in SCENARIOS:
            raise HTTPException(400, {"code": "VALIDATION", "message": f"scenario must be one of {SCENARIOS}"})
        if body.key == "quote_delay_hours":
            ok = isinstance(body.value, list) and body.value and all(isinstance(v, int) and v > 0 for v in body.value)
        elif body.key == "scenario":
            ok = True
        else:
            ok = isinstance(body.value, int) and not isinstance(body.value, bool) and body.value >= 0
        if not ok:
            raise HTTPException(400, {"code": "VALIDATION", "message": "invalid value"})
        set_setting(db, body.key, body.value)
        return {"key": body.key, "value": body.value}

    @app.post("/api/chat")
    def chat(body: ChatIn):
        if llm is None:
            raise HTTPException(503, {"code": "LLM_NOT_CONFIGURED", "message": "set ABZ_ENTERPRISE_LLM_BASE_URL"})
        if body.role not in USER_NAMES:
            raise HTTPException(400, {"code": "VALIDATION", "message": "unknown role"})
        who = f"USER {USER_NAMES[body.role]} ({body.role})"
        return guard(lambda: agent.run_agent_turn(db, llm, body.case_id, body.text, source=who))

    @app.get("/api/cases")
    def cases():
        return [{"case_id": c["case_id"], "state": c["state"], "item_id": c["item_id"], "qty": c["qty"],
                 "dept_id": c["dept_id"]} for c in cs.list_cases(db)]

    @app.get("/api/cases/{case_id}")
    def case_detail(case_id: str):
        return guard(lambda: {"context": agent.build_context(db, case_id), "events": cs.list_events(db, case_id)})

    @app.get("/api/messages")
    def messages(case_id: str | None = None):
        return mailbox.list_messages(db, case_id=case_id, limit=50)

    @app.get("/api/escalations")
    def escalations(status: str | None = "OPEN"):
        return escalation.list_escalations(db, status=status)

    @app.post("/api/escalations/{esc_id}/resolve")
    def resolve(esc_id: str, body: ResolveIn):
        name = body.user_name or USER_NAMES.get(body.role, body.role.lower())
        esc = guard(lambda: escalation.resolve_escalation(db, esc_id, body.option, body.role, name))
        text = f"Escalation {esc_id} ({esc['reason_code']}) was resolved by {body.role} with option {body.option}."
        return {"escalation": esc, "agent_turns": agent_turns([esc["case_id"]], text)}

    @app.post("/api/time/advance")
    def advance(body: AdvanceIn):
        res = guard(lambda: world.advance_time(db, body.hours))
        text = "Simulation time advanced. Events: " + ", ".join(p["kind"] for p in res["processed"])
        return {**res, "agent_turns": agent_turns(res["case_ids"], text)}

    @app.post("/api/time/next")
    def advance_next():
        res = guard(lambda: world.advance_to_next_event(db))
        text = "Simulation time advanced. Events: " + ", ".join(p["kind"] for p in res["processed"])
        return {**res, "agent_turns": agent_turns(res["case_ids"], text)}

    return app