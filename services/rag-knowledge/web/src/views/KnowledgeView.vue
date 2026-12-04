<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import AppIcon from '../components/AppIcon.vue'
import { api, type Identity } from '../api'

interface ACL { global: boolean; department_ids: string[]; role_ids: string[]; user_ids: string[] }
interface Doc { id: string; title: string | null; category?: string; can_read: boolean; enabled?: boolean; deleted_at?: string | null; revision: number; acl: ACL; manager_ids?: string[]; processing_status: string; format: string }
interface Task { id: string; document_id: string; filename: string | null; status: string; stage: string; progress: number; attempt: number; recovery_state: string; error_message: string | null }
interface Option { id: string; name: string }
interface Directory { departments: Option[]; roles: Option[]; users: Option[] }

const props = defineProps<{ user: Identity }>()
const can = (action: string) => props.user.permissions.includes(`knowledge:${action}`)
const canManage = computed(() => ['create', 'import', 'update', 'delete', 'acl', 'assign'].some(can))
const view = ref(can('read') ? 'read' : 'manage')
const rows = ref<Doc[]>([])
const tasks = ref<Task[]>([])
const total = ref(0)
const page = ref(1)
const query = ref('')

interface ImportItem { id: string; file: File; path: string; idempotencyKey: string; state: 'queued' | 'uploading' | 'accepted' | 'failed' | 'invalid'; taskId?: string; progress: number; message?: string }
const busy = ref(false)
const category = ref('')
const dragActive = ref(false)
const importItems = ref<ImportItem[]>([])
const supportedFormats = new Set(['pdf', 'md', 'docx', 'txt'])

const importSummary = computed(() => {
  const ready = importItems.value.filter(item => item.state === 'accepted' && tasks.value.some(task => task.id === item.taskId && task.status === 'ready')).length
  const failed = importItems.value.filter(item => item.state === 'failed' || item.state === 'invalid' || tasks.value.some(task => task.id === item.taskId && task.status === 'failed')).length
  const active = importItems.value.filter(item => item.state === 'queued' || item.state === 'uploading' || item.state === 'accepted' && tasks.value.some(task => task.id === item.taskId && !['ready', 'failed', 'cancelled'].includes(task.status))).length
  return { total: importItems.value.length, ready, failed, active }
})

const createDialog = ref(false), createForm = ref({ title: '', category: '', content: '' })
const aclDialog = ref(false), managerDialog = ref(false), selected = ref<Doc | null>(null)
const acl = ref<ACL>({ global: false, department_ids: [], role_ids: [], user_ids: [] })
const managers = ref<string[]>([]), directory = ref<Directory>({ departments: [], roles: [], users: [] })
const content = ref(''), contentDialog = ref(false)
const editDialog = ref(false), editForm = ref({ title: '', category: '', content: '' })

interface ReindexProfile { base_url: string; model: string; dimension: number }
const reindexDialog = ref(false), reindexKey = ref('')
const reindexForm = ref<ReindexProfile>({ base_url: '', model: '', dimension: 1024 })

async function openReindex(row: Doc) {
  selected.value = row
  try {
    const config = await api<{ embedding: ReindexProfile; active_embedding_profile: ReindexProfile | null }>('/settings')
    const active = config.active_embedding_profile ?? config.embedding
    reindexForm.value = { base_url: active.base_url, model: active.model, dimension: active.dimension }
    reindexKey.value = crypto.randomUUID()
    reindexDialog.value = true
  } catch (error) { ElMessage.error((error as Error).message) }
}

async function reindex() {
  busy.value = true
  try {
    await api(`/documents/${selected.value!.id}/reindex`, {
      method: 'POST',
      headers: { 'Idempotency-Key': reindexKey.value },
      body: JSON.stringify(reindexForm.value),
    })
    reindexDialog.value = false
    ElMessage.success('新索引代次已进入处理队列')
    await load()
  } catch (error) { ElMessage.error((error as Error).message) }
  finally { busy.value = false }
}

interface EditableChunk { id: string; chunk_version: string; text: string; order: number }
const chunksDialog = ref(false), chunkRows = ref<EditableChunk[]>([]), chunkPage = ref(1), chunkTotal = ref(0)
const chunkDraft = ref<EditableChunk | null>(null)

async function loadChunks() {
  try {
    const result = await api<{ items: EditableChunk[]; total: number }>(`/documents/${selected.value!.id}/chunks?page=${chunkPage.value}`)
    chunkRows.value = result.items
    chunkTotal.value = result.total
  } catch (error) { ElMessage.error((error as Error).message) }
}

async function openChunks(row: Doc) {
  selected.value = row
  chunkPage.value = 1
  chunkDraft.value = null
  await loadChunks()
  chunksDialog.value = true
}

async function saveChunk() {
  busy.value = true
  try {
    await api(`/documents/${selected.value!.id}/chunks/${chunkDraft.value!.id}`, {
      method: 'PUT',
      body: JSON.stringify({ revision: selected.value!.revision, chunk_version: chunkDraft.value!.chunk_version, text: chunkDraft.value!.text }),
    })
    chunksDialog.value = false
    ElMessage.success('切片修订已进入处理队列')
    await load()
  } catch (error) { ElMessage.error((error as Error).message); await load() }
  finally { busy.value = false }
}

let poll: ReturnType<typeof setInterval> | undefined

async function load() {
  try {
    const result = await api<{ items: Doc[]; total: number }>(`/documents?view=${view.value}&q=${encodeURIComponent(query.value)}&page=${page.value}`)
    rows.value = result.items
    total.value = result.total
    if (canManage.value) {
      const listed = (await api<{ items: Task[] }>('/tasks')).items
      const missing = importItems.value.flatMap(item => item.taskId && !listed.some(task => task.id === item.taskId) ? [item.taskId] : [])
      tasks.value = [...listed, ...await Promise.all(missing.map(id => api<Task>(`/tasks/${id}`)))]
    }
  } catch (error) { ElMessage.error((error as Error).message) }
}

function chooseFiles(event: Event) { addFiles(Array.from((event.target as HTMLInputElement).files ?? [])) }

function addFiles(files: File[]) {
  const known = new Set(importItems.value.map(item => `${item.path}:${item.file.size}:${item.file.lastModified}`))
  for (const file of files) {
    const path = (file as File & { webkitRelativePath?: string }).webkitRelativePath || file.name
    const fingerprint = `${path}:${file.size}:${file.lastModified}`
    if (known.has(fingerprint)) continue
    known.add(fingerprint)
    const extension = file.name.split('.').pop()?.toLowerCase() ?? ''
    const valid = supportedFormats.has(extension)
    importItems.value.push({
      id: crypto.randomUUID(),
      file,
      path,
      idempotencyKey: crypto.randomUUID(),
      state: valid ? 'queued' : 'invalid',
      progress: 0,
      message: valid ? undefined : `不支持 .${extension || '未知'} 格式`,
    })
  }
}

function readEntry(entry: FileSystemEntry, prefix = ''): Promise<File[]> {
  if (entry.isFile) return new Promise((resolve, reject) => {
    (entry as FileSystemFileEntry).file(file => {
      Object.defineProperty(file, 'webkitRelativePath', { value: `${prefix}${file.name}` })
      resolve([file])
    }, reject)
  })
  if (!entry.isDirectory) return Promise.resolve([])
  const reader = (entry as FileSystemDirectoryEntry).createReader()
  const readBatch = (): Promise<FileSystemEntry[]> => new Promise((resolve, reject) => reader.readEntries(resolve, reject))
  return (async () => {
    const entries: FileSystemEntry[] = []
    let batch = await readBatch()
    while (batch.length) { entries.push(...batch); batch = await readBatch() }
    const files = await Promise.all(entries.map(child => readEntry(child, `${prefix}${entry.name}/`)))
    return files.flat()
  })()
}

async function dropFiles(event: DragEvent) {
  event.preventDefault()
  dragActive.value = false
  const items = Array.from(event.dataTransfer?.items ?? [])
  const entries = items.map(item => item.webkitGetAsEntry?.()).filter((entry): entry is FileSystemEntry => !!entry)
  if (entries.length) addFiles((await Promise.all(entries.map(entry => readEntry(entry)))).flat())
  else addFiles(Array.from(event.dataTransfer?.files ?? []))
}

async function submitImport(item: ImportItem) {
  if (item.state === 'invalid') return
  const existingTask = item.taskId ? tasks.value.find(task => task.id === item.taskId) : undefined
  if (existingTask?.status === 'failed' && existingTask.recovery_state === 'none') {
    busy.value = true
    try {
      await api(`/tasks/${existingTask.id}/retry`, { method: 'POST', body: JSON.stringify({}) })
      ElMessage.success(`${item.path} 已重新进入处理队列`)
      await load()
    } catch (error) { item.message = (error as Error).message; ElMessage.error(item.message) }
    finally { busy.value = false }
    return
  }
  item.state = 'uploading'; item.message = undefined; busy.value = true
  try {
    const form = new FormData()
    form.append('files', item.file, item.path)
    form.append('category', category.value)
    const result = await api<{ items: Task[] }>('/documents/import', {
      method: 'POST', headers: { 'Idempotency-Key': item.idempotencyKey }, body: form,
    })
    item.taskId = result.items[0]?.id
    item.state = 'accepted'; item.progress = 0
    view.value = 'manage'
    await load()
  } catch (error) {
    item.state = 'failed'; item.message = (error as Error).message
  } finally { busy.value = false }
}

async function upload() {
  for (const item of importItems.value.filter(row => row.state === 'queued' || row.state === 'failed')) {
    await submitImport(item)
  }
  if (importItems.value.some(item => item.state === 'accepted')) ElMessage.success('文件已逐项提交，后台处理中')
}

async function retryImport(item: ImportItem) { await submitImport(item) }

function itemStatus(item: ImportItem) {
  if (item.state === 'invalid') return '不支持'
  if (item.state === 'uploading') return '上传中'
  if (item.state === 'failed') return '提交失败'
  if (item.taskId) {
    const task = tasks.value.find(row => row.id === item.taskId)
    if (task) { item.progress = task.progress; return stage(task) }
  }
  return item.state === 'queued' ? '待提交' : '已受理'
}

async function create() {
  busy.value = true
  try {
    await api('/documents', { method: 'POST', headers: { 'Idempotency-Key': crypto.randomUUID() }, body: JSON.stringify(createForm.value) })
    createDialog.value = false; view.value = 'manage'; ElMessage.success('文本已进入处理队列'); await load()
  } catch (error) { ElMessage.error((error as Error).message) }
  finally { busy.value = false }
}

async function lookup(purpose: 'knowledge_acl' | 'knowledge_managers', q = '') {
  directory.value = await api<Directory>(`/directory?purpose=${purpose}&document_id=${selected.value!.id}&q=${encodeURIComponent(q)}`)
}

async function openACL(row: Doc) {
  selected.value = row; acl.value = { global: row.acl.global, department_ids: [...row.acl.department_ids], role_ids: [...row.acl.role_ids], user_ids: [...row.acl.user_ids] }
  try { await lookup('knowledge_acl'); aclDialog.value = true }
  catch (error) { ElMessage.error((error as Error).message) }
}

async function saveACL() {
  busy.value = true
  try {
    await api(`/documents/${selected.value!.id}/acl`, { method: 'PUT', body: JSON.stringify({ ...acl.value, revision: selected.value!.revision }) })
    aclDialog.value = false; ElMessage.success('读取授权已保存'); await load()
  } catch (error) { ElMessage.error((error as Error).message); await load() }
  finally { busy.value = false }
}

async function openManagers(row: Doc) {
  selected.value = row; managers.value = [...(row.manager_ids ?? [])]
  try { await lookup('knowledge_managers'); managerDialog.value = true }
  catch (error) { ElMessage.error((error as Error).message) }
}

async function saveManagers() {
  busy.value = true
  try {
    await api(`/documents/${selected.value!.id}/managers`, { method: 'PUT', body: JSON.stringify({ manager_ids: managers.value, revision: selected.value!.revision }) })
    managerDialog.value = false; ElMessage.success('管理人已保存'); await load()
  } catch (error) { ElMessage.error((error as Error).message); await load() }
  finally { busy.value = false }
}

async function read(row: Doc) {
  try { content.value = (await api<{ content: string }>(`/documents/${row.id}`)).content; contentDialog.value = true }
  catch (error) { ElMessage.error((error as Error).message) }
}

async function edit(row: Doc) {
  selected.value = row
  try {
    const value = await api<{ content: string }>(`/documents/${row.id}`)
    editForm.value = { title: row.title ?? '', category: row.category ?? '', content: value.content }
    editDialog.value = true
  } catch (error) { ElMessage.error((error as Error).message) }
}

async function saveEdit() {
  if (!selected.value) return
  busy.value = true
  try {
    await api(`/documents/${selected.value.id}/content`, { method: 'PUT', body: JSON.stringify({ ...editForm.value, revision: selected.value.revision }) })
    editDialog.value = false; ElMessage.success('新版本已进入处理队列'); await load()
  } catch (error) { ElMessage.error((error as Error).message); await load() }
  finally { busy.value = false }
}

async function setEnabled(row: Doc, enabled: boolean) {
  busy.value = true
  try {
    await api(`/documents/${row.id}/status`, { method: 'PUT', body: JSON.stringify({ enabled, revision: row.revision }) })
    ElMessage.success(enabled ? '知识已恢复' : '知识已停用'); await load()
  } catch (error) { ElMessage.error((error as Error).message); await load() }
  finally { busy.value = false }
}

async function remove(row: Doc) {
  busy.value = true
  try {
    await api(`/documents/${row.id}?revision=${row.revision}`, { method: 'DELETE' })
    ElMessage.success('知识已逻辑删除'); await load()
  } catch (error) { ElMessage.error((error as Error).message); await load() }
  finally { busy.value = false }
}

const WORK_STATES = ['queued', 'parsing', 'embedding', 'indexing']
const STAGE_LABEL: Record<string, string> = { queued: '排队', parsing: '解析', embedding: '向量化', indexing: '发布', ready: '完成', failed: '失败', cancelled: '已取消' }
const DOC_STATUS_TYPE: Record<string, 'success' | 'warning' | 'danger' | 'info'> = {
  ready: 'success',
  failed: 'danger',
  cancelled: 'info',
}
const stage = (task: Task) => STAGE_LABEL[task.stage] ?? task.stage
// Cancel is offered only before the durable publishing intent.
const canCancel = (task: Task) => can('import') && (WORK_STATES.includes(task.status) || (task.status === 'failed' && ['none', 'adjudicated_failed'].includes(task.recovery_state)))
const canRetry = (task: Task) => can('import') && task.status === 'failed' && task.recovery_state === 'none'

async function cancel(task: Task) {
  busy.value = true
  try {
    await api(`/tasks/${task.id}/cancel`, { method: 'POST', body: JSON.stringify({ reason: '操作者取消导入' }) })
    ElMessage.success('任务已取消'); await load()
  } catch (error) { ElMessage.error((error as Error).message); await load() }
  finally { busy.value = false }
}

async function retry(task: Task) {
  busy.value = true
  try {
    await api(`/tasks/${task.id}/retry`, { method: 'POST', body: JSON.stringify({}) })
    ElMessage.success('任务已重新进入队列'); await load()
  } catch (error) { ElMessage.error((error as Error).message); await load() }
  finally { busy.value = false }
}

onMounted(async () => {
  await load()
  poll = setInterval(() => {
    if (tasks.value.some(task => !['ready', 'failed', 'cancelled'].includes(task.status))) void load()
  }, 2000)
})
onUnmounted(() => { if (poll) clearInterval(poll) })
</script>

<template>
  <section class="organization-view">
    <div class="organization-toolbar">
      <div>
        <p class="eyebrow"><AppIcon name="book" :size="13" /> KNOWLEDGE BASE</p>
        <h2>知识维护</h2>
        <p class="muted">知识默认仅可治理。配置四维读取授权后，命中任一条件的用户才可阅读与检索。</p>
      </div>
      <el-button v-if="can('create')" type="primary" @click="createDialog = true">
        <AppIcon name="plus" :size="15" style="margin-right: 5px" />创建文本
      </el-button>
    </div>

    <el-card v-if="can('import')" shadow="never" class="import-card">
      <div class="import-toolbar">
        <div class="import-title">
          <strong>批量导入数据集</strong>
          <span class="muted">支持 PDF（含 OCR）、Markdown、DOCX、TXT；文件夹自动递归枚举文件。</span>
        </div>
        <el-form inline class="import-form" @submit.prevent="upload">
          <el-form-item label="分类">
            <el-input v-model="category" maxlength="100" placeholder="可选：业务分类" />
          </el-form-item>
          <el-button
            type="primary"
            native-type="submit"
            :disabled="!importItems.some(item => item.state === 'queued' || item.state === 'failed')"
            :loading="busy"
          >
            提交待处理文件
          </el-button>
        </el-form>
      </div>

      <div
        class="import-dropzone"
        :class="{ 'import-dropzone--active': dragActive }"
        @dragover.prevent="dragActive = true"
        @dragleave="dragActive = false"
        @drop="dropFiles"
      >
        <span class="dropzone-icon"><AppIcon name="upload" :size="22" /></span>
        <span class="dropzone-hint">拖放文件或文件夹到此处，或通过下方按钮添加</span>
        <div class="picker-group">
          <label class="import-picker">
            <AppIcon name="file-text" :size="15" /> 选择文件
            <input aria-label="选择文件" type="file" multiple accept=".pdf,.md,.docx,.txt,application/pdf,text/markdown,text/plain" @change="chooseFiles" />
          </label>
          <label class="import-picker">
            <AppIcon name="folder" :size="15" /> 选择文件夹
            <input aria-label="选择文件夹" type="file" multiple webkitdirectory directory @change="chooseFiles" />
          </label>
        </div>
      </div>

      <div v-if="importItems.length" class="import-summary" role="status">
        共 {{ importSummary.total }} 个文件 · 已完成 {{ importSummary.ready }} · 处理中 {{ importSummary.active }} · 失败/不支持 {{ importSummary.failed }}
      </div>

      <el-table v-if="importItems.length" :data="importItems" border row-key="id" empty-text="暂无文件">
        <el-table-column label="文件" min-width="240">
          <template #default="{ row }"><span class="import-path" :title="row.path">{{ row.path }}</span></template>
        </el-table-column>
        <el-table-column label="状态" width="130">
          <template #default="{ row }">
            <el-tag :type="row.state === 'invalid' || row.state === 'failed' || tasks.some(task => task.id === row.taskId && task.status === 'failed') ? 'danger' : tasks.some(task => task.id === row.taskId && task.status === 'ready') ? 'success' : 'info'">
              {{ itemStatus(row) }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="进度" min-width="150">
          <template #default="{ row }">
            <el-progress :percentage="row.progress" :status="tasks.some(task => task.id === row.taskId && task.status === 'failed') || row.state === 'failed' || row.state === 'invalid' ? 'exception' : tasks.some(task => task.id === row.taskId && task.status === 'ready') ? 'success' : undefined" />
          </template>
        </el-table-column>
        <el-table-column label="结果" min-width="180">
          <template #default="{ row }">
            <span v-if="row.message" class="error-text">{{ row.message }}</span>
            <span v-else-if="row.taskId && tasks.find(task => task.id === row.taskId)?.error_message" class="error-text">{{ tasks.find(task => task.id === row.taskId)?.error_message }}</span>
            <span v-else class="muted">{{ row.taskId ? `任务 ${row.taskId}` : '等待提交' }}</span>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="100">
          <template #default="{ row }">
            <el-button v-if="row.state === 'failed' || row.taskId && tasks.some(task => task.id === row.taskId && task.status === 'failed' && task.recovery_state === 'none')" link type="primary" :disabled="busy" @click="retryImport(row)">重试</el-button>
          </template>
        </el-table-column>
      </el-table>
    </el-card>

    <div class="surface-card">
      <div class="ledger-bar">
        <el-radio-group v-model="view" @change="page = 1; load()">
          <el-radio-button v-if="can('read')" value="read">可读知识</el-radio-button>
          <el-radio-button v-if="canManage" value="manage">治理台账</el-radio-button>
        </el-radio-group>

        <el-form inline class="ledger-search" @submit.prevent="page = 1; load()">
          <el-form-item>
            <el-input v-model="query" placeholder="搜索编号或可读标题" clearable style="width: 240px" />
          </el-form-item>
          <el-button type="primary" plain native-type="submit">查询</el-button>
          <el-button @click="load">刷新</el-button>
        </el-form>
      </div>

      <el-table :data="rows" border empty-text="暂无匹配知识">
        <el-table-column prop="id" label="文档编号" min-width="250">
          <template #default="{ row }"><span class="mono-id">{{ row.id }}</span></template>
        </el-table-column>
        <el-table-column label="标题" min-width="200">
          <template #default="{ row }">
            <span :class="{ muted: row.title === null }">{{ row.title ?? '无读取权限' }}</span>
          </template>
        </el-table-column>
        <el-table-column prop="format" label="格式" width="90">
          <template #default="{ row }"><el-tag size="small" effect="plain">{{ (row.format || 'txt').toUpperCase() }}</el-tag></template>
        </el-table-column>
        <el-table-column prop="processing_status" label="处理状态" width="115">
          <template #default="{ row }">
            <el-tag size="small" :type="DOC_STATUS_TYPE[row.processing_status] || 'warning'">
              {{ STAGE_LABEL[row.processing_status] || row.processing_status }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="操作" min-width="300">
          <template #default="{ row }">
            <div class="table-actions">
              <el-button v-if="row.can_read" link type="primary" @click="read(row)">阅读</el-button>
              <el-button v-if="view === 'manage' && row.can_read && can('update')" link type="primary" @click="edit(row)">修订</el-button>
              <el-button v-if="view === 'manage' && row.can_read && can('update') && row.processing_status === 'ready'" link type="primary" @click="openChunks(row)">切片维护</el-button>
              <el-button v-if="view === 'manage' && row.can_read && can('update') && user.permissions.includes('settings:update') && user.permissions.includes('settings:read') && row.processing_status === 'ready'" link type="primary" @click="openReindex(row)">索引代次</el-button>
              <el-button v-if="view === 'manage' && can('update') && row.enabled" link type="warning" @click="setEnabled(row, false)">停用</el-button>
              <el-button v-if="view === 'manage' && can('update') && !row.enabled" link type="success" @click="setEnabled(row, true)">恢复</el-button>
              <el-button v-if="view === 'manage' && can('delete') && !row.deleted_at" link type="danger" @click="remove(row)">删除</el-button>
              <el-button v-if="view === 'manage' && can('acl')" link type="primary" @click="openACL(row)">读取授权</el-button>
              <el-button v-if="view === 'manage' && can('assign')" link type="primary" @click="openManagers(row)">管理人</el-button>
            </div>
          </template>
        </el-table-column>
      </el-table>

      <el-pagination v-model:current-page="page" :total="total" :page-size="20" layout="prev, pager, next, total" @current-change="load" />
    </div>

    <div v-if="canManage" class="surface-card">
      <div class="section-heading">
        <h3>处理任务</h3>
        <span class="muted">共 {{ tasks.length }} 条近期队列记录</span>
      </div>
      <el-table :data="tasks" border empty-text="暂无后台导入或修订任务">
        <el-table-column prop="id" label="任务编号" min-width="250">
          <template #default="{ row }"><span class="mono-id">{{ row.id }}</span></template>
        </el-table-column>
        <el-table-column label="文件名" min-width="160">
          <template #default="{ row }">
            <span :class="{ muted: row.filename === null }">{{ row.filename ?? '无读取权限' }}</span>
          </template>
        </el-table-column>
        <el-table-column label="阶段" width="105">
          <template #default="{ row }">
            <el-tag size="small" :type="row.status === 'ready' ? 'success' : row.status === 'failed' ? 'danger' : row.status === 'cancelled' ? 'info' : 'warning'">
              {{ stage(row) }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="attempt" label="执行次数" width="90" />
        <el-table-column label="进度" min-width="160">
          <template #default="{ row }">
            <el-progress :percentage="row.progress" :status="row.status === 'failed' ? 'exception' : row.status === 'ready' ? 'success' : undefined" />
          </template>
        </el-table-column>
        <el-table-column prop="error_message" label="说明" min-width="180" />
        <el-table-column label="操作" min-width="220">
          <template #default="{ row }">
            <div class="table-actions">
              <el-button v-if="canCancel(row)" link type="danger" :disabled="busy" @click="cancel(row)">{{ row.status === 'failed' ? '放弃任务' : '取消' }}</el-button>
              <el-button v-if="canRetry(row)" link type="primary" :disabled="busy" @click="retry(row)">重试</el-button>
              <span v-if="row.recovery_state === 'awaiting_adjudication'" class="muted">请求结果待确认，暂不能重试</span>
            </div>
          </template>
        </el-table-column>
      </el-table>
    </div>

    <el-dialog v-model="createDialog" title="创建文本知识" width="min(640px,94vw)">
      <el-form label-position="top" @submit.prevent="create">
        <el-form-item label="标题"><el-input v-model="createForm.title" maxlength="200" placeholder="输入知识单元标题" /></el-form-item>
        <el-form-item label="分类"><el-input v-model="createForm.category" maxlength="100" placeholder="可选：业务分类" /></el-form-item>
        <el-form-item label="正文"><el-input v-model="createForm.content" type="textarea" :rows="10" placeholder="粘贴或输入知识正文内容" /></el-form-item>
        <el-button type="primary" native-type="submit" :loading="busy" :disabled="!createForm.title.trim() || !createForm.content.trim()">创建并处理</el-button>
      </el-form>
    </el-dialog>

    <el-dialog v-model="aclDialog" title="读取授权" width="min(640px,94vw)">
      <el-alert title="四维条件采用 OR；全部为空时拒绝读取。管理身份不自动获得读取权。" type="info" :closable="false" show-icon style="margin-bottom: 16px" />
      <el-form label-position="top" @submit.prevent="saveACL">
        <el-form-item label="全局（已认证用户）"><el-switch v-model="acl.global" /></el-form-item>
        <el-form-item label="直属部门"><el-select v-model="acl.department_ids" multiple filterable remote :remote-method="(q: string) => lookup('knowledge_acl', q)" style="width:100%"><el-option v-for="o in directory.departments" :key="o.id" :value="o.id" :label="o.name" /></el-select></el-form-item>
        <el-form-item label="角色"><el-select v-model="acl.role_ids" multiple filterable remote :remote-method="(q: string) => lookup('knowledge_acl', q)" style="width:100%"><el-option v-for="o in directory.roles" :key="o.id" :value="o.id" :label="o.name" /></el-select></el-form-item>
        <el-form-item label="个人"><el-select v-model="acl.user_ids" multiple filterable remote :remote-method="(q: string) => lookup('knowledge_acl', q)" style="width:100%"><el-option v-for="o in directory.users" :key="o.id" :value="o.id" :label="o.name" /></el-select></el-form-item>
        <el-button type="primary" native-type="submit" :loading="busy">保存读取授权</el-button>
      </el-form>
    </el-dialog>

    <el-dialog v-model="managerDialog" title="管理人" width="min(540px,94vw)">
      <el-select v-model="managers" multiple filterable remote :remote-method="(q: string) => lookup('knowledge_managers', q)" style="width:100%">
        <el-option v-for="o in directory.users" :key="o.id" :value="o.id" :label="o.name" />
      </el-select>
      <el-button type="primary" style="margin-top:20px" :loading="busy" @click="saveManagers">保存管理人</el-button>
    </el-dialog>

    <el-dialog v-model="reindexDialog" title="准备索引新代次" width="min(640px,94vw)">
      <p class="muted" style="margin-top: 0">新代次会重新向量化整个知识库的已发布文档。准备期间继续使用旧代次，全部完成后统一切换；失败会保留旧代次。环境锁定的模型字段需由部署方修改。</p>
      <el-form label-position="top" @submit.prevent="reindex">
        <el-form-item label="Embedding 服务地址"><el-input v-model="reindexForm.base_url" /></el-form-item>
        <el-form-item label="模型"><el-input v-model="reindexForm.model" /></el-form-item>
        <el-form-item label="向量维度"><el-input-number v-model="reindexForm.dimension" :min="1" :max="65536" /></el-form-item>
        <el-button native-type="submit" type="primary" :loading="busy" :disabled="!reindexForm.base_url.trim() || !reindexForm.model.trim()">创建索引代次</el-button>
      </el-form>
    </el-dialog>

    <el-dialog v-model="chunksDialog" title="知识切片维护" width="min(820px,94vw)">
      <el-table :data="chunkRows" border>
        <el-table-column prop="order" label="顺序" width="80" />
        <el-table-column prop="text" label="内容" show-overflow-tooltip />
        <el-table-column label="操作" width="90">
          <template #default="{ row }"><el-button link type="primary" @click="chunkDraft = { ...row }">修订</el-button></template>
        </el-table-column>
      </el-table>
      <el-pagination v-model:current-page="chunkPage" :total="chunkTotal" :page-size="20" layout="prev, pager, next, total" @current-change="loadChunks" />
      <el-form v-if="chunkDraft" label-position="top" style="margin-top: 16px" @submit.prevent="saveChunk">
        <el-form-item :label="`切片 ${chunkDraft.order}`"><el-input v-model="chunkDraft.text" type="textarea" :rows="8" /></el-form-item>
        <el-button native-type="submit" type="primary" :loading="busy" :disabled="!chunkDraft.text.trim()">提交切片修订</el-button>
      </el-form>
    </el-dialog>

    <el-dialog v-model="contentDialog" title="文档正文" width="min(800px,94vw)">
      <pre class="doc-reader">{{ content }}</pre>
    </el-dialog>

    <el-dialog v-model="editDialog" title="准备正文新版本" width="min(800px,94vw)">
      <el-form label-position="top" @submit.prevent="saveEdit">
        <el-form-item label="标题"><el-input v-model="editForm.title" maxlength="200" /></el-form-item>
        <el-form-item label="分类"><el-input v-model="editForm.category" maxlength="100" /></el-form-item>
        <el-form-item label="正文"><el-input v-model="editForm.content" type="textarea" :rows="14" /></el-form-item>
        <el-button type="primary" native-type="submit" :loading="busy" :disabled="!editForm.title.trim() || !editForm.content.trim()">提交修订</el-button>
      </el-form>
    </el-dialog>
  </section>
</template>

<style scoped>
.import-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  flex-wrap: wrap;
}

.import-title {
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.import-title strong {
  font-size: 15.5px;
  color: #0f172a;
}

.import-form {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.import-form :deep(.el-form-item) {
  margin-bottom: 0;
  margin-right: 4px;
}

.import-dropzone {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  min-height: 136px;
  margin: 16px 0;
  padding: 22px 18px;
  border-radius: 14px;
  border: 1.5px dashed #cbd5e1;
  background: linear-gradient(180deg, #f8fafc 0%, #f4f9f8 100%);
  color: #64748b;
  transition: all 0.18s ease;
}

.import-dropzone--active,
.import-dropzone:hover {
  border-color: #0d746b;
  background: #f0fdfa;
}

.dropzone-icon {
  display: grid;
  place-items: center;
  width: 42px;
  height: 42px;
  border-radius: 12px;
  background: #ffffff;
  color: #0d746b;
  box-shadow: var(--kp-shadow-xs);
}

.dropzone-hint {
  font-size: 13.5px;
  color: #475569;
}

.picker-group {
  display: flex;
  gap: 10px;
  flex-wrap: wrap;
  margin-top: 2px;
}

.import-picker {
  position: relative;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  overflow: hidden;
  padding: 7px 14px;
  border-radius: 9px;
  background: #ffffff;
  border: 1px solid #dbe3ec;
  color: #0d746b;
  font-size: 13px;
  font-weight: 550;
  cursor: pointer;
  transition: all 0.15s ease;
}

.import-picker:hover {
  border-color: #0d746b;
  background: #ecfdf8;
}

.import-picker input {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  opacity: 0;
  cursor: pointer;
}

.import-summary {
  margin: 12px 0;
  padding: 8px 14px;
  border-radius: 9px;
  background: #f8fafc;
  border: 1px solid #e2e8f0;
  font-size: 13px;
  font-weight: 500;
  color: #334155;
}

.import-path {
  display: block;
  overflow-wrap: anywhere;
  font-weight: 500;
}

.error-text {
  color: var(--el-color-danger);
  overflow-wrap: anywhere;
  font-size: 13px;
}

.ledger-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  flex-wrap: wrap;
  margin-bottom: 16px;
}

.ledger-search {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.ledger-search :deep(.el-form-item) {
  margin: 0;
}

.doc-reader {
  margin: 0;
  padding: 18px;
  border-radius: 12px;
  background: #f8fafc;
  border: 1px solid #e2e8f0;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  line-height: 1.75;
  max-height: 62vh;
  overflow-y: auto;
}
</style>
