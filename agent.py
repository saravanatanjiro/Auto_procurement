"""P0-M8 Agent runtime: LLMClient interface, OpenAI-compatible client, scripted test double,
context builder and turn runner."""
from __future__ import annotations

import json
import os
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

import httpx

from . import case_store as cs
from . import tool_gate as tg
from .foundation import Database, ABZEnterpriseError, now_iso, pct_of, rupees
from pydantic import BaseModel, Field


@dataclass
class LLMResponse:
    content: str | None
    tool_calls: list[dict] | None


class LLMClient(ABC):
    @abstractmethod
    def chat(self, messages: list[dict], tools: list[dict] | None = None) -> LLMResponse:
        pass


class ScriptedLLM(LLMClient):
    """Test double: returns scripted responses in order."""

    def __init__(self, script: list[LLMResponse | dict]):
        self._script = [r if isinstance(r, LLMResponse) else LLMResponse(**r) for r in script]
        self._idx = 0

    def chat(self, messages: list[dict], tools: list[dict] | None = None) -> LLMResponse:
        if self._idx >= len(self._script):
            # Return a default response based on available tools
            if tools:
                for t in tools:
                    fname = t.get("function", {}).get("name", "")
                    if fname == "run_three_way_match":
                        return LLMResponse(content=None, tool_calls=[{"id": "call-match", "name": "run_three_way_match", "arguments": '{"case_id": "CASE-0001"}'}])
                    if fname == "schedule_payment":
                        return LLMResponse(content=None, tool_calls=[{"id": "call-pay", "name": "schedule_payment", "arguments": '{"case_id": "CASE-0001"}'}])
            return LLMResponse(content="The process is complete.", tool_calls=None)
        resp = self._script[self._idx]
        self._idx += 1
        return resp

    def generate(self, prompt: str) -> str:
        """Simple text generation for non-chat use cases (e.g., budget advocacy)."""
        resp = self.chat([{"role": "user", "content": prompt}], None)
        return resp.content or ""


class OpenAICompatClient(LLMClient):
    """Provider-neutral client for OpenAI-compatible /chat/completions endpoints."""

    def __init__(self, base_url: str | None = None, api_key: str | None = None,
                 model: str | None = None, timeout_s: float = 60.0):
        self.base_url = base_url or os.getenv("LLM_BASE_URL", "http://localhost:11434/v1")
        self.api_key = api_key or os.getenv("LLM_API_KEY", "ollama")
        self.model = model or os.getenv("LLM_MODEL", "llama3")
        self.timeout_s = timeout_s
        self._client = httpx.Client(timeout=timeout_s)

    def chat(self, messages: list[dict], tools: list[dict] | None = None) -> LLMResponse:
        payload = {"model": self.model, "messages": messages, "temperature": 0}
        if tools:
            payload["tools"] = [{"type": "function", "function": t} for t in tools]
            payload["tool_choice"] = "auto"

        headers = {"Authorization": f"Bearer {self.api_key}"}
        r = self._client.post(f"{self.base_url}/chat/completions", json=payload, headers=headers)
        r.raise_for_status()
        data = r.json()

        choice = data["choices"][0]
        msg = choice.get("message", {})
        content = msg.get("content")
        tool_calls = msg.get("tool_calls")

        if tool_calls:
            # Normalize to our format
            normalized = []
            for tc in tool_calls:
                fn = tc.get("function", {})
                normalized.append({
                    "id": tc.get("id", ""),
                    "name": fn.get("name", ""),
                    "arguments": fn.get("arguments", "{}"),
                })
            return LLMResponse(content=content, tool_calls=normalized)

        # Check for text-form tool call
        if content:
            parsed = parse_text_tool_call(content)
            if parsed:
                return LLMResponse(content=None, tool_calls=[parsed])

        return LLMResponse(content=content, tool_calls=None)


def parse_text_tool_call(text: str) -> dict | None:
    """Extract a JSON tool call from free text if it looks like one."""
    text = text.strip()
    if not text.startswith("{"):
        return None
    try:
        obj = json.loads(text)
        if isinstance(obj, dict) and "tool" in obj and "arguments" in obj:
            return {"id": "text-call", "name": obj["tool"], "arguments": json.dumps(obj["arguments"])}
    except json.JSONDecodeError:
        pass
    return None


# ---------- context builder ----------
SYSTEM_PROMPT = """You are the autonomous P2P agent for ABZ Enterprise. You act on behalf of the organization
to procure goods and services through a structured process. You have access to tools for each
stage of the procurement lifecycle. Follow the principles:

1. HONESTY: Never fabricate data. If you don't know, say so or use the appropriate tool.
2. PROCESS: Advance the case through the defined states. Do not skip stages.
3. POLICY: Respect budgets, approval rules, and vendor selection criteria.
4. CLARITY: Ask the user for missing required information rather than guessing.
5. AUDIT: Every action is recorded. Explain your reasoning in plain language.

You will receive the current case context, the available tools, and the user's message.
Decide what to do and call the appropriate tools. When no tool is needed, reply directly."""

NEXT_ACTION = {
    "INTAKE": "Identify what the user needs. Use search_catalog to find items, then submit_pr to create a requisition.",
    "PR_SUBMITTED": "Call check_policy_and_budget to verify budget and approval requirements.",
    "APPROVAL_PENDING": "Wait for human approval (escalation). You cannot proceed until resolved.",
    "APPROVED": "Send RFQs to vendors with send_rfq.",
    "RFQ_SENT": "Wait for quotes. You can call compare_quotes once quotes arrive.",
    "QUOTES_RECEIVED": "Call compare_quotes to rank them, then select_vendor to pick the best.",
    "VENDOR_SELECTED": "Create the purchase order with create_po.",
    "PO_ISSUED": "Wait for vendor acknowledgment and delivery.",
    "PARTIAL_RECEIVED": "Wait for remaining goods or handle remainder.",
    "GOODS_COMPLETE": "Wait for the vendor invoice.",
    "INVOICE_RECEIVED": "Run the three-way match with run_three_way_match.",
    "MATCHED": "Schedule payment with schedule_payment.",
    "PAYMENT_SCHEDULED": "Wait for payment execution.",
    "CLOSED": "The case is complete. Inform the user.",
    "REJECTED": "The case was rejected. Inform the user.",
    "CANCELLED": "The case was cancelled. Inform the user.",
}


def _case_snapshot(db: Database, case_id: str) -> dict:
    case = cs.get_case(db, case_id)
    if not case:
        return {}

    # Money fields with display
    est = case.get("est_total_paise")
    snap = {
        "case_id": case["case_id"],
        "state": case["state"],
        "requester": case["requester"],
        "item_id": case.get("item_id"),
        "qty": case.get("qty"),
        "dept_id": case.get("dept_id"),
        "needed_by": case.get("needed_by"),
        "justification": case.get("justification"),
        "est_total_display": rupees(est) if est else None,
        "po_id": case.get("po_id"),
        "vendor_id": case.get("vendor_id"),
    }

    # Open escalation
    esc = db.one("SELECT * FROM escalations WHERE case_id=? AND status='OPEN'", (case_id,))
    if esc:
        snap["escalation"] = {
            "reason_code": esc["reason_code"],
            "required_role": esc["required_role"],
            "payload": json.loads(esc["payload"] or "{}"),
        }

    # Last 5 audit events
    events = cs.list_events(db, case_id)
    snap["recent_events"] = [
        {"actor": e["actor"], "code": e["kind"], "payload": e["payload"]}
        for e in events[-5:]
    ]

    return snap


def build_context(db: Database, case_id: str | None) -> dict:
    """Assemble the context the LLM sees each turn."""
    ctx = {"system_prompt": SYSTEM_PROMPT, "tools": []}
    if case_id:
        ctx["case"] = _case_snapshot(db, case_id)
        state = ctx["case"].get("state")
        if state and state in NEXT_ACTION:
            ctx["next_action"] = NEXT_ACTION[state]
        # Tool specs for current state
        tools = tg.tool_specs(state)
        ctx["tools"] = tools
    else:
        # No case yet - provide intake tools (search_catalog, submit_pr)
        ctx["tools"] = tg.tool_specs(None)
    # Last 8 chat messages for this case (if any)
    if case_id:
        rows = db.all("""
            SELECT sender, body AS content FROM messages
            WHERE case_id=? ORDER BY sent_at DESC LIMIT 8
        """, (case_id,))
        ctx["chat_history"] = list(reversed([{"role": r["sender"], "content": r["content"]} for r in rows]))
    else:
        ctx["chat_history"] = []
    return ctx


from . import mailbox

def _append_chat(db: Database, case_id: str | None, role: str, content: str) -> None:
    if not case_id:
        return
    mailbox.send_message(db, case_id=case_id, sender=role, recipient="ALL", subject="Chat", body=content)


def run_agent_turn(db: Database, llm: LLMClient, case_id: str | None,
                   text: str, source: str, max_iterations: int = 8) -> dict:
    """Run one agent turn: build context, call LLM, execute tools, repeat."""
    trace = []
    current_case_id = case_id

    for iteration in range(max_iterations):
        ctx = build_context(db, current_case_id)

        # Build messages
        messages = [{"role": "system", "content": ctx["system_prompt"]}]
        if ctx.get("case"):
            messages.append({"role": "system", "content": f"CONTEXT: {json.dumps(ctx['case'])}"})
        if ctx.get("next_action"):
            messages.append({"role": "system", "content": f"NEXT ACTION: {ctx['next_action']}"})
        for ch in ctx.get("chat_history", []):
            messages.append(ch)
        messages.append({"role": "user", "content": f"MESSAGE FROM {source}: {text}"})

        # Call LLM
        resp = llm.chat(messages, ctx.get("tools"))
        trace.append({"iteration": iteration, "response": {"content": resp.content, "tool_calls": resp.tool_calls}})

        if resp.tool_calls:
            # Execute each tool call
            for tc in resp.tool_calls:
                name = tc.get("name", "")
                args = tc.get("arguments", "{}")
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except json.JSONDecodeError:
                        args = {}
                result = tg.execute_tool(db, name, args, "AGENT")
                trace.append({"tool_call": {"name": name, "arguments": args}, "result": result})
                # If tool created a case, track it
                if result.get("data", {}).get("case_id"):
                    current_case_id = result["data"]["case_id"]
            # Loop again with tool results
            text = "Tool results: " + json.dumps([t for t in trace if "tool_call" in t])
            continue

        # No tool calls - final reply
        if resp.content:
            _append_chat(db, current_case_id, "assistant", resp.content)
        return {"reply": resp.content or "", "case_id": current_case_id, "trace": trace}

    # Iteration cap hit
    msg = "Agent iteration limit reached. Please try again or contact admin."
    _append_chat(db, current_case_id, "assistant", msg)
    return {"reply": msg, "case_id": current_case_id, "trace": trace}


def get_case_status(db: Database, case_id: str) -> dict:
    """Agent tool: return full current case status for the user."""
    case = cs.get_case(db, case_id)
    if not case:
        raise ABZEnterpriseError("NOT_FOUND", f"case {case_id} not found")
    events = cs.list_events(db, case_id)
    return {
        "case": case,
        "events": [{"actor": e["actor"], "code": e["kind"], "payload": e["payload"]}
                   for e in events],
    }


def init(db: Database) -> None:
    """No schema needed for agent module."""
    pass


def register() -> None:
    class CaseStatusArgs(BaseModel):
        case_id: str

    tg.register_tool(tg.Tool("get_case_status", "Read the full current status of a case.",
                             CaseStatusArgs, lambda db, a: get_case_status(db, a.case_id)))