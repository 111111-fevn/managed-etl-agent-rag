<script setup>
const props = defineProps({ plan: Object, columns: Array, tables: { type: Array, default: () => [] } })
function dimensionChanged(event) {
  if (!event.target.checked) { delete props.plan.current_dimension; return }
  props.plan.current_dimension = { table: '', primary_key: '', foreign_key: '', updated_at: '',
    lookback_us: 0, upper: { updated_at_us: 0, primary_key: 0 }, mappings: [{ source: '', target: '' }] }
}
function dimensionColumns() { return props.tables.find(t => t.name === props.plan.current_dimension?.table)?.columns || [] }
function modeChanged(event) {
  props.plan.mode = event.target.value
  if (props.plan.mode === 'bounded_incremental') props.plan.incremental ||= {
    updated_at: '', encoding: 'utc_epoch_microseconds', lookback_us: 0,
    upper: { updated_at_us: 0, primary_key: 0 }
  }
  else { delete props.plan.incremental; delete props.plan.current_dimension }
}
function integer(object, key, value) {
  const parsed = /^-?(0|[1-9][0-9]*)$/.test(value) ? Number(value) : NaN
  object[key] = Number.isSafeInteger(parsed) ? parsed : value
}
</script>

<template>
  <section>
    <label>读取模式<select :value="plan.mode" @change="modeChanged"><option value="bounded_full">有界全量</option><option value="bounded_incremental">有界订单水位增量</option></select></label>
    <template v-if="plan.mode === 'bounded_incremental' && plan.incremental">
      <p class="notice">有限支持：单整数主键，非空 BIGINT 表示 UTC 微秒时间；不支持时间字符串、物理删除或超出回看窗口的晚到数据。相同更新时间按主键确定上边界。</p>
      <label>更新时间字段<select v-model="plan.incremental.updated_at"><option value="">选择 BIGINT 字段</option><option v-for="column in columns.filter(c => c.type.toLowerCase() === 'bigint' && !c.nullable && c.key !== 'PRI')" :key="column.name" :value="column.name">{{ column.name }}</option></select></label>
      <label>包含式回看窗口（微秒，0–86400000000）<input :value="plan.incremental.lookback_us" inputmode="numeric" @input="integer(plan.incremental, 'lookback_us', $event.target.value)"></label>
      <label>本版上边界 UTC 微秒（含）<input :value="plan.incremental.upper.updated_at_us" inputmode="numeric" @input="integer(plan.incremental.upper, 'updated_at_us', $event.target.value)"></label>
      <label>上边界同时间主键（含）<input :value="plan.incremental.upper.primary_key" inputmode="numeric" @input="integer(plan.incremental.upper, 'primary_key', $event.target.value)"></label>
      <label><input type="checkbox" :checked="!!plan.current_dimension" @change="dimensionChanged">启用当前用户维度刷新历史订单</label>
      <fieldset v-if="plan.current_dimension">
        <legend>当前用户维度（同一 MySQL 受管资源）</legend>
        <p class="notice">使用执行时当前用户资料，不是订单发生时的 as-of 语义。维度窗口内变化的用户会重读其上边界内全部历史订单，即使没有新增订单。缺失用户按 LEFT JOIN 空值进入原质量门禁；不支持物理删除。</p>
        <label>用户表<select v-model="plan.current_dimension.table"><option value="">选择用户表</option><option v-for="t in tables.filter(t => t.name !== plan.source.table)" :key="t.name">{{ t.name }}</option></select></label>
        <label>用户整数主键<select v-model="plan.current_dimension.primary_key"><option value="">选择主键</option><option v-for="c in dimensionColumns().filter(c => c.key === 'PRI')" :key="c.name">{{ c.name }}</option></select></label>
        <label>订单用户外键<select v-model="plan.current_dimension.foreign_key"><option value="">选择订单字段</option><option v-for="c in columns" :key="c.name">{{ c.name }}</option></select></label>
        <label>用户更新时间（非空 BIGINT UTC 微秒）<select v-model="plan.current_dimension.updated_at"><option value="">选择时间字段</option><option v-for="c in dimensionColumns().filter(c => c.type.toLowerCase() === 'bigint' && !c.nullable)" :key="c.name">{{ c.name }}</option></select></label>
        <label>维度回看窗口（微秒）<input :value="plan.current_dimension.lookback_us" @input="integer(plan.current_dimension, 'lookback_us', $event.target.value)"></label>
        <label>维度上边界 UTC 微秒（含）<input :value="plan.current_dimension.upper.updated_at_us" @input="integer(plan.current_dimension.upper, 'updated_at_us', $event.target.value)"></label>
        <label>维度上边界同时间用户主键（含）<input :value="plan.current_dimension.upper.primary_key" @input="integer(plan.current_dimension.upper, 'primary_key', $event.target.value)"></label>
        <div v-for="(mapping, index) in plan.current_dimension.mappings" :key="index" class="row">
          <label>用户属性<select v-model="mapping.source"><option value="">选择属性</option><option v-for="c in dimensionColumns()" :key="c.name">{{ c.name }}</option></select></label>
          <label>源字段别名<input v-model="mapping.target" placeholder="例如 current_user_name"></label>
          <button type="button" @click="plan.current_dimension.mappings.splice(index, 1)">移除属性</button>
        </div>
        <button type="button" @click="plan.current_dimension.mappings.push({source: '', target: ''})">添加用户属性</button>
        <p class="muted">别名会加入下方源字段映射列表；与订单字段不可重名。变更用户与订单增量的并集仅读取一次，完整影子表、目标串行和原预算门禁仍需通过。</p>
      </fieldset>
      <p class="muted">完整历史按主键保留：更新时间较新者优先，同时间增量覆盖旧值。水位、规范源状态引用与保留快照仅在确认发布事务内共同推进。历史复制和增量写入共用已批准预算，放大率仍以源增量为分母。</p>
      <p class="notice">历史执行须具备独立工作进程与实时网络证明，并通过原始写入字节回执、完整内容及原预算门禁；缺少任一证明都保持发布闭锁。配置审查通过不代表完整运行已通过验收。</p>
    </template>
  </section>
</template>
