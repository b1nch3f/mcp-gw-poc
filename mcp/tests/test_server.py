"""Tests with an in-process fake BFA and FastMCP's in-memory client."""

import asyncio

import grpc
import pytest
from fastmcp import Client

from devices_mcp import server
from bfa.v1 import bfa_pb2, bfa_pb2_grpc  # type: ignore[import-not-found]

CORR = "ex-" + "a" * 32


class FakeBFA(bfa_pb2_grpc.AgentBackendServicer):
    def __init__(self):
        self.metadata = []
        self.mode = "ok"

    async def RebootDevice(self, request, context):
        self.metadata.append(dict(context.invocation_metadata()))
        if self.mode == "busy":
            await context.abort(grpc.StatusCode.FAILED_PRECONDITION, "device busy: R1")
        if self.mode == "slow":
            await asyncio.sleep(30)
        return bfa_pb2.OperationResult(correlation_id=dict(context.invocation_metadata())["correlation-id"],
                                       status=bfa_pb2.OperationResult.STATUS_PROCESSING,
                                       operation="RebootDevice", resource_id=request.device_id, detail="queued")

    async def GetOperationStatus(self, request, context):
        return bfa_pb2.OperationResult(correlation_id=request.correlation_id,
                                       status=bfa_pb2.OperationResult.STATUS_SUCCEEDED,
                                       operation="RebootDevice", resource_id="R1", detail="back online")


@pytest.fixture
async def fake(monkeypatch):
    srv = grpc.aio.server()
    f = FakeBFA()
    bfa_pb2_grpc.add_AgentBackendServicer_to_server(f, srv)
    port = srv.add_insecure_port("127.0.0.1:0")
    await srv.start()
    monkeypatch.setattr(server, "BFA_ADDR", f"127.0.0.1:{port}")
    monkeypatch.setattr(server, "_stub", None)
    yield f
    await srv.stop(None)


async def test_reboot_passes_gateway_ids_to_bfa(fake):
    async with Client(server.mcp) as c:
        r = await c.call_tool("reboot_device", {"device_id": "R1"},
                              meta={"gateway/execution_id": CORR, "gateway/approver_id": "alice"})
    assert r.structured_content["status"] == "PROCESSING"
    assert r.structured_content["correlation_id"] == CORR
    assert fake.metadata[-1]["correlation-id"] == CORR
    assert fake.metadata[-1]["approver-id"] == "alice"


async def test_reboot_without_gateway_id_is_refused(fake):
    async with Client(server.mcp) as c:
        r = await c.call_tool("reboot_device", {"device_id": "R1"}, raise_on_error=False)
    assert r.is_error and fake.metadata == []


async def test_busy_device_is_a_tool_error(fake):
    fake.mode = "busy"
    async with Client(server.mcp) as c:
        r = await c.call_tool("reboot_device", {"device_id": "R1"}, meta={"gateway/execution_id": CORR},
                              raise_on_error=False)
    assert r.is_error and "busy" in r.content[0].text


async def test_unclear_outcome_is_unknown_not_failed(fake, monkeypatch):
    fake.mode = "slow"
    orig = server.bfa

    class Short:
        def __init__(self, stub):
            self.stub = stub

        def __getattr__(self, name):
            fn = getattr(self.stub, name)
            return lambda req, **kw: fn(req, **{**kw, "timeout": 0.3})

    monkeypatch.setattr(server, "bfa", lambda: Short(orig()))
    async with Client(server.mcp) as c:
        r = await c.call_tool("reboot_device", {"device_id": "R1"}, meta={"gateway/execution_id": CORR},
                              raise_on_error=False)
    assert not r.is_error and r.structured_content["status"] == "UNKNOWN"
    assert len(fake.metadata) == 1  # sent once, never retried


async def test_schema_rejects_bad_device_ids(fake):
    async with Client(server.mcp) as c:
        r = await c.call_tool("reboot_device", {"device_id": "R1; R2"}, meta={"gateway/execution_id": CORR},
                              raise_on_error=False)
    assert r.is_error and fake.metadata == []


async def test_operation_status(fake):
    async with Client(server.mcp) as c:
        r = await c.call_tool("get_operation_status", {"correlation_id": CORR})
    assert r.structured_content == {"status": "SUCCEEDED", "correlation_id": CORR, "operation": "RebootDevice",
                                    "device_id": "R1", "detail": "back online"}
