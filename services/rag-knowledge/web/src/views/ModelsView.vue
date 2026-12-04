<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import AppIcon from '../components/AppIcon.vue'
import { api, ApiError, type Identity } from '../api'
import ModelConfigurationForm from './ModelConfigurationForm.vue'

const props = defineProps<{ user: Identity }>()
type Kind = 'embedding' | 'chat'
type Source = 'env' | 'db' | 'default'
interface ModelConfiguration {
  base_url: string
  model: string
  dimension?: number | null
  timeout: number
  sources: Record<string, Source>
  has_api_key: boolean
  provider: string
  retention: string
  outbound_content: string
}
interface Snapshot {
  embedding: { base_url: string; model: string; dimension: number | null; timeout?: number }
  chat: { base_url: string; model: string; timeout?: number }
}
interface Configuration { revision: number; effective_version: string; embedding: ModelConfiguration; chat: ModelConfiguration }
interface HistoryItem {
  revision: number; actor_id: string; created_at: string; effective_version: string; configuration: Snapshot
}
interface EffectiveVersion { version: string; database_revision: number; created_at: string; configuration: Snapshot }
interface History { items: HistoryItem[]; effective_versions: EffectiveVersion[] }
interface Receipt { input_tokens: number | null; output_tokens: number | null; usage_source: string; reported_model: string | null }
interface TestResult { dimension?: number; count?: number; receipt: Receipt }

const kinds: Kind[] = ['embedding', 'chat']
const titles = { embedding: 'Embedding', chat: 'Chat' }
const configuration = ref<Configuration>()
const history = ref<HistoryItem[]>([])
const effectiveVersions = ref<EffectiveVersion[]>([])
const forms = reactive<Record<Kind, { base_url: string; model: string; dimension: number | null; timeout: number; operation: string; secret: string }>>({
  embedding: { base_url: '', model: '', dimension: null, timeout: 30, operation: 'keep', secret: '' },
  chat: { base_url: '', model: '', dimension: null, timeout: 30, operation: 'keep', secret: '' },
})
const busy = ref(false)
const error = ref('')
const notice = ref('')
const results = reactive<Record<Kind, string>>({ embedding: '', chat: '' })
const can = (permission: string) => props.user.permissions.includes(permission)
const locked = (kind: Kind, field: string) => configuration.value?.[kind].sources[field] === 'env'

function errorText(value: unknown) {
  if (value instanceof ApiError) return `${value.message}${value.requestId ? `（请求 ${value.requestId}）` : ''}`
  return value instanceof Error ? value.message : '请求失败'
}

async function load() {
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    const loaded = await api<Configuration>('/settings')
    configuration.value = loaded
    for (const kind of kinds) {
      Object.assign(forms[kind], {
        base_url: loaded[kind].base_url,
        model: loaded[kind].model,
        dimension: loaded[kind].dimension ?? null,
        timeout: loaded[kind].timeout,
        operation: 'keep',
        secret: '',
      })
      results[kind] = ''
    }
    const records = await api<History>('/settings/history')
    history.value = records.items
    effectiveVersions.value = records.effective_versions
  } catch (value) { error.value = errorText(value) }
  finally { busy.value = false }
}

async function save() {
  if (!configuration.value) return
  const body: Record<string, unknown> = { expected_revision: configuration.value.revision }
  for (const kind of kinds) {
    const form = forms[kind]
    const update: Record<string, unknown> = {}
    for (const field of ['base_url', 'model', 'timeout'] as const) {
      if (!locked(kind, field)) update[field] = form[field]
    }
    if (kind === 'embedding' && !locked(kind, 'dimension') && form.dimension !== null) update.dimension = form.dimension
    if (!locked(kind, 'api_key')) {
      update.api_key = { operation: form.operation, ...(form.operation === 'replace' ? { value: form.secret } : {}) }
    }
    body[kind] = update
  }
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    const saved = await api<Configuration>('/settings', { method: 'PUT', body: JSON.stringify(body) })
    configuration.value = saved
    for (const kind of kinds) { forms[kind].secret = ''; forms[kind].operation = 'keep'; results[kind] = '' }
    notice.value = `已保存，修订 ${saved.revision}`
    const records = await api<History>('/settings/history')
    history.value = records.items
    effectiveVersions.value = records.effective_versions
  } catch (value) { error.value = errorText(value) }
  finally { busy.value = false }
}

async function test(kind: Kind) {
  busy.value = true
  results[kind] = ''
  error.value = ''
  try {
    const result = await api<TestResult>('/settings/test', { method: 'POST', body: JSON.stringify({ kind }) })
    const usage = result.receipt.usage_source === 'unknown' ? 'usage 未知' : `输入 tokens：${result.receipt.input_tokens ?? '未知'}；输出 tokens：${result.receipt.output_tokens ?? '未知'}`
    results[kind] = `${kind === 'embedding' ? `连接成功：${result.count} 条向量，${result.dimension} 维` : '连接成功：已收到完整 Chat 流'}；${usage}`
  } catch (value) { error.value = errorText(value) }
  finally { busy.value = false }
}

onMounted(load)
</script>

<template>
  <section class="organization-view models-page">
    <div class="organization-toolbar models-heading">
      <div>
        <p class="eyebrow"><AppIcon name="cpu" :size="13" /> MODEL PROVIDERS</p>
        <h1>模型设置</h1>
        <p class="intro">分别配置向量化与回答模型，保存后验证真实服务连接。</p>
      </div>
      <div class="models-actions">
        <el-button :disabled="busy" @click="load">重新加载</el-button>
        <el-button v-if="can('settings:update')" type="primary" :loading="busy" :disabled="!configuration" @click="save">保存设置</el-button>
      </div>
    </div>

    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon />
    <el-alert v-if="notice" :title="notice" type="success" :closable="false" show-icon />

    <template v-if="configuration">
      <div class="revision-banner">
        <span>当前修订 <strong>{{ configuration.revision }}</strong></span>
        <span>·</span>
        <span>有效版本 <code :title="configuration.effective_version" class="mono-id">{{ configuration.effective_version.slice(0, 12) }}</code></span>
        <span>·</span>
        <span class="muted">环境变量优先于数据库；被锁定字段由部署方维护。冲突时请重新加载。</span>
      </div>

      <div class="models-grid">
        <ModelConfigurationForm
          v-for="kind in kinds"
          :key="kind"
          :kind="kind"
          :title="titles[kind]"
          :configuration="configuration[kind]"
          :form="forms[kind]"
          :busy="busy"
          :editable="can('settings:update')"
          :testable="can('settings:test')"
          :result="results[kind]"
          @test="test(kind)"
        />
      </div>

      <div class="surface-card">
        <h2 class="history-heading">配置历史</h2>
        <p class="muted" style="margin-bottom: 14px">仅保存非密钥配置快照；密钥替换和清空会产生新修订。</p>
        <el-table :data="history" stripe border empty-text="尚无保存记录">
          <el-table-column prop="revision" label="修订" width="80" />
          <el-table-column label="有效版本" width="150">
            <template #default="{ row }"><code :title="row.effective_version" class="mono-id">{{ row.effective_version.slice(0, 12) }}</code></template>
          </el-table-column>
          <el-table-column label="Embedding">
            <template #default="{ row }">{{ row.configuration.embedding.model || '未配置' }} · {{ row.configuration.embedding.dimension ?? '未知' }} 维</template>
          </el-table-column>
          <el-table-column label="Chat">
            <template #default="{ row }">{{ row.configuration.chat.model || '未配置' }}</template>
          </el-table-column>
          <el-table-column label="保存时间">
            <template #default="{ row }">{{ new Date(row.created_at).toLocaleString() }}</template>
          </el-table-column>
        </el-table>
      </div>

      <div class="surface-card">
        <h2 class="history-heading">有效配置版本记录</h2>
        <p class="muted" style="margin-bottom: 14px">包含默认配置和环境覆盖产生的版本。仅记录非密钥有效值及首次观测时间；请求回执关联完整版本标识。旧记录未捕获的超时显示为“未记录”。</p>
        <el-table :data="effectiveVersions" stripe border>
          <el-table-column label="有效版本" width="150">
            <template #default="{ row }"><code :title="row.version" class="mono-id">{{ row.version.slice(0, 12) }}</code></template>
          </el-table-column>
          <el-table-column prop="database_revision" label="首次关联修订" width="130" />
          <el-table-column label="Embedding">
            <template #default="{ row }">{{ row.configuration.embedding.model || '未配置' }} · {{ row.configuration.embedding.timeout === undefined ? '超时未记录' : `${row.configuration.embedding.timeout} 秒` }}</template>
          </el-table-column>
          <el-table-column label="Chat">
            <template #default="{ row }">{{ row.configuration.chat.model || '未配置' }} · {{ row.configuration.chat.timeout === undefined ? '超时未记录' : `${row.configuration.chat.timeout} 秒` }}</template>
          </el-table-column>
          <el-table-column label="首次观测">
            <template #default="{ row }">{{ new Date(row.created_at).toLocaleString() }}</template>
          </el-table-column>
        </el-table>
      </div>
    </template>
  </section>
</template>

<style scoped>
.models-actions {
  display: flex;
  gap: 8px;
  flex-shrink: 0;
}

.revision-banner {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  padding: 10px 16px;
  border-radius: 12px;
  background: #ffffff;
  border: 1px solid #e2e8f0;
  font-size: 13.5px;
}

.models-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 20px;
}

.history-heading {
  margin: 0 0 6px;
  font-size: 18px;
  font-weight: 700;
  color: #0f172a;
}

@media (max-width: 1000px) {
  .models-grid {
    grid-template-columns: 1fr;
  }
}
</style>
