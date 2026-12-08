"""Orchestrates the lead session and parallel builder sessions."""

from __future__ import annotations

import asyncio
import logging
import uuid
from contextlib import suppress
from dataclasses import asdict, dataclass
from typing import Any, Callable

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    StreamEvent,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from . import prompts
from .bridge import BridgeError, BrowserBridge
from .catalog import Catalog
from .config import BASE_URL
from .history import output_images, summarize
from .regions import Region, RegionAllocator
from .tools import SERVER_NAME, AgentContext, build_server, tool_names

log = logging.getLogger("claude_swarm")

PALETTE = ["#D97757", "#6A9BCC", "#788C5D", "#C46686", "#BCA45E", "#8E7CC3", "#4FA3A5", "#E0A458"]
PREFIX = f"mcp__{SERVER_NAME}__"
MAX_BUFFER = 32 * 1024 * 1024  # image tool results pass through the CLI's JSON stream


@dataclass
class Settings:
    lead_model: str = "deepseek-flash"  # the vision-capable DeepSeek model; view_outputs needs image input
    builder_model: str = "deepseek-flash"
    max_iterations: int = 3
    max_builders: int = 4

    def update(self, data: dict) -> None:
        for key in ("lead_model", "builder_model"):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                setattr(self, key, value.strip())
        for key, lo, hi in (("max_iterations", 0, 10), ("max_builders", 1, 8)):
            if key in data:
                with suppress(TypeError, ValueError):
                    setattr(self, key, max(lo, min(hi, int(data[key]))))


@dataclass
class BuilderRun:
    ctx: AgentContext
    task: asyncio.Task
    collected: bool = False


class SwarmBusy(Exception):
    pass


def _preview(content: Any, limit: int = 300) -> str:
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = " ".join(b.get("text", "[image]" if b.get("type") == "image" else "")
                        for b in content if isinstance(b, dict))
    else:
        text = ""
    return text[:limit]


class Swarm:
    def __init__(self, catalog: Catalog, bridge: BrowserBridge, emit: Callable[[dict], None],
                 history: Callable[[str], dict], load_image: Callable[[dict], str], workdir: str,
                 client_factory: Callable[..., Any] | None = ClaudeSDKClient):
        self._catalog = catalog
        self._bridge = bridge
        self._emit = emit
        self._history = history
        self._load_image = load_image
        self._workdir = workdir
        self._factory = client_factory
        self.settings = Settings()
        self._lead: AgentContext | None = None
        self._lead_client = None
        self._lead_model: str | None = None
        self._lead_key: str | None = None
        self._api_key: str | None = None
        self._builders: dict[str, BuilderRun] = {}
        self._clients: set = set()
        self._allocator = RegionAllocator(None)
        self._sem = asyncio.Semaphore(self.settings.max_builders)
        self._queued = 0
        self._busy = False

    # ---- public API -------------------------------------------------------

    @property
    def busy(self) -> bool:
        return self._busy

    def state(self) -> dict:
        agents = [r.ctx.public() | {"task": r.ctx.task} for r in self._builders.values()]
        if self._lead:
            agents.insert(0, self._lead.public())
        return {"busy": self._busy, "settings": asdict(self.settings), "agents": agents,
                "connected": self._bridge.client_id is not None}

    def start(self, text: str, settings: dict, bounds) -> asyncio.Task:
        if self._busy:
            raise SwarmBusy()
        self._busy = True
        return asyncio.create_task(self._run(text, settings, bounds))

    async def chat(self, text: str, settings: dict, bounds) -> None:
        await self.start(text, settings, bounds)

    async def stop(self) -> None:
        if not self._busy:
            return
        self._bridge.cancel_all("Stopped by user")
        for run in self._builders.values():
            run.task.cancel()
        clients = list(self._clients) + ([self._lead_client] if self._lead_client else [])
        for client in clients:
            with suppress(Exception):
                await client.interrupt()
        self._emit({"kind": "stopped"})

    async def reset(self) -> None:
        await self.stop()
        await self._drop_lead()
        self._builders.clear()
        self._emit({"kind": "reset"})

    def set_api_key(self, key: str) -> None:
        """Use the panel's key for the next agent sessions; empty falls back to the server's own credentials."""
        self._api_key = key.strip() or None

    async def _drop_lead(self) -> None:
        if self._lead_client is not None:
            with suppress(Exception):
                await self._lead_client.disconnect()
        self._lead_client = None
        self._lead_model = None
        self._lead_key = None

    # ---- LeadOps (called by the lead's tools) ------------------------------

    async def spawn_builder(self, name: str, task: str) -> dict:
        if len(self._builders) >= 12:
            raise ValueError("Too many builders in one request; reuse sections instead.")
        index = len(self._builders) + 1
        ctx = AgentContext(agent_id=f"b{index}-{uuid.uuid4().hex[:4]}", name=name.strip()[:24] or f"Builder {index}",
                           role="builder", color=PALETTE[index % len(PALETTE)],
                           region=self._allocator.allocate(), task=task)
        run = BuilderRun(ctx=ctx, task=asyncio.create_task(self._run_builder(ctx)))
        self._builders[ctx.agent_id] = run
        self._emit_agent(ctx, "queued")
        return {"builder_id": ctx.agent_id, "name": ctx.name, "region": ctx.region.as_list()}

    async def wait_builders(self, timeout: float = 20.0) -> dict:
        runs = [r for r in self._builders.values() if not r.collected]
        if not runs:
            return {"done": True, "builders": []}
        _, pending = await asyncio.wait([r.task for r in runs], timeout=timeout)
        if pending:
            return {"done": False, "builders": [self._progress(r) for r in runs]}
        out = []
        for run in runs:
            run.collected = True
            if run.task.cancelled():
                out.append(self._failed(run, "stopped"))
            elif run.task.exception() is not None:
                out.append(self._failed(run, repr(run.task.exception())))
            else:
                out.append(run.task.result())
        return {"done": True, "builders": out}

    async def message_builder(self, lead: AgentContext, builder_id: str, message: str) -> dict:
        run = self._find_builder(builder_id)
        if run.task.done():
            raise ValueError(f"{run.ctx.name} already finished; fix its nodes yourself (you may edit any node).")
        run.ctx.inbox.append(message)
        with suppress(BridgeError):  # the lead's cursor flying over is only a visual
            await self._bridge.call(lead.public(), "point", {"target": run.ctx.agent_id,
                                                             "region": run.ctx.region.as_list(),
                                                             "label": f"→ {run.ctx.name}: {message[:60]}"})
        return {"delivered": "on its next action", "builder_id": run.ctx.agent_id}

    async def stop_builder(self, builder_id: str) -> dict:
        run = self._find_builder(builder_id)
        run.task.cancel()
        return {"stopped": run.ctx.agent_id, "name": run.ctx.name, "nodes": sorted(run.ctx.owned)}

    async def tidy_canvas(self, lead: AgentContext) -> dict:
        titles = list(lead.groups) + [t for r in self._builders.values() for t in r.ctx.groups]
        if not titles:
            raise ValueError("No groups were made in this request; use arrange_group first.")
        return await self._bridge.call(lead.public(), "tidy", {"groups": titles})

    async def queue_workflow(self, lead: AgentContext) -> dict:
        if self._queued >= 1 + self.settings.max_iterations:
            raise ValueError(f"The re-run cap ({self.settings.max_iterations}) is reached. "
                             "Stop and report the results to the user.")
        self._queued += 1
        return await self._bridge.call(lead.public(), "queue", {})

    async def wait_result(self, prompt_id: str, timeout: float = 600.0) -> dict:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            entry = (self._history(prompt_id) or {}).get(prompt_id)
            if entry:
                return summarize(entry)
            if loop.time() > deadline:
                raise ValueError(f"Timed out after {timeout:g}s waiting for prompt {prompt_id}.")
            await asyncio.sleep(0.5)

    async def view_outputs(self, prompt_id: str, max_images: int = 2) -> list[dict]:
        entry = (self._history(prompt_id) or {}).get(prompt_id)
        if not entry:
            raise ValueError("No history for that prompt yet; call wait_result first.")
        blocks = []
        for ref in output_images(entry)[:max_images]:
            data = await asyncio.to_thread(self._load_image, ref)
            blocks.append({"type": "text", "text": f"node {ref['node_id']}: {ref['filename']}"})
            blocks.append({"type": "image", "data": data, "mimeType": "image/jpeg"})
        return blocks

    # ---- internals ---------------------------------------------------------

    def _find_builder(self, builder_id: str) -> BuilderRun:
        run = self._builders.get(builder_id) or next(
            (r for r in self._builders.values() if r.ctx.name.lower() == builder_id.lower()), None)
        if run is None:
            known = ", ".join(f"{r.ctx.agent_id} ({r.ctx.name})" for r in self._builders.values()) or "none"
            raise ValueError(f"No builder '{builder_id}'. Builders: {known}")
        return run

    def _progress(self, run: BuilderRun) -> dict:
        ctx = run.ctx
        return {"builder_id": ctx.agent_id, "name": ctx.name, "state": ctx.state, "nodes": sorted(ctx.owned),
                "recent": ctx.log[-8:], "errors": [line for line in ctx.log if line.startswith("✗")][-3:]}

    def _failed(self, run: BuilderRun, error: str) -> dict:
        return {"builder_id": run.ctx.agent_id, "name": run.ctx.name, "ok": False,
                "error": error, "nodes": sorted(run.ctx.owned)}

    def _lead_ctx(self) -> AgentContext:
        if self._lead is None:
            self._lead = AgentContext(agent_id="lead", name="Lead", role="lead", color=PALETTE[0],
                                      region=Region(0, 0, RegionAllocator.W, RegionAllocator.H))
        return self._lead

    def _begin_request(self, settings: dict, bounds) -> None:
        self.settings.update(settings or {})
        self._allocator = RegionAllocator(bounds)
        self._sem = asyncio.Semaphore(self.settings.max_builders)
        self._builders = {}
        self._queued = 0
        lead = self._lead_ctx()
        lead.region = self._allocator.allocate()
        lead.placed = 0
        lead.groups = []
        lead.log = []

    def _options(self, ctx: AgentContext, model: str, system_prompt: str, server) -> ClaudeAgentOptions:
        allowed = [PREFIX + name for name in tool_names(ctx.role)]

        async def can_use_tool(name, _input, _context):
            if name in allowed:
                return PermissionResultAllow()
            return PermissionResultDeny(message=f"{name} is not available inside the ComfyUI sandbox.")

        env = {}
        if self._api_key:
            env = {"ANTHROPIC_BASE_URL": BASE_URL, "ANTHROPIC_AUTH_TOKEN": self._api_key}

        return ClaudeAgentOptions(
            model=model,
            env=env,
            system_prompt=system_prompt,
            tools=[],
            mcp_servers={SERVER_NAME: server},
            strict_mcp_config=True,
            can_use_tool=can_use_tool,  # the only gate: nothing is pre-allowed
            max_buffer_size=MAX_BUFFER,
            setting_sources=[],
            include_partial_messages=True,
            cwd=self._workdir,
            max_turns=200 if ctx.role == "lead" else 80,
        )

    async def _ensure_lead(self):
        lead = self._lead_ctx()
        if self._lead_client is not None and self._lead_key != self._api_key:
            await self._drop_lead()  # a different key starts a fresh session
        if self._lead_client is None:
            server = build_server(lead, self._catalog, self._bridge, lead_ops=self)
            self._lead_client = self._factory(
                options=self._options(lead, self.settings.lead_model, prompts.LEAD, server))
            await self._lead_client.connect()
            self._lead_model = self.settings.lead_model
            self._lead_key = self._api_key
        elif self._lead_model != self.settings.lead_model:
            await self._lead_client.set_model(self.settings.lead_model)
            self._lead_model = self.settings.lead_model
        return self._lead_client

    async def _run(self, text: str, settings: dict, bounds) -> None:
        try:
            self._begin_request(settings, bounds)
            client = await self._ensure_lead()
            self._emit_agent(self._lead, "working")
            await client.query(text)
            await self._pump(self._lead, client)
        except Exception as e:  # surfaced in chat; never crashes the server
            log.exception("claude swarm request failed")
            self._emit({"kind": "error", "agent_id": "lead",
                        "message": f"{str(e) or repr(e)} (the lead session was restarted)"})
            await self._drop_lead()
        finally:
            for run in self._builders.values():
                if not run.task.done():
                    run.task.cancel()
            self._busy = False
            if self._lead:
                self._emit_agent(self._lead, "idle")
            self._emit({"kind": "done"})

    async def _run_builder(self, ctx: AgentContext) -> dict:
        async with self._sem:
            self._emit_agent(ctx, "working")
            server = build_server(ctx, self._catalog, self._bridge)
            client = self._factory(options=self._options(ctx, self.settings.builder_model,
                                                         prompts.builder(ctx), server))
            self._clients.add(client)
            try:
                await client.connect()
                await client.query(prompts.builder_task(ctx))
                summary = await self._pump(ctx, client)
                if ctx.owned and not ctx.groups:
                    with suppress(BridgeError):
                        await self._bridge.call(ctx.public(), "arrange_group", {
                            "title": ctx.name, "node_ids": sorted(ctx.owned), "color": ctx.color,
                            "origin": [ctx.region.x, ctx.region.y]})
                        ctx.groups.append(ctx.name)
                self._emit_agent(ctx, "done")
                return {"builder_id": ctx.agent_id, "name": ctx.name, "ok": True,
                        "summary": summary, "nodes": sorted(ctx.owned)}
            except asyncio.CancelledError:
                self._emit_agent(ctx, "stopped")
                raise
            except Exception as e:
                log.exception("builder %s failed", ctx.name)
                self._emit_agent(ctx, "failed")
                return {"builder_id": ctx.agent_id, "name": ctx.name, "ok": False,
                        "error": str(e) or repr(e), "nodes": sorted(ctx.owned)}
            finally:
                self._clients.discard(client)
                with suppress(Exception):
                    await client.disconnect()

    async def _pump(self, ctx: AgentContext, client) -> str:
        final = ""
        async for msg in client.receive_response():
            if isinstance(msg, StreamEvent):
                ev = msg.event or {}
                delta = ev.get("delta") or {}
                if ev.get("type") == "content_block_delta" and delta.get("type") == "text_delta":
                    self._emit({"kind": "text_delta", "agent_id": ctx.agent_id, "text": delta.get("text", "")})
            elif isinstance(msg, AssistantMessage):
                for block in msg.content:
                    if isinstance(block, TextBlock):
                        final = block.text
                        self._emit({"kind": "text", "agent_id": ctx.agent_id, "text": block.text})
                    elif isinstance(block, ToolUseBlock):
                        self._emit({"kind": "tool", "agent_id": ctx.agent_id, "tool_use_id": block.id,
                                    "name": block.name.removeprefix(PREFIX), "input": block.input})
            elif isinstance(msg, UserMessage) and isinstance(msg.content, list):
                for block in msg.content:
                    if isinstance(block, ToolResultBlock):
                        self._emit({"kind": "tool_result", "agent_id": ctx.agent_id,
                                    "tool_use_id": block.tool_use_id, "is_error": bool(block.is_error),
                                    "preview": _preview(block.content)})
            elif isinstance(msg, ResultMessage):
                final = msg.result or final
                self._emit({"kind": "turn_end", "agent_id": ctx.agent_id, "is_error": msg.is_error,
                            "cost_usd": msg.total_cost_usd, "result": msg.result})
        return final

    def _emit_agent(self, ctx: AgentContext, state: str) -> None:
        ctx.state = state
        self._emit({"kind": "agent", "agent": ctx.public() | {"state": state, "task": ctx.task}})
