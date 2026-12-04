<script setup lang="ts">
import { computed } from 'vue'
import AppIcon from '../components/AppIcon.vue'
import type { Identity } from '../api'
import { workspaceGroups, type WorkspaceEntry } from './index'

const props = defineProps<{
  user: Identity
  entries?: WorkspaceEntry[]
}>()

const emit = defineEmits<{
  navigate: [id: string]
}>()

const canChat = computed(() => props.user.permissions.includes('chat:use'))

const featureSections = computed(() => {
  const list = (props.entries ?? []).filter(entry => entry.id !== 'workspace')
  return workspaceGroups
    .map(group => ({
      group,
      items: list.filter(item => item.group === group),
    }))
    .filter(section => section.items.length > 0)
})
</script>

<template>
  <section class="workspace-home">
    <div class="hero-card">
      <div class="hero-main">
        <p class="eyebrow"><AppIcon name="sparkles" :size="13" /> AI KNOWLEDGE WORKSPACE</p>
        <h1>欢迎回来，{{ user.display_name }}</h1>
        <p class="intro">在这里发起可溯源知识问答、治理企业知识资产并跟进高频问题沉淀。</p>
        <div class="hero-badges">
          <span class="meta-pill">账号：{{ user.username }}</span>
          <span class="meta-pill">{{ user.department_id ? '已归属直属部门' : '未分配直属部门' }}</span>
          <span class="meta-pill">操作能力 {{ user.permissions.length }} 项</span>
          <span class="meta-pill">授权修订 v{{ user.authz_revision }}</span>
        </div>
      </div>

      <div v-if="canChat" class="hero-cta">
        <div class="cta-card" @click="emit('navigate', 'chat')">
          <div class="cta-icon"><AppIcon name="message" :size="22" /></div>
          <div class="cta-body">
            <strong>开始 AI 知识问答</strong>
            <p>基于您当前授权范围检索标准 FAQ 与知识切片</p>
          </div>
          <el-button type="primary" @click.stop="emit('navigate', 'chat')">
            进入问答 <AppIcon name="arrow-right" :size="15" style="margin-left: 6px" />
          </el-button>
        </div>
      </div>
    </div>

    <el-alert
      title="知识内容按四维读取权限（全局 / 直属部门 / 角色 / 个人）实时核验开放；拥有管理或审计能力不代表自动读取全部文档正文。"
      type="info"
      :closable="false"
      show-icon
    />

    <template v-if="featureSections.length">
      <div v-for="section in featureSections" :key="section.group" class="module-section">
        <h2 class="section-label">{{ section.group }}</h2>
        <div class="module-grid">
          <button
            v-for="item in section.items"
            :key="item.id"
            type="button"
            class="module-card"
            @click="emit('navigate', item.id)"
          >
            <div class="module-card-top">
              <span class="module-icon"><AppIcon :name="item.icon" :size="20" /></span>
              <span class="module-arrow"><AppIcon name="arrow-right" :size="16" /></span>
            </div>
            <h3>{{ item.label }}</h3>
            <p>{{ item.description }}</p>
          </button>
        </div>
      </div>
    </template>

    <div v-else class="surface-card">
      <el-empty description="当前账号暂未分配业务模块能力，请联系平台管理员授权角色。" />
    </div>
  </section>
</template>

<style scoped>
.workspace-home {
  display: flex;
  flex-direction: column;
  gap: 22px;
}

.hero-card {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 28px;
  flex-wrap: wrap;
  padding: 28px 32px;
  border-radius: 20px;
  background:
    radial-gradient(560px circle at 92% 12%, rgba(13, 148, 136, 0.11), transparent 65%),
    radial-gradient(420px circle at 15% 100%, rgba(79, 70, 229, 0.06), transparent 65%),
    #ffffff;
  border: 1px solid rgba(226, 232, 240, 0.95);
  box-shadow: var(--kp-shadow-sm);
}

.hero-main {
  flex: 1 1 420px;
}

.hero-main h1 {
  margin: 6px 0 8px;
  font-size: 28px;
  font-weight: 750;
  letter-spacing: -0.025em;
  color: #0f172a;
}

.hero-badges {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 16px;
}

.meta-pill {
  font-size: 12.5px;
  color: #475569;
  background: #f8fafc;
  border: 1px solid #e2e8f0;
  padding: 4px 11px;
  border-radius: 999px;
  font-weight: 500;
}

.hero-cta {
  flex: 0 1 380px;
}

.cta-card {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 12px;
  padding: 20px 22px;
  border-radius: 16px;
  background: linear-gradient(145deg, #f0fdfa 0%, #f8fafc 100%);
  border: 1px solid rgba(13, 116, 107, 0.2);
  cursor: pointer;
  transition: transform 0.18s ease, box-shadow 0.18s ease;
}

.cta-card:hover {
  transform: translateY(-2px);
  box-shadow: 0 12px 28px rgba(13, 116, 107, 0.1);
}

.cta-icon {
  display: grid;
  place-items: center;
  width: 40px;
  height: 40px;
  border-radius: 12px;
  background: #0d746b;
  color: #fff;
}

.cta-body strong {
  display: block;
  font-size: 15.5px;
  color: #0f172a;
  margin-bottom: 2px;
}

.cta-body p {
  margin: 0;
  font-size: 13px;
  color: #64748b;
}

.module-section {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.section-label {
  margin: 4px 0 0;
  font-size: 13px;
  font-weight: 650;
  letter-spacing: 0.04em;
  color: #64748b;
}

.module-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(260px, 1fr));
  gap: 14px;
}

.module-card {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  text-align: left;
  padding: 20px;
  border-radius: 16px;
  background: #ffffff;
  border: 1px solid rgba(226, 232, 240, 0.92);
  box-shadow: var(--kp-shadow-xs);
  cursor: pointer;
  transition: transform 0.18s ease, border-color 0.18s ease, box-shadow 0.18s ease;
}

.module-card:hover {
  transform: translateY(-2px);
  border-color: rgba(13, 116, 107, 0.35);
  box-shadow: var(--kp-shadow-md);
}

.module-card-top {
  width: 100%;
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 14px;
}

.module-icon {
  display: grid;
  place-items: center;
  width: 38px;
  height: 38px;
  border-radius: 11px;
  background: #f0fdfa;
  color: #0d746b;
  border: 1px solid rgba(13, 116, 107, 0.14);
}

.module-arrow {
  color: #94a3b8;
  transition: transform 0.18s ease, color 0.18s ease;
}

.module-card:hover .module-arrow {
  transform: translateX(3px);
  color: #0d746b;
}

.module-card h3 {
  margin: 0 0 6px;
  font-size: 15.5px;
  font-weight: 650;
  color: #0f172a;
}

.module-card p {
  margin: 0;
  font-size: 13px;
  color: #64748b;
  line-height: 1.6;
}
</style>
