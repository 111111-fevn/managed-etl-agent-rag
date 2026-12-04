<script setup>
import { computed, ref, watch } from 'vue'
const props = defineProps({ api: Function, tenantId: String, projects: Array })
const projectId = ref('')
const profiles = ref([])
const dataset = ref(null)
const reports = ref([])
const detail = ref(null)
const busy = ref(false)
const error = ref('')
const modelProfileId = ref('')
const bindings = ref({})
const models = ref([])
const base = computed(() => `/api/tenants/${props.tenantId}/projects/${projectId.value}/benchmarks/generation`)
const kinds = ['mysql', 'postgresql', 'csv']
const labels = { mysql: 'MySQL', postgresql: 'PostgreSQL', csv: 'CSV' }
async function run(action) {
  busy.value = true; error.value = ''
  try { await action() } catch (cause) { error.value = cause.message } finally { busy.value = false }
}
async function load() {
  profiles.value = []; models.value = []; reports.value = []; detail.value = null; dataset.value = null
  bindings.value = Object.fromEntries(kinds.map(kind => [kind, { source: '', sourceProfile: '', sourceTable: '', target: '', targetProfile: '', targetTable: '', textField: '' }]))
  if (!projectId.value) return
  const [connections, modelList, data, saved] = await Promise.all([
    props.api(`/api/tenants/${props.tenantId}/projects/${projectId.value}/connections`),
    props.api(`${base.value}/model-profiles`), props.api(`${base.value}/dataset`), props.api(`${base.value}/reports`),
  ])
  profiles.value = connections
  models.value = modelList; modelProfileId.value = modelList.find(item => item.configured)?.id || ''
  dataset.value = data; reports.value = saved
}
async function profileChanged(kind, side) {
  const binding = bindings.value[kind]
  const connectionId = binding[side]
  if (!connectionId) return
  const list = await props.api(`/api/tenants/${props.tenantId}/projects/${projectId.value}/connections/${connectionId}/profiles`)
  binding[side + 'Profiles'] = list
  binding[side + 'Profile'] = list[0]?.id || ''
  binding[side + 'Tables'] = list[0]?.content?.tables || []
  binding[side + 'Table'] = binding[side + 'Tables'][0]?.name || ''
  await chooseProfile(kind, side)
}
async function chooseProfile(kind, side) {
  const binding = bindings.value[kind]
  const profile = (binding[side + 'Profiles'] || []).find(item => item.id === binding[side + 'Profile'])
  binding[side + 'Tables'] = profile?.content?.tables || []
  binding[side + 'Table'] = binding[side + 'Tables'][0]?.name || ''
  if (side === 'source' && !binding.textField) binding.textField = binding[side + 'Tables'][0]?.columns?.find(column => column.type.toLowerCase().includes('char') && column.key !== 'PRI')?.name || ''
}
function requestBinding(kind) {
  const binding = bindings.value[kind]
  const sourceTable = binding.sourceTables?.find(table => table.name === binding.sourceTable)
  const targetTable = binding.targetTables?.find(table => table.name === binding.targetTable)
  if (!sourceTable || !targetTable) throw new Error(`请完成 ${labels[kind]} 源与目标档案选择`)
  const mappings = targetTable.columns.map(target => ({ source: target.name, target: target.name }))
  return { source: { profile_id: binding.sourceProfile, table: binding.sourceTable },
    target: { profile_id: binding.targetProfile, table: binding.targetTable }, mappings, text_field: binding.textField }
}
async function start() {
  const payload = { model_profile_id: modelProfileId.value,
    bindings: Object.fromEntries(kinds.map(kind => [kind, requestBinding(kind)])) }
  detail.value = await props.api(`${base.value}/reports`, { method: 'POST', body: JSON.stringify(payload) })
  reports.value = await props.api(`${base.value}/reports`)
}
async function advance() {
  detail.value = await props.api(`${base.value}/reports/${detail.value.id}/next`, { method: 'POST', body: '{}' })
  reports.value = await props.api(`${base.value}/reports`)
}
async function finalize() {
  detail.value = await props.api(`${base.value}/reports/${detail.value.id}/finalize`, { method: 'POST', body: '{}' })
  reports.value = await props.api(`${base.value}/reports`)
}
async function openReport(id) { detail.value = await props.api(`${base.value}/reports/${id}`) }
watch(projectId, () => run(load))
watch(() => props.projects, () => { if (!props.projects.some(project => project.id === projectId.value)) projectId.value = '' })
const canStart = computed(() => projectId.value && modelProfileId.value && kinds.every(kind => {
  const value = bindings.value[kind]
  return value?.sourceProfile && value?.targetProfile && value?.textField
}))
</script>

<template>
  <div class="connections-panel">
    <label class="project-picker">所属项目<select v-model="projectId" :disabled="busy"><option value="">选择项目</option><option v-for="p in projects" :key="p.id" :value="p.id">{{ p.name }}</option></select></label>
    <p v-if="error" class="notice error" role="alert">{{ error }}</p>
    <template v-if="projectId">
      <section v-if="dataset" class="panel">
        <div class="panel-title"><div><p class="eyebrow">GENERATION EVALUATION</p><h2>生成质量 Benchmark</h2></div><span class="badge accent">{{ dataset.version }} · {{ dataset.denominator }} 例</span></div>
        <p class="muted">独立绑定真实源和 Doris 档案，使用项目模型配置逐例生成并通过唯一计划门禁与语义评分。失败仍计入固定分母；最多两次技术修复；不触发数据执行。</p>
        <div class="form-grid"><label>生成模型<select v-model="modelProfileId" :disabled="busy"><option v-for="model in models" :key="model.id" :value="model.id" :disabled="!model.configured">{{ model.label }} · {{ model.model }}{{ model.configured ? '' : ' · 未配置' }}</option></select></label></div>
        <div v-for="kind in kinds" :key="kind" class="form-grid benchmark-binding">
          <strong>{{ labels[kind] }}</strong>
          <label>源连接<select v-model="bindings[kind].source" @change="profileChanged(kind, 'source')"><option value="">选择真实源</option><option v-for="c in profiles.filter(c => c.kind === kind && c.direction === 'source')" :key="c.id" :value="c.id">{{ c.name }} · {{ c.resource_id }}</option></select></label>
          <label>源档案<select v-model="bindings[kind].sourceProfile" @change="chooseProfile(kind, 'source')"><option v-for="p in bindings[kind].sourceProfiles || []" :key="p.id" :value="p.id">{{ p.version }} · {{ p.content?.schema_sha256 || p.id }}</option></select></label>
          <label>源表<select v-model="bindings[kind].sourceTable"><option v-for="t in bindings[kind].sourceTables || []" :key="t.name" :value="t.name">{{ t.name }}</option></select></label>
          <label>Doris目标连接<select v-model="bindings[kind].target" @change="profileChanged(kind, 'target')"><option value="">选择真实目标</option><option v-for="c in profiles.filter(c => c.kind === 'doris' && c.direction === 'target')" :key="c.id" :value="c.id">{{ c.name }} · {{ c.resource_id }}</option></select></label>
          <label>目标档案<select v-model="bindings[kind].targetProfile" @change="chooseProfile(kind, 'target')"><option v-for="p in bindings[kind].targetProfiles || []" :key="p.id" :value="p.id">{{ p.version }} · {{ p.content?.schema_sha256 || p.id }}</option></select></label>
          <label>目标表<select v-model="bindings[kind].targetTable"><option v-for="t in bindings[kind].targetTables || []" :key="t.name" :value="t.name">{{ t.name }}</option></select></label>
          <label>语义检查文本字段<input v-model="bindings[kind].textField" placeholder="如 full_name" maxlength="64"></label>
          <small>映射按同名字段生成，提交前由后端检查完整目标覆盖和真实Schema兼容性。</small>
        </div>
        <button class="primary" :disabled="busy || !canStart" @click="run(start)">创建并冻结 20 例报告</button>
      </section>
      <section v-if="detail" class="panel">
        <div class="panel-title"><div><p class="eyebrow">{{ detail.status }}</p><h2>报告 {{ detail.id }}</h2></div><span class="badge" :class="detail.summary.target_met ? 'accent' : ''">首轮 {{ (detail.summary.first_accuracy * 100).toFixed(0) }}% · 最终 {{ (detail.summary.final_accuracy * 100).toFixed(0) }}%</span></div>
        <p class="muted">{{ detail.summary.completed }}/{{ detail.summary.denominator }} 完成；首轮 {{ detail.summary.first_correct }} 正确，最终 {{ detail.summary.final_correct }} 正确。{{ detail.summary.real_model ? '部署管理真实模型配置' : '测试 Provider，不计真实模型通过' }} · 门槛 {{ (detail.summary.target_accuracy * 100).toFixed(0) }}%。</p>
        <div class="actions"><button class="primary" :disabled="busy || !detail.cases.some(item => item.status === 'pending')" @click="run(advance)">运行下一例</button><button class="secondary" :disabled="busy || detail.status === 'finalized'" @click="run(finalize)">结束并将未运行用例计失败</button></div>
        <div class="table-scroll"><table><thead><tr><th>用例</th><th>状态</th><th>首轮</th><th>最终</th><th>修复</th><th>失败 / 语义差异</th></tr></thead><tbody><tr v-for="item in detail.cases" :key="item.id"><td>{{ item.id }} · {{ item.title }}</td><td>{{ item.status }}</td><td>{{ item.attempts?.[0]?.correct ? '通过' : '失败' }}</td><td>{{ item.final_correct ? '通过' : '失败' }}</td><td>{{ item.repair_count || 0 }}</td><td>{{ item.attempts?.at(-1)?.failure || item.attempts?.at(-1)?.semantic_differences?.join('、') || '—' }}</td></tr></tbody></table></div>
      </section>
      <section class="panel"><div class="panel-title"><h2>历史报告</h2><span class="count">{{ reports.length }}</span></div><div class="table-scroll"><table><thead><tr><th>创建时间</th><th>状态</th><th>数据集</th><th>模型</th><th>准确率</th><th>操作</th></tr></thead><tbody><tr v-for="report in reports" :key="report.id"><td>{{ report.created_at }}</td><td>{{ report.status }}</td><td>{{ report.conditions.dataset_version }} · {{ report.summary.denominator }}</td><td>{{ report.conditions.model.label }}</td><td>{{ (report.summary.final_accuracy * 100).toFixed(0) }}%</td><td><button class="text-button" @click="run(() => openReport(report.id))">查看</button></td></tr></tbody></table></div></section>
    </template>
  </div>
</template>
