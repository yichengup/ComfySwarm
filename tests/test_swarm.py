import asyncio

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    StreamEvent,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from claude_swarm.bridge import BrowserBridge
from claude_swarm.catalog import Catalog
from claude_swarm.swarm import Swarm, SwarmBusy


def result(text="done"):
    return ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                         num_turns=1, session_id="s", result=text, total_cost_usd=0.01)


def lead_script():
    return [
        StreamEvent(uuid="u1", session_id="s",
                    event={"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Building"}}),
        AssistantMessage(content=[TextBlock(text="Building"),
                                  ToolUseBlock(id="t1", name="mcp__comfy__get_graph", input={})], model="m"),
        UserMessage(content=[ToolResultBlock(tool_use_id="t1", content=[{"type": "text", "text": "{}"}])]),
        result("All set."),
    ]


class FakeClient:
    instances = []

    def __init__(self, options, script, gate=None):
        self.options = options
        self.script = script
        self.gate = gate
        self.queries = []
        self.interrupted = False
        self.disconnected = False
        FakeClient.instances.append(self)

    async def connect(self):
        pass

    async def query(self, text):
        self.queries.append(text)

    async def receive_response(self):
        if self.gate is not None:
            await self.gate.wait()
        for msg in self.script:
            yield msg

    async def interrupt(self):
        self.interrupted = True

    async def disconnect(self):
        self.disconnected = True

    async def set_model(self, model):
        self.options.model = model


@pytest.fixture
def env():
    FakeClient.instances = []
    events = []
    sent = []
    bridge = BrowserBridge(send=lambda e, d, sid: sent.append((e, d, sid)), timeout=1)

    async def loader():
        return {}

    gate = asyncio.Event()
    gate.set()

    def factory(options):
        is_lead = options.system_prompt.startswith("You are the lead")
        script = lead_script() if is_lead else [result("node 5 KSampler; open: 5.model")]
        return FakeClient(options, script, gate)

    swarm = Swarm(
        catalog=Catalog(loader, lambda f: [], lambda name: []),
        bridge=bridge,
        emit=lambda data: events.append(data),
        history=lambda pid: {},
        load_image=lambda ref: "AAA",
        workdir=".",
        client_factory=factory,
    )
    return swarm, events, bridge, sent, gate


async def test_lead_options_are_sandboxed(env):
    swarm, *_ = env
    await swarm.chat("hi", {}, None)
    opts = FakeClient.instances[0].options
    assert opts.tools == []
    assert opts.strict_mcp_config is True
    assert opts.setting_sources == []
    assert set(opts.mcp_servers) == {"comfy"}
    assert opts.allowed_tools == []  # every call goes through can_use_tool
    assert opts.max_buffer_size >= 16 * 1024 * 1024
    assert opts.model == "deepseek-flash"
    deny = await opts.can_use_tool("Bash", {}, None)
    allow = await opts.can_use_tool("mcp__comfy__spawn_builder", {}, None)
    assert isinstance(deny, PermissionResultDeny)
    assert isinstance(allow, PermissionResultAllow)


async def test_chat_streams_events(env):
    swarm, events, *_ = env
    await swarm.chat("make sdxl", {"lead_model": "claude-sonnet-5-5"}, None)
    kinds = [e["kind"] for e in events]
    assert kinds[0] == "agent" and events[0]["agent"]["state"] == "working"
    assert {"kind": "text_delta", "agent_id": "lead", "text": "Building"} in events
    tool = next(e for e in events if e["kind"] == "tool")
    assert tool["name"] == "get_graph" and tool["tool_use_id"] == "t1"
    tres = next(e for e in events if e["kind"] == "tool_result")
    assert tres["is_error"] is False and tres["preview"] == "{}"
    end = next(e for e in events if e["kind"] == "turn_end")
    assert end["result"] == "All set." and end["agent_id"] == "lead"
    assert kinds[-1] == "done"
    assert FakeClient.instances[0].queries == ["make sdxl"]
    assert FakeClient.instances[0].options.model == "claude-sonnet-5-5"


async def test_lead_session_is_reused_across_chats(env):
    swarm, *_ = env
    await swarm.chat("one", {}, None)
    await swarm.chat("two", {}, None)
    assert len(FakeClient.instances) == 1
    assert FakeClient.instances[0].queries == ["one", "two"]


async def test_busy_rejects_second_chat(env):
    swarm, events, bridge, sent, gate = env
    gate.clear()
    task = swarm.start("first", {}, None)
    with pytest.raises(SwarmBusy):
        swarm.start("second", {}, None)
    gate.set()
    await task
    assert swarm.busy is False


async def test_stop_interrupts_and_cancels_bridge(env):
    swarm, events, bridge, sent, gate = env
    gate.clear()
    bridge.attach("tab")
    task = swarm.start("first", {}, None)
    await asyncio.sleep(0)
    pending = asyncio.create_task(bridge.call({"id": "lead"}, "get_graph", {}))
    await asyncio.sleep(0)
    await swarm.stop()
    assert FakeClient.instances[0].interrupted is True
    with pytest.raises(Exception, match="Stopped by user"):
        await pending
    gate.set()
    await task
    assert any(e["kind"] == "stopped" for e in events)


def auto_answer(bridge, sent, result=None):
    async def loop():
        while True:
            await asyncio.sleep(0)
            for _, data, _ in sent:
                bridge.resolve(data["op_id"], True, result if result is not None else {"ok": True})
    return asyncio.create_task(loop())


async def test_builders_run_and_report(env):
    swarm, events, *_ = env
    swarm._begin_request({}, [0, 0, 500, 500])
    info = await swarm.spawn_builder("Loader", "load sdxl")
    assert info["region"][0] >= 500
    res = await swarm.wait_builders(5)
    assert res["done"] is True
    assert res["builders"][0]["ok"] is True
    assert res["builders"][0]["summary"] == "node 5 KSampler; open: 5.model"
    builder = FakeClient.instances[-1]
    assert builder.options.model == "deepseek-flash"
    assert isinstance(await builder.options.can_use_tool("mcp__comfy__spawn_builder", {}, None), PermissionResultDeny)
    assert builder.queries == ["Your task:\nload sdxl"]
    assert builder.disconnected is True
    states = [e["agent"]["state"] for e in events if e["kind"] == "agent" and e["agent"]["role"] == "builder"]
    assert states == ["queued", "working", "done"]
    assert await swarm.wait_builders(5) == {"done": True, "builders": []}  # collected once


async def test_wait_builders_reports_progress_and_lead_can_correct(env):
    swarm, events, bridge, sent, gate = env
    gate.clear()
    swarm._begin_request({}, None)
    info = await swarm.spawn_builder("Sampling", "add a ksampler")
    run = swarm._builders[info["builder_id"]]
    run.ctx.log.extend(["+ KSampler #5", "✗ set_widget: bad value"])
    run.ctx.owned.add(5)
    progress = await swarm.wait_builders(0.05)
    assert progress["done"] is False
    (p,) = progress["builders"]
    assert p["name"] == "Sampling" and p["state"] == "working" and p["nodes"] == [5]
    assert p["recent"][-1] == "✗ set_widget: bad value"
    assert p["errors"] == ["✗ set_widget: bad value"]

    lead = swarm._lead_ctx()
    out = await swarm.message_builder(lead, "sampling", "use dpmpp_2m")  # by name, case-insensitive
    assert out["builder_id"] == info["builder_id"]
    assert run.ctx.inbox == ["use dpmpp_2m"]
    with pytest.raises(ValueError, match="No builder 'nope'"):
        await swarm.message_builder(lead, "nope", "x")

    stopped = await swarm.stop_builder(info["builder_id"])
    assert stopped["nodes"] == [5]
    res = await swarm.wait_builders(5)
    assert res["done"] is True and res["builders"][0]["ok"] is False
    with pytest.raises(ValueError, match="already finished"):
        await swarm.message_builder(lead, info["builder_id"], "x")


async def test_finished_builder_section_is_auto_arranged_and_tidied(env):
    swarm, events, bridge, sent, gate = env
    gate.clear()
    bridge.attach("tab")
    helper = auto_answer(bridge, sent)
    swarm._begin_request({}, None)
    info = await swarm.spawn_builder("Upscale & Save", "upscale")
    run = swarm._builders[info["builder_id"]]
    run.ctx.owned.update({7, 8})
    gate.set()
    await swarm.wait_builders(5)
    arrange = [d for _, d, _ in sent if d["op"] == "arrange_group"]
    assert arrange[0]["args"] == {"title": "Upscale & Save", "node_ids": [7, 8], "color": run.ctx.color,
                                  "origin": [run.ctx.region.x, run.ctx.region.y]}
    lead = swarm._lead_ctx()
    lead.groups.append("Model & Prompts")
    await swarm.tidy_canvas(lead)
    tidy = [d for _, d, _ in sent if d["op"] == "tidy"]
    assert tidy[0]["args"] == {"groups": ["Model & Prompts", "Upscale & Save"]}
    helper.cancel()


async def test_tidy_without_groups_is_an_error(env):
    swarm, *_ = env
    swarm._begin_request({}, None)
    with pytest.raises(ValueError, match="No groups"):
        await swarm.tidy_canvas(swarm._lead_ctx())


async def test_queue_cap(env):
    swarm, events, bridge, sent, gate = env
    swarm._begin_request({"max_iterations": 1}, None)
    bridge.attach("tab")
    lead_ctx = swarm._lead_ctx()

    async def answer():
        while True:
            await asyncio.sleep(0)
            for _, data, _ in sent:
                bridge.resolve(data["op_id"], True, {"prompt_id": "p"})

    helper = asyncio.create_task(answer())
    assert (await swarm.queue_workflow(lead_ctx))["prompt_id"] == "p"
    assert (await swarm.queue_workflow(lead_ctx))["prompt_id"] == "p"
    with pytest.raises(ValueError, match="re-run cap"):
        await swarm.queue_workflow(lead_ctx)
    helper.cancel()


async def test_wait_result_and_view_outputs():
    entry = {"outputs": {"9": {"images": [{"filename": "a.png", "subfolder": "", "type": "output"}]}},
             "status": {"status_str": "success", "completed": True, "messages": []}}

    async def loader():
        return {}

    swarm = Swarm(catalog=Catalog(loader, lambda f: [], lambda name: []), bridge=BrowserBridge(lambda *a: None),
                  emit=lambda d: None, history=lambda pid: {pid: entry}, load_image=lambda ref: "AAA",
                  workdir=".", client_factory=None)
    summary = await swarm.wait_result("p", timeout=1)
    assert summary["status"] == "success"
    blocks = await swarm.view_outputs("p", 4)
    assert blocks == [{"type": "text", "text": "node 9: a.png"},
                      {"type": "image", "data": "AAA", "mimeType": "image/jpeg"}]


async def test_crashed_lead_session_is_replaced(env):
    swarm, events, *_ = env
    await swarm.chat("one", {}, None)
    broken = FakeClient.instances[0]

    async def boom():
        raise RuntimeError("JSON message exceeded maximum buffer size")
        yield

    broken.receive_response = boom
    await swarm.chat("two", {}, None)
    assert any(e["kind"] == "error" and "buffer size" in e["message"] for e in events)
    assert broken.disconnected is True
    await swarm.chat("three", {}, None)
    assert FakeClient.instances[-1] is not broken
    assert FakeClient.instances[-1].queries == ["three"]


async def test_stop_when_idle_is_silent(env):
    swarm, events, *_ = env
    await swarm.stop()
    assert not any(e["kind"] == "stopped" for e in events)
