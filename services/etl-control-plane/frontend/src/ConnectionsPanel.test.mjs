import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import * as Vue from 'vue'
import { compileScript, parse } from 'vue/compiler-sfc'

// Compile and render the real SFC, exercising its input events and API payload.
const source = readFileSync(new URL('./ConnectionsPanel.vue', import.meta.url), 'utf8')
const { descriptor } = parse(source)
const compiled = compileScript(descriptor, { id: 'vault-profile-display-test', inlineTemplate: true })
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

test('standard Vault profile shows its name, pinned version and safe references for both slots', async () => {
  const connection = { id: 'connection', name: 'Vault connection', kind: 'mysql', status: 'ready',
    secret_profile: 'vault', secret_version: 2, secret_reference_id: 'readonly-ref',
    writer_secret_profile: 'vault', writer_secret_version: 3, writer_secret_reference_id: 'writer-ref' }
  const api = async url => {
    if (url.endsWith('/connector-resources') || url.endsWith('/profiles')) return []
    if (url.endsWith('/connections')) return [connection]
    throw new Error('unexpected request')
  }
  const root = element('root')
  const app = renderer.createApp(component, { api, tenantId: 'tenant',
    projects: [{ id: 'project', name: 'Project', roles: ['auditor'] }] })
  app.mount(root)
  try {
    nodes(root).find(node => node.type === 'select').props['onUpdate:modelValue']('project')
    await settle()
    nodes(root).find(node => node.type === 'button' && text(node).includes('查看档案')).props.onClick()
    await settle()
    const rendered = text(root)
    assert.equal((rendered.match(/Vault KVv2/g) || []).length, 2)
    assert.ok(rendered.includes('凭据版本 2') && rendered.includes('执行写入凭据版本 3'))
    assert.ok(rendered.includes('readonly-ref') && rendered.includes('writer-ref'))
    assert.ok(!rendered.includes('存储 Profile 未知'))
  } finally { app.unmount() }
})
