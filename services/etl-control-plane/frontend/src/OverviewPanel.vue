<script setup>
import { ref, watch } from 'vue'
const props = defineProps({ api: Function, tenantId: String, projects: Array })
const projectId = ref('')
const facts = ref(null)
const error = ref('')
const busy = ref(false)
let requestSequence = 0
const cards = { connections: '连接与资产', candidates: '管道草稿', versions: '冻结版本', preparations: '准备单', runs: '运行记录', schedules: '周期调度', published_snapshots: '已发布快照', evidence_events: '项目证据事件' }
const resourceNames = { 'mysql:source': 'MySQL 源', 'postgresql:source': 'PostgreSQL 源', 'csv:source': 'CSV 源', 'doris:target': 'Doris 目标' }
const stateNames = { queued: '已排队', submitting: '提交中', running: '运行中', succeeded: '已成功', failed: '已失败', published: '已发布', cancelled: '已取消', unknown: '待对账' }
async function refresh() {
  facts.value = null
  error.value = ''
  if (!projectId.value) return
  busy.value = true
  const requested = projectId.value
  const sequence = ++requestSequence
  try {
    const result = await props.api(`/api/tenants/${props.tenantId}/projects/${requested}/overview`)
    if (sequence === requestSequence && requested === projectId.value) facts.value = result
  } catch (e) {
    if (sequence === requestSequence && requested === projectId.value) error.value = e.message
  } finally {
    if (sequence === requestSequence) busy.value = false
  }
}
watch(() => props.projects, projects => {
  if (!projects.some(project => project.id === projectId.value)) projectId.value = projects[0]?.id || ''
}, { immediate: true })
watch(projectId, refresh, { immediate: true })
</script>

<template>
  <section class="panel">
    <div class="panel-title"><div><p class="eyebrow">项目运行事实</p><h2>总览</h2></div><button class="secondary" :disabled="busy || !projectId" @click="refresh">刷新总览</button></div>
    <label>当前项目<select v-model="projectId"><option disabled value="">选择项目</option><option v-for="project in projects" :key="project.id" :value="project.id">{{ project.name }}</option></select></label>
    <p class="muted">统计来自当前项目的持久化记录。质量允许发布、快照已发布与真实 L2 验收是不同事实。</p>
    <p v-if="error" class="notice error" role="alert">{{ error }}</p>
    <p v-if="busy" role="status">正在读取项目事实…</p>
    <template v-if="facts">
      <div class="overview-grid"><article v-for="(label, key) in cards" :key="key" class="overview-card"><span>{{ label }}</span><strong>{{ facts.counts[key] }}</strong></article></div>
      <div class="overview-grid">
        <article class="overview-card"><span>待审批门禁</span><strong>{{ facts.pending_approval_gates }}</strong></article>
        <article class="overview-card"><span>发布尝试成功率</span><strong>{{ facts.run_success_rate.value === null ? '暂无已结束发布尝试' : `${(facts.run_success_rate.value * 100).toFixed(1)}%` }}</strong><small>已发布或已回退 {{ facts.run_success_rate.numerator }} / 已结束发布尝试 {{ facts.run_success_rate.denominator }}</small></article>
      </div>
      <h3>资源分布</h3>
      <div class="badges"><span v-for="(count, resource) in facts.resource_distribution" :key="resource" class="badge">{{ resourceNames[resource] || resource }} · {{ count }}</span><span v-if="!Object.keys(facts.resource_distribution).length" class="muted">尚无已登记资源</span></div>
      <h3>运行状态分布</h3>
      <div class="badges"><span v-for="(count, state) in facts.run_states" :key="state" class="badge">{{ stateNames[state] || state }} · {{ count }}</span><span v-if="!facts.counts.runs" class="muted">尚无运行记录</span></div>
      <p>质量报告已结算 {{ facts.quality.finalized }} 份；允许发布 {{ facts.quality.publishable }} 份；阻止发布 {{ facts.quality.vetoed }} 份。</p>
      <h3>最近十次运行</h3>
      <div class="table-scroll"><table><thead><tr><th>运行编号</th><th>状态</th><th>引擎作业</th><th>受理时间</th></tr></thead><tbody><tr v-for="run in facts.recent_runs" :key="run.id"><td><code>{{ run.id }}</code></td><td>{{ stateNames[run.status] || run.status }}</td><td>{{ run.engine_job_id || '尚未绑定' }}</td><td>{{ new Date(run.accepted_at).toLocaleString('zh-CN') }}</td></tr></tbody></table></div>
      <p v-if="!facts.recent_runs.length" class="empty">尚无运行；完成准备与审批后可在运行中心查看执行进展。</p>
      <p class="muted small">读取时间：{{ new Date(facts.observed_at).toLocaleString('zh-CN') }}。数据会随执行与审批变化，请刷新查看。</p>
    </template>
    <p v-else-if="!projectId" class="empty">暂无可访问项目，请联系项目管理员分配成员角色。</p>
  </section>
</template>

<style scoped>
.overview-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 12px; margin: 24px 0; }
.overview-card { border: 1px solid #e4e9ef; border-radius: 10px; padding: 18px; display: flex; flex-direction: column; gap: 10px; }
.overview-card span { color: #596779; font-size: 13px; }
.overview-card strong { font-size: 30px; }
</style>
