<script setup>
defineProps({ state: Object })
const cursor = value => value ? '(' + value.updated_at_us + ', ' + value.primary_key + ')' : '尚无确认水位'
</script>
<template>
  <section v-if="state" class="panel">
    <div class="panel-title"><h2>订单水位与完整历史</h2><span class="badge">仅确认发布才推进</span></div>
    <div class="body">
      <dl><dt>准备时确认水位</dt><dd>{{ cursor(state.contract.before?.cursor) }}</dd><dt>冻结上边界</dt><dd>{{ cursor(state.contract.upper) }}</dd><dt>包含式回看下界（UTC 微秒）</dt><dd>{{ state.contract.lower_updated_at_us }}</dd><dt>回看窗口（微秒）</dt><dd>{{ state.contract.lookback_us }}</dd><dt>当前持久水位</dt><dd>{{ cursor(state.confirmed?.cursor) }}</dd><dt>水位所属快照</dt><dd>{{ state.confirmed?.snapshot_id || '尚无确认快照' }}</dd><dt>当前版本</dt><dd>{{ state.confirmed?.revision || 0 }}</dd><dt>完整历史阶段</dt><dd>{{ state.history?.phase || '尚无历史阶段记录' }}</dd><dt>历史闭锁原因</dt><dd>{{ state.history?.reason || '尚无已记录原因；请结合发布事实核对' }}</dd></dl>
      <p class="notice">{{ state.confirmed ? '当前持久水位已确认；本次运行的发布状态请以发布事实为准，水位可能来自其他快照。' : '尚无确认持久水位；本次运行的发布状态请以发布事实为准。' }}</p>
      <p v-if="state.history?.reason === 'incremental_history_sink_bytes_unqualified'" class="notice">缺少历史合并的可信写入字节；尚未开始历史复制，保持目标隔离和原水位。</p>
      <p class="muted">有界订单水位增量，非 CDC；不支持物理删除或超出回看窗口的晚到数据。仅确认发布事务推进持久水位，历史阶段完成仍需核对发布事实。</p>
      <p v-if="state.history?.phase === 'unknown'" class="notice">历史结果未知，保持目标隔离；请核对原运行事实，不能据此推进水位或再次发布。</p>
      <section v-if="state.current_dimension">
        <h3>当前用户维度刷新</h3>
        <p class="notice">执行时当前资料（不是订单时点 as-of）；变更用户触发其历史订单重读。缺失用户为空值，仍受原质量门禁约束。</p>
        <dl><dt>本次用户变化窗口下界（微秒）</dt><dd>{{ state.current_dimension.changed_user_window.lower_updated_at_us }}</dd><dt>本次用户变化上边界</dt><dd>{{ cursor(state.current_dimension.changed_user_window.upper) }}</dd><dt>订单增量与受影响历史订单去重并集读取数</dt><dd>{{ state.current_dimension.candidate_orders_read ?? '尚无可信读取报告' }}</dd><dt>确认维度水位</dt><dd>{{ cursor(state.confirmed?.dimension_state?.cursor) }}</dd><dt>维度规范状态所属快照</dt><dd>{{ state.confirmed?.dimension_state?.snapshot_id || '尚无确认快照' }}</dd></dl>
        <p class="muted">读取数包含窗口内订单与用户变化触发的历史订单，不等同于纯历史刷新数。旧规范源与维度状态随发布快照保留；失败或未知不推进。</p>
      </section>
      <details><summary>规范源引用、维度状态与合并证据</summary><pre>{{ JSON.stringify(state, null, 2) }}</pre></details>
    </div>
  </section>
</template>
