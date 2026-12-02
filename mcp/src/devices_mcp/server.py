"""FastMCP server with device tools (mcp_architecture.design.md).

It only translates MCP tool calls into BFA gRPC calls. It contains no
business logic.

Security constraints:
  * Only the MCP gateway can call this server (Istio). That is why it can
    trust the gateway's _meta fields: gateway/execution_id becomes BFA's
    correlation-id, and gateway/approver_id becomes approver-id.
  * It never retries a call to BFA. If a reboot call's outcome is unclear, it
    reports UNKNOWN so that nothing resends it.
"""

from __future__ import annotations

import os
from typing import Annotated, Any

import grpc
from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field

from devices_mcp import gen  # noqa: F401  (sets the import path)
from bfa.v1 import bfa_pb2, bfa_pb2_grpc  # type: ignore[import-not-found]

BFA_ADDR = os.environ.get("BFA_ADDR", "bfa.bfa.svc.cluster.local:9090")
META_EXECUTION_ID = "gateway/execution_id"
META_APPROVER_ID = "gateway/approver_id"

DeviceID = Annotated[str, Field(pattern=r"^R[0-9]{1,6}$", description="Device ID, for example R1.")]
CorrelationID = Annotated[str, Field(pattern=r"^ex-[0-9a-f]{32}$", description="The gateway's execution_id.")]

mcp = FastMCP(
    "devices",
    instructions="Read and reboot routers. Rebooting needs the requesting employee's confirmation through the MCP gateway.",
)

_stub: bfa_pb2_grpc.AgentBackendStub | None = None


def bfa() -> bfa_pb2_grpc.AgentBackendStub:
    """One channel to BFA. Plain gRPC here; Istio adds mTLS. Retries are off."""
    global _stub
    if _stub is None:
        channel = grpc.aio.insecure_channel(BFA_ADDR, options=[("grpc.enable_retries", 0)])
        _stub = bfa_pb2_grpc.AgentBackendStub(channel)
    return _stub


def _status(s: int) -> str:
    return bfa_pb2.OperationResult.Status.Name(s).removeprefix("STATUS_")


def _operation(r: Any) -> dict[str, str]:
    # The common reply shape the gateway reads (mcp_gateway.design.md §12.1).
    return {
        "status": _status(r.status),
        "correlation_id": r.correlation_id,
        "operation": r.operation,
        "device_id": r.resource_id,
        "detail": r.detail,
    }


_CLEAR_REFUSALS = {
    grpc.StatusCode.INVALID_ARGUMENT,
    grpc.StatusCode.PERMISSION_DENIED,
    grpc.StatusCode.FAILED_PRECONDITION,
    grpc.StatusCode.NOT_FOUND,
}


@mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": False})
async def get_device(device_id: DeviceID) -> dict[str, str]:
    """Get a router's name, site and current status."""
    try:
        d = await bfa().GetDevice(bfa_pb2.GetDeviceRequest(device_id=device_id), timeout=10)
    except grpc.aio.AioRpcError as e:
        raise ToolError(e.details() or e.code().name) from None
    return {"device_id": d.device_id, "name": d.name, "site": d.site, "device_status": d.status}


@mcp.tool(annotations={"destructiveHint": True, "idempotentHint": False, "openWorldHint": False})
async def reboot_device(device_id: DeviceID, ctx: Context) -> dict[str, str]:
    """Reboot a router. Returns PROCESSING once the reboot is queued; it takes a few minutes."""
    meta = ctx.request_context.meta or {}
    correlation_id = meta.get(META_EXECUTION_ID, "")
    approver_id = meta.get(META_APPROVER_ID, "")
    if not correlation_id:
        raise ToolError("missing the MCP gateway's execution ID")
    metadata = [("correlation-id", correlation_id)]
    if approver_id:
        metadata.append(("approver-id", approver_id))
    try:
        r = await bfa().RebootDevice(bfa_pb2.RebootDeviceRequest(device_id=device_id), metadata=metadata, timeout=10)
    except grpc.aio.AioRpcError as e:
        if e.code() in _CLEAR_REFUSALS:
            raise ToolError(e.details() or e.code().name) from None
        # Timeout or connection loss: BFA may or may not have queued it.
        return {"status": "UNKNOWN", "correlation_id": correlation_id, "operation": "RebootDevice",
                "device_id": device_id, "detail": f"outcome unclear: {e.code().name}"}
    return _operation(r)


@mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": False})
async def get_operation_status(correlation_id: CorrelationID) -> dict[str, str]:
    """Status of an action by the gateway's execution_id. Used by the MCP gateway only."""
    try:
        r = await bfa().GetOperationStatus(bfa_pb2.GetOperationStatusRequest(correlation_id=correlation_id), timeout=10)
    except grpc.aio.AioRpcError as e:
        raise ToolError(e.details() or e.code().name) from None
    return _operation(r)


def run() -> None:
    import uvicorn

    hosts = [h for h in os.environ.get("MCP_ALLOWED_HOSTS", "").split(",") if h]
    app = mcp.http_app(path="/mcp", stateless_http=True, json_response=True, allowed_hosts=hosts or None)
    uvicorn.run(app, host=os.environ.get("MCP_HOST", "0.0.0.0"), port=int(os.environ.get("MCP_PORT", "8000")))
