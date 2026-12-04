<script setup>
import { computed, ref, watch } from 'vue'
const props = defineProps({ api: Function, base: String, workflow: Object, canMake: Boolean })
const emit = defineEmits(['updated'])
const profiles = ref([])
const selectedProfile = ref('')
const busy = ref(false)
const error = ref('')
const humanAnswer = ref('')
const humanPlan = ref('')
watch(() => props.workflow, workflow => {
  const history = workflow?.repair_history || []
  humanPlan.value = JSON.stringify(history.at(-1)?.after || workflow?.plan || {}, null, 2)
  humanAnswer.value = ''
}, { immediate: true })
const labels = { blocked: '门禁未通过', repairing: '正在进行有限修复', repair_exhausted: '已达两次修复上限', human_required: '需要人工澄清', ready: '门禁通过', failed: '模型调用失败' }
const canRepair = computed(() => props.canMake && props.workflow?.status === 'blocked' && (props.workflow?.repair_count || 0) < 2)
watch(() => props.base, async () => {
  profiles.value = []; selectedProfile.value = ''; error.value = ''
  if (!props.base) return
  try { profiles.value = await props.api(props.base + '/studio/model-profiles') }
  catch (cause) { error.value = cause.message }
}, { immediate: true })
watch(() => props.workflow?.profile_id, value => { selectedProfile.value = value || '' }, { immediate: true })
async function clarify() {
  busy.value = true; error.value = ''
  try {
    const result = await props.api(props.base + '/studio/workflows/' + props.workflow.id + '/clarify', { method: 'POST', body: JSON.stringify({ expected_revision: props.workflow.revision, answer: humanAnswer.value, plan: JSON.parse(humanPlan.value) }) })
    emit('updated', result)
  } catch (cause) { error.value = cause.message }
  finally { busy.value = false }
}
async function repair() {
  busy.value = true; error.value = ''
  try {
    const result = await props.api(props.base + '/studio/workflows/' + props.workflow.id + '/repair', { method: 'POST', body: JSON.stringify({ expected_revision: props.workflow.revision, profile_id: selectedProfile.value || null }) })
    emit('updated', result)
  } catch (cause) { error.value = cause.message }
  finally { busy.value = false }
}
</script>

<template>
  <section v-if="workflow" aria-label="有限自动修复">
    <h4>有限自动修复与模型 Profile</h4>
    <p>已用 {{ workflow.repair_count || 0 }} / 2 次修复（首次生成不计入）。{{ labels[workflow.status] || workflow.status }}</p>
    <p>每轮重新运行完整门禁。资源、预算、业务映射或规则的变化需人工确认；停止后不会自动重试。</p>
    <label>受管模型
      <select v-model="selectedProfile" :disabled="busy || !canRepair">
        <option value="">沿用当前受管配置</option>
        <option v-for="profile in profiles" :key="profile.id" :value="profile.id" :disabled="!profile.configured">{{ profile.label }} · {{ profile.model }}{{ profile.configured ? '' : '（尚未配置凭据）' }}</option>
      </select>
    </label>
    <button :disabled="busy || !canRepair" @click="repair">{{ busy ? '修复中…' : '开始有限自动修复' }}</button>
    <p>调用来源：{{ workflow.model_source?.source || '部署受管配置' }} · {{ workflow.profile_id || '默认 Profile' }}。失败不会回退到演示模型。</p>
    <fieldset v-if="workflow.status === 'human_required' && canMake" :disabled="busy">
      <legend>人工业务澄清</legend>
      <p>请核对完整方案并说明确认内容。提交后仅重新运行确定性门禁，不调用模型，也不重置已用修复次数。</p>
      <label>确认说明<textarea v-model="humanAnswer" rows="2" /></label>
      <label>人工确认的 EtlPlan<textarea v-model="humanPlan" rows="10" /></label>
      <button :disabled="!humanAnswer.trim()" @click="clarify">确认方案并重新校验</button>
    </fieldset>
    <p v-if="error" role="alert">{{ error }}</p>
    <details v-for="(confirmation, index) in workflow.human_confirmations || []" :key="'human-' + index">
      <summary>人工确认 {{ index + 1 }}：{{ confirmation.answer }}</summary>
      <p>确认账号：{{ confirmation.actor_id }}</p>
      <pre>{{ JSON.stringify({ before: confirmation.before, after: confirmation.after, assessment: confirmation.assessment }, null, 2) }}</pre>
    </details>
    <article v-for="round in workflow.repair_history || []" :key="round.attempt">
      <h5>第 {{ round.attempt }} 次：{{ labels[round.outcome] || round.outcome }}</h5>
      <p>本轮模型：{{ round.profile_id || '默认 Profile' }} · {{ round.model_source?.source || '部署受管配置' }}</p>
      <p>原失败门禁：{{ round.before_failed_gates?.join('、') || '无' }}；停止原因：{{ round.failure?.code || '无' }}</p>
      <details><summary>修复前后与完整门禁</summary><pre>{{ JSON.stringify({ before: round.before, after: round.after, assessment: round.assessment }, null, 2) }}</pre></details>
    </article>
  </section>
</template>
