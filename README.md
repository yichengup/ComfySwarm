# ComfySwarm

A chat panel for ComfyUI. A lead Claude agent and parallel builder agents build, run and iterate on
workflows live on your canvas. Each agent has its own cursor, drawn inside the LiteGraph canvas.

## Install

From the release zip, unzip `ComfySwarm/` into `ComfyUI/custom_nodes/`; from source,
`git clone https://github.com/SyntaxDiffusion/ComfySwarm` there instead. Then:

```
pip install -r ComfyUI/custom_nodes/ComfySwarm/requirements.txt   # with ComfyUI's Python
```

## 注意看安装说明--Restart ComfyUI. See [INSTALL.md](INSTALL.md) for step-by-step install and troubleshooting.

Requires ComfyUI ≥ 0.47 with frontend ≥ 1.60.

## Sign in

The agents run on DeepSeek models (picked in the panel), through the
[Claude Agent SDK](https://docs.claude.com/en/api/agent-sdk/overview) pointed at DeepSeek's
Anthropic-compatible endpoint.

Paste a DeepSeek API key into the panel's **API key** field and press **Save**. It is stored in
`user/comfyswarm/config.json` on this machine, so every browser that opens the panel uses it, and
it applies from the next request without restarting ComfyUI. Saving verifies the key against
DeepSeek first, so a typo is rejected right away instead of failing silently later. Clearing the
field and saving falls back to whatever credentials the machine already has (`ANTHROPIC_API_KEY`
or a `claude login`); the panel never shows the key again, only its last four characters.

The panel's routes have no authentication of their own. Anyone who can reach your ComfyUI server
can replace the stored key and start agents on it, so keep ComfyUI on localhost or behind your own
auth when you use `--listen`. The key travels over plain HTTP unless ComfyUI is served over TLS.

## Use

Open the **ComfySwarm** tab in the left sidebar, describe a workflow, press Ctrl+Enter.

- **Lead / Builders**: models for the lead agent and the builders.
- **Re-runs**: how many times the lead may re-queue to fix errors or improve results.
- **Cursor speed**: 1×, 2×, 4× or 0 (instant).
- **Stop** interrupts all agents. **Revert** restores the graph from before the last request. **New chat** starts a fresh lead session.

## Sandbox

Agents have no shell, file or web tools: only the ComfyUI graph tools in `claude_swarm/tools.py`.
When a run fails or looks wrong, the lead can read ComfyUI's bundled workflow templates for the model's reference settings.
Builders can only edit nodes they created, inside their own canvas region. Only the lead can queue.
Cursors are drawn in LiteGraph's foreground pass and never interact with the rest of the UI.

## Develop

```
python -m pytest -q   # with ComfyUI's Python
node --test tests_js/*.test.js
```

## License

[GPL-3.0](LICENSE)
