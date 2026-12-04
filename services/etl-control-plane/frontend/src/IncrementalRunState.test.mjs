import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import * as Vue from 'vue'
import { renderToString } from 'vue/server-renderer'
import { compileScript, parse } from 'vue/compiler-sfc'

// Render the real SFC at its public state prop; assertions exclude collapsed raw evidence.
const { descriptor } = parse(readFileSync(new URL('./IncrementalRunState.vue', import.meta.url), 'utf8'))
const compiled = compileScript(descriptor, { id: 'incremental-run-state-test', inlineTemplate: true })
const component = new Function('Vue', compiled.content
  .replace(/import \{([\s\S]*?)\} from ['"]vue['"]/g, (_, bindings) =>
    'const {' + bindings.replace(/ as /g, ': ') + '} = Vue')
  .replace('export default', 'return'))(Vue)

const state = () => ({
  contract: {
    before: { cursor: { updated_at_us: 100, primary_key: 7 } },
    lower_updated_at_us: 90, upper: { updated_at_us: 200, primary_key: 9 }, lookback_us: 10,
    deletions: 'unsupported',
  },
  confirmed: { cursor: { updated_at_us: 200, primary_key: 9 }, revision: 2, snapshot_id: 'snapshot-published' },
  history: { phase: 'finished', reason: null, result: {} },
  advance_policy: 'publication_confirmation_transaction_only', real_l2_qualified: false,
})
async function visible(input) {
  const html = await renderToString(Vue.createSSRApp(component, { state: input }))
  return html.replace(/<details[\s\S]*?<\/details>/g, '')
}

test('confirmed durable watermark is shown as a persisted fact after publication, without a development acceptance warning', async () => {
  const html = await visible(state())
  assert.match(html, /当前持久水位已确认/)
  assert.match(html, /snapshot-published/)
  assert.match(html, /\(200, 9\)/)
  assert.match(html, /finished/)
  assert.doesNotMatch(html, /真实完整增量运行尚未通过验收|本次运行已发布|已取得.*L2/)
})

test('unknown history exposes the blocking reason while a previous snapshot watermark stays distinct from this run', async () => {
  const input = state()
  input.confirmed = { cursor: { updated_at_us: 100, primary_key: 7 }, revision: 1, snapshot_id: 'snapshot-older' }
  input.history = { phase: 'unknown', reason: 'history_worker_result_unknown', result: null }
  const html = await visible(input)
  assert.match(html, /unknown/)
  assert.match(html, /history_worker_result_unknown/)
  assert.match(html, /保持目标隔离/)
  assert.match(html, /snapshot-older/)
  assert.match(html, /本次运行的发布状态请以发布事实为准/)
  assert.doesNotMatch(html, /本次运行已发布|真实完整增量运行尚未通过验收/)
})

test('unqualified history bytes keep the recorded watermark visible and explain the bounded window limits', async () => {
  const input = state()
  input.confirmed.snapshot_id = 'snapshot-before-byte-check'
  input.history = { phase: 'unqualified', reason: 'incremental_history_sink_bytes_unqualified',
    result: { history_mutation_started: false, sink_bytes: null, publication_eligible: false } }
  const html = await visible(input)
  assert.match(html, /缺少历史合并的可信写入字节/)
  assert.match(html, /尚未开始历史复制/)
  assert.match(html, /当前持久水位已确认/)
  assert.match(html, /snapshot-before-byte-check/)
  assert.match(html, /unqualified/)
  assert.match(html, /有界.*非 CDC/)
  assert.match(html, /回看窗口（微秒）<\/dt><dd>10/)
  assert.match(html, /不支持物理删除或超出回看窗口的晚到数据/)
  assert.doesNotMatch(html, /真实完整增量运行尚未通过验收|本次运行已发布|已取得.*L2/)
})

test('missing history and watermark are presented as absent facts rather than an inferred running stage', async () => {
  const input = state()
  input.confirmed = null
  input.history = null
  const html = await visible(input)
  assert.match(html, /尚无确认持久水位/)
  assert.match(html, /尚无确认快照/)
  assert.match(html, /尚无历史阶段记录/)
  assert.doesNotMatch(html, /当前持久水位已确认|等待增量通道终止|本次运行已发布/)
  assert.doesNotMatch(await visible(null), /订单水位与完整历史/)
})
