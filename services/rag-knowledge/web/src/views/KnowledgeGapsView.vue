<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import AppIcon from '../components/AppIcon.vue'
import { api, type Identity } from '../api'

interface Evaluation {
  evaluation_version: string; policy: Record<string, unknown>; sufficient: boolean
  reasons: string[]; observations: Record<string, number | null>
}
interface Solution { document_id: string; document_version: string; title: string }
interface Verification {
  id: string; status: string; created_at: string; failure_code: string | null
  policy: Record<string, unknown>; evaluation: Evaluation | null; solution: Solution | null
}
interface Change { id: string; action: string; status: string; created_at: string; note: string; solution: Solution | null }
interface Task {
  id: string; gap_id: string; assignee_id: string; status: string; note: string; revision: number
  solution: Solution | null; changes?: Change[]; verifications?: Verification[]
}
interface Gap {
  id: string; question: string; owner_id: string; owner_name: string; department_id: string | null
  frequency: number; recent_frequency: number; categories: string[]; status: string
  confidence: number | null; score_explanation: string; evaluation_version: string; evaluation: Evaluation
  tasks?: Task[]; occurrences?: Array<{ request_id: string; created_at: string; evaluation: Evaluation }>
  assignees?: Array<{ id: string; display_name: string }>
}
interface Document { id: string; title: string; published_version: string }

const props = defineProps<{ user: Identity }>()
const canCreate = props.user.permissions.includes('gap:create')
const canUpdate = props.user.permissions.includes('gap:update')
const canReadDocuments = props.user.permissions.includes('knowledge:read')
const rows = ref<Gap[]>([])
const total = ref(0)
const page = ref(1)
const query = ref('')
const status = ref('')
const loading = ref(false)
const saving = ref(false)
const verifying = ref(false)
const detail = ref<Gap | null>(null)
const task = ref<Task | null>(null)
const assignee = ref('')
const documents = ref<Document[]>([])
const verificationKey = ref('')
const form = ref({ status: 'in_progress', assignee_id: '', document_id: '', document_version: '', note: '' })

const labels: Record<string, string> = {
  open: '待处理', in_progress: '补文中', resolved: '已解决', reopened: '重新打开', cancelled: '已取消',
  running: '复验中', passed: '通过', insufficient: '仍不足', technical_error: '技术失败',
}
const statusTypes: Record<string, 'success' | 'warning' | 'danger' | 'info'> = {
  resolved: 'success', passed: 'success',
  in_progress: 'warning', running: 'warning', reopened: 'warning',
  open: 'danger', insufficient: 'danger', technical_error: 'danger',
  cancelled: 'info',
}
function label(value: string) { return labels[value] || value }

async function load() {
  loading.value = true
  try {
    const params = new URLSearchParams({ page: String(page.value), q: query.value, status: status.value })
    const result = await api<{ items: Gap[]; total: number }>(`/knowledge-gaps?${params}`)
    rows.value = result.items
    total.value = result.total
  } catch (error) { ElMessage.error((error as Error).message) }
  finally { loading.value = false }
}

async function open(row: Gap) {
  task.value = null
  try {
    detail.value = await api<Gap>(`/knowledge-gaps/${row.id}`)
    assignee.value = detail.value.assignees?.find(item => item.id === props.user.id)?.id || detail.value.assignees?.[0]?.id || ''
    if (canUpdate && canReadDocuments) {
      documents.value = (await api<{ items: Document[] }>('/documents?page_size=100')).items.filter(item => item.published_version)
    }
  } catch (error) { ElMessage.error((error as Error).message) }
}

async function selectTask(value: Task) {
  try {
    task.value = await api<Task>(`/knowledge-gap-tasks/${value.id}`)
    form.value = {
      status: task.value.status,
      assignee_id: task.value.assignee_id,
      document_id: task.value.solution?.document_id || '',
      document_version: task.value.solution?.document_version || '',
      note: task.value.note,
    }
    verificationKey.value = crypto.randomUUID()
  } catch (error) { ElMessage.error((error as Error).message) }
}

function chooseDocument(id: string) {
  form.value.document_version = documents.value.find(item => item.id === id)?.published_version || ''
}

async function createTask() {
  if (!detail.value) return
  saving.value = true
  try {
    const value = await api<Task>(`/knowledge-gaps/${detail.value.id}/tasks`, {
      method: 'POST',
      body: JSON.stringify({ assignee_id: assignee.value }),
    })
    await open(detail.value); await selectTask(value); ElMessage.success('补文任务已就绪')
  } catch (error) { ElMessage.error((error as Error).message) }
  finally { saving.value = false }
}

async function saveTask() {
  if (!task.value || !detail.value) return
  saving.value = true
  try {
    const value = await api<Task>(`/knowledge-gap-tasks/${task.value.id}`, {
      method: 'PUT',
      body: JSON.stringify({
        ...form.value,
        revision: task.value.revision,
        document_id: form.value.document_id || null,
        document_version: form.value.document_version || null,
      }),
    })
    await open(detail.value); await selectTask(value); await load(); ElMessage.success('补文进展已保存')
  } catch (error) { ElMessage.error((error as Error).message) }
  finally { saving.value = false }
}

async function verify() {
  if (!task.value || !detail.value) return
  verifying.value = true
  try {
    const value = await api<Verification>(`/knowledge-gap-tasks/${task.value.id}/verify`, {
      method: 'POST',
      headers: { 'Idempotency-Key': verificationKey.value },
      body: '{}',
    })
    const selected = task.value
    await open(detail.value); await selectTask(selected); await load()
    ElMessage.info(`原问题检索复验：${label(value.status)}`)
  } catch (error) { ElMessage.error((error as Error).message) }
  finally { verifying.value = false }
}

onMounted(load)
</script>

<template>
  <section class="organization-view">
    <div class="organization-toolbar">
      <div>
        <p class="eyebrow"><AppIcon name="target" :size="13" /> GAP CLOSURE</p>
        <h2>知识缺口</h2>
        <p class="muted">仅显示当前运营范围内的资料不足问题。按提问人和规范问题聚合，优先展示近 30 天频次。</p>
      </div>
    </div>

    <div class="surface-card">
      <div class="gap-filter">
        <el-form inline @submit.prevent="page = 1; load()">
          <el-form-item><el-input v-model="query" clearable placeholder="搜索原问题" style="width: 240px" /></el-form-item>
          <el-form-item>
            <el-select v-model="status" clearable placeholder="缺口状态" style="width: 160px">
              <el-option v-for="value in ['open', 'in_progress', 'resolved', 'reopened']" :key="value" :label="label(value)" :value="value" />
            </el-select>
          </el-form-item>
          <el-button type="primary" plain native-type="submit">查询缺口</el-button>
        </el-form>
      </div>

      <el-table v-loading="loading" :data="rows" border empty-text="当前运营范围内暂无知识缺口">
        <el-table-column prop="question" label="原问题" min-width="220" />
        <el-table-column prop="owner_name" label="提问人" width="115" />
        <el-table-column prop="department_id" label="影响直属部门" min-width="130">
          <template #default="{ row }">{{ row.department_id || '—' }}</template>
        </el-table-column>
        <el-table-column label="可读知识分类" min-width="130">
          <template #default="{ row }">{{ row.categories.join('、') || '无可读分类' }}</template>
        </el-table-column>
        <el-table-column prop="recent_frequency" label="近30天频次" width="110" />
        <el-table-column prop="frequency" label="累计频次" width="100" />
        <el-table-column label="原始向量相似度" width="150">
          <template #default="{ row }">
            <el-tooltip :content="row.score_explanation">
              <span class="mono-id">{{ row.confidence === null ? '无向量分数' : row.confidence.toFixed(4) }}</span>
            </el-tooltip>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="105">
          <template #default="{ row }">
            <el-tag size="small" :type="statusTypes[row.status] || 'info'">{{ label(row.status) }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="100">
          <template #default="{ row }"><el-button link type="primary" @click="open(row)">缺口详情</el-button></template>
        </el-table-column>
      </el-table>

      <el-pagination v-model:current-page="page" :page-size="20" :total="total" layout="prev, pager, next, total" @current-change="load" />
    </div>

    <el-drawer :model-value="!!detail" title="知识缺口与补文任务" size="min(800px, 96vw)" @close="detail = null; task = null">
      <template v-if="detail">
        <div class="gap-summary">
          <div class="gap-summary-head">
            <h3>{{ detail.question }}</h3>
            <el-tag :type="statusTypes[detail.status] || 'info'">{{ label(detail.status) }}</el-tag>
          </div>
          <p class="muted">提问人：{{ detail.owner_name }} · 充分性规则：{{ detail.evaluation_version }} · 原因：{{ detail.evaluation.reasons.join('、') }}</p>
          <p class="muted">{{ detail.score_explanation }}</p>
          <details class="policy-details">
            <summary>查看原充分性规则参数</summary>
            <pre>{{ JSON.stringify(detail.evaluation.policy, null, 2) }}</pre>
          </details>
        </div>

        <el-form v-if="canCreate && detail.status !== 'resolved'" inline class="assign-bar" @submit.prevent="createTask">
          <el-form-item label="负责人">
            <el-select v-model="assignee" placeholder="当前范围内可处理人员" style="width: 220px">
              <el-option v-for="item in detail.assignees" :key="item.id" :value="item.id" :label="item.display_name" />
            </el-select>
          </el-form-item>
          <el-button native-type="submit" type="primary" :disabled="!assignee" :loading="saving">创建或打开补文任务</el-button>
        </el-form>

        <h4 class="drawer-h4">补文任务列表</h4>
        <el-table :data="detail.tasks" border empty-text="暂无补文任务">
          <el-table-column label="状态" width="110">
            <template #default="{ row }"><el-tag size="small" :type="statusTypes[row.status] || 'info'">{{ label(row.status) }}</el-tag></template>
          </el-table-column>
          <el-table-column label="已发布补文"><template #default="{ row }">{{ row.solution?.title || '未关联或当前不可读' }}</template></el-table-column>
          <el-table-column label="操作" width="110"><template #default="{ row }"><el-button link type="primary" @click="selectTask(row)">任务详情</el-button></template></el-table-column>
        </el-table>

        <div v-if="task" class="task-panel">
          <h3>补文任务 · {{ label(task.status) }}</h3>
          <p v-if="task.solution">已关联：<strong>{{ task.solution.title }}</strong> · <code>{{ task.solution.document_version }}</code></p>
          <p v-else class="muted">未关联补文，或该版本当前不可读。历史记录不授予来源读取权限。</p>

          <el-form v-if="canUpdate && ['open', 'in_progress'].includes(task.status)" label-position="top" @submit.prevent="saveTask">
            <el-form-item label="负责人">
              <el-select v-model="form.assignee_id" style="width: 100%">
                <el-option v-for="item in detail.assignees" :key="item.id" :value="item.id" :label="item.display_name" />
              </el-select>
            </el-form-item>
            <el-form-item label="补文进度">
              <el-select v-model="form.status" style="width: 100%">
                <el-option v-for="value in ['open', 'in_progress', 'cancelled']" :key="value" :label="label(value)" :value="value" />
              </el-select>
            </el-form-item>
            <el-form-item v-if="canReadDocuments" label="关联当前已发布补文">
              <el-select v-model="form.document_id" clearable filterable style="width: 100%" @change="chooseDocument">
                <el-option v-for="item in documents" :key="item.id" :value="item.id" :label="item.title" />
              </el-select>
            </el-form-item>
            <el-form-item label="具体已发布版本">
              <el-input v-model="form.document_version" readonly placeholder="选择已发布文档后自动填入" />
            </el-form-item>
            <el-form-item label="补文进展">
              <el-input v-model="form.note" type="textarea" :rows="3" maxlength="4000" />
            </el-form-item>
            <div class="task-actions">
              <el-button native-type="submit" :loading="saving" :disabled="verifying">保存补文进展</el-button>
              <el-button type="primary" :loading="verifying" :disabled="!task.solution || saving" @click="verify">原问题检索复验</el-button>
            </div>
            <p class="muted" style="margin-top: 10px">先保存关联版本再复验；使用原提问人的当前权限和原充分性规则，只在检索通过时解决缺口。</p>
          </el-form>

          <h4 class="drawer-h4">复验历史</h4>
          <el-table :data="task.verifications" border empty-text="尚无复验记录">
            <el-table-column prop="created_at" label="时间" min-width="160" />
            <el-table-column label="结果"><template #default="{ row }">{{ label(row.status) }} {{ row.failure_code }}</template></el-table-column>
            <el-table-column label="规则"><template #default="{ row }">{{ row.policy.version }}</template></el-table-column>
            <el-table-column label="来源版本"><template #default="{ row }">{{ row.solution ? `${row.solution.title} · ${row.solution.document_version}` : '当前不可读' }}</template></el-table-column>
          </el-table>

          <h4 class="drawer-h4">任务进展历史</h4>
          <el-timeline>
            <el-timeline-item v-for="item in task.changes" :key="item.id" :timestamp="item.created_at">
              {{ item.action }} · {{ label(item.status) }} {{ item.note }}
            </el-timeline-item>
          </el-timeline>
        </div>

        <h4 class="drawer-h4">最近资料不足记录（最多 50 条）</h4>
        <el-table :data="detail.occurrences" border>
          <el-table-column prop="created_at" label="时间" />
          <el-table-column prop="request_id" label="请求标识" />
        </el-table>
      </template>
    </el-drawer>
  </section>
</template>

<style scoped>
.gap-filter {
  margin-bottom: 16px;
}

.gap-filter :deep(.el-form-item) {
  margin-bottom: 0;
  margin-right: 10px;
}

.gap-summary {
  padding: 16px 18px;
  border-radius: 14px;
  background: #f8fafc;
  border: 1px solid #e2e8f0;
}

.gap-summary-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 8px;
}

.gap-summary-head h3 {
  margin: 0;
  font-size: 17px;
  color: #0f172a;
}

.policy-details {
  margin-top: 10px;
  font-size: 13px;
  color: #475569;
}

.policy-details pre {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  padding: 12px;
  border-radius: 8px;
  background: #ffffff;
  border: 1px solid #e2e8f0;
  margin: 8px 0 0;
}

.assign-bar {
  margin: 16px 0;
}

.drawer-h4 {
  margin: 20px 0 10px;
  font-size: 14.5px;
  font-weight: 650;
  color: #0f172a;
}

.task-panel {
  margin-top: 20px;
  padding: 18px;
  border-radius: 14px;
  background: #fbfcfd;
  border: 1px solid #e2e8f0;
}

.task-panel h3 {
  margin: 0 0 8px;
  font-size: 16px;
}

.task-actions {
  display: flex;
  gap: 10px;
  flex-wrap: wrap;
}
</style>
