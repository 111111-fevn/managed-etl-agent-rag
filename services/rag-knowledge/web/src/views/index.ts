import { markRaw, type Component } from 'vue'
import WorkspaceView from './WorkspaceView.vue'
import DepartmentsView from './DepartmentsView.vue'
import RolesView from './RolesView.vue'
import UsersView from './UsersView.vue'
import ModelsView from './ModelsView.vue'
import KnowledgeView from './KnowledgeView.vue'
import ChatView from './ChatView.vue'
import AuditView from './AuditView.vue'
import AnalyticsView from './AnalyticsView.vue'
import FAQView from './FAQView.vue'
import FaqCandidatesView from './FaqCandidatesView.vue'
import KnowledgeGapsView from './KnowledgeGapsView.vue'

export type WorkspaceGroup = '探索与对话' | '知识与问答资产' | '运营与审计' | '组织与底座'

export interface WorkspaceEntry {
  id: string
  label: string
  icon: string
  group: WorkspaceGroup
  description: string
  permission?: string
  any_permissions?: string[]
  component: Component
}

export const workspaceGroups: WorkspaceGroup[] = [
  '探索与对话',
  '知识与问答资产',
  '运营与审计',
  '组织与底座',
]

// Visibility uses the same operation names as APIs; backend still enforces all endpoints.
export const workspaceEntries: WorkspaceEntry[] = [
  {
    id: 'workspace',
    label: '工作台',
    icon: 'home',
    group: '探索与对话',
    description: '查看当前授权身份概览，快速进入已开放的业务空间。',
    component: markRaw(WorkspaceView),
  },
  {
    id: 'chat',
    label: '知识问答',
    icon: 'message',
    group: '探索与对话',
    description: '基于授权知识库与标准 FAQ 发起多轮问答，定位原文证据片段。',
    permission: 'chat:use',
    component: markRaw(ChatView),
  },
  {
    id: 'knowledge',
    label: '知识维护',
    icon: 'book',
    group: '知识与问答资产',
    description: '多格式文档与目录导入、切片修订、索引代次切换及四维读取授权。',
    any_permissions: ['read', 'create', 'import', 'update', 'delete', 'acl', 'assign'].map(action => `knowledge:${action}`),
    component: markRaw(KnowledgeView),
  },
  {
    id: 'faq',
    label: 'FAQ维护',
    icon: 'faq',
    group: '知识与问答资产',
    description: '发布与修订标准问答对，独立配置读取权限与精确/语义直答缓存。',
    permission: 'faq:read',
    component: markRaw(FAQView),
  },
  {
    id: 'faq-candidates',
    label: 'FAQ 候选',
    icon: 'bulb',
    group: '知识与问答资产',
    description: '从运营范围内的历史提问聚类挖掘高频问题，人工审核沉淀标准答案。',
    permission: 'faq:read',
    component: markRaw(FaqCandidatesView),
  },
  {
    id: 'knowledge-gaps',
    label: '知识缺口',
    icon: 'target',
    group: '知识与问答资产',
    description: '追踪依据不足的业务提问，指派补文任务并按原规则自动检索复验。',
    permission: 'gap:read',
    component: markRaw(KnowledgeGapsView),
  },
  {
    id: 'analytics',
    label: '运营看板',
    icon: 'chart',
    group: '运营与审计',
    description: '观测授权范围内的访问趋势、FAQ 直答命中率、响应延时与模型用量。',
    permission: 'analytics:read',
    component: markRaw(AnalyticsView),
  },
  {
    id: 'audit',
    label: '问答审计',
    icon: 'shield',
    group: '运营与审计',
    description: '核查运营范围内的提问记录、检索路径、授权版本与可读证据链。',
    permission: 'audit:read',
    component: markRaw(AuditView),
  },
  {
    id: 'departments',
    label: '部门管理',
    icon: 'sitemap',
    group: '组织与底座',
    description: '维护组织架构与直属部门树，支撑直属部门维度的精确内容授权。',
    permission: 'department:read',
    component: markRaw(DepartmentsView),
  },
  {
    id: 'users',
    label: '用户管理',
    icon: 'users',
    group: '组织与底座',
    description: '管理平台成员账号、直属部门归属、多角色分配与即时启停状态。',
    permission: 'user:read',
    component: markRaw(UsersView),
  },
  {
    id: 'roles',
    label: '角色与能力',
    icon: 'key',
    group: '组织与底座',
    description: '定义角色与细粒度资源操作能力，实现管理能力与正文读取权解耦。',
    permission: 'role:read',
    component: markRaw(RolesView),
  },
  {
    id: 'models',
    label: '模型设置',
    icon: 'cpu',
    group: '组织与底座',
    description: '配置并验证 Embedding 与 Chat 服务连接、超时策略及有效版本记录。',
    permission: 'settings:read',
    component: markRaw(ModelsView),
  },
]
