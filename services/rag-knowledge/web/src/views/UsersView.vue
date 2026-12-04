<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import AppIcon from '../components/AppIcon.vue'
import { api, ApiError, type Identity } from '../api'

interface User { id: string; username: string; display_name: string; department_id: string | null; role_ids: string[]; enabled: boolean; revision: number }
interface Option { id: string; name: string; children?: Option[] }

const props = defineProps<{ user: Identity }>()
const emit = defineEmits<{ 'identity-changed': [] }>()
const can = (action: string) => props.user.permissions.includes(`user:${action}`)
const rows = ref<User[]>([])
const total = ref(0)
const page = ref(1)
const query = ref('')
const loading = ref(false)
const saving = ref(false)
const dialog = ref(false)
const roleDialog = ref(false)
const editing = ref<User | null>(null)
const departments = ref<Option[]>([])
const roles = ref<Option[]>([])
const departmentNames = ref<Record<string, string>>({})
const roleNames = ref<Record<string, string>>({})
const selectedRoles = ref<string[]>([])
const form = ref({ username: '', display_name: '', password: '', department_id: null as string | null, enabled: true })

async function loadDepartmentOptions(q = '') {
  try {
    departments.value = (await api<{ departments: Option[] }>(`/directory?purpose=user_department&q=${encodeURIComponent(q)}`)).departments
    departmentNames.value = { ...departmentNames.value, ...Object.fromEntries(departments.value.map(o => [o.id, o.name])) }
  } catch (error) { ElMessage.error((error as Error).message) }
}

async function loadRoleOptions(q = '') {
  try {
    roles.value = (await api<{ roles: Option[] }>(`/directory?purpose=user_roles&q=${encodeURIComponent(q)}`)).roles
    roleNames.value = { ...roleNames.value, ...Object.fromEntries(roles.value.map(o => [o.id, o.name])) }
  } catch (error) { ElMessage.error((error as Error).message) }
}

async function load() {
  loading.value = true
  try {
    const result = await api<{ items: User[]; total: number }>(`/users?page=${page.value}&q=${encodeURIComponent(query.value)}`)
    rows.value = result.items
    total.value = result.total
  } catch (error) { ElMessage.error((error as Error).message) }
  finally { loading.value = false }
}

function open(row: User | null = null) {
  editing.value = row
  form.value = { username: row?.username ?? '', display_name: row?.display_name ?? '', password: '', department_id: row?.department_id ?? null, enabled: row?.enabled ?? true }
  dialog.value = true
}

function openRoles(row: User) { editing.value = row; selectedRoles.value = [...row.role_ids]; roleDialog.value = true }

async function save() {
  saving.value = true
  try {
    const row = editing.value
    const body = row ? {
      display_name: form.value.display_name,
      department_id: form.value.department_id,
      enabled: form.value.enabled,
      revision: row.revision,
      ...(form.value.password ? { password: form.value.password } : {}),
    } : form.value
    await api(`/users${row ? `/${row.id}` : ''}`, { method: row ? 'PUT' : 'POST', body: JSON.stringify(body) })
    dialog.value = false; ElMessage.success('用户已保存'); await load(); emit('identity-changed')
  } catch (error) { ElMessage.error((error as Error).message); if (error instanceof ApiError && error.status === 409) { dialog.value = false; await load() } }
  finally { saving.value = false }
}

async function saveRoles() {
  saving.value = true
  try {
    const row = editing.value!
    await api(`/users/${row.id}`, { method: 'PUT', body: JSON.stringify({ role_ids: selectedRoles.value, revision: row.revision }) })
    roleDialog.value = false; ElMessage.success('角色分配已保存'); await load(); emit('identity-changed')
  } catch (error) { ElMessage.error((error as Error).message); if (error instanceof ApiError && error.status === 409) { roleDialog.value = false; await load() } }
  finally { saving.value = false }
}

async function remove(row: User) {
  try { await ElMessageBox.confirm(`确认删除用户“${row.display_name}”？如需保留关联记录，可选择编辑并停用。`, '删除用户', { type: 'warning' }) }
  catch { return }
  try { await api(`/users/${row.id}?revision=${row.revision}`, { method: 'DELETE' }); ElMessage.success('用户已删除'); await load(); emit('identity-changed') }
  catch (error) { ElMessage.error((error as Error).message); if (error instanceof ApiError && error.status === 409) await load() }
}

onMounted(async () => {
  await load()
  try {
    if (can('create') || can('update')) await loadDepartmentOptions()
    if (can('assign')) await loadRoleOptions()
  } catch (error) { ElMessage.error((error as Error).message) }
})
</script>

<template>
  <section class="organization-view">
    <div class="organization-toolbar">
      <div>
        <p class="eyebrow"><AppIcon name="users" :size="13" /> MEMBERS &amp; ACCESS</p>
        <h2>用户管理</h2>
        <p class="muted">维护账号、直属部门与多角色。停用和授权变更对现有登录立即生效。</p>
      </div>
      <el-button v-if="can('create')" type="primary" @click="open()">
        <AppIcon name="plus" :size="15" style="margin-right: 5px" />新增用户
      </el-button>
    </div>

    <div class="surface-card">
      <div class="list-filter">
        <el-form inline @submit.prevent="page = 1; load()">
          <el-form-item><el-input v-model="query" clearable placeholder="搜索账号或姓名" style="width: 240px" /></el-form-item>
          <el-button type="primary" plain native-type="submit">查询</el-button>
        </el-form>
      </div>

      <el-table v-loading="loading" :data="rows" border empty-text="暂无匹配用户">
        <el-table-column prop="username" label="账号" min-width="150">
          <template #default="{ row }"><span class="mono-id">{{ row.username }}</span></template>
        </el-table-column>
        <el-table-column prop="display_name" label="姓名" min-width="140">
          <template #default="{ row }">
            <div class="user-cell">
              <span class="mini-avatar">{{ (row.display_name || row.username).charAt(0).toUpperCase() }}</span>
              <span>{{ row.display_name }}</span>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="直属部门" min-width="140">
          <template #default="{ row }">{{ row.department_id ? departmentNames[row.department_id] ?? '已分配部门' : '未分配' }}</template>
        </el-table-column>
        <el-table-column label="角色" min-width="200">
          <template #default="{ row }">
            <div class="permissions">
              <el-tag v-for="id in row.role_ids" :key="id" size="small" effect="plain">{{ roleNames[id] ?? '已分配角色' }}</el-tag>
              <span v-if="!row.role_ids.length" class="muted">未分配</span>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="90">
          <template #default="{ row }"><el-tag size="small" :type="row.enabled ? 'success' : 'info'">{{ row.enabled ? '启用' : '停用' }}</el-tag></template>
        </el-table-column>
        <el-table-column v-if="can('update') || can('assign') || can('delete')" label="操作" min-width="200">
          <template #default="{ row }">
            <div class="table-actions">
              <el-button v-if="can('update')" link type="primary" @click="open(row)">编辑</el-button>
              <el-button v-if="can('assign')" link type="primary" @click="openRoles(row)">分配角色</el-button>
              <el-button v-if="can('delete')" link type="danger" @click="remove(row)">删除</el-button>
            </div>
          </template>
        </el-table-column>
      </el-table>

      <el-pagination v-model:current-page="page" :page-size="20" :total="total" layout="prev, pager, next, total" @current-change="load" />
    </div>

    <el-dialog v-model="dialog" :title="editing ? '编辑用户' : '新增用户'" width="min(540px, 94vw)">
      <el-form label-position="top" @submit.prevent="save">
        <el-form-item label="账号" required><el-input v-model="form.username" :disabled="!!editing" maxlength="100" autocomplete="off" /></el-form-item>
        <el-form-item label="姓名" required><el-input v-model="form.display_name" maxlength="100" /></el-form-item>
        <el-form-item :label="editing ? '重设密码（留空保持）' : '初始密码（至少12位）'" :required="!editing">
          <el-input v-model="form.password" type="password" show-password autocomplete="new-password" />
        </el-form-item>
        <el-form-item label="直属部门">
          <el-select v-model="form.department_id" filterable remote :remote-method="loadDepartmentOptions" clearable placeholder="搜索直属部门" style="width: 100%">
            <el-option v-for="option in departments" :key="option.id" :value="option.id" :label="option.name" />
          </el-select>
        </el-form-item>
        <el-form-item label="启用账号"><el-switch v-model="form.enabled" /></el-form-item>
        <el-button type="primary" native-type="submit" :loading="saving" :disabled="!form.username.trim() || !form.display_name.trim() || (!editing && form.password.length < 12) || (!!form.password && form.password.length < 12)">保存</el-button>
      </el-form>
    </el-dialog>

    <el-dialog v-model="roleDialog" :title="`分配角色 · ${editing?.display_name ?? ''}`" width="min(540px, 94vw)">
      <el-select v-model="selectedRoles" multiple filterable remote :remote-method="loadRoleOptions" placeholder="搜索可分配角色，留空解除全部角色" style="width: 100%; margin: 12px 0 20px">
        <el-option v-for="role in roles" :key="role.id" :value="role.id" :label="role.name" />
      </el-select>
      <el-button type="primary" :loading="saving" @click="saveRoles">保存角色分配</el-button>
    </el-dialog>
  </section>
</template>

<style scoped>
.list-filter {
  margin-bottom: 16px;
}

.list-filter :deep(.el-form-item) {
  margin-bottom: 0;
  margin-right: 10px;
}

.user-cell {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.mini-avatar {
  display: inline-grid;
  place-items: center;
  width: 24px;
  height: 24px;
  border-radius: 999px;
  background: #ecfdf8;
  border: 1px solid rgba(13, 116, 107, 0.22);
  color: #0d746b;
  font-size: 11.5px;
  font-weight: 700;
  flex-shrink: 0;
}
</style>
