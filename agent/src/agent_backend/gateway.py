"""Calls to the MCP gateway (JSON-RPC over Streamable HTTP).

The gateway is stateless: every call is a single POST with the employee's
gateway token. Nothing here retries a tool call.
"""

from __future__ import annotations

import itertools
import json
from dataclasses import dataclass
from typing import Any

import httpx

from agent_backend.config import settings

# The gateway's own tools. The agent's code uses them; the model never sees them.
GATEWAY_TOOLS = {"get_execution_result", "submit_approval"}
FINAL_STATES = {"SUCCEEDED", "FAILED", "UNKNOWN", "REJECTED", "EXPIRED", "CANCELLED", "NOT_FOUND", "DENIED"}

_ids = itertools.count(1)


class GatewayError(Exception):
    pass


@dataclass
class ToolResult:
    text: str
    structured: dict[str, Any]
    is_error: bool

    @property
    def status(self) -> str:
        return str(self.structured.get("status", "")).upper()

    def for_model(self) -> str:
        # Structured data is the reliable part; include the text for context.
        if self.structured:
            return json.dumps(self.structured, sort_keys=True)
        return self.text


class Gateway:
    def __init__(self, token: str, http: httpx.AsyncClient | None = None):
        self.token = token
        self.http = http or httpx.AsyncClient(timeout=httpx.Timeout(60, connect=5))

    async def _rpc(self, server: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
        r = await self.http.post(
            f"{settings.gateway_url}/mcp/{server}",
            headers={"Authorization": f"Bearer {self.token}", "Accept": "application/json"},
            json={"jsonrpc": "2.0", "id": next(_ids), "method": method, "params": params},
        )
        if r.status_code != 200:
            raise GatewayError(f"gateway HTTP {r.status_code}")
        body = r.json()
        if body.get("error"):
            raise GatewayError(body["error"].get("message", "gateway error"))
        return body["result"]

    async def list_tools(self) -> list[dict[str, Any]]:
        """Tools for the model, as Anthropic tool definitions, in a stable order."""
        tools = []
        for server in settings.servers:
            result = await self._rpc(server, "tools/list", {})
            for t in result.get("tools", []):
                if t["name"] in GATEWAY_TOOLS:
                    continue
                tools.append({"name": t["name"], "description": t.get("description", ""),
                              "input_schema": t["inputSchema"]})
        return sorted(tools, key=lambda t: t["name"])

    async def call_tool(self, name: str, arguments: dict[str, Any], server: str | None = None) -> ToolResult:
        result = await self._rpc(server or settings.servers[0], "tools/call", {"name": name, "arguments": arguments})
        text = "\n".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")
        return ToolResult(text=text, structured=result.get("structuredContent") or {}, is_error=bool(result.get("isError")))

    async def execution_result(self, execution_id: str) -> ToolResult:
        return await self.call_tool("get_execution_result", {"execution_id": execution_id})

    async def submit_approval(self, execution_id: str, credential: dict[str, Any]) -> ToolResult:
        return await self.call_tool("submit_approval", {"execution_id": execution_id, "credential": credential})
