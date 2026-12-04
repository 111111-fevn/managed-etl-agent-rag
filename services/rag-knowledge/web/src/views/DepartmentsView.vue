<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import AppIcon from '../components/AppIcon.vue'
import { api, ApiError, type Identity } from '../api'

interface Department { id: string; name: string; parent_id: string | null; revision: number; children: Department[] }
const props = defineProps<{ user: Identity }>()
const emit = defineEmits<{ 'identity-changed': [] }>()
const can = (action: string) => props.user.permissions.includes(`department:${action}`)
const rows = ref<Department[]>([])
const loading = ref(false)
const saving = ref(false)
const dialog = ref(false)
const editing = ref<Department | null>(null)
const form = ref({ name: '', parent_id: null as string | null })
const choices = computed(() => rows.value)
const treeProps = { label: 'name', children: 'children' }

async function load() {
  loading.value = true
  try { rows.value = (await api<{ items: Department[] }>('/departments?tree=true')).items }
  catch (error) { ElMessage.error((error as Error).message) }
  finally { loading.value = false }
}

function open(row: Department | null = null) {
  editing.value = row
  form.value = { name: row?.name ?? '', parent_id: row?.parent_id ?? null }
  dialog.value = true
}

async function save() {
  saving.value = true
  try {
    const row = editing.value
    await api(`/departments${row ? `/${row.id}` : ''}`, {
      method: row ? 'PUT' : 'POST',
      body: JSON.stringify({ ...form.value, ...(row ? { revision: row.revision } : {}) }),
    })
    dialog.value = false
    ElMessage.success('部门已保存')
    await load()
    emit('identity-changed')
  } catch (error) {
    ElMessage.error((error as Error).message)
    if (error instanceof ApiError && error.status === 409) { dialog.value = false; await load() }
  } finally { saving.value = false }
}

async function remove(row: Department) {
  try { await ElMessageBox.confirm(`确认删除部门“${row.name}”？请先移走直属成员和下级部门。`, '删除部门', { type: 'warning' }) }
  catch { return }
  try {
    await api(`/departments/${row.id}?revision=${row.revision}`, { method: 'DELETE' })
    ElMessage.success('部门已删除')
    await load()
    emit('identity-changed')
  } catch (error) { ElMessage.error((error as Error).message); if (error instanceof ApiError && error.status === 409) await load() }
}

onMounted(load)
</script>

<template>
  <section class="organization-view">
    <div class="organization-toolbar">
      <div>
        <p class="eyebrow"><AppIcon name="sitemap" :size="13" /> ORGANIZATION</p>
        <h2>部门管理</h2>
        <p class="muted">维护直属部门树，每位用户至多属于一个直属部门；部门共享仅精确匹配直属部门。</p>
      </div>
      <el-button v-if="can('create')" type="primary" @click="open()">
        <AppIcon name="plus" :size="15" style="margin-right: 5px" />新增部门
      </el-button>
    </div>

    <div class="surface-card">
      <el-table v-loading="loading" :data="rows" row-key="id" default-expand-all border empty-text="暂无部门，请新增根部门">
        <el-table-column prop="name" label="部门名称" min-width="260" />
        <el-table-column prop="revision" label="版本" width="95">
          <template #default="{ row }"><el-tag size="small" effect="plain">v{{ row.revision }}</el-tag></template>
        </el-table-column>
        <el-table-column v-if="can('update') || can('delete')" label="操作" width="180">
          <template #default="{ row }">
            <div class="table-actions">
              <el-button v-if="can('update')" link type="primary" @click="open(row)">编辑</el-button>
              <el-button v-if="can('delete')" link type="danger" @click="remove(row)">删除</el-button>
            </div>
          </template>
        </el-table-column>
      </el-table>
    </div>

    <el-dialog v-model="dialog" :title="editing ? '编辑部门' : '新增部门'" width="min(520px, 94vw)">
      <el-form label-position="top" @submit.prevent="save">
        <el-form-item label="部门名称" required><el-input v-model="form.name" maxlength="100" /></el-form-item>
        <el-form-item label="上级部门">
          <el-tree-select v-model="form.parent_id" :data="choices" :props="treeProps" node-key="id" check-strictly clearable placeholder="留空为根部门" style="width: 100%" />
        </el-form-item>
        <p class="muted">不能将部门移动到自身或下级部门；有成员或下级部门时不能删除。</p>
        <el-button type="primary" native-type="submit" :disabled="!form.name.trim()" :loading="saving">保存</el-button>
      </el-form>
    </el-dialog>
  </section>
</template>
