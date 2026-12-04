<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import AppIcon from './components/AppIcon.vue'
import { recordWorkspaceVisit } from './visits'
import { api, hasToken, setToken, setUnauthorizedHandler, setForbiddenHandler, type Identity, type LoginResult } from './api'
import { workspaceEntries, workspaceGroups } from './views'

const user = ref<Identity | null>(null)
const username = ref('')
const password = ref('')
const busy = ref(false)
const initializing = ref(true)
const loginError = ref('')
const selected = ref('workspace')
const showIdentity = ref(false)
const mobileNavOpen = ref(false)

watch(() => user.value?.id, id => {
  if (id && user.value?.permissions.includes('chat:use')) {
    void recordWorkspaceVisit(id).catch(() => ElMessage.warning('访问记录未确认，将在下次进入工作台补报'))
  }
})

const entries = computed(() => workspaceEntries.filter(entry => entry.any_permissions
  ? entry.any_permissions.some(permission => user.value?.permissions.includes(permission))
  : !entry.permission || user.value?.permissions.includes(entry.permission)))

const groupedEntries = computed(() => workspaceGroups
  .map(group => ({
    group,
    items: entries.value.filter(entry => entry.group === group),
  }))
  .filter(section => section.items.length > 0))

const current = computed(() => entries.value.find(entry => entry.id === selected.value) ?? entries.value[0])
const userInitial = computed(() => (user.value?.display_name || user.value?.username || '知').trim().charAt(0).toUpperCase())

setUnauthorizedHandler(() => { user.value = null; showIdentity.value = false; mobileNavOpen.value = false })
setForbiddenHandler(() => { void refreshIdentity() })
const onFocus = () => { if (hasToken()) void refreshIdentity() }

function selectEntry(id: string) {
  selected.value = id
  mobileNavOpen.value = false
}

async function login() {
  if (!username.value || !password.value) {
    loginError.value = '请输入账号和密码'
    return
  }
  busy.value = true
  loginError.value = ''
  try {
    const result = await api<LoginResult>('/auth/login', {
      method: 'POST',
      body: JSON.stringify({ username: username.value, password: password.value }),
    })
    setToken(result.access_token)
    user.value = result.user
    password.value = ''
  } catch (error) {
    loginError.value = error instanceof Error ? error.message : '登录失败'
  } finally {
    busy.value = false
  }
}

async function refreshIdentity(show = false) {
  if (!hasToken()) return
  try {
    user.value = await api<Identity>('/auth/me')
    if (show) showIdentity.value = true
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '获取身份失败')
  }
}

async function logout() {
  busy.value = true
  try {
    await api<void>('/auth/logout', { method: 'POST' })
    setToken(null)
    user.value = null
    showIdentity.value = false
    mobileNavOpen.value = false
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '退出失败，请重试')
  } finally {
    busy.value = false
  }
}

onMounted(async () => {
  window.addEventListener('focus', onFocus)
  if (hasToken()) {
    try { user.value = await api<Identity>('/auth/me') }
    catch (error) { ElMessage.error(error instanceof Error ? error.message : '恢复登录失败') }
  }
  initializing.value = false
})
onUnmounted(() => window.removeEventListener('focus', onFocus))
</script>

<template>
  <div v-if="initializing" class="loading" role="status">
    <span class="boot-mark"><AppIcon name="sparkles" :size="22" /></span>
    <span>正在恢复登录状态…</span>
  </div>

  <main v-else-if="!user" class="login-page">
    <div class="login-shell">
      <section class="login-intro">
        <p class="eyebrow"><AppIcon name="sparkles" :size="13" /> AI KNOWLEDGE WORKSPACE</p>
        <h1>让每一份知识，<br />成为可溯源的工作依据。</h1>
        <p class="login-lead">融合混合检索、精细化读取授权与知识闭环治理的现代智能知识库工作台。</p>

        <div class="login-highlights">
          <div class="highlight-item">
            <span class="highlight-icon"><AppIcon name="lock" :size="18" /></span>
            <div>
              <strong>授权前置与默认拒绝</strong>
              <p>四维读取边界实时核验，管理权限与正文读取严格解耦。</p>
            </div>
          </div>
          <div class="highlight-item">
            <span class="highlight-icon"><AppIcon name="message" :size="18" /></span>
            <div>
              <strong>可溯源 AI 问答与直答</strong>
              <p>支持 FAQ 精确/语义直答与混合检索流式生成，逐条定位原文切片。</p>
            </div>
          </div>
          <div class="highlight-item">
            <span class="highlight-icon"><AppIcon name="bulb" :size="18" /></span>
            <div>
              <strong>候选挖掘与缺口复验闭环</strong>
              <p>自动聚类高频提问、追踪知识缺口并按原充分性策略检索复验。</p>
            </div>
          </div>
        </div>
      </section>

      <el-card class="login-card" shadow="never">
        <div class="login-card-head">
          <span class="brand-glyph"><AppIcon name="sparkles" :size="20" /></span>
          <div>
            <h2>登录知识库管理平台</h2>
            <p class="muted">使用管理员为您分配的工作台账号</p>
          </div>
        </div>

        <el-form label-position="top" @submit.prevent="login">
          <el-form-item label="账号">
            <el-input v-model="username" size="large" autocomplete="username" placeholder="请输入账号" maxlength="100" />
          </el-form-item>
          <el-form-item label="密码">
            <el-input v-model="password" size="large" type="password" autocomplete="current-password" show-password placeholder="请输入密码" />
          </el-form-item>
          <el-alert v-if="loginError" :title="loginError" type="error" :closable="false" show-icon class="login-error" />
          <el-button type="primary" size="large" native-type="submit" :loading="busy" class="login-button">登录</el-button>
        </el-form>
      </el-card>
    </div>
  </main>

  <el-container v-else class="workspace">
    <div v-if="mobileNavOpen" class="mobile-backdrop" @click="mobileNavOpen = false" />
    <el-aside width="244px" class="sidebar" :class="{ 'sidebar--open': mobileNavOpen }">
      <div class="brand" @click="selectEntry('workspace')">
        <span class="brand-glyph"><AppIcon name="sparkles" :size="18" /></span>
        <div class="brand-text">
          <span class="brand-title">知 · 工作空间</span>
          <span class="brand-sub">AI Knowledge Hub</span>
        </div>
      </div>

      <div class="sidebar-scroll">
        <el-menu :default-active="current?.id" class="nav-menu" @select="selectEntry">
          <el-menu-item-group v-for="section in groupedEntries" :key="section.group" :title="section.group">
            <el-menu-item v-for="entry in section.items" :key="entry.id" :index="entry.id">
              <AppIcon :name="entry.icon" :size="17" class="nav-icon" />
              <span>{{ entry.label }}</span>
            </el-menu-item>
          </el-menu-item-group>
        </el-menu>
      </div>

      <div class="sidebar-footer">
        <button type="button" class="identity-pill" @click="refreshIdentity(true)" aria-label="查看当前身份详情">
          <span class="avatar-badge">{{ userInitial }}</span>
          <span class="identity-meta">
            <strong>{{ user.display_name }}</strong>
            <small>@{{ user.username }}</small>
          </span>
        </button>
      </div>
    </el-aside>

    <el-container class="main-column">
      <el-header class="topbar">
        <div class="topbar-left">
          <button type="button" class="mobile-menu-btn" aria-label="展开导航菜单" @click="mobileNavOpen = !mobileNavOpen">
            <AppIcon name="menu" :size="18" />
          </button>
          <span class="crumb-group">{{ current?.group }}</span>
          <span class="crumb-sep">/</span>
          <span class="crumb-current">{{ current?.label }}</span>
        </div>
        <div class="account-actions">
          <el-button text class="identity-btn" @click="refreshIdentity(true)">
            <span class="avatar-dot">{{ userInitial }}</span>
            {{ user.display_name }} · 当前身份
          </el-button>
          <el-button size="default" :loading="busy" @click="logout">退出登录</el-button>
        </div>
      </el-header>

      <el-main class="content" :class="{ 'content--chat': current?.id === 'chat' }">
        <component
          :is="current?.component"
          :user="user"
          :entries="entries"
          @identity-changed="refreshIdentity()"
          @navigate="selectEntry"
        />
      </el-main>
    </el-container>
  </el-container>

  <el-dialog v-model="showIdentity" title="当前身份" width="min(640px, 92vw)">
    <template v-if="user">
      <el-descriptions :column="1" border>
        <el-descriptions-item label="账号">{{ user.username }}</el-descriptions-item>
        <el-descriptions-item label="姓名">{{ user.display_name }}</el-descriptions-item>
        <el-descriptions-item label="直属部门">{{ user.department_id || '未分配' }}</el-descriptions-item>
        <el-descriptions-item label="授权版本">{{ user.authz_revision }}</el-descriptions-item>
      </el-descriptions>
      <p class="capability-title">当前操作能力（{{ user.permissions.length }} 项）</p>
      <div class="permissions">
        <el-tag v-for="permission in user.permissions" :key="permission" size="small" effect="plain">{{ permission }}</el-tag>
        <span v-if="!user.permissions.length" class="muted">暂无额外管理操作能力</span>
      </div>
    </template>
  </el-dialog>
</template>

<style scoped>
.boot-mark {
  display: grid;
  place-items: center;
  width: 44px;
  height: 44px;
  border-radius: 14px;
  background: linear-gradient(135deg, #0d746b, #14968b);
  color: #fff;
  box-shadow: 0 8px 24px rgba(13, 116, 107, 0.24);
}

/* Login Page */
.login-page {
  min-height: 100vh;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 40px 28px;
  background:
    radial-gradient(720px circle at 12% 18%, rgba(13, 148, 136, 0.12), transparent 60%),
    radial-gradient(640px circle at 88% 82%, rgba(79, 70, 229, 0.08), transparent 60%),
    linear-gradient(180deg, #f8fafc 0%, #f1f5f9 100%);
}

.login-shell {
  display: grid;
  grid-template-columns: minmax(0, 1.15fr) 420px;
  gap: clamp(36px, 6vw, 88px);
  align-items: center;
  max-width: 1120px;
  width: 100%;
}

.login-intro h1 {
  font-size: clamp(32px, 3.6vw, 48px);
  line-height: 1.24;
  letter-spacing: -0.03em;
  margin: 14px 0 16px;
  color: #0f172a;
}

.login-lead {
  margin: 0 0 30px;
  font-size: 16px;
  color: #475569;
  line-height: 1.7;
  max-width: 520px;
}

.login-highlights {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.highlight-item {
  display: flex;
  align-items: flex-start;
  gap: 14px;
  padding: 14px 16px;
  border-radius: 14px;
  background: rgba(255, 255, 255, 0.68);
  border: 1px solid rgba(226, 232, 240, 0.85);
  backdrop-filter: blur(8px);
}

.highlight-icon {
  display: grid;
  place-items: center;
  width: 36px;
  height: 36px;
  border-radius: 10px;
  background: #ecfdf8;
  color: #0d746b;
  flex-shrink: 0;
}

.highlight-item strong {
  display: block;
  font-size: 14px;
  font-weight: 650;
  color: #0f172a;
  margin-bottom: 2px;
}

.highlight-item p {
  margin: 0;
  font-size: 13px;
  color: #64748b;
  line-height: 1.55;
}

.login-card {
  border-radius: 22px;
  padding: 14px 12px 10px;
  background: rgba(255, 255, 255, 0.94);
  backdrop-filter: blur(16px);
  border: 1px solid rgba(226, 232, 240, 0.95);
  box-shadow: 0 20px 50px rgba(15, 23, 42, 0.08) !important;
}

.login-card-head {
  display: flex;
  align-items: center;
  gap: 14px;
  margin-bottom: 24px;
}

.login-card-head h2 {
  margin: 0 0 2px;
  font-size: 20px;
  font-weight: 700;
  color: #0f172a;
}

.login-card-head p {
  margin: 0;
  font-size: 13px;
}

.login-button {
  width: 100%;
  margin-top: 10px;
  height: 44px;
  font-size: 15px;
  font-weight: 600;
}

.login-error {
  margin-bottom: 12px;
}

/* Workspace Shell */
.workspace {
  min-height: 100vh;
  align-items: stretch;
}

.sidebar {
  position: sticky;
  top: 0;
  height: 100vh;
  display: flex;
  flex-direction: column;
  background: #fbfcfd;
  border-right: 1px solid #e6ecf2;
  z-index: 30;
  flex-shrink: 0;
}

.brand {
  display: flex;
  align-items: center;
  gap: 11px;
  padding: 20px 18px 16px;
  cursor: pointer;
  user-select: none;
}

.brand-glyph {
  display: grid;
  place-items: center;
  width: 34px;
  height: 34px;
  border-radius: 10px;
  background: linear-gradient(135deg, #0d746b 0%, #14968b 100%);
  color: #fff;
  box-shadow: 0 4px 12px rgba(13, 116, 107, 0.24);
  flex-shrink: 0;
}

.brand-text {
  display: flex;
  flex-direction: column;
  line-height: 1.2;
}

.brand-title {
  font-size: 16px;
  font-weight: 700;
  color: #0f172a;
  letter-spacing: -0.01em;
}

.brand-sub {
  font-size: 11px;
  color: #64748b;
  font-weight: 500;
}

.sidebar-scroll {
  flex: 1;
  overflow-y: auto;
  padding: 4px 10px 12px;
}

.nav-menu {
  border-right: 0;
  background: transparent;
}

.nav-menu :deep(.el-menu-item-group__title) {
  padding: 14px 12px 6px;
  font-size: 11px;
  font-weight: 650;
  letter-spacing: 0.06em;
  color: #94a3b8;
  text-transform: uppercase;
}

.nav-menu :deep(.el-menu-item) {
  height: 39px;
  line-height: 39px;
  margin: 2px 0;
  padding: 0 12px !important;
  border-radius: 10px;
  color: #334155;
  font-size: 13.5px;
  font-weight: 500;
  display: flex;
  align-items: center;
  gap: 10px;
  transition: background-color 0.16s ease, color 0.16s ease;
}

.nav-menu :deep(.el-menu-item:hover) {
  background: #f1f5f9;
  color: #0f172a;
}

.nav-menu :deep(.el-menu-item.is-active) {
  background: linear-gradient(90deg, rgba(13, 116, 107, 0.12), rgba(13, 116, 107, 0.05));
  color: #0d746b;
  font-weight: 650;
  box-shadow: inset 0 0 0 1px rgba(13, 116, 107, 0.15);
}

.nav-icon {
  opacity: 0.85;
}

.sidebar-footer {
  padding: 12px;
  border-top: 1px solid #edf2f7;
}

.identity-pill {
  width: 100%;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 10px;
  border-radius: 12px;
  border: 1px solid transparent;
  background: transparent;
  cursor: pointer;
  text-align: left;
  transition: background-color 0.15s ease, border-color 0.15s ease;
}

.identity-pill:hover {
  background: #f1f5f9;
  border-color: #e2e8f0;
}

.avatar-badge {
  display: grid;
  place-items: center;
  width: 32px;
  height: 32px;
  border-radius: 999px;
  background: linear-gradient(135deg, #0d746b, #2563eb);
  color: #fff;
  font-size: 13px;
  font-weight: 700;
  flex-shrink: 0;
}

.identity-meta {
  display: flex;
  flex-direction: column;
  min-width: 0;
  line-height: 1.25;
}

.identity-meta strong {
  font-size: 13px;
  font-weight: 600;
  color: #0f172a;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.identity-meta small {
  font-size: 11.5px;
  color: #64748b;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* Main Column & Sticky Topbar */
.main-column {
  min-width: 0;
  display: flex;
  flex-direction: column;
}

.topbar {
  position: sticky;
  top: 0;
  z-index: 20;
  display: flex;
  align-items: center;
  justify-content: space-between;
  height: 60px;
  padding: 0 28px;
  background: rgba(247, 249, 252, 0.84);
  backdrop-filter: blur(12px);
  border-bottom: 1px solid rgba(226, 232, 240, 0.85);
}

.topbar-left {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.mobile-menu-btn {
  display: none;
  place-items: center;
  width: 34px;
  height: 34px;
  border-radius: 9px;
  border: 1px solid #e2e8f0;
  background: #fff;
  color: #334155;
  cursor: pointer;
}

.crumb-group {
  font-size: 13px;
  color: #64748b;
}

.crumb-sep {
  color: #cbd5e1;
  font-size: 13px;
}

.crumb-current {
  font-size: 14px;
  font-weight: 650;
  color: #0f172a;
}

.account-actions {
  display: flex;
  gap: 8px;
  align-items: center;
}

.identity-btn {
  font-weight: 500;
  color: #334155;
}

.avatar-dot {
  display: inline-grid;
  place-items: center;
  width: 22px;
  height: 22px;
  margin-right: 6px;
  border-radius: 999px;
  background: #ecfdf8;
  border: 1px solid rgba(13, 116, 107, 0.25);
  color: #0d746b;
  font-size: 11px;
  font-weight: 700;
}

.content {
  padding: 28px 32px 44px;
  max-width: 1440px;
  width: 100%;
  margin: 0 auto;
}

.content--chat {
  padding-top: 20px;
  padding-bottom: 24px;
}

.capability-title {
  margin: 18px 0 10px;
  font-size: 13px;
  font-weight: 600;
  color: #334155;
}

.mobile-backdrop {
  display: none;
}

@media (max-width: 920px) {
  .login-shell {
    grid-template-columns: 1fr;
    max-width: 460px;
    gap: 28px;
  }

  .login-highlights {
    display: none;
  }

  .mobile-menu-btn {
    display: inline-grid;
  }

  .crumb-group,
  .crumb-sep {
    display: none;
  }

  .sidebar {
    position: fixed;
    left: 0;
    top: 0;
    bottom: 0;
    transform: translateX(-100%);
    transition: transform 0.22s cubic-bezier(0.16, 1, 0.3, 1);
    box-shadow: 0 20px 50px rgba(15, 23, 42, 0.16);
  }

  .sidebar--open {
    transform: translateX(0);
  }

  .mobile-backdrop {
    display: block;
    position: fixed;
    inset: 0;
    background: rgba(15, 23, 42, 0.32);
    backdrop-filter: blur(2px);
    z-index: 25;
  }

  .topbar {
    padding: 0 16px;
  }

  .content {
    padding: 20px 16px 32px;
  }
}
</style>
