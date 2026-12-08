"""aiohttp routes on ComfyUI's PromptServer, and production wiring."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys

import aiohttp
from aiohttp import web

from . import config
from .bridge import BrowserBridge
from .catalog import Catalog
from .history import encode_image
from .swarm import Swarm, SwarmBusy

log = logging.getLogger("claude_swarm")


def _local_base(server) -> str:
    host = server.address if server.address not in (None, "", "0.0.0.0", "::") else "127.0.0.1"
    if ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{server.port}"


def setup(server) -> Swarm:
    import folder_paths
    from comfyui_workflow_templates import get_asset_path

    if sys.platform == "win32" and not isinstance(asyncio.get_event_loop_policy(),
                                                  asyncio.WindowsProactorEventLoopPolicy):
        log.warning("[claude-swarm] Windows event loop is not Proactor; the Claude CLI subprocess may fail to start.")

    bridge = BrowserBridge(send=server.send_sync)

    async def load_object_info() -> dict:
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{_local_base(server)}/object_info") as resp:
                resp.raise_for_status()
                return await resp.json()

    def history(prompt_id: str) -> dict:
        return server.prompt_queue.get_history(prompt_id=prompt_id)

    def load_image(ref: dict) -> str:
        base = folder_paths.get_directory_by_type(ref.get("type") or "output")
        path = os.path.join(base, ref.get("subfolder") or "", ref["filename"])
        return encode_image(path)

    def load_template(name: str):
        with open(get_asset_path(name, f"{name}.json"), encoding="utf-8") as f:
            return json.load(f)

    workdir = os.path.join(folder_paths.get_user_directory(), "claude_swarm")
    os.makedirs(workdir, exist_ok=True)

    swarm = Swarm(
        catalog=Catalog(load_object_info, folder_paths.get_filename_list, load_template),
        bridge=bridge,
        emit=lambda data: server.send_sync("claude.event", data, bridge.client_id),
        history=history,
        load_image=load_image,
        workdir=workdir,
    )
    routes = server.routes
    config_path = os.path.join(workdir, "config.json")
    settings = config.load(config_path)
    swarm.set_api_key(str(settings.get("api_key") or ""))

    @routes.get("/claude/config")
    async def get_config(request):
        key = str(settings.get("api_key") or "")
        return web.json_response({"configured": bool(key), "hint": f"…{key[-4:]}" if len(key) > 4 else ""})

    @routes.post("/claude/config")
    async def set_config(request):
        body = await request.json()
        key = str(body.get("api_key") or "").strip()
        if key:
            error = await verify_key(key)
            if error:
                return web.json_response({"error": error}, status=400)
        settings["api_key"] = key
        config.save(config_path, settings)
        swarm.set_api_key(key)  # takes effect on the next request; no restart
        return web.json_response({"ok": True, "configured": bool(key)})

    async def verify_key(key: str) -> str | None:
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(config.MODELS_URL, headers={"Authorization": f"Bearer {key}"},
                                       timeout=aiohttp.ClientTimeout(total=15)) as resp:
                    if resp.status == 200:
                        return None
                    return f"DeepSeek rejected that key ({resp.status}): {(await resp.text())[:200]}"
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            return f"Could not reach DeepSeek to verify the key: {e}"

    @routes.get("/claude/state")
    async def state(request):
        return web.json_response(swarm.state())

    @routes.post("/claude/chat")
    async def chat(request):
        body = await request.json()
        text = str(body.get("text") or "").strip()
        if not text:
            return web.json_response({"error": "Empty message."}, status=400)
        if body.get("client_id"):
            bridge.attach(str(body["client_id"]))
        swarm._catalog.invalidate()  # pick up newly installed nodes/models
        try:
            swarm.start(text, body.get("settings") or {}, body.get("bounds"))
        except SwarmBusy:
            return web.json_response({"error": "The swarm is still working. Stop it first."}, status=409)
        return web.json_response({"ok": True}, status=202)

    @routes.post("/claude/tool_result")
    async def tool_result(request):
        body = await request.json()
        resolved = bridge.resolve(str(body.get("op_id")), bool(body.get("ok")),
                                  body.get("result"), body.get("error"))
        return web.json_response({"resolved": resolved})

    @routes.post("/claude/stop")
    async def stop(request):
        await swarm.stop()
        return web.json_response({"ok": True})

    @routes.post("/claude/reset")
    async def reset(request):
        await swarm.reset()
        return web.json_response({"ok": True})

    log.info("[claude-swarm] routes registered")
    return swarm
