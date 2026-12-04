<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import MarkdownIt from 'markdown-it'
import hljs from 'highlight.js'
import 'highlight.js/styles/github.css'
import AppIcon from '../components/AppIcon.vue'
import { api, authenticatedFetch } from '../api'
import { streamChat } from '../chat'

interface Citation {
  id: string; label: string; kind?: string; faq_id?: string; faq_version?: string; document_id: string; document_title: string
  document_version: string; chunk_id: string; chunk_version: string
  span?: { start: number; end: number } | null
}
interface Chunk { id: string; chunk_version: string; document_version: string; text: string }
interface Conversation { id: string; created_at: string; updated_at: string; turn_count: number; last_turn_at: string | null }
interface HistoryMessage { id: string; request_id: string; question: string; answer: string | null; state: string; created_at: string }

const conversations = ref<Conversation[]>([])
const conversationId = ref<string>()
const history = ref<HistoryMessage[]>([])
const historyBusy = ref(false)
const streamEnd = ref<HTMLElement>()
let requestConversationId: string | undefined

const examplePrompts = [
  'AX-100 何时清洁？',
  '差旅报销住宿标准是什么？',
  '收到的商品破损怎么申请退款？',
]

async function loadConversations() {
  conversations.value = (await api<{ items: Conversation[] }>('/chat/conversations')).items
}

async function openConversation(id: string) {
  historyBusy.value = true
  try {
    const result = await api<{ id: string; messages: HistoryMessage[] }>(`/chat/conversations/${id}`)
    newConversation()
    conversationId.value = result.id
    history.value = result.messages
  } catch (cause) {
    ElMessage.error((cause as Error).message)
  } finally {
    historyBusy.value = false
  }
}

function newConversation() {
  conversationId.value = undefined
  history.value = []
  question.value = ''
  submitted.value = ''
  answer.value = ''
  error.value = ''
  citations.value = []
  auditId.value = ''
  requestId.value = ''
  state.value = 'idle'
  hitPath.value = ''
  cacheHit.value = false
}

async function deleteConversation(id: string) {
  try {
    await api(`/chat/conversations/${id}`, { method: 'DELETE' })
    if (conversationId.value === id) newConversation()
    await loadConversations()
    ElMessage.success('会话已删除')
  } catch (cause) {
    ElMessage.error((cause as Error).message)
  }
}

onMounted(() => { void loadConversations().catch(cause => ElMessage.error((cause as Error).message)) })

const question = ref('')
const submitted = ref('')
const answer = ref('')
const error = ref('')
const state = ref<'idle' | 'running' | 'completed' | 'failed' | 'cancelled'>('idle')
const requestId = ref('')
const auditId = ref('')
const citations = ref<Citation[]>([])
const hitPath = ref('')
const cacheHit = ref(false)
const hitText = computed(() => hitPath.value === 'faq_exact' ? 'FAQ 精确直答' : hitPath.value === 'faq_semantic' ? 'FAQ 语义直答' : '检索问答')
const citation = ref<Citation | null>(null)
const sourceText = ref('')
const sourceError = ref('')
const sourceBusy = ref(false)
const sourceOpen = ref(false)
let controller: AbortController | null = null

const markdown = new MarkdownIt({
  html: false,
  linkify: false,
  breaks: true,
  highlight(code, language): string {
    const escaped: string = language && hljs.getLanguage(language)
      ? hljs.highlight(code, { language }).value
      : code.replace(/[&<>"']/g, char => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[char] || char)
    return `<pre class="hljs"><button type="button" class="copy-code">复制代码</button><code>${escaped}</code></pre>`
  },
})

const rendered = computed(() => markdown.render(answer.value))
const statusText = computed(() => ({
  idle: '等待提问',
  running: '正在回答…',
  completed: '回答完成',
  failed: '回答未完成',
  cancelled: '已停止，回答未完成',
})[state.value])

function applyPrompt(prompt: string) {
  if (state.value === 'running') return
  question.value = prompt
}

function onComposerKeydown(event: KeyboardEvent) {
  if (!event.isComposing && (event.ctrlKey || event.metaKey) && event.key === 'Enter') {
    event.preventDefault()
    void send()
  }
}

async function send(retry = false) {
  if (state.value === 'running') return
  if (!retry) {
    if (!question.value.trim()) return
    if (submitted.value) {
      history.value.push({
        id: requestId.value,
        request_id: auditId.value,
        question: submitted.value,
        answer: answer.value,
        state: state.value,
        created_at: '',
      })
    }
    submitted.value = question.value.trim()
    question.value = ''
    requestId.value = crypto.randomUUID()
    requestConversationId = conversationId.value
  }
  answer.value = ''
  error.value = ''
  citations.value = []
  auditId.value = ''
  hitPath.value = ''
  cacheHit.value = false
  state.value = 'running'
  controller = new AbortController()
  await nextTick()
  streamEnd.value?.scrollIntoView({ behavior: 'smooth', block: 'end' })

  try {
    await streamChat(submitted.value, requestId.value, controller.signal, ({ event, data }) => {
      if (event === 'meta') {
        auditId.value = String(data.request_id)
        conversationId.value = String(data.conversation_id)
        hitPath.value = String(data.path || 'retrieval')
      }
      if (event === 'delta') answer.value += String(data.content ?? '')
      if (event === 'citations') citations.value = data.items as Citation[]
      if (event === 'done') {
        state.value = 'completed'
        hitPath.value = String(data.path || hitPath.value || 'retrieval')
        cacheHit.value = data.cache_hit === true
      }
      if (event === 'error') {
        state.value = 'failed'
        error.value = String(data.detail || '本轮问答未完成')
        // A failed partial response is never presented as an authorized completed answer.
        answer.value = ''
        citations.value = []
      }
    }, requestConversationId)
  } catch (cause) {
    if (controller.signal.aborted) state.value = 'cancelled'
    else {
      state.value = 'failed'
      error.value = cause instanceof Error ? cause.message : '请求失败'
    }
    answer.value = ''
    citations.value = []
  } finally {
    controller = null
    await loadConversations().catch(cause => ElMessage.error((cause as Error).message))
  }
}

function stop() { controller?.abort() }
onUnmounted(stop)

async function copy(text: string) {
  try {
    await navigator.clipboard.writeText(text)
    ElMessage.success('已复制')
  } catch {
    ElMessage.error('无法复制，请手动选择文本')
  }
}

function answerClick(event: MouseEvent) {
  const target = event.target as HTMLElement
  if (target.closest('.copy-code')) {
    void copy(target.closest('pre')?.querySelector('code')?.textContent || '')
  }
}

async function openCitation(item: Citation) {
  sourceOpen.value = true
  sourceBusy.value = true
  sourceError.value = ''
  sourceText.value = ''
  citation.value = null
  try {
    const fresh = await api<Citation>(`/citations/${item.id}`)
    citation.value = fresh
    if (fresh.kind === 'faq') {
      const faq = await api<{ answer: string; published_version: string }>(`/faqs/${fresh.faq_id}`)
      if (faq.published_version !== fresh.faq_version) throw new Error('引用版本已不可用')
      sourceText.value = faq.answer
      await api(`/citations/${item.id}`)
      return
    }
    let page = 1
    while (true) {
      const chunks = await api<{ items: Chunk[]; total: number }>(`/documents/${fresh.document_id}/chunks?page=${page}&page_size=100`)
      const chunk = chunks.items.find(entry => entry.id === fresh.chunk_id && entry.chunk_version === fresh.chunk_version
        && entry.document_version === fresh.document_version)
      if (chunk) { sourceText.value = chunk.text; break }
      if (page * 100 >= chunks.total) throw new Error('引用版本已不可用')
      page++
    }
    // Recheck the citation after the separate authorized chunk read.
    await api(`/citations/${item.id}`)
  } catch (cause) {
    citation.value = null
    sourceText.value = ''
    sourceError.value = cause instanceof Error ? cause.message : '引用不可用'
  } finally {
    sourceBusy.value = false
  }
}

async function download() {
  if (!citation.value) return
  try {
    await api(`/citations/${citation.value.id}`)
    const response = await authenticatedFetch(`/documents/${citation.value.document_id}/download`)
    const url = URL.createObjectURL(await response.blob())
    const link = document.createElement('a')
    link.href = url
    link.download = citation.value.document_title
    link.click()
    URL.revokeObjectURL(url)
  } catch (cause) {
    ElMessage.error(cause instanceof Error ? cause.message : '下载失败')
  }
}
</script>

<template>
  <section class="chat-page">
    <header class="chat-header">
      <div class="chat-title-wrap">
        <span class="chat-badge"><AppIcon name="sparkles" :size="18" /></span>
        <div>
          <h1>知识问答</h1>
          <p class="muted">基于当前授权知识库与标准 FAQ 生成可溯源回答</p>
        </div>
      </div>

      <div class="session-toolbar">
        <el-select
          :model-value="conversationId"
          placeholder="选择我的会话"
          :disabled="state === 'running' || historyBusy"
          clearable
          @change="(id: string) => id ? openConversation(id) : newConversation()"
        >
          <el-option
            v-for="item in conversations"
            :key="item.id"
            :value="item.id"
            :label="`${new Date(item.last_turn_at || item.created_at).toLocaleString()} · ${item.turn_count} 轮`"
          />
        </el-select>
        <el-button :disabled="state === 'running' || historyBusy" @click="newConversation">新建会话</el-button>
        <el-popconfirm v-if="conversationId" title="删除此会话？" @confirm="deleteConversation(conversationId!)">
          <template #reference>
            <el-button type="danger" plain :disabled="state === 'running' || historyBusy">删除会话</el-button>
          </template>
        </el-popconfirm>
      </div>
    </header>

    <!-- Continuous Top-to-Bottom Conversation Thread -->
    <div class="chat-stream">
      <div v-if="historyBusy" class="loading-banner" role="status">正在读取会话…</div>

      <div v-else-if="!history.length && !submitted" class="empty-stage">
        <div class="empty-orb"><AppIcon name="sparkles" :size="26" /></div>
        <h2>有什么可以帮您检索或解答？</h2>
        <p class="muted">每一次回答均实时核验您的四维读取权限，支持 FAQ 精确/语义直答与原文证据定位。</p>
        <div class="prompt-chips">
          <button
            v-for="prompt in examplePrompts"
            :key="prompt"
            type="button"
            class="prompt-chip"
            @click="applyPrompt(prompt)"
          >
            <AppIcon name="message" :size="14" />
            <span>{{ prompt }}</span>
          </button>
        </div>
      </div>

      <!-- Persisted History Turns -->
      <article v-for="message in history" :key="message.id" class="history-message">
        <div class="turn-user">
          <div class="user-bubble">
            <h2>{{ message.question }}</h2>
          </div>
        </div>
        <div class="turn-assistant">
          <span class="ai-avatar"><AppIcon name="sparkles" :size="15" /></span>
          <div class="ai-bubble">
            <div v-if="message.answer" class="markdown-answer" @click="answerClick" v-html="markdown.render(message.answer)" />
            <p v-if="message.state !== 'completed'" class="unfinished-note">本轮未完成：{{ message.state }}</p>
          </div>
        </div>
      </article>

      <!-- Active / Latest Turn -->
      <article v-if="submitted" class="answer-card" :aria-busy="state === 'running'">
        <div class="turn-user">
          <div class="user-bubble">
            <h2>{{ submitted }}</h2>
          </div>
        </div>

        <div class="turn-assistant">
          <span class="ai-avatar" :class="{ 'ai-avatar--thinking': state === 'running' }">
            <AppIcon name="sparkles" :size="15" />
          </span>
          <div class="ai-bubble ai-bubble--active">
            <div class="ai-meta-bar">
              <span class="ai-name">知识助手</span>
              <p v-if="hitPath && state === 'completed'" class="hit-path">
                <el-tag size="small" effect="light">{{ hitText }}</el-tag>
                <el-tag v-if="cacheHit" size="small" type="success" effect="light">缓存命中</el-tag>
              </p>
              <span v-else-if="state === 'running'" class="streaming-pill">
                <span class="pulse-dot" /> 正在检索与生成…
              </span>
            </div>

            <div v-if="state === 'running' && !answer" class="thinking-skeleton">
              <span class="sk-line sk-line--long" />
              <span class="sk-line sk-line--mid" />
            </div>

            <div v-if="answer" class="markdown-answer" @click="answerClick" v-html="rendered" />

            <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon class="turn-alert" />

            <div v-if="(state === 'completed' && answer) || auditId" class="answer-actions">
              <el-button v-if="state === 'completed' && answer" size="small" @click="copy(answer)">复制回答</el-button>
              <p v-if="auditId" class="audit-id">请求编号：{{ auditId }}</p>
            </div>

            <div v-if="state === 'completed' && citations.length" class="citations">
              <h3><AppIcon name="file-text" :size="15" /> 参考资料</h3>
              <div class="citation-list">
                <el-button
                  v-for="item in citations"
                  :key="item.id"
                  link
                  type="primary"
                  class="citation-chip"
                  @click="openCitation(item)"
                >
                  [{{ item.label }}] {{ item.document_title }} · 定位片段
                </el-button>
              </div>
            </div>
          </div>
        </div>
      </article>

      <el-alert v-if="error && !submitted" :title="error" type="error" :closable="false" show-icon />
      <div ref="streamEnd" />
    </div>

    <!-- Bottom Sticky AI Composer -->
    <div class="chat-composer">
      <div class="composer-top">
        <div class="status-pill">
          <span class="status-dot" :class="`status-dot--${state}`" />
          <div class="chat-status" role="status">{{ statusText }}</div>
        </div>
        <span class="shortcut-hint"><kbd>Ctrl</kbd> + <kbd>Enter</kbd> 发送</span>
      </div>

      <el-form label-position="top" class="composer-form" @submit.prevent="send()">
        <el-form-item label="问题" class="composer-item">
          <el-input
            v-model="question"
            type="textarea"
            :autosize="{ minRows: 2, maxRows: 6 }"
            maxlength="2000"
            show-word-limit
            placeholder="例如：AX-100 何时清洁？"
            :disabled="state === 'running'"
            @keydown="onComposerKeydown"
          />
        </el-form-item>
        <div class="composer-footer">
          <div class="composer-secondary">
            <el-button v-if="state === 'running'" @click="stop">停止回答</el-button>
            <el-button v-if="state === 'failed' || state === 'cancelled'" @click="send(true)">重试本轮请求</el-button>
          </div>
          <el-button
            type="primary"
            native-type="submit"
            :disabled="!question.trim() || state === 'running'"
          >
            发送问题
          </el-button>
        </div>
      </el-form>
    </div>

    <el-dialog v-model="sourceOpen" title="引用原文" width="min(800px, 94vw)">
      <p v-if="sourceBusy" role="status" class="muted">正在核验引用权限…</p>
      <el-alert v-if="sourceError" :title="sourceError" type="error" :closable="false" show-icon />
      <template v-if="citation && !sourceBusy">
        <div class="source-head">
          <div>
            <h3>{{ citation.document_title }} · {{ citation.label }}</h3>
            <p class="muted">已定位到回答所依据的原文片段</p>
          </div>
          <el-tag size="small" effect="plain">{{ citation.kind === 'faq' ? '标准 FAQ' : '知识切片' }}</el-tag>
        </div>
        <pre class="source-chunk">{{ sourceText }}</pre>
        <div v-if="citation?.kind !== 'faq'" class="source-footer">
          <el-button type="primary" plain @click="download">下载原文</el-button>
        </div>
      </template>
    </el-dialog>
  </section>
</template>

<style scoped>
.chat-page {
  max-width: 940px;
  margin: 0 auto;
  min-height: calc(100vh - 108px);
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.chat-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  flex-wrap: wrap;
  padding: 14px 18px;
  background: #ffffff;
  border: 1px solid rgba(226, 232, 240, 0.9);
  border-radius: 16px;
  box-shadow: var(--kp-shadow-xs);
}

.chat-title-wrap {
  display: flex;
  align-items: center;
  gap: 12px;
}

.chat-badge {
  display: grid;
  place-items: center;
  width: 38px;
  height: 38px;
  border-radius: 11px;
  background: linear-gradient(135deg, #ecfdf8, #e0f2fe);
  color: #0d746b;
  border: 1px solid rgba(13, 116, 107, 0.16);
  flex-shrink: 0;
}

.chat-title-wrap h1 {
  margin: 0;
  font-size: 19px;
  font-weight: 700;
  color: #0f172a;
  line-height: 1.25;
}

.chat-title-wrap p {
  margin: 2px 0 0;
  font-size: 12.5px;
}

.session-toolbar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.session-toolbar .el-select {
  width: min(300px, 72vw);
}

/* Conversation Stream */
.chat-stream {
  flex: 1;
  display: flex;
  flex-direction: column;
  gap: 22px;
  padding: 8px 2px 12px;
}

.loading-banner {
  padding: 16px;
  border-radius: 12px;
  background: #fff;
  border: 1px solid #e2e8f0;
  text-align: center;
  color: #64748b;
  font-size: 14px;
}

.empty-stage {
  margin: auto 0;
  padding: 44px 28px;
  text-align: center;
  border-radius: 20px;
  background:
    radial-gradient(480px circle at 50% 0%, rgba(13, 148, 136, 0.09), transparent 70%),
    #ffffff;
  border: 1px dashed #cbd5e1;
}

.empty-orb {
  display: inline-grid;
  place-items: center;
  width: 54px;
  height: 54px;
  border-radius: 16px;
  background: linear-gradient(135deg, #0d746b, #14968b);
  color: #fff;
  box-shadow: 0 10px 24px rgba(13, 116, 107, 0.22);
  margin-bottom: 14px;
}

.empty-stage h2 {
  margin: 0 0 8px;
  font-size: 21px;
  font-weight: 700;
  color: #0f172a;
}

.empty-stage p {
  max-width: 520px;
  margin: 0 auto 22px;
}

.prompt-chips {
  display: flex;
  justify-content: center;
  flex-wrap: wrap;
  gap: 10px;
}

.prompt-chip {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding: 9px 15px;
  border-radius: 999px;
  background: #f8fafc;
  border: 1px solid #e2e8f0;
  color: #334155;
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  transition: all 0.16s ease;
}

.prompt-chip:hover {
  background: #ecfdf8;
  border-color: rgba(13, 116, 107, 0.35);
  color: #0d746b;
  transform: translateY(-1px);
}

/* Message Bubbles */
.history-message,
.answer-card {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.turn-user {
  display: flex;
  justify-content: flex-end;
}

.user-bubble {
  max-width: min(76%, 680px);
  padding: 12px 18px;
  border-radius: 18px 18px 4px 18px;
  background: linear-gradient(135deg, #0d746b 0%, #118278 100%);
  color: #ffffff;
  box-shadow: 0 4px 14px rgba(13, 116, 107, 0.16);
}

.user-bubble h2 {
  margin: 0;
  font-size: 15px;
  font-weight: 500;
  line-height: 1.6;
  overflow-wrap: anywhere;
  white-space: pre-wrap;
}

.turn-assistant {
  display: flex;
  align-items: flex-start;
  gap: 12px;
}

.ai-avatar {
  display: grid;
  place-items: center;
  width: 32px;
  height: 32px;
  border-radius: 10px;
  background: #ecfdf8;
  border: 1px solid rgba(13, 116, 107, 0.2);
  color: #0d746b;
  flex-shrink: 0;
  margin-top: 2px;
}

.ai-avatar--thinking {
  animation: pulseGlow 1.6s ease-in-out infinite;
}

.ai-bubble {
  flex: 1;
  min-width: 0;
  padding: 16px 20px;
  border-radius: 6px 18px 18px 18px;
  background: #ffffff;
  border: 1px solid rgba(226, 232, 240, 0.95);
  box-shadow: var(--kp-shadow-sm);
}

.ai-bubble--active {
  border-color: rgba(13, 116, 107, 0.22);
}

.ai-meta-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 10px;
}

.ai-name {
  font-size: 12.5px;
  font-weight: 650;
  color: #475569;
}

.hit-path {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin: 0;
}

.streaming-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: #0d746b;
  font-weight: 500;
}

.pulse-dot {
  width: 7px;
  height: 7px;
  border-radius: 999px;
  background: #0d746b;
  animation: pulseGlow 1.2s ease-in-out infinite;
}

.thinking-skeleton {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 6px 0 4px;
}

.sk-line {
  height: 12px;
  border-radius: 6px;
  background: linear-gradient(90deg, #f1f5f9 25%, #e2e8f0 50%, #f1f5f9 75%);
  background-size: 200% 100%;
  animation: shimmer 1.5s infinite;
}

.sk-line--long { width: 78%; }
.sk-line--mid { width: 52%; }

.unfinished-note {
  margin: 8px 0 0;
  font-size: 12.5px;
  color: #94a3b8;
}

.turn-alert {
  margin-top: 10px;
}

.answer-actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  margin-top: 14px;
  padding-top: 12px;
  border-top: 1px dashed #edf2f7;
}

.audit-id {
  margin: 0;
  font-size: 12px;
  color: #94a3b8;
  font-family: "JetBrains Mono", Consolas, monospace;
  overflow-wrap: anywhere;
}

.citations {
  border-top: 1px solid #edf2f7;
  margin-top: 14px;
  padding-top: 12px;
}

.citations h3 {
  display: flex;
  align-items: center;
  gap: 6px;
  margin: 0 0 10px;
  font-size: 13px;
  font-weight: 650;
  color: #475569;
}

.citation-list {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 6px;
}

.citation-chip {
  padding: 7px 12px !important;
  border-radius: 9px !important;
  background: #f8fafc !important;
  border: 1px solid #e2e8f0 !important;
  white-space: normal;
  text-align: left;
  height: auto;
  line-height: 1.45;
}

.citation-chip:hover {
  background: #ecfdf8 !important;
  border-color: rgba(13, 116, 107, 0.3) !important;
}

/* Markdown Typography */
.markdown-answer {
  line-height: 1.78;
  color: #1e293b;
  font-size: 14.5px;
  overflow-wrap: anywhere;
}

.markdown-answer :deep(p) {
  margin: 0 0 10px;
}

.markdown-answer :deep(p:last-child) {
  margin-bottom: 0;
}

.markdown-answer :deep(:not(pre) > code) {
  padding: 2px 6px;
  border-radius: 5px;
  background: #f1f5f9;
  color: #0f766e;
  font-size: 0.9em;
}

.markdown-answer :deep(pre) {
  position: relative;
  overflow-x: auto;
  margin: 12px 0;
  padding: 38px 16px 14px;
  border-radius: 12px;
  background: #f8fafc;
  border: 1px solid #e2e8f0;
}

.markdown-answer :deep(.copy-code) {
  position: absolute;
  top: 8px;
  right: 10px;
  padding: 3px 9px;
  font-size: 12px;
  border: 1px solid #dbe3ec;
  border-radius: 6px;
  background: #ffffff;
  color: #475569;
  cursor: pointer;
  transition: all 0.15s ease;
}

.markdown-answer :deep(.copy-code:hover) {
  border-color: #0d746b;
  color: #0d746b;
}

.markdown-answer :deep(table) {
  border-collapse: collapse;
  width: 100%;
  margin: 12px 0;
  font-size: 13.5px;
}

.markdown-answer :deep(td),
.markdown-answer :deep(th) {
  border: 1px solid #e2e8f0;
  padding: 7px 12px;
}

.markdown-answer :deep(th) {
  background: #f8fafc;
}

/* Sticky Floating Composer */
.chat-composer {
  position: sticky;
  bottom: 14px;
  z-index: 10;
  padding: 12px 16px 14px;
  border-radius: 18px;
  background: rgba(255, 255, 255, 0.95);
  backdrop-filter: blur(14px);
  border: 1px solid #dbe4ee;
  box-shadow: 0 10px 32px rgba(15, 23, 42, 0.08);
  transition: border-color 0.18s ease, box-shadow 0.18s ease;
}

.chat-composer:focus-within {
  border-color: rgba(13, 116, 107, 0.55);
  box-shadow: 0 12px 36px rgba(13, 116, 107, 0.12), 0 0 0 3px rgba(13, 116, 107, 0.08);
}

.composer-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 6px;
}

.status-pill {
  display: inline-flex;
  align-items: center;
  gap: 7px;
}

.status-dot {
  width: 8px;
  height: 8px;
  border-radius: 999px;
  background: #94a3b8;
}

.status-dot--running {
  background: #0d746b;
  animation: pulseGlow 1.2s ease-in-out infinite;
}

.status-dot--completed { background: #10b981; }
.status-dot--failed { background: #ef4444; }
.status-dot--cancelled { background: #f59e0b; }

.chat-status {
  font-size: 12.5px;
  font-weight: 500;
  color: #475569;
}

.shortcut-hint {
  font-size: 11.5px;
  color: #94a3b8;
}

.shortcut-hint kbd {
  padding: 1px 5px;
  border-radius: 4px;
  background: #f1f5f9;
  border: 1px solid #e2e8f0;
  font-family: inherit;
  font-size: 11px;
  color: #64748b;
}

.composer-item {
  margin-bottom: 10px;
}

.composer-item :deep(.el-form-item__label) {
  padding-bottom: 4px;
  font-size: 12px;
  color: #64748b;
}

.composer-item :deep(.el-textarea__inner) {
  background: #f8fafc;
  border-radius: 12px;
  padding: 10px 14px;
  font-size: 14.5px;
  line-height: 1.6;
}

.composer-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.composer-secondary {
  display: flex;
  gap: 8px;
}

/* Citation Source Dialog */
.source-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
}

.source-head h3 {
  margin: 0 0 4px;
  font-size: 16px;
  color: #0f172a;
}

.source-head p {
  margin: 0;
}

.source-chunk {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  margin: 0;
  padding: 16px 18px;
  border-radius: 12px;
  background: #f8fafc;
  border: 1px solid #e2e8f0;
  border-left: 4px solid #0d746b;
  color: #1e293b;
  font-size: 13.5px;
  line-height: 1.75;
  max-height: 52vh;
  overflow-y: auto;
}

.source-footer {
  margin-top: 16px;
  display: flex;
  justify-content: flex-end;
}

@keyframes pulseGlow {
  0%, 100% { opacity: 1; transform: scale(1); }
  50% { opacity: 0.45; transform: scale(0.92); }
}

@keyframes shimmer {
  0% { background-position: 200% 0; }
  100% { background-position: -200% 0; }
}

@media (max-width: 720px) {
  .user-bubble { max-width: 90%; }
  .shortcut-hint { display: none; }
}
</style>
