"""M06 tool registry, executor and policy gate. LLM proposes, this code disposes."""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable

from pydantic import BaseModel

from . import case_store
from .foundation import Database, ABZEnterpriseError


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    args_model: type[BaseModel]
    handler: Callable[[Database, Any], dict]
    actors: frozenset = frozenset({"AGENT"})
    allowed_states: frozenset | None = None  # when set, args must contain case_id


REGISTRY: dict[str, Tool] = {}


def register_tool(tool: Tool) -> None:
    REGISTRY[tool.name] = tool


def clear_registry() -> None:
    REGISTRY.clear()


def _err(code: str, message: str) -> dict:
    return {"ok": False, "error": {"code": code, "message": message}}


def execute_tool(db: Database, name: str, raw_args: dict | str, actor: str) -> dict:
    """Validate, authorize, run inside one transaction, audit. Never raises."""
    tool = REGISTRY.get(name)
    if tool is None:
        return _err("UNKNOWN_TOOL", f"no tool named {name}")
    if actor not in tool.actors:
        return _err("POLICY_DENIED", f"{actor} may not call {name}")
    try:
        if isinstance(raw_args, str):
            raw_args = json.loads(raw_args or "{}")
        if not isinstance(raw_args, dict):
            raise ValueError("arguments must be a JSON object")
        args = tool.args_model(**raw_args)
    except (ValueError, TypeError) as e:
        return _err("VALIDATION", str(e).replace("\n", " ")[:400])
    case_id = getattr(args, "case_id", None)
    try:
        with db.tx():
            if tool.allowed_states is not None:
                state = case_store.get_case(db, case_id)["state"]
                if state not in tool.allowed_states:
                    raise HomingoError(
                        "ILLEGAL_STATE",
                        f"{name} is not allowed in state {state}; allowed: {sorted(tool.allowed_states)}")
            result = {"ok": True, "data": tool.handler(db, args)}
    except HomingoError as e:
        result = _err(e.code, e.message)
    log_case = case_id or (result.get("data") or {}).get("case_id")
    case_store.append_event(db, log_case, actor, "TOOL_CALL",
                            {"tool": name, "args": raw_args, "ok": result["ok"],
                             "error": result.get("error")})
    return result


def _strip_titles(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: _strip_titles(v) for k, v in node.items() if k != "title"}
    if isinstance(node, list):
        return [_strip_titles(v) for v in node]
    return node


def tool_specs(state: str | None) -> list[dict]:
    """OpenAI-format tool list visible to the agent in the given case state."""
    out = []
    for t in sorted(REGISTRY.values(), key=lambda t: t.name):
        if "AGENT" not in t.actors:
            continue
        if t.allowed_states is not None and (state is None or state not in t.allowed_states):
            continue
        out.append({"type": "function", "function": {
            "name": t.name, "description": t.description,
            "parameters": _strip_titles(t.args_model.model_json_schema())}})
    return out