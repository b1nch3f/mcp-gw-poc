"""HTTP API for the chat UI.

    POST /v1/threads                        start a conversation
    POST /v1/threads/{id}/messages          {"text"}: send a message
    GET  /v1/threads/{id}                   transcript and state; also checks a waiting action
    POST /v1/threads/{id}/approval          {"execution_id", "credential"}: pass on the passkey confirmation

Every call needs the employee's chat token. Threads belong to the employee
who started them. Approval cards are never drawn from this API: the chat UI
gets them from the gateway (agent_architecture.design.md §4).
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from langgraph.types import Command
from pydantic import BaseModel, Field

from agent_backend import graph as agent_graph
from agent_backend.auth import AuthError, Employee, gateway_token, verify_chat_token
from agent_backend.config import settings
from agent_backend.gateway import FINAL_STATES, Gateway, GatewayError

app = FastAPI(title="agent-backend")
app.add_middleware(CORSMiddleware, allow_origins=[settings.allowed_origin], allow_methods=["GET", "POST"],
                   allow_headers=["Authorization", "Content-Type"])

graph = agent_graph.build(agent_graph.anthropic_model())
owners: dict[str, str] = {}  # thread_id -> employee subject (in memory: PoC, single replica)
locks: dict[str, asyncio.Lock] = {}


def employee(authorization: str | None = Header(default=None)) -> Employee:
    try:
        return verify_chat_token(authorization)
    except AuthError as e:
        raise HTTPException(status_code=401, detail=str(e)) from None


def _config(thread_id: str) -> dict[str, Any]:
    return {"configurable": {"thread_id": thread_id}}


def _own(thread_id: str, who: Employee) -> None:
    if owners.get(thread_id) != who.subject:
        raise HTTPException(status_code=404, detail="no such conversation")


async def _context(who: Employee, with_tools: bool) -> Gateway:
    try:
        gw = Gateway(await gateway_token(who))
        agent_graph.current_gateway.set(gw)
        agent_graph.current_tools.set(await gw.list_tools() if with_tools else [])
        return gw
    except (AuthError, GatewayError) as e:
        raise HTTPException(status_code=502, detail=f"cannot reach the MCP gateway: {e}") from None


def _waiting(thread_id: str) -> dict[str, Any] | None:
    snap = graph.get_state(_config(thread_id))
    for task in snap.tasks:
        for i in task.interrupts:
            return i.value
    return None


def _view(thread_id: str, status: str | None = None) -> dict[str, Any]:
    snap = graph.get_state(_config(thread_id))
    waiting = _waiting(thread_id)
    return {
        "thread_id": thread_id,
        "transcript": snap.values.get("transcript", []),
        "waiting_for": waiting,  # {"execution_id", "name"} while an action is pending
        "action_status": status,
    }


class NewMessage(BaseModel):
    text: str = Field(min_length=1, max_length=4000)


class Approval(BaseModel):
    execution_id: str
    credential: dict[str, Any]


@app.post("/v1/threads")
async def new_thread(who: Employee = Depends(employee)) -> dict[str, Any]:
    thread_id = "th-" + uuid.uuid4().hex
    owners[thread_id] = who.subject
    return {"thread_id": thread_id, "transcript": [], "waiting_for": None, "action_status": None}


@app.post("/v1/threads/{thread_id}/messages")
async def send(thread_id: str, msg: NewMessage, who: Employee = Depends(employee)) -> dict[str, Any]:
    _own(thread_id, who)
    async with locks.setdefault(thread_id, asyncio.Lock()):
        if _waiting(thread_id):
            raise HTTPException(status_code=409, detail="an action in this conversation is still waiting for its outcome")
        await _context(who, with_tools=True)
        await graph.ainvoke({"messages": [{"role": "user", "content": msg.text}],
                             "transcript": [{"role": "user", "text": msg.text}], "calls": []}, _config(thread_id))
        return _view(thread_id)


@app.get("/v1/threads/{thread_id}")
async def get_thread(thread_id: str, who: Employee = Depends(employee)) -> dict[str, Any]:
    """Also checks a waiting action once; when it has a final result, the conversation continues."""
    _own(thread_id, who)
    async with locks.setdefault(thread_id, asyncio.Lock()):
        waiting = _waiting(thread_id)
        if not waiting:
            return _view(thread_id)
        gw = await _context(who, with_tools=True)
        r = await gw.execution_result(waiting["execution_id"])
        if r.status not in FINAL_STATES:
            return _view(thread_id, status=r.status)
        await graph.ainvoke(Command(resume={"content": r.for_model(), "is_error": r.is_error, "status": r.status}),
                            _config(thread_id))
        return _view(thread_id, status=r.status)


@app.post("/v1/threads/{thread_id}/approval")
async def approve(thread_id: str, body: Approval, who: Employee = Depends(employee)) -> dict[str, Any]:
    """The agent's own code passes on the signed response; the model is not involved."""
    _own(thread_id, who)
    async with locks.setdefault(thread_id, asyncio.Lock()):
        waiting = _waiting(thread_id)
        if not waiting or waiting["execution_id"] != body.execution_id:
            raise HTTPException(status_code=409, detail="this conversation is not waiting for that action")
        gw = await _context(who, with_tools=False)
        r = await gw.submit_approval(body.execution_id, body.credential)
        if r.is_error:
            raise HTTPException(status_code=400, detail=r.text or "confirmation not accepted")
        return _view(thread_id, status=r.status)


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}
