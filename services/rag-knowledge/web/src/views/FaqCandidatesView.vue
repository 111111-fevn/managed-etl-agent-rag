<script setup lang="ts">
import { onMounted, onUnmounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import AppIcon from '../components/AppIcon.vue'
import { api, type Identity } from '../api'

interface MiningConfig {
  id: string; name: string; user_ids: string[]; department_ids: string[]; enabled: boolean
  interval_minutes: number; window_days: number; min_frequency: number; semantic_threshold: number; revision: number; next_run_at: string
}
interface Job { id: string; config_id: string; trigger: string; status: string; attempt: number; error_code: string | null; created_at: string }
interface Candidate {
  id: string; config_id: string; revision: number; status: string; question: string; answer: string | null
  reference_answer: string | null; frequency: number; variants: string[]; window_start: string; window_end: string
  eligible: boolean; review_stale: boolean; evidence_status: string; reviewed_by: string | null; reviewed_at: string | null
  evaluation: { method: string; model: string; model_version: string; threshold: number; cohesion: number }
  evidence: Array<{ document_id: string; document_version: number; title: string; source: unknown; excerpt: string }>
}

const props = defineProps<{ user: Identity }>()
const can = (permission: string) => props.user.permissions.includes(permission)
const configs = ref<MiningConfig[]>([])
const jobs = ref<Job[]>([])
const candidates = ref<Candidate[]>([])
const page = ref(1)
const total = ref(0)
const loading = ref(false)
const saving = ref(false)
const scope = ref({ user_ids: [] as string[], department_ids: [] as string[], revision: 0 })
const configVisible = ref(false)
const editingConfig = ref<MiningConfig | null>(null)
const form = reactive({ name: '', user_ids: '', department_ids: '', enabled: true, interval_minutes: 1440, window_days: 7, min_frequency: 50, semantic_threshold: 0.82 })
const detail = ref<Candidate | null>(null)
const detailVisible = ref(false)
const draft = reactive({ question: '', answer: '', reason: '' })
const assignees = ref<Array<{ id: string; username: string; display_name: string }>>([])
const grantee = ref(props.user.id)
const grant = reactive({ user_ids: '', department_ids: '', revision: 0 })
let timer: ReturnType<typeof setInterval> | undefined

const split = (value: string) => value.split(/[\s,]+/).filter(Boolean)
const states: Record<string, string> = {
  queued: '等待执行', running: '执行中', succeeded: '成功', failed: '失败',
  pending: '待审核', edited: '已编辑', rejected: '已驳回', published: '已发布',
}
const stateTypes: Record<string, 'success' | 'warning' | 'danger' | 'info'> = {
  succeeded: 'success', edited: 'success', published: 'success',
  queued: 'info', pending: 'warning', running: 'warning',
  failed: 'danger', rejected: 'info',
}
const time = (value: string) => new Date(value).toLocaleString()

async function load() {
  loading.value = true
  try {
    const [configuration, tasks, result, currentScope] = await Promise.all([
      api<{ items: MiningConfig[] }>('/faq-mining/configs'),
      api<{ items: Job[] }>('/faq-mining/jobs'),
      api<{ items: Candidate[]; total: number }>(`/faq-mining/candidates?page=${page.value}`),
      api<typeof scope.value>('/faq-mining/scope'),
    ])
    configs.value = configuration.items
    jobs.value = tasks.items
    candidates.value = result.items
    total.value = result.total
    scope.value = currentScope
  } catch (error) { ElMessage.error((error as Error).message) }
  finally { loading.value = false }
}

function openConfig(row?: MiningConfig) {
  editingConfig.value = row || null
  Object.assign(form, row ? { ...row, user_ids: row.user_ids.join('\n'), department_ids: row.department_ids.join('\n') } : {
    name: '', user_ids: scope.value.user_ids.join('\n'), department_ids: scope.value.department_ids.join('\n'),
    enabled: true, interval_minutes: 1440, window_days: 7, min_frequency: 50, semantic_threshold: 0.82,
  })
  configVisible.value = true
}

async function saveConfig() {
  saving.value = true
  try {
    const body = {
      name: form.name, user_ids: split(form.user_ids), department_ids: split(form.department_ids),
      enabled: form.enabled, interval_minutes: form.interval_minutes, window_days: form.window_days,
      min_frequency: form.min_frequency, semantic_threshold: form.semantic_threshold,
      ...(editingConfig.value ? { revision: editingConfig.value.revision } : {}),
    }
    await api(`/faq-mining/configs${editingConfig.value ? '/' + editingConfig.value.id : ''}`, {
      method: editingConfig.value ? 'PUT' : 'POST',
      body: JSON.stringify(body),
    })
    configVisible.value = false; ElMessage.success('挖掘配置已保存'); await load()
  } catch (error) { ElMessage.error((error as Error).message) }
  finally { saving.value = false }
}

async function run(row: MiningConfig) {
  saving.value = true
  try {
    await api('/faq-mining/jobs', { method: 'POST', headers: { 'Idempotency-Key': crypto.randomUUID() }, body: JSON.stringify({ config_id: row.id }) })
    ElMessage.success('任务已入队'); await load()
  } catch (error) { ElMessage.error((error as Error).message) }
  finally { saving.value = false }
}

async function retry(row: Job) {
  try {
    await api(`/faq-mining/jobs/${row.id}/retry`, { method: 'POST', body: JSON.stringify({ attempt: row.attempt }) })
    await load()
  } catch (error) { ElMessage.error((error as Error).message) }
}

async function open(row: Candidate) {
  try {
    detail.value = await api<Candidate>(`/faq-mining/candidates/${row.id}`)
    draft.question = detail.value.question; draft.answer = detail.value.answer || ''; draft.reason = ''
    detailVisible.value = true
  } catch (error) { detail.value = null; detailVisible.value = false; ElMessage.error((error as Error).message); await load() }
}

async function review(action: 'edit' | 'reject') {
  if (!detail.value) return
  saving.value = true
  try {
    const id = detail.value.id
    const body = action === 'edit' ? { revision: detail.value.revision, question: draft.question, answer: draft.answer } : { revision: detail.value.revision, reason: draft.reason }
    await api(`/faq-mining/candidates/${id}${action === 'reject' ? '/reject' : ''}`, { method: action === 'edit' ? 'PUT' : 'POST', body: JSON.stringify(body) })
    ElMessage.success(action === 'edit' ? '审核草稿已保存' : '候选已驳回')
    detailVisible.value = false; detail.value = null; await load()
  } catch (error) { ElMessage.error((error as Error).message); detailVisible.value = false; detail.value = null; await load() }
  finally { saving.value = false }
}

async function loadGrant() {
  try {
    const value = await api<typeof scope.value>(`/users/${grantee.value}/operation-scope`)
    Object.assign(grant, { user_ids: value.user_ids.join('\n'), department_ids: value.department_ids.join('\n'), revision: value.revision })
  } catch (error) { ElMessage.error((error as Error).message) }
}

async function saveGrant() {
  try {
    await api(`/users/${grantee.value}/operation-scope`, {
      method: 'PUT',
      body: JSON.stringify({ revision: grant.revision, user_ids: split(grant.user_ids), department_ids: split(grant.department_ids) }),
    })
    ElMessage.success('运营范围已保存'); detailVisible.value = false; detail.value = null; await loadGrant(); await load()
  } catch (error) { ElMessage.error((error as Error).message); await loadGrant() }
}

onMounted(async () => {
  await load()
  if (can('audit:assign')) {
    try { assignees.value = (await api<{ items: typeof assignees.value }>('/audit/assignees')).items; await loadGrant() }
    catch (error) { ElMessage.error((error as Error).message) }
  }
  timer = setInterval(() => { if (!loading.value && jobs.value.some(job => ['queued', 'running'].includes(job.status))) void load() }, 5000)
})
onUnmounted(() => { if (timer) clearInterval(timer) })
</script>

<template>
  <section class="organization-view">
    <div class="organization-toolbar">
      <div>
        <p class="eyebrow"><AppIcon name="bulb" :size="13" /> FAQ MINING</p>
        <h2>FAQ 候选</h2>
        <p class="muted">从已授权的问答记录中聚类发现高频问题，经人工核实审核后交由发布流程上线。</p>
      </div>
      <el-button :loading="loading" @click="load">刷新</el-button>
    </div>

    <el-alert
      type="info"
      :closable="false"
      show-icon
      :title="`当前运营范围：${scope.user_ids.length} 个明确用户、${scope.department_ids.length} 个直属部门。来源正文依当前知识读取权限展示。`"
    />

    <el-collapse v-if="can('audit:assign')">
      <el-collapse-item title="分配运营范围" name="scope">
        <el-form label-position="top" @submit.prevent="saveGrant">
          <el-form-item label="运营人员">
            <el-select v-model="grantee" style="width: 100%" @change="loadGrant">
              <el-option v-for="person in assignees" :key="person.id" :value="person.id" :label="`${person.display_name} (${person.username})`" />
            </el-select>
          </el-form-item>
          <el-form-item label="明确用户 ID（每行一个）"><el-input v-model="grant.user_ids" type="textarea" :rows="2" /></el-form-item>
          <el-form-item label="直属部门 ID（每行一个）"><el-input v-model="grant.department_ids" type="textarea" :rows="2" /></el-form-item>
          <el-button type="primary" plain native-type="submit">保存运营范围</el-button>
        </el-form>
      </el-collapse-item>
    </el-collapse>

    <div class="surface-card">
      <div class="section-heading">
        <h3>挖掘配置</h3>
        <el-button v-if="can('faq:mine')" type="primary" size="small" @click="openConfig()">新建配置</el-button>
      </div>
      <el-table :data="configs" border empty-text="尚未创建挖掘配置">
        <el-table-column prop="name" label="名称" min-width="160" />
        <el-table-column label="调度" min-width="140">
          <template #default="{ row }">
            <el-tag size="small" :type="row.enabled ? 'success' : 'info'">{{ row.enabled ? `每 ${row.interval_minutes} 分钟` : '已暂停' }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="筛选条件" min-width="220">
          <template #default="{ row }">{{ row.window_days }} 天 / 至少 {{ row.min_frequency }} 次 / 余弦 ≥ {{ row.semantic_threshold }}</template>
        </el-table-column>
        <el-table-column label="下次调度" min-width="180">
          <template #default="{ row }">{{ row.enabled ? time(row.next_run_at) : '—' }}</template>
        </el-table-column>
        <el-table-column v-if="can('faq:mine')" label="操作" width="160">
          <template #default="{ row }">
            <div class="table-actions">
              <el-button link @click="openConfig(row)">编辑</el-button>
              <el-button link type="primary" :disabled="saving" @click="run(row)">立即挖掘</el-button>
            </div>
          </template>
        </el-table-column>
      </el-table>
    </div>

    <div class="surface-card">
      <div class="section-heading">
        <h3>任务进度</h3>
      </div>
      <el-table :data="jobs" border max-height="260" empty-text="暂无任务">
        <el-table-column label="创建时间" min-width="175"><template #default="{ row }">{{ time(row.created_at) }}</template></el-table-column>
        <el-table-column label="触发方式" width="100"><template #default="{ row }">{{ row.trigger === 'scheduled' ? '定时' : '手动' }}</template></el-table-column>
        <el-table-column label="状态" width="115">
          <template #default="{ row }">
            <el-tag size="small" :type="stateTypes[row.status] || 'info'">{{ states[row.status] || row.status }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="attempt" label="执行次数" width="100" />
        <el-table-column prop="error_code" label="故障代码" min-width="160" />
        <el-table-column v-if="can('faq:mine')" label="操作" width="90">
          <template #default="{ row }"><el-button v-if="row.status === 'failed'" link type="primary" @click="retry(row)">重试</el-button></template>
        </el-table-column>
      </el-table>
    </div>

    <div class="surface-card">
      <div class="section-heading">
        <h3>候选清单</h3>
        <span class="muted">共 {{ total }} 项候选</span>
      </div>
      <el-table v-loading="loading" :data="candidates" border empty-text="当前范围内暂无候选">
        <el-table-column prop="question" label="代表问题" min-width="250" show-overflow-tooltip />
        <el-table-column prop="frequency" label="当前频次" width="105" />
        <el-table-column label="审核状态" min-width="140">
          <template #default="{ row }">
            <el-tag size="small" :type="row.review_stale ? 'warning' : (stateTypes[row.status] || 'info')">
              {{ states[row.status] || row.status }}{{ row.review_stale ? ' · 需重新审核' : '' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="资料" width="125">
          <template #default="{ row }">
            <el-tag size="small" effect="plain" :type="row.evidence_status === 'needs_evidence' ? 'warning' : 'success'">
              {{ row.evidence_status === 'needs_evidence' ? '资料不足' : '有参考资料' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="100">
          <template #default="{ row }"><el-button link type="primary" @click="open(row)">查看审核</el-button></template>
        </el-table-column>
      </el-table>
      <el-pagination v-model:current-page="page" :total="total" :page-size="20" layout="prev, pager, next, total" @current-change="load" />
    </div>

    <el-dialog v-model="configVisible" :title="editingConfig ? '编辑挖掘配置' : '新建挖掘配置'" width="min(620px, 94vw)">
      <el-form label-position="top" @submit.prevent="saveConfig">
        <el-form-item label="配置名称"><el-input v-model="form.name" maxlength="100" /></el-form-item>
        <el-form-item label="用户分区 ID（每行一个，须位于当前授权范围）"><el-input v-model="form.user_ids" type="textarea" :rows="2" /></el-form-item>
        <el-form-item label="直属部门分区 ID（每行一个）"><el-input v-model="form.department_ids" type="textarea" :rows="2" /></el-form-item>
        <div class="config-grid">
          <el-form-item label="启用定时调度"><el-switch v-model="form.enabled" /></el-form-item>
          <el-form-item label="调度间隔（分钟）"><el-input-number v-model="form.interval_minutes" :min="1" :max="525600" style="width: 100%" /></el-form-item>
          <el-form-item label="统计窗口（天）"><el-input-number v-model="form.window_days" :min="1" :max="365" style="width: 100%" /></el-form-item>
          <el-form-item label="最低频次"><el-input-number v-model="form.min_frequency" :min="2" style="width: 100%" /></el-form-item>
        </div>
        <el-form-item label="语义余弦阈值（聚类内每对不同问题都需满足）">
          <el-input-number v-model="form.semantic_threshold" :min="0.01" :max="1" :step="0.01" :precision="2" style="width: 100%" />
        </el-form-item>
        <el-button native-type="submit" type="primary" :loading="saving">保存配置</el-button>
      </el-form>
    </el-dialog>

    <el-drawer v-model="detailVisible" title="候选审核" size="min(760px, 96vw)" destroy-on-close>
      <template v-if="detail">
        <el-alert
          v-if="detail.review_stale || !detail.eligible"
          type="warning"
          :closable="false"
          show-icon
          style="margin-bottom: 14px"
          :title="detail.review_stale ? '运营范围或样本已变化，原审核草稿已隐藏，请重新审核。' : '当前频次低于配置门槛。'"
        />
        <div class="candidate-meta">
          <span>{{ time(detail.window_start) }} — {{ time(detail.window_end) }}</span>
          <span>当前 {{ detail.frequency }} 次</span>
          <span>版本 {{ detail.revision }}</span>
        </div>

        <h3 class="drawer-sub">原始问法</h3>
        <div class="variant-chips">
          <el-tag v-for="variant in detail.variants" :key="variant" effect="plain">{{ variant }}</el-tag>
        </div>
        <p class="muted">评估方法：{{ detail.evaluation.method }}；余弦阈值 {{ detail.evaluation.threshold }}，当前问法最小相似度 {{ detail.evaluation.cohesion.toFixed(3) }}。相似度不代表答案正确概率。</p>
        <p class="muted">Embedding：{{ detail.evaluation.model }} · 模型版本 {{ detail.evaluation.model_version }}</p>

        <h3 class="drawer-sub">当前可读参考资料</h3>
        <el-empty v-if="!detail.evidence.length" description="资料不足。请补充资料或人工编写可核实的答案。" />
        <el-card v-for="source in detail.evidence" :key="`${source.document_id}:${source.document_version}`" shadow="never" class="mining-source">
          <strong>{{ source.title }}</strong>
          <p class="mining-text">{{ source.excerpt }}</p>
          <small class="muted">来源：{{ source.source }} · 版本 {{ source.document_version }}</small>
        </el-card>

        <el-form label-position="top" class="review-form" @submit.prevent="review('edit')">
          <el-form-item label="代表问题">
            <el-input v-model="draft.question" type="textarea" :rows="2" :disabled="!can('faq:update') || detail.status === 'published'" />
          </el-form-item>
          <el-form-item label="人工审核答案">
            <el-input v-model="draft.answer" type="textarea" :rows="6" placeholder="核实参考资料后填写标准答案" :disabled="!can('faq:update') || detail.status === 'published'" />
          </el-form-item>
          <el-button v-if="can('faq:update') && detail.status !== 'published'" native-type="submit" type="primary" :loading="saving" :disabled="!draft.question.trim() || !draft.answer.trim()">保存审核草稿</el-button>
        </el-form>

        <el-form v-if="can('faq:reject') && detail.status !== 'published'" label-position="top" class="reject-form" @submit.prevent="review('reject')">
          <el-form-item label="驳回原因"><el-input v-model="draft.reason" type="textarea" :rows="2" placeholder="填写驳回该候选的说明" /></el-form-item>
          <el-button native-type="submit" type="danger" plain :loading="saving" :disabled="!draft.reason.trim()">驳回候选</el-button>
        </el-form>

        <p v-if="detail.reviewed_by" class="muted" style="margin-top: 16px">最近审核人：{{ detail.reviewed_by }} · {{ detail.reviewed_at ? time(detail.reviewed_at) : '' }}</p>
      </template>
    </el-drawer>
  </section>
</template>

<style scoped>
.config-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 0 14px;
}

.candidate-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  padding: 10px 14px;
  border-radius: 10px;
  background: #f8fafc;
  border: 1px solid #e2e8f0;
  font-size: 13px;
  color: #475569;
}

.drawer-sub {
  margin: 20px 0 10px;
  font-size: 15px;
  font-weight: 650;
  color: #0f172a;
}

.variant-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 10px;
}

.mining-source {
  margin-bottom: 12px;
  background: #f8fafc;
}

.mining-text {
  margin: 8px 0;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  font-size: 13.5px;
  line-height: 1.7;
}

.review-form {
  margin-top: 20px;
  padding-top: 16px;
  border-top: 1px solid #edf2f7;
}

.reject-form {
  margin-top: 20px;
  padding-top: 16px;
  border-top: 1px dashed #edf2f7;
}
</style>
