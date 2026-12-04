<script setup lang="ts">
import { nextTick, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox, ElTree } from 'element-plus'
import AppIcon from '../components/AppIcon.vue'
import { api, ApiError, type Identity } from '../api'

interface Role { id: string; name: string; permissions: string[]; revision: number }
interface Capability { id: string; label: string; children?: Capability[] }

const props = defineProps<{ user: Identity }>()
const emit = defineEmits<{ 'identity-changed': [] }>()
const can = (action: string) => props.user.permissions.includes(`role:${action}`)
const rows = ref<Role[]>([])
const total = ref(0)
const page = ref(1)
const query = ref('')
const loading = ref(false)
const saving = ref(false)
const dialog = ref(false)
const editing = ref<Role | null>(null)
const name = ref('')
const capabilities = ref<Capability[]>([])
const tree = ref<InstanceType<typeof ElTree>>()

async function load() {
  loading.value = true
  try {
    const result = await api<{ items: Role[]; total: number }>(`/roles?page=${page.value}&q=${encodeURIComponent(query.value)}`)
    rows.value = result.items
    total.value = result.total
  } catch (error) { ElMessage.error((error as Error).message) }
  finally { loading.value = false }
}

async function open(row: Role | null = null) {
  editing.value = row
  name.value = row?.name ?? ''
  dialog.value = true
  await nextTick()
  tree.value?.setCheckedKeys(row?.permissions ?? [])
}

async function save() {
  saving.value = true
  try {
    const row = editing.value
    await api(`/roles${row ? `/${row.id}` : ''}`, {
      method: row ? 'PUT' : 'POST',
      body: JSON.stringify({ name: name.value, permissions: tree.value?.getCheckedKeys(true), ...(row ? { revision: row.revision } : {}) }),
    })
    dialog.value = false; ElMessage.success('角色已保存'); await load(); emit('identity-changed')
  } catch (error) { ElMessage.error((error as Error).message); if (error instanceof ApiError && error.status === 409) { dialog.value = false; await load() } }
  finally { saving.value = false }
}

async function remove(row: Role) {
  try { await ElMessageBox.confirm(`确认删除角色“${row.name}”？正在使用的角色需先解除用户分配。`, '删除角色', { type: 'warning' }) }
  catch { return }
  try { await api(`/roles/${row.id}?revision=${row.revision}`, { method: 'DELETE' }); ElMessage.success('角色已删除'); await load(); emit('identity-changed') }
  catch (error) { ElMessage.error((error as Error).message); if (error instanceof ApiError && error.status === 409) await load() }
}

onMounted(async () => {
  await load()
  try { capabilities.value = (await api<{ items: Capability[] }>('/capabilities')).items }
  catch (error) { ElMessage.error((error as Error).message) }
})
</script>

<template>
  <section class="organization-view">
    <div class="organization-toolbar">
      <div>
        <p class="eyebrow"><AppIcon name="key" :size="13" /> ROLES &amp; CAPABILITIES</p>
        <h2>角色与操作能力</h2>
        <p class="muted">角色能力控制入口和治理操作；知识单元与 FAQ 正文可见范围仍由内容授权决定。</p>
      </div>
      <el-button v-if="can('create')" type="primary" @click="open()">
        <AppIcon name="plus" :size="15" style="margin-right: 5px" />新增角色
      </el-button>
    </div>

    <div class="surface-card">
      <div class="role-filter">
        <el-form inline @submit.prevent="page = 1; load()">
          <el-form-item><el-input v-model="query" clearable placeholder="搜索角色名称" style="width: 240px" /></el-form-item>
          <el-button type="primary" plain native-type="submit">查询</el-button>
        </el-form>
      </div>

      <el-table v-loading="loading" :data="rows" border empty-text="暂无匹配角色">
        <el-table-column prop="name" label="角色名称" min-width="160" />
        <el-table-column label="操作能力" min-width="340">
          <template #default="{ row }">
            <div class="permissions">
              <el-tag v-for="permission in row.permissions" :key="permission" size="small" effect="plain">{{ permission }}</el-tag>
              <span v-if="!row.permissions.length" class="muted">未授予操作能力</span>
            </div>
          </template>
        </el-table-column>
        <el-table-column v-if="can('update') || can('delete')" label="操作" width="150">
          <template #default="{ row }">
            <div class="table-actions">
              <el-button v-if="can('update')" link type="primary" @click="open(row)">编辑</el-button>
              <el-button v-if="can('delete')" link type="danger" @click="remove(row)">删除</el-button>
            </div>
          </template>
        </el-table-column>
      </el-table>

      <el-pagination v-model:current-page="page" :page-size="20" :total="total" layout="prev, pager, next, total" @current-change="load" />
    </div>

    <el-dialog v-model="dialog" :title="editing ? '编辑角色' : '新增角色'" width="min(620px, 94vw)">
      <el-form label-position="top" @submit.prevent="save">
        <el-form-item label="角色名称" required><el-input v-model="name" maxlength="100" /></el-form-item>
        <el-form-item label="操作能力">
          <div class="tree-box">
            <el-tree ref="tree" :data="capabilities" show-checkbox node-key="id" default-expand-all />
          </div>
        </el-form-item>
        <el-button type="primary" native-type="submit" :loading="saving" :disabled="!name.trim()">保存</el-button>
      </el-form>
    </el-dialog>
  </section>
</template>

<style scoped>
.role-filter {
  margin-bottom: 16px;
}

.role-filter :deep(.el-form-item) {
  margin-bottom: 0;
  margin-right: 10px;
}

.tree-box {
  width: 100%;
  max-height: 45vh;
  overflow: auto;
  padding: 10px 12px;
  border-radius: 10px;
  border: 1px solid #e2e8f0;
  background: #f8fafc;
}

.tree-box :deep(.el-tree) {
  background: transparent;
}
</style>
