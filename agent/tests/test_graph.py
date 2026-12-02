"""Graph tests with a scripted model and a fake gateway (no network, no API key)."""

from types import SimpleNamespace

from langgraph.types import Command

from agent_backend import graph as g
from agent_backend.gateway import ToolResult


def block(**kw):
    return SimpleNamespace(to_dict=lambda kw=kw: dict(kw))


def reply(stop_reason, *blocks):
    return SimpleNamespace(stop_reason=stop_reason, content=list(blocks))


class ScriptedModel:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.seen = []

    async def __call__(self, messages, tools):
        self.seen.append([dict(m) for m in messages])
        return self.replies.pop(0)


class FakeGateway:
    def __init__(self, results):
        self.results = results
        self.calls = []

    async def call_tool(self, name, arguments, server=None):
        self.calls.append((name, arguments))
        return self.results[name]


def run_ctx(gw):
    g.current_gateway.set(gw)
    g.current_tools.set([{"name": "reboot_device", "description": "", "input_schema": {"type": "object"}}])


THINK = dict(type="thinking", thinking="", signature="sig-1")


async def test_allowed_tool_then_answer():
    model = ScriptedModel(
        reply("tool_use", block(**THINK), block(type="tool_use", id="tu1", name="get_device", input={"device_id": "R1"})),
        reply("end_turn", block(type="text", text="R1 is online.")),
    )
    gw = FakeGateway({"get_device": ToolResult("", {"device_id": "R1", "device_status": "online"}, False)})
    run_ctx(gw)
    app = g.build(model)
    out = await app.ainvoke({"messages": [{"role": "user", "content": "status of R1?"}], "transcript": [], "calls": []},
                            {"configurable": {"thread_id": "t1"}})
    assert out["transcript"][-1] == {"role": "assistant", "text": "R1 is online."}
    # The thinking block went back to the model unchanged, before the tool result.
    second = model.seen[1]
    assert second[1]["content"][0] == THINK
    assert second[2]["content"][0]["type"] == "tool_result" and second[2]["content"][0]["tool_use_id"] == "tu1"


async def test_pending_action_pauses_and_resumes_once():
    model = ScriptedModel(
        reply("tool_use", block(type="tool_use", id="tu1", name="reboot_device", input={"device_id": "R1"})),
        reply("end_turn", block(type="text", text="R1 rebooted and is back online.")),
    )
    gw = FakeGateway({"reboot_device": ToolResult("PENDING", {"status": "PENDING", "execution_id": "ex-1"}, False)})
    run_ctx(gw)
    app = g.build(model)
    cfg = {"configurable": {"thread_id": "t2"}}
    await app.ainvoke({"messages": [{"role": "user", "content": "reboot R1"}], "transcript": [], "calls": []}, cfg)

    snap = app.get_state(cfg)
    waiting = [i.value for t in snap.tasks for i in t.interrupts]
    assert waiting == [{"execution_id": "ex-1", "name": "reboot_device"}]
    assert {"role": "approval_required", "execution_id": "ex-1", "name": "reboot_device"} in snap.values["transcript"]
    assert len(model.seen) == 1  # the model has not been told anything yet

    run_ctx(gw)
    out = await app.ainvoke(Command(resume={"content": '{"status": "SUCCEEDED"}', "status": "SUCCEEDED"}), cfg)
    assert gw.calls == [("reboot_device", {"device_id": "R1"})]  # called once, not again on resume
    result = model.seen[1][-1]["content"][0]
    assert result == {"type": "tool_result", "tool_use_id": "tu1", "content": '{"status": "SUCCEEDED"}'}
    assert out["transcript"][-1]["text"] == "R1 rebooted and is back online."


async def test_rejected_action_is_an_error_result():
    model = ScriptedModel(
        reply("tool_use", block(type="tool_use", id="tu1", name="reboot_device", input={"device_id": "R2"})),
        reply("end_turn", block(type="text", text="The reboot was rejected.")),
    )
    gw = FakeGateway({"reboot_device": ToolResult("PENDING", {"status": "PENDING", "execution_id": "ex-2"}, False)})
    run_ctx(gw)
    app = g.build(model)
    cfg = {"configurable": {"thread_id": "t3"}}
    await app.ainvoke({"messages": [{"role": "user", "content": "reboot R2"}], "transcript": [], "calls": []}, cfg)
    run_ctx(gw)
    await app.ainvoke(Command(resume={"content": '{"status": "REJECTED"}', "is_error": True, "status": "REJECTED"}), cfg)
    assert model.seen[1][-1]["content"][0]["is_error"] is True


async def test_refusal_is_reported():
    model = ScriptedModel(reply("refusal"))
    run_ctx(FakeGateway({}))
    out = await g.build(model).ainvoke({"messages": [{"role": "user", "content": "x"}], "transcript": [], "calls": []},
                                       {"configurable": {"thread_id": "t4"}})
    assert out["transcript"][-1]["role"] == "notice"
