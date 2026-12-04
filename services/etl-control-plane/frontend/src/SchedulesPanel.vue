<script setup>
import { computed, ref, watch } from 'vue'
const props = defineProps({ api: Function, tenantId: String, projects: Array })
const projectId = ref(''), versionId = ref(''), versions = ref([]), schedules = ref([]), triggers = ref([]), selected = ref(null)
const busy = ref(false), error = ref(''), message = ref('')
const form = ref({ interval_seconds: 3600, start_at: '' })
const base = computed(() => '/api/tenants/' + props.tenantId + '/projects/' + projectId.value)
const roles = computed(() => props.projects.find(p => p.id === projectId.value)?.roles || [])
const stateNames = { prepared: '待审批', expired: '已过期', denied: '未生成准备单' }
function time(value) { return new Date(value).toLocaleString('zh-CN') }
async function run(action) { busy.value = true; error.value = ''; message.value = ''; try { await action() } catch (cause) { error.value = cause.message } finally { busy.value = false } }
async function load() { versions.value = []; schedules.value = []; selected.value = null; triggers.value = []; versionId.value = ''; if (!projectId.value) return; const result = await Promise.all([props.api(base.value + '/versions'), props.api(base.value + '/schedules')]); versions.value = result[0]; schedules.value = result[1] }
async function open(row) { selected.value = row; triggers.value = await props.api(base.value + '/schedules/' + row.id + '/triggers') }
async function create() { await run(async () => { const at = form.value.start_at ? new Date(form.value.start_at).toISOString() : new Date().toISOString(); const row = await props.api(base.value + '/schedules', { method: 'POST', body: JSON.stringify({ version_id: versionId.value, tool: 'pipeline.publish', interval_seconds: Number(form.value.interval_seconds), start_at: at }) }); schedules.value = await props.api(base.value + '/schedules'); await open(row); message.value = '调度已启用。每次触发都会创建全新的24小时准备单，不会继承旧审批，也不会直接执行。' }) }
async function toggle() { await run(async () => { const row = selected.value; const changed = await props.api(base.value + '/schedules/' + row.id, { method: 'PATCH', body: JSON.stringify({ expected_revision: row.revision, enabled: !row.enabled }) }); schedules.value = await props.api(base.value + '/schedules'); await open(changed); message.value = changed.enabled ? '调度已恢复，并从新修订号开始计算触发。' : '调度已暂停，旧触发及其准备单会在服务端校验时失效。' }) }
watch(projectId, () => run(load))
watch(() => props.projects, () => { if (!props.projects.some(p => p.id === projectId.value)) projectId.value = ''; else if (projectId.value) run(load) })
</script>
<template>
<div class="schedules-panel"><p class="muted">Celery Beat 只负责唤醒受管调度。每个时间点独立生成待审批准备单；任何审批都不会自动提交执行。</p>
<label class="project-picker">所属项目<select v-model="projectId" :disabled="busy"><option value="">选择项目</option><option v-for="p in projects" :key="p.id" :value="p.id">{{ p.name }}</option></select></label>
<p v-if="error" class="notice error" role="alert">{{ error }}</p><p v-if="message" class="notice success" role="status">{{ message }}</p>
<template v-if="projectId"><section v-if="roles.includes('maker')" class="panel"><div class="panel-title"><h2>创建周期调度</h2><span class="badge accent">Maker</span></div><form class="editor" @submit.prevent="create"><label>冻结版本<select v-model="versionId" :disabled="busy" required><option value="">选择已审查版本</option><option v-for="v in versions" :key="v.id" :value="v.id">{{ v.name }} · {{ v.id.slice(0, 8) }}</option></select></label><div class="form-grid"><label>间隔（秒）<input v-model.number="form.interval_seconds" type="number" min="60" max="31536000" required></label><label>首次触发<input v-model="form.start_at" type="datetime-local"></label></div><button class="primary" :disabled="busy || !versionId">启用周期调度</button><p class="muted small">调度只生成 Preparation，不创建运行、命令或 Outbox。</p></form></section>
<section class="panel"><div class="panel-title"><h2>项目调度</h2><button class="secondary" :disabled="busy" @click="run(load)">刷新调度</button></div><div class="preparation-list"><button v-for="row in schedules" :key="row.id" :class="['preparation-button', { active: row.id === selected?.id }]" :disabled="busy" @click="run(() => open(row))"><strong>{{ row.enabled ? '运行中' : '已暂停' }} · 修订 {{ row.revision }}</strong><small>{{ row.tool }} · 每 {{ row.interval_seconds }} 秒</small><small>下次 {{ time(row.next_due_at) }}</small></button><p v-if="!schedules.length" class="muted">尚无周期调度，请由 Maker 创建。</p></div></section>
<section v-if="selected" class="panel"><div class="panel-title"><h2>触发与准备单</h2><button v-if="roles.includes('maker')" class="secondary" :disabled="busy" @click="toggle">{{ selected.enabled ? '暂停调度' : '恢复调度' }}</button></div><div class="body"><p class="muted">每一行对应一个独立时间点。准备单必须逐次审批，Operator Commit 仍是唯一执行入口。</p><div class="table-scroll"><table><thead><tr><th>触发时间</th><th>状态</th><th>Preparation</th><th>说明</th></tr></thead><tbody><tr v-for="trigger in triggers" :key="trigger.id"><td>{{ time(trigger.due_at) }}</td><td>{{ stateNames[trigger.state] || trigger.state }}</td><td><code>{{ trigger.preparation_id || '未生成' }}</code></td><td>{{ trigger.reason || '等待本次独立审批' }}</td></tr></tbody></table></div></div></section></template><div v-else class="choose-project">选择项目，查看周期调度和逐次准备状态。</div></div>
</template>
<style scoped>
.project-picker{max-width:460px;margin-bottom:24px}.body{padding:20px 24px}.preparation-list{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:12px;padding:20px 24px}.preparation-button{text-align:left;padding:16px;background:#f7fafb;border:1px solid #e3eaf0;border-radius:10px;color:#253f50}.preparation-button.active{border-color:#1c7180;background:#eef8f8}.preparation-button small{display:block;margin-top:8px;color:#657783}.table-scroll{overflow:auto}table{width:100%;min-width:680px}td{vertical-align:top}code{overflow-wrap:anywhere}
</style>
