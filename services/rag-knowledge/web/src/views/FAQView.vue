<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import AppIcon from '../components/AppIcon.vue'
import { api, type Identity } from '../api'

const props = defineProps<{ user: Identity }>()
const can = (cap: string) => props.user.permissions.includes(`faq:${cap}`)

interface ACL { global: boolean; department_ids: string[]; role_ids: string[]; user_ids: string[] }
interface FAQ {
  id: string; revision: number; published_version: string; status: string; enabled: boolean
  cache_enabled: boolean; question: string; answer: string; variants: string[]; acl: ACL
  source_refs: { title: string; snippet: string; download: string }[]
}
interface Option { id: string; name: string }

const items = ref<FAQ[]>([])
const query = ref('')
const manage = ref(false)
const busy = ref(false)
const open = ref(false)
const selected = ref<FAQ>()
const question = ref('')
const answer = ref('')
const variants = ref('')
const acl = ref<ACL>({ global: false, department_ids: [], role_ids: [], user_ids: [] })
const directory = ref<{ departments: Option[]; roles: Option[]; users: Option[] }>({ departments: [], roles: [], users: [] })
const candidates = ref<{ id: string; revision: number; question: string; answer: string; variants: string[]; eligible: boolean; review_stale: boolean; status: string }[]>([])
const candidateId = ref('')
const candidateRevision = ref<number>()

async function load() {
  try {
    items.value = (await api<{ items: FAQ[] }>(`/faqs?view=${manage.value ? 'manage' : 'read'}&q=${encodeURIComponent(query.value)}`)).items
  } catch (error) {
    ElMessage.error((error as Error).message)
  }
}

async function edit(row?: FAQ) {
  selected.value = row
  question.value = row?.question || ''
  answer.value = row?.answer || ''
  variants.value = row?.variants.join('\n') || ''
  candidateId.value = ''
  candidateRevision.value = undefined
  acl.value = row
    ? { global: row.acl.global, department_ids: [...row.acl.department_ids], role_ids: [...row.acl.role_ids], user_ids: [...row.acl.user_ids] }
    : { global: false, department_ids: [], role_ids: [], user_ids: [] }
  try {
    directory.value = await api(`/directory?purpose=faq_acl${row ? `&faq_id=${row.id}` : ''}`)
    if (!row && can('read')) {
      candidates.value = (await api<{ items: typeof candidates.value }>('/faq-mining/candidates?page=1&page_size=100')).items.filter(c => c.eligible && !c.review_stale && c.status === 'edited')
    }
    open.value = true
  } catch (error) {
    ElMessage.error((error as Error).message)
  }
}

function selectCandidate(id: string) {
  const candidate = candidates.value.find(c => c.id === id)
  if (!candidate) return
  question.value = candidate.question
  answer.value = candidate.answer
  variants.value = candidate.variants.join('\n')
  candidateRevision.value = candidate.revision
}

async function save() {
  busy.value = true
  try {
    await api(`/faqs${selected.value ? `/${selected.value.id}` : ''}`, {
      method: selected.value ? 'PUT' : 'POST',
      body: JSON.stringify({
        revision: selected.value?.revision || 0,
        question: question.value,
        answer: answer.value,
        variants: variants.value.split('\n').map(v => v.trim()).filter(Boolean),
        acl: acl.value,
        ...(candidateId.value ? { candidate_id: candidateId.value, candidate_revision: candidateRevision.value } : {}),
      }),
    })
    open.value = false
    ElMessage.success('FAQ 已发布')
    await load()
  } catch (error) {
    ElMessage.error((error as Error).message)
  } finally {
    busy.value = false
  }
}

async function withdraw(row: FAQ) {
  try {
    await api(`/faqs/${row.id}/withdraw`, { method: 'POST', body: JSON.stringify({ revision: row.revision }) })
    ElMessage.success('FAQ 已撤回')
    await load()
  } catch (error) {
    ElMessage.error((error as Error).message)
  }
}

async function option(row: FAQ, field: 'cache_enabled' | 'enabled', value: boolean) {
  try {
    await api(`/faqs/${row.id}/${field === 'cache_enabled' ? 'cache' : 'enabled'}`, {
      method: 'PUT',
      body: JSON.stringify({ revision: row.revision, [field]: value }),
    })
    ElMessage.success(field === 'cache_enabled' ? 'FAQ 直答设置已更新' : 'FAQ 可用状态已更新')
    await load()
  } catch (error) {
    ElMessage.error((error as Error).message)
    await load()
  }
}

onMounted(load)
</script>

<template>
  <section class="organization-view faq-page">
    <header class="organization-toolbar">
      <div>
        <p class="eyebrow"><AppIcon name="faq" :size="13" /> CURATED FAQ</p>
        <h1>FAQ 维护</h1>
        <p class="muted">发布经人工审核的标准问答对，独立配置四维读取权限与精确/语义直答缓存。</p>
      </div>
      <el-button v-if="can('create') && can('publish') && can('acl')" type="primary" @click="edit()">
        <AppIcon name="plus" :size="15" style="margin-right: 5px" />发布 FAQ
      </el-button>
    </header>

    <div class="surface-card">
      <div class="toolbar">
        <div class="search-group">
          <el-input v-model="query" placeholder="搜索标准问题或相似问法" clearable @keyup.enter="load" />
          <el-button type="primary" plain @click="load">搜索</el-button>
        </div>
        <el-switch v-model="manage" active-text="我的维护范围" @change="load" />
      </div>

      <el-table :data="items" row-key="id" border empty-text="暂无可读 FAQ">
        <el-table-column type="expand">
          <template #default="{ row }">
            <div class="detail">
              <div class="detail-block">
                <span class="detail-label">标准答案</span>
                <p class="detail-answer">{{ row.answer }}</p>
              </div>
              <div v-if="row.variants.length" class="detail-block">
                <span class="detail-label">相似问法</span>
                <div class="variant-tags">
                  <el-tag v-for="v in row.variants" :key="v" size="small" effect="plain">{{ v }}</el-tag>
                </div>
              </div>
              <div v-if="row.source_refs.length" class="detail-block">
                <span class="detail-label">参考知识来源</span>
                <div v-for="source in row.source_refs" :key="source.download" class="source-item">
                  <strong>{{ source.title }}</strong> · {{ source.snippet }}
                </div>
              </div>
            </div>
          </template>
        </el-table-column>

        <el-table-column prop="question" label="标准问题" min-width="220" />
        <el-table-column prop="answer" label="标准答案" min-width="280" show-overflow-tooltip />
        <el-table-column label="状态" width="105">
          <template #default="{ row }">
            <el-tag size="small" :type="row.status === 'published' ? 'success' : 'info'">
              {{ row.status === 'published' ? '已发布' : '已撤回' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="FAQ 直答" width="145">
          <template #default="{ row }">
            <el-switch :model-value="row.cache_enabled" :disabled="!manage || !can('cache')" active-text="开启" inactive-text="关闭" @change="(value: string | number | boolean) => option(row, 'cache_enabled', Boolean(value))" />
          </template>
        </el-table-column>
        <el-table-column label="启用" width="90">
          <template #default="{ row }">
            <el-switch :model-value="row.enabled" :disabled="!manage || !can('update')" @change="(value: string | number | boolean) => option(row, 'enabled', Boolean(value))" />
          </template>
        </el-table-column>
        <el-table-column label="操作" width="170">
          <template #default="{ row }">
            <div class="table-actions">
              <el-button v-if="can('update') && can('publish') && can('acl')" link type="primary" @click="edit(row)">修订</el-button>
              <el-popconfirm v-if="can('delete') && row.status === 'published'" title="撤回此 FAQ？" @confirm="withdraw(row)">
                <template #reference><el-button link type="danger">撤回</el-button></template>
              </el-popconfirm>
            </div>
          </template>
        </el-table-column>
      </el-table>
    </div>

    <el-dialog v-model="open" :title="selected ? '修订 FAQ' : '发布 FAQ'" width="min(700px, 94vw)">
      <el-form label-position="top">
        <el-form-item v-if="!selected" label="已审核候选">
          <el-select v-model="candidateId" clearable placeholder="可选：使用当前范围已审核候选" @change="selectCandidate">
            <el-option v-for="candidate in candidates" :key="candidate.id" :label="candidate.question" :value="candidate.id" />
          </el-select>
        </el-form-item>
        <el-form-item label="标准问题"><el-input v-model="question" aria-label="标准问题" maxlength="500" /></el-form-item>
        <el-form-item label="标准答案"><el-input v-model="answer" aria-label="标准答案" type="textarea" :rows="5" /></el-form-item>
        <el-form-item label="相似问法（每行一条）"><el-input v-model="variants" aria-label="相似问法" type="textarea" :rows="2" /></el-form-item>
        <el-divider>FAQ 独立读取授权</el-divider>
        <el-form-item><el-checkbox v-model="acl.global">全员可读</el-checkbox></el-form-item>
        <el-form-item label="授权部门"><el-select v-model="acl.department_ids" multiple filterable><el-option v-for="option in directory.departments" :key="option.id" :label="option.name" :value="option.id" /></el-select></el-form-item>
        <el-form-item label="授权角色"><el-select v-model="acl.role_ids" multiple filterable><el-option v-for="option in directory.roles" :key="option.id" :label="option.name" :value="option.id" /></el-select></el-form-item>
        <el-form-item label="授权用户"><el-select v-model="acl.user_ids" multiple filterable><el-option v-for="option in directory.users" :key="option.id" :label="option.name" :value="option.id" /></el-select></el-form-item>
        <el-alert title="四类授权按任一命中；未选择任何授权时默认不可读。FAQ 与来源文档分别授权。" type="info" :closable="false" show-icon />
      </el-form>
      <template #footer>
        <el-button @click="open = false">取消</el-button>
        <el-button type="primary" :loading="busy" :disabled="!question.trim() || !answer.trim()" @click="save">确认发布</el-button>
      </template>
    </el-dialog>
  </section>
</template>

<style scoped>
.toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  flex-wrap: wrap;
  margin-bottom: 16px;
}

.search-group {
  display: flex;
  align-items: center;
  gap: 8px;
  flex: 1 1 320px;
  max-width: 460px;
}

.el-select {
  width: 100%;
}

.detail {
  display: flex;
  flex-direction: column;
  gap: 14px;
  padding: 16px 24px;
  background: #f8fafc;
  border-radius: 10px;
}

.detail-block {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.detail-label {
  font-size: 12px;
  font-weight: 650;
  color: #64748b;
}

.detail-answer {
  margin: 0;
  white-space: pre-wrap;
  color: #1e293b;
  line-height: 1.7;
}

.variant-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.source-item {
  padding: 8px 12px;
  border-radius: 8px;
  background: #ffffff;
  border: 1px solid #e2e8f0;
  font-size: 13px;
  color: #334155;
}
</style>
