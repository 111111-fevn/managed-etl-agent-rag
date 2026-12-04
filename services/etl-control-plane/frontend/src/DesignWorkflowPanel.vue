<script setup>
import { computed, ref, watch } from 'vue'
import DesignRepairPanel from './DesignRepairPanel.vue'

const props = defineProps({ api: Function, tenantId: String, projects: Array })
const projectId = ref('')
const connections = ref([])
const profiles = ref([])
const modelProfiles = ref([])
const modelProfileId = ref('')
const selections = ref([])
const requirement = ref('')
const name = ref('自然语言设计')
const workflows = ref([])
const selected = ref(null)
const busy = ref(false)
const error = ref('')
const message = ref('')
const base = computed(() => "/api/tenants/" + props.tenantId + "/projects/" + projectId.value)
const canMake = computed(() => props.projects.find(p => p.id === projectId.value)?.roles.includes('maker'))
const statusLabels = { running: '正在设计', interrupted: '等待澄清', ready: '门禁通过', blocked: '门禁未通过', failed: '设计失败', repairing: '正在修复', repair_exhausted: '已达修复上限', human_required: '等待人工确认' }
const failureLabels = { model_not_configured: '部署尚未配置模型凭据', model_unavailable: '模型暂不可用', model_output_invalid: '模型返回格式不合法', repair_limit: '两次有限修复已用完', repair_interrupted: '修复请求已中断，请人工处理', protected_change: '模型提出受保护业务变化，需人工确认' }
const tables = profileId => profiles.value.find(p => p.id === profileId)?.content?.tables || []
async function run(action) {
  busy.value = true; error.value = ''; message.value = ''
  try { await action() } catch (cause) { error.value = cause.message }
  finally { busy.value = false }
}
async function load() {
  connections.value = []; profiles.value = []; workflows.value = []; selected.value = null
  if (!projectId.value) return
  const [managed, saved, models] = await Promise.all([props.api(base.value + '/connections'), props.api(base.value + '/studio/workflows'), props.api(base.value + '/studio/model-profiles')])
  modelProfiles.value = models; modelProfileId.value = models.find(profile => profile.configured)?.id || ''
  connections.value = managed
  const entries = await Promise.all(managed.filter(c => c.status === 'ready' && ['mysql', 'doris'].includes(c.kind)).map(c => props.api(base.value + '/connections/' + c.id + '/profiles')))
  profiles.value = entries.flat()
  workflows.value = saved
}
async function create() {
  await run(async () => {
    const row = await props.api(base.value + '/studio/workflows', { method: 'POST', body: JSON.stringify({ name: name.value, requirement: requirement.value, metadata: selections.value, profile_id: modelProfileId.value || null }) })
    workflows.value.unshift(row); selected.value = row
    message.value = row.status === 'interrupted' ? '设计已暂停，等待补充信息。' : row.status === 'ready' ? '确定性门禁通过，候选已生成。' : '设计结束：' + (row.failure?.code || row.status)
  })
}
function updateWorkflow(row) {
  selected.value = row
  workflows.value = workflows.value.map(item => item.id === row.id ? row : item)
}
async function open(id) {
  await run(async () => { selected.value = await props.api(base.value + '/studio/workflows/' + id) })
}
async function resume(answer) {
  await run(async () => {
    selected.value = await props.api(base.value + '/studio/workflows/' + selected.value.id + '/resume', { method: 'POST', body: JSON.stringify({ expected_revision: selected.value.revision, answer }) })
    workflows.value = workflows.value.map(row => row.id === selected.value.id ? selected.value : row)
  })
}
watch(projectId, () => run(load))
watch(() => props.projects, () => { if (!props.projects.some(p => p.id === projectId.value)) projectId.value = '' })
</script>

<template>
  <div class="design-panel">
    <p v-if="error" class="notice error" role="alert">{{ error }}</p>
    <p v-if="message" class="notice success" role="status">{{ message }}</p>
    <label class="project-picker">所属项目<select v-model="projectId" :disabled="busy"><option value="">选择项目</option><option v-for="p in projects" :key="p.id" :value="p.id">{{ p.name }}</option></select></label>
    <template v-if="projectId">
      <section class="panel">
        <div class="panel-title"><h2>自然语言设计</h2><span class="badge accent">模型建议 · 确定性门禁</span></div>
        <form class="editor" @submit.prevent="create">
          <label>候选名称<input v-model="name" maxlength="100" required :disabled="busy"></label>
          <label>设计模型 Profile<select v-model="modelProfileId" :disabled="busy"><option value="">部署默认模型</option><option v-for="profile in modelProfiles" :key="profile.id" :value="profile.id" :disabled="!profile.configured">{{ profile.label }} · {{ profile.model }}{{ profile.configured ? '' : '（未配置凭据）' }}</option></select></label>
          <label>集成需求<textarea v-model="requirement" maxlength="8000" rows="4" required :disabled="busy" placeholder="描述数据来源、目标、筛选和质量要求"></textarea></label>
          <p class="muted small">模型只接收需求、澄清回答和所选档案中的表/列元数据，不接收凭据或原始数据。计划仍须通过服务端确定性门禁。</p>
          <div v-for="(item, index) in selections" :key="index" class="selection">
            <label>元数据档案<select v-model="item.profile_id" required :disabled="busy" @change="item.table = ''"><option value="" disabled>选择已探查档案</option><option v-for="profile in profiles" :key="profile.id" :value="profile.id">{{ connections.find(c => c.id === profile.connection_id)?.name }} · {{ profile.id.slice(0, 8) }}</option></select></label>
            <label>表<select v-model="item.table" required :disabled="busy || !item.profile_id"><option value="" disabled>选择表</option><option v-for="table in tables(item.profile_id)" :key="table.name" :value="table.name">{{ table.name }}</option></select></label>
            <button class="text-button danger" type="button" :disabled="busy" @click="selections.splice(index, 1)">移除</button>
          </div>
          <div class="actions"><button class="secondary" type="button" :disabled="busy || selections.length >= 8" @click="selections.push({ profile_id: '', table: '' })">＋ 添加档案</button><button class="primary" type="submit" :disabled="busy || !canMake || !selections.length">开始设计</button></div>
        </form>
      </section>
      <section class="panel">
        <div class="panel-title"><h2>设计会话</h2></div>
        <div class="workflow-list"><button v-for="row in workflows" :key="row.id" class="workflow-row" type="button" :disabled="busy" @click="open(row.id)"><strong>{{ row.name }}</strong><span>{{ statusLabels[row.status] || row.status }} · 修订 {{ row.revision }}</span></button><p v-if="!workflows.length" class="muted">暂无设计会话。</p></div>
        <div v-if="selected" class="workflow-detail">
          <h3>{{ selected.name }} · {{ statusLabels[selected.status] || selected.status }}</h3>
          <p>{{ selected.requirement }}</p>
          <details v-if="selected.conversation_history?.length"><summary>查看澄清问答历史</summary><ol><li v-for="(round, index) in selected.conversation_history" :key="index"><p v-for="(question, qi) in round.questions" :key="qi">问题：{{ question }}</p><p>回答：{{ round.answer ?? '等待补充' }}</p></li></ol></details>
          <ul v-if="selected.questions?.length"><li v-for="question in selected.questions" :key="question">{{ question }}</li></ul>
          <form v-if="selected.status === 'interrupted'" class="editor" @submit.prevent="resume($event.target.elements.answer.value)"><label>补充说明<textarea name="answer" maxlength="2000" required rows="3" :disabled="busy"></textarea></label><button class="primary" type="submit" :disabled="busy">继续设计</button></form>
          <details v-if="selected.plan"><summary>查看所产 EtlPlan 方案</summary><pre>{{ JSON.stringify(selected.plan, null, 2) }}</pre></details>
          <section v-if="selected.assessment?.gates?.length" aria-label="确定性门禁结果"><h4>确定性门禁</h4><article v-for="gate in selected.assessment.gates" :key="gate.gate"><strong>{{ gate.gate }}：{{ gate.passed ? '通过' : '未通过' }}</strong><ul v-if="gate.errors?.length"><li v-for="(issue, index) in gate.errors" :key="index">{{ issue.message || issue.code || issue }}<span v-if="issue.path">（{{ issue.path }}）</span></li></ul></article></section>
          <DesignRepairPanel :api="api" :base="base" :workflow="selected" :can-make="!!canMake" @updated="updateWorkflow" />
          <p v-if="selected.failure" class="notice error">{{ failureLabels[selected.failure.code] || '设计未完成' }}（{{ selected.failure.code }}）。</p>
          <p v-if="selected.status === 'blocked'" class="notice error">计划未通过确定性门禁，不会生成候选。</p>
          <p v-if="selected.status === 'ready'" class="notice success">门禁通过。候选编号：{{ selected.candidate_id }}。可在手工 Studio 中复核并冻结。</p>
        </div>
      </section>
    </template>
    <div v-else class="choose-project">选择项目以开始自然语言设计。</div>
  </div>
</template>

<style scoped>
.project-picker{max-width:460px;margin-bottom:24px}.editor textarea{width:100%;resize:vertical}.selection{display:grid;grid-template-columns:minmax(180px,1fr) minmax(180px,1fr) auto;align-items:end;gap:12px;margin:12px 0}.workflow-list{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:8px;padding:16px 24px}.workflow-row{display:flex;flex-direction:column;gap:6px;text-align:left;padding:12px;background:#f7fafb;border:1px solid #dbe5e9;border-radius:6px;color:#253f50}.workflow-row span,.muted{color:#657783}.workflow-detail{padding:0 24px 20px}.workflow-detail h3{font-size:17px}.workflow-detail li{margin:8px 0}.actions{display:flex;gap:10px;flex-wrap:wrap}@media(max-width:720px){.selection{grid-template-columns:1fr}.panel-title{flex-wrap:wrap;gap:12px}}
</style>
