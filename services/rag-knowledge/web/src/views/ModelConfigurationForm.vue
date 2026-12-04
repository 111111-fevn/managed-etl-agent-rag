<script setup lang="ts">
import AppIcon from '../components/AppIcon.vue'

interface Configuration {
  base_url: string; model: string; dimension?: number | null; timeout: number
  sources: Record<string, 'env' | 'db' | 'default'>
  has_api_key: boolean; provider: string; retention: string; outbound_content: string
}
interface Form { base_url: string; model: string; dimension: number | null; timeout: number; operation: string; secret: string }

const props = defineProps<{
  kind: 'embedding' | 'chat'
  title: string
  configuration: Configuration
  form: Form
  busy: boolean
  editable: boolean
  testable: boolean
  result: string
}>()

defineEmits<{ test: [] }>()

const sourceNames = { env: '环境变量锁定', db: '数据库', default: '默认值' }
const locked = (field: string) => props.configuration.sources[field] === 'env'
const source = (field: string) => sourceNames[props.configuration.sources[field]]
</script>

<template>
  <el-card shadow="never" class="model-card">
    <template #header>
      <div class="provider-head">
        <div class="provider-title">
          <span class="provider-icon"><AppIcon :name="kind === 'embedding' ? 'cpu' : 'sparkles'" :size="17" /></span>
          <span>{{ title }}</span>
        </div>
        <el-tag size="small" :type="configuration.has_api_key ? 'success' : 'info'" effect="plain">
          {{ configuration.has_api_key ? '密钥已就绪' : '未配置密钥' }}
        </el-tag>
      </div>
    </template>

    <el-form label-position="top" :disabled="busy || !editable">
      <el-form-item :label="`服务地址 · ${source('base_url')}`">
        <el-input v-model="form.base_url" :aria-label="`${title} 地址`" :disabled="locked('base_url')" placeholder="https://provider.example/v1" />
      </el-form-item>
      <el-form-item :label="`模型名称 · ${source('model')}`">
        <el-input v-model="form.model" :aria-label="`${title} 模型`" :disabled="locked('model')" />
      </el-form-item>
      <el-form-item v-if="kind === 'embedding'" :label="`向量维度 · ${source('dimension')}`">
        <el-input-number v-model="form.dimension" aria-label="Embedding 维度" :disabled="locked('dimension')" :min="1" :max="65536" :controls="false" />
      </el-form-item>
      <el-form-item :label="`请求超时（秒） · ${source('timeout')}`">
        <el-input-number v-model="form.timeout" :aria-label="`${title} 超时（秒）`" :disabled="locked('timeout')" :min="0.01" :step="1" :controls="false" />
      </el-form-item>
      <el-form-item :label="`API 密钥 · ${configuration.has_api_key ? '已设置' : '未设置'} · ${source('api_key')}`">
        <el-select v-model="form.operation" :aria-label="`${title} 密钥操作`" :disabled="locked('api_key')" style="width: 100%">
          <el-option label="保留现有密钥" value="keep" />
          <el-option label="替换密钥" value="replace" />
          <el-option label="清空密钥" value="clear" />
        </el-select>
        <el-input v-if="form.operation === 'replace'" v-model="form.secret" :aria-label="`${title} 新密钥`" type="password" autocomplete="new-password" placeholder="输入新密钥，保存后不再显示" class="new-secret" />
      </el-form-item>
    </el-form>

    <div class="model-disclosure">
      <p><strong>请求出口：</strong>{{ configuration.provider }}</p>
      <p><strong>发送内容：</strong>{{ configuration.outbound_content }}</p>
      <p><strong>服务商保留策略：</strong><span>{{ configuration.retention }}</span></p>
    </div>

    <p class="muted test-hint">验证使用已保存配置，向服务发送固定连接验证短句。每次点击发起一次真实调用。</p>
    <el-button v-if="testable" type="primary" plain :loading="busy" @click="$emit('test')">验证 {{ title }} 连接</el-button>
    <p v-if="result" role="status" class="model-result">{{ result }}</p>
  </el-card>
</template>

<style scoped>
.model-card {
  height: 100%;
}

.provider-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.provider-title {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 16px;
  font-weight: 700;
}

.provider-icon {
  display: grid;
  place-items: center;
  width: 30px;
  height: 30px;
  border-radius: 9px;
  background: #ecfdf8;
  color: #0d746b;
}

.model-card :deep(.el-input-number) {
  width: 100%;
}

.model-disclosure {
  background: #f8fafc;
  border: 1px solid #e8eef5;
  border-radius: 12px;
  padding: 12px 16px;
  overflow-wrap: anywhere;
}

.model-disclosure p {
  margin: 6px 0;
  line-height: 1.65;
  font-size: 13.5px;
  color: #334155;
}

.new-secret {
  margin-top: 10px;
}

.test-hint {
  margin: 14px 0 10px;
  font-size: 13px;
}

.model-result {
  margin: 12px 0 0;
  padding: 10px 14px;
  border-radius: 10px;
  background: #ecfdf5;
  border: 1px solid #a7f3d0;
  color: #065f46;
  font-size: 13.5px;
  line-height: 1.65;
}
</style>
