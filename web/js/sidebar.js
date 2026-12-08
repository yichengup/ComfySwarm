// The IDE-style chat panel. Pure DOM; ComfyUI objects are injected.
import { MILESTONES, activitySummary, countAmount, countKey, describeTool } from './activity.js'
import { graphBounds } from './graph_ops.js'
import { makeSizeOf } from './measure.js'
import { renderMarkdown } from './markdown.js'

const ICONS = { spawn_builder: '▶', message_builder: '↪', stop_builder: '■', tidy_canvas: '▦', queue_workflow: '⏵', wait_result: '⏳', view_outputs: '👁' }

// DeepSeek model ids. deepseek-flash is the only one that accepts images, so it is the default:
// view_outputs feeds output pictures back to the lead.
const MODELS = ['deepseek-flash', 'deepseek-v4-pro']

// The key is stored on the ComfyUI server (user/comfyswarm/config.json), so every browser here uses it.
const KEY_HINT = 'DeepSeek API key for this ComfyUI. Saved on the server and used by every browser that opens the panel.'
const CSS = `
.cs-root{display:flex;flex-direction:column;height:100%;font-size:13px;color:var(--fg-color,#ddd)}
.cs-settings{display:grid;grid-template-columns:auto 1fr;gap:4px 8px;padding:8px;border-bottom:1px solid var(--border-color,#444)}
.cs-settings select,.cs-settings input{background:var(--comfy-input-bg,#222);color:inherit;border:1px solid var(--border-color,#444);border-radius:4px;padding:2px 4px}
.cs-key{display:flex;gap:4px;min-width:0}.cs-key input{flex:1;min-width:0}
.cs-key button{flex:none;padding:2px 8px;border-radius:4px;border:1px solid var(--border-color,#444);background:var(--comfy-menu-bg,#333);color:inherit;cursor:pointer}
.cs-key button:disabled{opacity:.4;cursor:default}
.cs-roster{display:flex;flex-direction:column;gap:4px;padding:6px 8px;border-bottom:1px solid var(--border-color,#444)}
.cs-roster:empty{display:none}
.cs-agent{display:flex;gap:6px;align-items:center;font-size:12px;min-width:0}
.cs-dot{width:9px;height:9px;border-radius:50%;flex:none}
.cs-agent .cs-name{font-weight:600;flex:none}.cs-agent .cs-state{opacity:.7;flex:none}
.cs-agent .cs-line{opacity:.6;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.cs-log{flex:1;overflow-y:auto;padding:8px;display:flex;flex-direction:column;gap:8px}
.cs-msg{padding:6px 8px;border-radius:6px;line-height:1.45;overflow-wrap:anywhere}
.cs-user{background:var(--comfy-input-bg,#2a2a2a);align-self:flex-end;max-width:90%}
.cs-assistant pre{background:#0006;padding:6px;border-radius:4px;overflow-x:auto}
.cs-activity{font-size:12px;opacity:.75}
.cs-activity summary{cursor:pointer;list-style:none;padding:2px 0}
.cs-activity summary::before{content:'⚙ '}
.cs-activity ul{margin:4px 0 0;padding-left:16px;max-height:180px;overflow-y:auto}
.cs-activity li{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.cs-milestone{font-size:12px;padding:3px 8px;border-left:2px solid var(--border-color,#555)}
.cs-milestone .cs-detail{opacity:.65}
.cs-error{color:#f87171}.cs-meta{opacity:.55;font-size:11px}
.cs-input{display:flex;flex-direction:column;gap:6px;padding:8px;border-top:1px solid var(--border-color,#444)}
.cs-input textarea{min-height:64px;resize:vertical;background:var(--comfy-input-bg,#222);color:inherit;border:1px solid var(--border-color,#444);border-radius:6px;padding:6px}
.cs-buttons{display:flex;gap:6px}.cs-buttons button{flex:1;padding:5px;border-radius:5px;border:1px solid var(--border-color,#444);background:var(--comfy-menu-bg,#333);color:inherit;cursor:pointer}
.cs-buttons button:disabled{opacity:.4;cursor:default}
`

function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag)
  for (const [k, v] of Object.entries(attrs)) {
    if (k === 'text') node.textContent = v
    else if (k.startsWith('on')) node.addEventListener(k.slice(2), v)
    else node.setAttribute(k, v)
  }
  for (const child of children) node.append(child)
  return node
}

export class SwarmPanel {
  constructor({ app, api, cursors }) {
    this.app = app
    this.api = api
    this.cursors = cursors
    this.agents = new Map()
    this.toolCards = new Map()
    this.snapshots = []
    this.activity = null
    this.bubble = null
    this.sawDelta = false
    this.busy = false
    if (!document.getElementById('claude-swarm-css')) {
      document.head.append(el('style', { id: 'claude-swarm-css', text: CSS }))
    }
    this.root = this.build()
  }

  get graph() {
    return this.app.canvas?.graph ?? this.app.graph
  }

  mount(container) {
    container.append(this.root)
    this.loadKey().catch(() => {})
  }

  async loadKey() {
    const res = await this.api.fetchApi('/claude/config')
    const body = await res.json().catch(() => ({}))
    this.apiKey.placeholder = body.configured ? `saved …${body.hint} — paste a new key to replace` : 'paste your DeepSeek API key'
    this.clearKeyBtn.disabled = !body.configured
  }

  async saveKey(key = this.apiKey.value.trim()) {
    const res = await this.post('/claude/config', { api_key: key })
    const body = await res.json().catch(() => ({}))
    if (!res.ok) {
      this.note(body.error ?? `Could not save the key (${res.status})`, 'cs-error')
      return
    }
    this.apiKey.value = ''
    this.note(body.configured ? 'API key saved. Agents use it from the next request.' : 'API key cleared. Agents fall back to this machine\'s own credentials.', 'cs-meta')
    await this.loadKey().catch(() => {})
  }

  build() {
    const select = (values, value) => {
      const s = el('select', {}, values.map((v) => el('option', { value: v, text: v })))
      s.value = value
      return s
    }
    this.leadModel = select(MODELS, MODELS[0])
    this.builderModel = select(MODELS, MODELS[0])
    this.maxIter = el('input', { type: 'number', min: '0', max: '10', value: '3' })
    this.speed = select(['1', '2', '4', '0'], '1')
    this.speed.addEventListener('change', () => { this.cursors.speed = Number(this.speed.value) })
    this.apiKey = el('input', { type: 'password', autocomplete: 'off', spellcheck: 'false', title: KEY_HINT })
    this.saveKeyBtn = el('button', { text: 'Save', title: 'Save this key for every browser on this ComfyUI', onclick: () => this.saveKey() })
    this.clearKeyBtn = el('button', { text: 'Clear', title: 'Remove the saved key; agents fall back to this machine\'s own credentials', onclick: () => this.saveKey('') })
    this.keyRow = el('div', { class: 'cs-key' }, [this.apiKey, this.saveKeyBtn, this.clearKeyBtn])
    this.roster = el('div', { class: 'cs-roster' })
    this.log = el('div', { class: 'cs-log' })
    this.input = el('textarea', { placeholder: 'Describe a workflow… (Ctrl+Enter to send)' })
    this.input.addEventListener('keydown', (e) => {
      if (e.key !== 'Enter' || !(e.ctrlKey || e.metaKey)) return
      // Ctrl+Enter is also ComfyUI's Queue shortcut: keep it from queuing the canvas.
      e.preventDefault()
      e.stopPropagation()
      this.send()
    })
    this.sendBtn = el('button', { text: 'Send', onclick: () => this.send() })
    this.stopBtn = el('button', { text: 'Stop', onclick: () => this.stop(), disabled: '' })
    this.revertBtn = el('button', { text: 'Revert', title: 'Restore the graph from before the last request', onclick: () => this.revert(), disabled: '' })
    const newBtn = el('button', { text: 'New chat', onclick: () => this.reset() })
    return el('div', { class: 'cs-root' }, [
      el('div', { class: 'cs-settings' }, [
        el('label', { text: 'Lead' }), this.leadModel,
        el('label', { text: 'Builders' }), this.builderModel,
        el('label', { text: 'Re-runs' }), this.maxIter,
        el('label', { text: 'Cursor speed' }), this.speed,
        el('label', { text: 'API key', title: KEY_HINT }), this.keyRow,
      ]),
      this.roster,
      this.log,
      el('div', { class: 'cs-input' }, [this.input, el('div', { class: 'cs-buttons' }, [this.sendBtn, this.stopBtn, this.revertBtn, newBtn])]),
    ])
  }

  settings() {
    return { lead_model: this.leadModel.value, builder_model: this.builderModel.value, max_iterations: Number(this.maxIter.value) }
  }

  setBusy(busy) {
    this.busy = busy
    this.sendBtn.disabled = busy
    this.stopBtn.disabled = !busy
    this.revertBtn.disabled = busy || this.snapshots.length === 0
  }

  append(node) {
    const stick = this.log.scrollHeight - this.log.scrollTop - this.log.clientHeight < 40
    this.log.append(node)
    if (stick) this.log.scrollTop = this.log.scrollHeight
    return node
  }

  note(text, cls = 'cs-meta') {
    this.append(el('div', { class: `cs-msg ${cls}`, text }))
  }

  async post(path, body) {
    return this.api.fetchApi(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body ?? {}) })
  }

  async send() {
    const text = this.input.value.trim()
    if (!text || this.busy) return
    this.snapshots.push(structuredClone(this.graph.serialize()))
    this.input.value = ''
    this.append(el('div', { class: 'cs-msg cs-user', text }))
    this.bubble = null
    this.setBusy(true)
    const res = await this.post('/claude/chat', {
      text, client_id: this.api.clientId,
      settings: this.settings(), bounds: graphBounds(this.graph, makeSizeOf(this.app)),
    })
    if (!res.ok) {
      const body = await res.json().catch(() => ({}))
      this.note(body.error ?? `Request failed (${res.status})`, 'cs-error')
      this.snapshots.pop()
      this.setBusy(false)
    }
  }

  async stop() {
    await this.post('/claude/stop')
  }

  async reset() {
    await this.post('/claude/reset')
    this.log.replaceChildren()
    this.roster.replaceChildren()
    this.agents.clear()
    this.toolCards.clear()
    this.activity = null
    this.cursors.clear()
  }

  async revert() {
    const snap = this.snapshots.pop()
    if (snap) await this.app.loadGraphData(snap)
    this.note('Graph restored to before the last request.')
    this.setBusy(false)
  }

  updateAgent(agent) {
    let row = this.agents.get(agent.id)
    if (!row) {
      row = {
        dot: el('span', { class: 'cs-dot' }),
        name: el('span', { class: 'cs-name' }),
        state: el('span', { class: 'cs-state' }),
        line: el('span', { class: 'cs-line' }),
        counts: { nodes: 0, links: 0 },
      }
      row.el = el('div', { class: 'cs-agent' }, [row.dot, row.name, row.state, row.line])
      this.roster.append(row.el)
      this.agents.set(agent.id, row)
    }
    row.dot.style.background = agent.color
    row.name.textContent = agent.name
    row.state.textContent = agent.state
    if (agent.task && !row.line.textContent) row.line.textContent = agent.task
    if (agent.state === 'working') this.cursors.ensure(agent)
    if (['done', 'failed', 'stopped'].includes(agent.state)) setTimeout(() => this.cursors.remove(agent.id), 1200)
  }

  nameOf(agentId) {
    return this.agents.get(agentId)?.name.textContent
  }

  builderTool(ev) {
    const row = this.agents.get(ev.agent_id)
    if (!row) return
    const key = countKey(ev.name)
    if (key === 'nodes' || key === 'links') row.counts[key] += countAmount(ev.name, ev.input)
    const { nodes, links } = row.counts
    row.state.textContent = `${nodes} node${nodes === 1 ? '' : 's'} · ${links} link${links === 1 ? '' : 's'}`
    row.line.textContent = describeTool(ev.name, ev.input, (id) => this.nameOf(id))
  }

  leadTool(ev) {
    const text = describeTool(ev.name, ev.input, (id) => this.nameOf(id))
    if (MILESTONES.has(ev.name)) {
      this.activity = null
      const detail = el('span', { class: 'cs-detail' })
      const line = this.append(el('div', { class: 'cs-milestone', title: ev.input?.task ?? '' }, [`${ICONS[ev.name] ?? '•'} ${text} `, detail]))
      this.toolCards.set(ev.tool_use_id, { kind: 'milestone', name: ev.name, line, detail })
      return
    }
    if (!this.activity) {
      const summary = el('summary')
      const list = el('ul')
      this.activity = { summary, list, counts: { actions: 0, nodes: 0, links: 0, values: 0, errors: 0 } }
      this.append(el('details', { class: 'cs-activity' }, [summary, list]))
    }
    const a = this.activity
    a.counts.actions++
    const key = countKey(ev.name)
    if (key) a.counts[key] += countAmount(ev.name, ev.input)
    a.summary.textContent = activitySummary(a.counts)
    const item = el('li', { text })
    a.list.append(item)
    this.toolCards.set(ev.tool_use_id, { kind: 'activity', item, activity: a })
  }

  toolResult(ev) {
    const tc = this.toolCards.get(ev.tool_use_id)
    if (!tc) return
    if (tc.kind === 'activity') {
      if (!ev.is_error) return
      tc.item.classList.add('cs-error')
      tc.item.title = ev.preview
      tc.activity.counts.errors++
      tc.activity.summary.textContent = activitySummary(tc.activity.counts)
      return
    }
    if (ev.is_error) {
      tc.line.classList.add('cs-error')
      tc.detail.textContent = `— ${ev.preview.slice(0, 160)}`
      return
    }
    if (tc.name === 'wait_result') {
      try {
        const r = JSON.parse(ev.preview)
        tc.detail.textContent = r.errors?.length ? `— ${r.status}: ${r.errors[0].message.slice(0, 120)}` : `— ${r.status}`
        if (r.errors?.length) tc.line.classList.add('cs-error')
      } catch { tc.detail.textContent = '— finished' }
    } else if (tc.name === 'queue_workflow') {
      tc.detail.textContent = '— queued'
    }
  }

  onEvent(ev) {
    const lead = ev.agent_id === 'lead'
    switch (ev.kind) {
      case 'agent':
        this.updateAgent(ev.agent)
        break
      case 'text_delta':
        if (!lead) break
        this.activity = null
        if (!this.bubble) {
          this.bubble = this.append(el('div', { class: 'cs-msg cs-assistant' }))
          this.bubble.raw = ''
        }
        this.bubble.raw += ev.text
        this.bubble.innerHTML = renderMarkdown(this.bubble.raw)
        this.sawDelta = true
        break
      case 'text':
        if (lead && !this.sawDelta) {
          const b = this.append(el('div', { class: 'cs-msg cs-assistant' }))
          b.innerHTML = renderMarkdown(ev.text)
        }
        this.sawDelta = false
        break
      case 'tool':
        if (!lead) { this.builderTool(ev); break }
        this.bubble = null
        this.leadTool(ev)
        break
      case 'tool_result':
        this.toolResult(ev)
        break
      case 'turn_end':
        if (lead && ev.is_error) this.note(String(ev.result ?? 'The agent failed.').slice(0, 300), 'cs-error')
        break
      case 'error':
        this.note(ev.message, 'cs-error')
        break
      case 'stopped':
        if (this.busy) this.note('Stopped.')
        break
      case 'done':
        this.bubble = null
        this.activity = null
        this.setBusy(false)
        setTimeout(() => this.cursors.clear(), 1500)
        break
    }
  }
}
