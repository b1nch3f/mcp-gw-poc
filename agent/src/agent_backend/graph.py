r"""The agent's LangGraph graph.

    model --tool_use--> tools --(any pending?)--> await_approval --> ... --> finish_tools --> model
      |                   \--(none pending)----------------------------> finish_tools --> model
      +--end_turn / refusal / max_tokens--> END

Calls to Claude use the official Anthropic SDK. When the gateway answers
PENDING_APPROVAL, the graph pauses in await_approval (a LangGraph
interrupt) until the request reaches a final state; the outcome then becomes
the tool result the model sees. await_approval has no side effects, because
LangGraph re-runs an interrupted node when it resumes. Tools are called only
in the tools node, which never re-runs.
"""

from __future__ import annotations

import contextvars
import operator
from typing import Annotated, Any, Awaitable, Callable, TypedDict

import anthropic
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from agent_backend.config import settings
from agent_backend.gateway import Gateway, ToolResult

SYSTEM_PROMPT = """You help employees check and reboot network routers using the tools provided.

Use only the device the employee names, and ask if it is unclear. Report outcomes exactly as the tool results give them: say an action succeeded only if its result says SUCCEEDED. Keep replies short."""


class PendingCall(TypedDict, total=False):
    tool_use_id: str
    name: str
    content: str
    is_error: bool
    execution_id: str  # set while waiting for confirmation and the outcome


class State(TypedDict):
    messages: Annotated[list[dict[str, Any]], operator.add]
    calls: list[PendingCall]
    transcript: Annotated[list[dict[str, Any]], operator.add]


# Per-request values. Kept out of graph state so tokens are never checkpointed.
current_gateway: contextvars.ContextVar[Gateway] = contextvars.ContextVar("gateway")
current_tools: contextvars.ContextVar[list[dict[str, Any]]] = contextvars.ContextVar("tools")

ModelCall = Callable[[list[dict[str, Any]], list[dict[str, Any]]], Awaitable[Any]]


def anthropic_model() -> ModelCall:
    client = anthropic.AsyncAnthropic()  # ANTHROPIC_API_KEY from the environment

    async def call(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Any:
        return await client.messages.create(
            model=settings.model,
            max_tokens=16000,
            system=SYSTEM_PROMPT,
            tools=tools,
            messages=messages,
            output_config={"effort": settings.effort},
            cache_control={"type": "ephemeral"},
        )

    return call


def _block(b: Any) -> dict[str, Any]:
    # Keep every block, thinking included, exactly as returned.
    return b.to_dict() if hasattr(b, "to_dict") else dict(b)


def build(call_model: ModelCall, checkpointer: Any | None = None):
    async def model(state: State) -> dict[str, Any]:
        response = await call_model(state["messages"], current_tools.get())
        content = [_block(b) for b in response.content]
        events: list[dict[str, Any]] = []
        text = "\n".join(b["text"] for b in content if b.get("type") == "text" and b.get("text"))
        if text:
            events.append({"role": "assistant", "text": text})
        if response.stop_reason == "refusal":
            events.append({"role": "notice", "text": "The model declined this request."})
        elif response.stop_reason == "max_tokens":
            events.append({"role": "notice", "text": "The reply was cut off."})
        return {"messages": [{"role": "assistant", "content": content}], "transcript": events}

    def after_model(state: State) -> str:
        last = state["messages"][-1]["content"]
        return "tools" if any(b.get("type") == "tool_use" for b in last) else END

    async def tools(state: State) -> dict[str, Any]:
        gateway = current_gateway.get()
        calls: list[PendingCall] = []
        events: list[dict[str, Any]] = []
        for b in state["messages"][-1]["content"]:
            if b.get("type") != "tool_use":
                continue
            events.append({"role": "tool", "name": b["name"], "input": b.get("input", {})})
            try:
                r: ToolResult = await gateway.call_tool(b["name"], b.get("input") or {})
            except Exception as e:  # report, never retry
                calls.append({"tool_use_id": b["id"], "name": b["name"], "content": f"Tool call failed: {e}", "is_error": True})
                continue
            if r.status == "PENDING" and r.structured.get("execution_id"):
                calls.append({"tool_use_id": b["id"], "name": b["name"], "execution_id": r.structured["execution_id"]})
                events.append({"role": "approval_required", "execution_id": r.structured["execution_id"], "name": b["name"]})
            else:
                calls.append({"tool_use_id": b["id"], "name": b["name"], "content": r.for_model(), "is_error": r.is_error})
        return {"calls": calls, "transcript": events}

    def after_tools(state: State) -> str:
        return "await_approval" if any("content" not in c for c in state["calls"]) else "finish_tools"

    def await_approval(state: State) -> dict[str, Any]:
        calls = [dict(c) for c in state["calls"]]
        waiting = next(c for c in calls if "content" not in c)
        # Pauses here until the app resumes with the request's final result.
        outcome: dict[str, Any] = interrupt({"execution_id": waiting["execution_id"], "name": waiting["name"]})
        waiting["content"] = outcome["content"]
        waiting["is_error"] = outcome.get("is_error", False)
        return {"calls": calls, "transcript": [{"role": "outcome", "execution_id": waiting["execution_id"],
                                                 "status": outcome.get("status", "")}]}

    def finish_tools(state: State) -> dict[str, Any]:
        results = [{"type": "tool_result", "tool_use_id": c["tool_use_id"], "content": c["content"],
                    **({"is_error": True} if c.get("is_error") else {})} for c in state["calls"]]
        # All results in one user message.
        return {"messages": [{"role": "user", "content": results}], "calls": []}

    g = StateGraph(State)
    g.add_node("model", model)
    g.add_node("tools", tools)
    g.add_node("await_approval", await_approval)
    g.add_node("finish_tools", finish_tools)
    g.add_edge(START, "model")
    g.add_conditional_edges("model", after_model, ["tools", END])
    g.add_conditional_edges("tools", after_tools, ["await_approval", "finish_tools"])
    g.add_conditional_edges("await_approval", after_tools, ["await_approval", "finish_tools"])
    g.add_edge("finish_tools", "model")
    return g.compile(checkpointer=checkpointer or InMemorySaver())
