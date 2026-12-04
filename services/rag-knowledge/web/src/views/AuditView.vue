<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import AppIcon from '../components/AppIcon.vue'
import { api, type Identity } from '../api'

interface AuditItem {
  id: string; conversation_id: string; user_id: string; owner_display_name?: string
  created_at: string; question: string; result_status?: string; evidence_status?: string
  retrieval_status?: string; state?: string; usage?: Record<string, unknown>
  latency?: Record<string, unknown>; blocked_collection_status: string; blocked_ids?: string[] | null
}
interface AuditDetail extends AuditItem {
  session_id?: string; message_id?: string; authorization_revision?: number
  allowed_evidence: Array<Record<string, unknown>>
  authorized_candidates: Array<Record<string, unknown>>
  routes: Array<Record<string, unknown>>
  snapshots: string[]
}

const props = defineProps<{ user: Identity }>()
const rows = ref<AuditItem[]>([])
const total = ref(0)
const page = ref(1)
const query = ref('')
const resultStatus = ref('')
const loading = ref(false)
const detail = ref<AuditDetail | null>(null)
const detailLoading = ref(false)
const canAssign = props.user.permissions.includes('audit:assign')
const scope = ref({ user_ids: '', department_ids: '', revision: 0 })
const assignees = ref<Array<{ id: string; username: string; display_name: string }>>([])
const selectedGrantee = ref(props.user.id)
const scopeLoading = ref(false)

const resultLabel: Record<string, string> = {
  completed: '完成',
  failed: '失败',
  insufficient: '资料不足',
  interrupted: '中断',
}
const resultType: Record<string, 'success' | 'warning' | 'danger' | 'info'> = {
  completed: 'success',
  insufficient: 'warning',
  failed: 'danger',
  interrupted: 'info',
}

async function load() {
  loading.value = true
  try {
    const params = new URLSearchParams({ page: String(page.value), q: query.value })
    if (resultStatus.value) params.set('result_status', resultStatus.value)
    const result = await api<{ items: AuditItem[]; total: number }>(`/audits?${params}`)
    rows.value = result.items
    total.value = result.total
  } catch (error) { ElMessage.error((error as Error).message) }
  finally { loading.value = false }
}

async function open(row: AuditItem) {
  detailLoading.value = true
  try { detail.value = await api<AuditDetail>(`/audits/${row.id}`) }
  catch (error) { ElMessage.error((error as Error).message) }
  finally { detailLoading.value = false }
}

async function loadAssignees() {
  if (!canAssign) return
  try {
    assignees.value = (await api<{ items: Array<{ id: string; username: string; display_name: string }> }>('/audit/assignees')).items
  } catch (error) { ElMessage.error((error as Error).message) }
}

async function loadScope() {
  if (!canAssign) return
  try {
    const value = await api<{ user_ids: string[]; department_ids: string[]; revision: number }>(`/users/${selectedGrantee.value}/operation-scope`)
    scope.value = { user_ids: value.user_ids.join('\n'), department_ids: value.department_ids.join('\n'), revision: value.revision }
  } catch (error) { ElMessage.error((error as Error).message) }
}

async function saveScope() {
  scopeLoading.value = true
  try {
    const split = (value: string) => value.split(/[\s,]+/).map(item => item.trim()).filter(Boolean)
    const value = await api<{ user_ids: string[]; department_ids: string[]; revision: number }>(`/users/${selectedGrantee.value}/operation-scope`, {
      method: 'PUT',
      body: JSON.stringify({ user_ids: split(scope.value.user_ids), department_ids: split(scope.value.department_ids), revision: scope.value.revision }),
    })
    scope.value = { user_ids: value.user_ids.join('\n'), department_ids: value.department_ids.join('\n'), revision: value.revision }
    ElMessage.success('运营范围已保存')
    await load()
  } catch (error) { ElMessage.error((error as Error).message); await loadScope() }
  finally { scopeLoading.value = false }
}

onMounted(async () => {
  await load()
  if (canAssign) {
    await loadAssignees()
    await loadScope()
  }
})
</script>

<template>
  <section class="organization-view">
    <div class="organization-toolbar">
      <div>
        <p class="eyebrow"><AppIcon name="shield" :size="13" /> AUDIT &amp; COMPLIANCE</p>
        <h2>问答审计</h2>
        <p class="muted">仅显示当前运营范围内的问答记录，文档内容仍按知识读取权限单独授权。</p>
      </div>
    </div>

    <el-card v-if="canAssign" shadow="never" class="audit-scope">
      <template #header><span>审计运营范围</span></template>
      <el-form label-position="top" @submit.prevent="saveScope">
        <el-form-item label="审计人员">
          <el-select v-model="selectedGrantee" style="width: 100%" @change="loadScope">
            <el-option v-for="item in assignees" :key="item.id" :value="item.id" :label="`${item.display_name} (${item.username})`" />
          </el-select>
        </el-form-item>
        <div class="scope-grid">
          <el-form-item label="用户 ID（每行一个）"><el-input v-model="scope.user_ids" type="textarea" :rows="2" /></el-form-item>
          <el-form-item label="直属部门 ID（每行一个）"><el-input v-model="scope.department_ids" type="textarea" :rows="2" /></el-form-item>
        </div>
        <el-button type="primary" native-type="submit" :loading="scopeLoading">保存范围</el-button>
      </el-form>
    </el-card>

    <div class="surface-card">
      <div class="audit-filter">
        <el-form inline @submit.prevent="page = 1; load()">
          <el-form-item><el-input v-model="query" clearable placeholder="搜索问题" style="width: 240px" /></el-form-item>
          <el-form-item>
            <el-select v-model="resultStatus" clearable placeholder="终态" style="width: 150px">
              <el-option label="完成" value="completed" />
              <el-option label="失败" value="failed" />
              <el-option label="资料不足" value="insufficient" />
              <el-option label="中断" value="interrupted" />
            </el-select>
          </el-form-item>
          <el-button type="primary" plain native-type="submit">查询</el-button>
        </el-form>
      </div>

      <el-table v-loading="loading" :data="rows" border empty-text="暂无运营范围内的审计记录">
        <el-table-column prop="created_at" label="时间" min-width="175">
          <template #default="{ row }">{{ new Date(row.created_at).toLocaleString() }}</template>
        </el-table-column>
        <el-table-column prop="owner_display_name" label="用户" min-width="115" />
        <el-table-column prop="question" label="问题" min-width="260" show-overflow-tooltip />
        <el-table-column prop="result_status" label="终态" width="110">
          <template #default="{ row }">
            <el-tag v-if="row.result_status" size="small" :type="resultType[row.result_status] || 'info'">
              {{ resultLabel[row.result_status] || row.result_status }}
            </el-tag>
            <span v-else class="muted">—</span>
          </template>
        </el-table-column>
        <el-table-column prop="retrieval_status" label="检索" width="110">
          <template #default="{ row }">
            <el-tag v-if="row.retrieval_status" size="small" effect="plain">{{ row.retrieval_status }}</el-tag>
            <span v-else class="muted">—</span>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="90">
          <template #default="{ row }"><el-button link type="primary" @click="open(row)">详情</el-button></template>
        </el-table-column>
      </el-table>

      <el-pagination v-model:current-page="page" :page-size="20" :total="total" layout="prev, pager, next, total" @current-change="load" />
    </div>

    <el-drawer :model-value="!!detail" title="问答审计详情" size="min(720px, 92vw)" :loading="detailLoading" @close="detail = null">
      <template v-if="detail">
        <el-descriptions :column="1" border>
          <el-descriptions-item label="请求 ID"><span class="mono-id">{{ detail.id }}</span></el-descriptions-item>
          <el-descriptions-item label="会话 ID"><span class="mono-id">{{ detail.conversation_id }}</span></el-descriptions-item>
          <el-descriptions-item label="消息 ID">{{ detail.message_id || '未记录' }}</el-descriptions-item>
          <el-descriptions-item label="用户">{{ detail.owner_display_name || detail.user_id }}</el-descriptions-item>
          <el-descriptions-item label="问题">{{ detail.question }}</el-descriptions-item>
          <el-descriptions-item label="终态">{{ detail.result_status }} / {{ detail.state }}</el-descriptions-item>
          <el-descriptions-item label="授权版本">{{ detail.authorization_revision }}</el-descriptions-item>
          <el-descriptions-item label="拦截名单">{{ detail.blocked_collection_status }}（{{ detail.blocked_ids === null ? '未收集' : detail.blocked_ids }}）</el-descriptions-item>
        </el-descriptions>

        <h3 class="drawer-sub">检索路径</h3>
        <el-table :data="detail.routes" border>
          <el-table-column prop="method" label="方法" />
          <el-table-column prop="status" label="状态" />
          <el-table-column prop="candidate_count" label="候选数" />
        </el-table>

        <h3 class="drawer-sub">当前可读证据</h3>
        <el-table :data="detail.allowed_evidence" border empty-text="无当前可读证据">
          <el-table-column prop="document_id" label="文档" />
          <el-table-column prop="document_version" label="版本" />
          <el-table-column prop="title" label="标题" />
        </el-table>

        <p class="muted" style="margin-top: 14px">审计详情不返回模型回答；不可读取的候选和证据会整体隐藏。</p>
      </template>
    </el-drawer>
  </section>
</template>

<style scoped>
.scope-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 0 16px;
}

.audit-filter {
  margin-bottom: 16px;
}

.audit-filter :deep(.el-form-item) {
  margin-bottom: 0;
  margin-right: 10px;
}

.drawer-sub {
  margin: 20px 0 10px;
  font-size: 15px;
  font-weight: 650;
  color: #0f172a;
}

@media (max-width: 720px) {
  .scope-grid {
    grid-template-columns: 1fr;
  }
}
</style>
