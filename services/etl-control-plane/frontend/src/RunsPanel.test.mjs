import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import * as Vue from 'vue'
import { compileScript, parse } from 'vue/compiler-sfc'

// Compile and render the real SFC, exercising its input events and API payload.
const source = readFileSync(new URL('./RunsPanel.vue', import.meta.url), 'utf8')
const { descriptor } = parse(source)
const compiled = compileScript(descriptor, { id: 'publication-recovery-test', inlineTemplate: true })
const component = new Function('Vue', compiled.content
  .replace(/import \{([\s\S]*?)\} from ['"]vue['"]/g, (_, bindings) =>
    'const {' + bindings.replace(/ as /g, ': ') + '} = Vue')
  .replace(/import (\w+) from ['"][^'"]+\.vue['"]/g, (_, name) => 'const ' + name + ' = { render: () => null }')
  .replace('export default', 'return'))(Vue)

globalThis.document = { activeElement: null }
function element(type, text = '') {
  return {
    type, text, children: [], props: {}, tagName: type.toUpperCase(),
    addEventListener() {}, removeEventListener() {},
    get options() { return this.children.filter(child => child.type === 'option') },
    setAttribute(name, value) { this.props[name] = value },
    removeAttribute(name) { delete this.props[name] },
  }
}
const renderer = Vue.createRenderer({
  createElement: element,
  createText: text => element('#text', text),
  createComment: text => element('#comment', text),
  setText: (node, text) => { node.text = text },
  setElementText: (node, text) => { node.text = text; node.children = [] },
  parentNode: node => node.parent,
  nextSibling: node => node.parent?.children[node.parent.children.indexOf(node) + 1],
  patchProp: (node, key, _previous, value) => { node.props[key] = value; if (['value', 'checked'].includes(key)) node[key] = value },
  insert(node, parent, anchor = null) {
    if (node.parent) node.parent.children.splice(node.parent.children.indexOf(node), 1)
    node.parent = parent
    const index = anchor ? parent.children.indexOf(anchor) : -1
    if (index < 0) parent.children.push(node)
    else parent.children.splice(index, 0, node)
  },
  remove(node) { node.parent.children.splice(node.parent.children.indexOf(node), 1) },
})
function nodes(root) { return [root, ...root.children.flatMap(nodes)] }
function text(node) { return node.text + node.children.map(text).join('') }
async function settle() {
  for (let i = 0; i < 5; i++) { await Promise.resolve(); await Vue.nextTick() }
}

async function page(phase = 'unknown', roles = ['operator']) {
  const calls = []
  let postAttempts = 0
  const publication = {
    approved_contract: true, published: false,
    intent: { intent_id: 'intent-original', phase, reason: 'before_state_observed_no_replay' },
    observations: [{ record_id: 'observation-before', intent_id: 'intent-original', phase: 'unknown',
      basis: 'before_state_observed_no_replay', observed: { stable: { partition_ids: ['before-partition'] } },
      updated_at: '2026-11-15T01:00:00Z' }],
  }
  const runs = ['run-original', 'run-other'].map(id => ({
    id, preparation_id: 'preparation', subject: 'operator', status: 'publication_pending',
    accepted_at: '2026-11-15T00:00:00Z', outbox: { status: 'dispatched', attempts: 1 },
    execution: { publication_state: structuredClone(publication), reconciliation: [] },
  }))
  const projects = Vue.reactive([{ id: 'project', name: '项目', roles: [...roles] }])
  const api = async (url, options) => {
    if (!options) {
      if (url.endsWith('/preparations')) return []
      if (url.endsWith('/runs')) return structuredClone(runs)
      throw new Error('unexpected read: ' + url)
    }
    calls.push({ url, method: options.method, body: JSON.parse(options.body) })
    if (++postAttempts === 1) throw new Error('响应未确认')
    runs[0].execution.publication_state.observations.push({
      record_id: 'observation-confirmed', intent_id: 'intent-original', phase: 'confirmed',
      basis: 'after_identity_confirmed', observed: { stable: { partition_ids: ['after-partition'] } },
      updated_at: '2026-11-15T02:00:00Z',
    })
    return { record_id: 'observation-confirmed' }
  }
  const root = element('root')
  const app = renderer.createApp(component, { api, tenantId: 'tenant', projects })
  app.mount(root)
  const picker = () => nodes(root).find(node => node.type === 'select')
  picker().props['onUpdate:modelValue']('project')
  await settle()
  const button = label => nodes(root).find(node => node.type === 'button' && text(node).includes(label))
  const choose = async id => {
    button(id).props.onClick()
    await settle()
  }
  await choose('run-original')
  return { root, app, calls, projects, picker, button, choose,
    async click(label) { await button(label).props.onClick(); await settle() } }
}

test('publication recovery retains its original intent and key after an unknown response', async () => {
  const ui = await page()
  try {
    assert.match(text(ui.root), /仍观测到交换前身份；保持隔离，禁止重放交换/)
    assert.match(text(ui.root), /observation-before/)
    assert.match(text(ui.root), /before-partition/)
    await ui.click('只读核对原发布')
    assert.equal(ui.calls.length, 1)
    assert.equal(ui.calls[0].url, '/api/tenants/tenant/projects/project/runs/run-original/publication/reconcile')
    assert.equal(ui.calls[0].method, 'POST')
    assert.equal(ui.calls[0].body.intent_id, 'intent-original')
    assert.ok(ui.calls[0].body.idempotency_key)
    assert.equal(ui.picker().props.disabled, true)
    assert.match(text(ui.root), /响应未确认/)
    await ui.choose('run-other')
    await ui.click('重试同一发布核对')
    assert.equal(ui.calls.length, 1)
    assert.match(text(ui.root), /请选回原发布核对请求绑定的运行/)
    await ui.choose('run-original')
    await ui.click('重试同一发布核对')
    assert.deepEqual(ui.calls[1], ui.calls[0])
    assert.equal(ui.picker().props.disabled, false)
    assert.match(text(ui.root), /observation-confirmed/)
    assert.match(text(ui.root), /正式表与旧表物理身份均与原意图一致/)
    assert.match(text(ui.root), /after-partition/)
    ui.projects[0].roles.splice(0)
    await settle()
    assert.equal(ui.button('只读核对原发布'), undefined)
  } finally { ui.app.unmount() }
})

test('prepared intents cannot request recovery and nonoperators have no recovery action', async () => {
  const prepared = await page('prepared')
  try {
    assert.equal(prepared.button('只读核对原发布').props.disabled, true)
    assert.equal(prepared.calls.length, 0)
  } finally { prepared.app.unmount() }
  const viewer = await page('unknown', ['maker'])
  try {
    assert.equal(viewer.button('只读核对原发布'), undefined)
    assert.match(text(viewer.root), /observation-before/)
    assert.equal(viewer.calls.length, 0)
  } finally { viewer.app.unmount() }
})
