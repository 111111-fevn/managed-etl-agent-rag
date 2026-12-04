import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import * as Vue from 'vue'
import { compileScript, parse } from 'vue/compiler-sfc'

// Compile and render the real SFC, exercising its input events and API payload.
const source = readFileSync(new URL('./DesignWorkflowPanel.vue', import.meta.url), 'utf8')
const { descriptor } = parse(source)
const compiled = compileScript(descriptor, { id: 'studio-input-test', inlineTemplate: true })
const repairSource = readFileSync(new URL('./DesignRepairPanel.vue', import.meta.url), 'utf8')
const repairCompiled = compileScript(parse(repairSource).descriptor, { id: 'repair-test', inlineTemplate: true })
const repairComponent = new Function('Vue', repairCompiled.content
  .replace(/import \{([\s\S]*?)\} from ['"]vue['"]/g, (_, bindings) =>
    'const {' + bindings.replace(/ as /g, ': ') + '} = Vue')
  .replace('export default', 'return'))(Vue)
const component = new Function('Vue', 'RepairComponent', compiled.content
  .replace("import DesignRepairPanel from './DesignRepairPanel.vue'", 'const DesignRepairPanel = RepairComponent')
  .replace(/import \{([\s\S]*?)\} from ['"]vue['"]/g, (_, bindings) =>
    'const {' + bindings.replace(/ as /g, ': ') + '} = Vue')
  .replace('export default', 'return'))(Vue, repairComponent)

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

test('workflow UI sends selected metadata and resumes with expected revision', async () => {
  const calls = []
  const row = { id: 'flow', name: '自然语言设计', requirement: '同步', status: 'interrupted', revision: 3, questions: ['目标字段如何映射？'] }
  const api = async (url, options) => {
    if (options) {
      calls.push({ url, body: JSON.parse(options.body) })
      return options.body.includes('expected_revision') ? { ...row, status: 'blocked', revision: 4, conversation_history: [{ questions: ['目标字段如何映射？'], answer: '确认按同名字段映射' }], plan: { version: '1', name: '方案可见' }, assessment: { passed: false, gates: [{ gate: 'schema', passed: false, errors: [{ code: 'missing_column', message: '源字段不存在', path: 'mappings.0.source' }] }] } } : row
    }
    if (url.endsWith('/model-profiles')) return [{ id: 'primary', label: '主模型', model: 'model-a', configured: true }, { id: 'secondary', label: '第二模型', model: 'model-b', configured: true }]
    if (url.endsWith('/connections')) return [{ id: 'connection', name: '受管库', kind: 'mysql', direction: 'source', status: 'ready' }]
    if (url.endsWith('/profiles')) return [{ id: 'profile', connection_id: 'connection', content: { tables: [{ name: 'users', columns: [] }] } }]
    if (url.endsWith('/workflows')) return []
    throw new Error('unexpected API')
  }
  const root = element('root')
  const app = renderer.createApp(component, { api, tenantId: 'tenant', projects: [{ id: 'project', name: '项目', roles: ['maker'] }] })
  app.mount(root)
  try {
    nodes(root).find(node => node.type === 'select').props['onUpdate:modelValue']('project')
    await settle()
    nodes(root).find(node => node.type === 'button' && text(node).includes('添加档案')).props.onClick()
    await settle()
    const selectors = nodes(root).filter(node => node.type === 'select')
    selectors[1].props['onUpdate:modelValue']('secondary')
    selectors[2].props['onUpdate:modelValue']('profile')
    selectors[3].props['onUpdate:modelValue']('users')
    nodes(root).find(node => node.type === 'textarea').props['onUpdate:modelValue']('同步用户到目标')
    nodes(root).find(node => node.type === 'form').props.onSubmit({ preventDefault() {} })
    await settle()
    assert.deepEqual(calls[0].body.metadata, [{ profile_id: 'profile', table: 'users' }])
    assert.equal(calls[0].body.requirement, '同步用户到目标')
    assert.equal(calls[0].body.profile_id, 'secondary')
    assert.match(text(root), /目标字段如何映射？/)
    const forms = nodes(root).filter(node => node.type === 'form')
    forms[1].props.onSubmit({ preventDefault() {}, target: { elements: { answer: { value: '确认按同名字段映射' } } } })
    await settle()
    assert.deepEqual(calls[1].body, { expected_revision: 3, answer: '确认按同名字段映射' })
    assert.match(text(root), /计划未通过确定性门禁/)
    assert.match(text(root), /方案可见/)
    assert.match(text(root), /查看澄清问答历史/)
    assert.match(text(root), /回答：确认按同名字段映射/)
    assert.match(text(root), /schema：未通过/)
    assert.match(text(root), /源字段不存在/)
    assert.doesNotMatch(text(root), /门禁通过。候选编号/)
  } finally { app.unmount() }
})

test('repair UI switches managed profile, shows history and confirms business plan without a second repair', async () => {
  const calls = []
  const original = { version: '1', name: '修复前' }
  const changed = { version: '1', name: '人工确认后' }
  const workflow = Vue.ref({ id: 'repair-flow', status: 'blocked', revision: 7, repair_count: 0, plan: original, profile_id: 'primary', model_source: { source: 'deployment_environment' } })
  const api = async (url, options) => {
    if (!options) return [{ id: 'primary', label: '主模型', model: 'a', configured: true }, { id: 'secondary', label: '第二模型', model: 'b', configured: true }]
    calls.push({ url, body: JSON.parse(options.body) })
    if (url.endsWith('/repair')) return { ...workflow.value, status: 'human_required', revision: 8, repair_count: 1, profile_id: 'secondary', repair_history: [{ attempt: 1, outcome: 'human_required', before: original, after: changed, before_failed_gates: ['schema'], failure: { code: 'protected_change' }, assessment: { passed: true } }] }
    return { ...workflow.value, status: 'ready', revision: 9, plan: changed, human_confirmations: [{ actor_id: 'maker', answer: calls.at(-1).body.answer, before: original, after: changed }] }
  }
  const root = element('root')
  const app = renderer.createApp({ setup: () => () => Vue.h(repairComponent, { api, base: '/project', workflow: workflow.value, canMake: true, onUpdated: row => { workflow.value = row } }) })
  app.mount(root)
  try {
    await settle()
    nodes(root).find(node => node.type === 'select').props['onUpdate:modelValue']('secondary')
    nodes(root).find(node => node.type === 'button' && text(node).includes('开始有限')).props.onClick()
    await settle()
    assert.deepEqual(calls[0].body, { expected_revision: 7, profile_id: 'secondary' })
    assert.ok(text(root).includes('已用 1 / 2'))
    assert.match(text(root), /protected_change/)
    assert.match(text(root), /修复前/)
    assert.match(text(root), /人工确认后/)
    const editors = nodes(root).filter(node => node.type === 'textarea')
    editors[0].props['onUpdate:modelValue']('确认既有资源和业务规则')
    editors[1].props['onUpdate:modelValue'](JSON.stringify(changed))
    nodes(root).find(node => node.type === 'button' && text(node).includes('确认方案')).props.onClick()
    await settle()
    assert.deepEqual(calls[1].body, { expected_revision: 8, answer: '确认既有资源和业务规则', plan: changed })
    assert.ok(calls[1].url.endsWith('/clarify'))
    assert.equal(calls.filter(call => call.url.endsWith('/repair')).length, 1)
    assert.match(text(root), /确认账号：maker/)
    assert.equal(nodes(root).find(node => node.type === 'button' && text(node).includes('开始有限')).props.disabled, true)
  } finally { app.unmount() }
})

test('repair UI disables calls after limit or without Maker role', async () => {
  for (const [canMake, status, repair_count] of [[true, 'repair_exhausted', 2], [false, 'blocked', 0]]) {
    let calls = 0
    const root = element('root')
    const app = renderer.createApp(repairComponent, { api: async (_url, options) => { if (options) calls++; return [] }, base: '/project', workflow: { id: 'flow', status, repair_count }, canMake })
    app.mount(root)
    try {
      await settle()
      assert.equal(nodes(root).find(node => node.type === 'button').props.disabled, true)
      assert.equal(calls, 0)
    } finally { app.unmount() }
  }
})
