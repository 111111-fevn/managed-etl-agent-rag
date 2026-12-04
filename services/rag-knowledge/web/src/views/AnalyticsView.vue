<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, shallowRef } from 'vue'
import * as echarts from 'echarts/core'
import { LineChart, BarChart } from 'echarts/charts'
import { GridComponent, TooltipComponent, LegendComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import AppIcon from '../components/AppIcon.vue'
import { api } from '../api'

echarts.use([LineChart, BarChart, GridComponent, TooltipComponent, LegendComponent, CanvasRenderer])

interface Distribution { n: number; missing: number; mean: number | null; p50: number | null; p95: number | null; bins: number[]; bin_labels: string[] }
interface Usage { calls: number; input_tokens: number; output_tokens: number; input_unknown: number; output_unknown: number }
interface Dashboard {
  window: { start: string; end: string }; metrics: Record<string, number | null>
  trend: Array<{ day: string; pv: number; uv: number; accepted: number; completed: number; failed: number; cancelled: number }>
  questions: Array<{ id: string; version: string; question: string; count: number }>
  resources: Array<{ resource_id: string; title: string; kind: string; count: number }>
  usage: Record<string, Record<string, Usage>>; latency: Record<string, Record<string, Distribution>>
  freshness: { updated_at: string | null; pending: number; lag_seconds: number; stale: boolean; error: string | null; target_seconds: number }
  definitions: Record<string, string>; cluster_version: string
}

const data = shallowRef<Dashboard>()
const period = ref('week')
const owner = ref('')
const error = ref('')
const busy = ref(false)
const users = ref<Array<{ id: string; username: string; display_name: string }>>([])
const viewElement = ref<HTMLElement>()
const trendElement = ref<HTMLElement>()
const questionsElement = ref<HTMLElement>()
const resourcesElement = ref<HTMLElement>()
const latencyElement = ref<HTMLElement>()
const terminal = ref('completed')
const metric = ref('total_ms')
const charts: echarts.ECharts[] = []
let timer: ReturnType<typeof setInterval> | undefined
let generation = 0
let resize: ResizeObserver | undefined

const format = (value: number | null | undefined) => value == null ? '未知' : value.toLocaleString('zh-CN', { maximumFractionDigits: 1 })
const percent = (value: number | null | undefined) => value == null ? '无完成样本' : `${(value * 100).toFixed(1)}%`
const localTime = (value: string | null) => value ? new Date(value).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false }) : '尚未成功投影'

const cards = computed(() => data.value ? [
  ['访问 PV / UV', `${format(data.value.metrics.pv)} / ${format(data.value.metrics.uv)}`],
  ['逻辑提问', format(data.value.metrics.accepted)],
  ['成功 / 故障 / 取消', `${format(data.value.metrics.completed)} / ${format(data.value.metrics.failed)} / ${format(data.value.metrics.cancelled)}`],
  ['可读文档 / FAQ', `${format(data.value.metrics.documents)} / ${format(data.value.metrics.faqs)}`],
  ['FAQ 直接命中率', percent(data.value.metrics.faq_direct_rate)],
  ['证据命中覆盖率', percent(data.value.metrics.evidence_coverage_rate)],
] : [])

const latencyRows = computed(() => data.value ? Object.entries(data.value.latency).flatMap(([state, metrics]) => Object.entries(metrics).map(([name, value]) => ({ state, name, ...value }))) : [])
const usageRows = computed(() => data.value ? Object.entries(data.value.usage).flatMap(([kind, sources]) => Object.entries(sources).map(([source, value]) => ({ kind, source, ...value }))) : [])

function draw() {
  charts.splice(0).forEach(chart => chart.dispose())
  if (!data.value) return
  const create = (element: HTMLElement | undefined, option: echarts.EChartsCoreOption) => {
    if (element) {
      const chart = echarts.init(element)
      chart.setOption(option)
      charts.push(chart)
    }
  }
  const axisStyle = {
    axisLine: { lineStyle: { color: '#e2e8f0' } },
    axisTick: { show: false },
    axisLabel: { color: '#64748b', fontSize: 12 },
    splitLine: { lineStyle: { color: '#f1f5f9', type: 'dashed' } },
  }
  const common = {
    tooltip: { trigger: 'axis', renderMode: 'richText' },
    grid: { left: 54, right: 24, top: 42, bottom: 40 },
    color: ['#0d746b', '#4f46e5', '#f59e0b', '#10b981'],
  }

  create(trendElement.value, {
    ...common,
    legend: { data: ['PV', 'UV', '提问', '完成'], top: 4, textStyle: { color: '#475569' } },
    xAxis: { type: 'category', data: data.value.trend.map(row => row.day), ...axisStyle },
    yAxis: { type: 'value', minInterval: 1, ...axisStyle },
    series: ([['PV', 'pv'], ['UV', 'uv'], ['提问', 'accepted'], ['完成', 'completed']] as const).map(([name, key]) => ({
      name,
      type: 'line',
      smooth: true,
      symbolSize: 6,
      lineStyle: { width: 2.5 },
      areaStyle: { opacity: 0.06 },
      data: data.value!.trend.map(row => row[key]),
    })),
  })

  const ranking = (items: Array<{ label: string; count: number }>, barColor: string) => ({
    ...common,
    grid: { left: '36%', right: 28, top: 12, bottom: 26 },
    xAxis: { type: 'value', minInterval: 1, ...axisStyle },
    yAxis: {
      type: 'category',
      inverse: true,
      data: items.map(item => item.label),
      ...axisStyle,
      axisLabel: { color: '#334155', fontSize: 12, width: 190, overflow: 'truncate' },
    },
    series: [{
      type: 'bar',
      data: items.map(item => item.count),
      barMaxWidth: 20,
      itemStyle: { color: barColor, borderRadius: [0, 6, 6, 0] },
    }],
  })

  create(questionsElement.value, ranking(data.value.questions.slice(0, 8).map(row => ({ label: row.question, count: row.count })), '#0d746b'))
  create(resourcesElement.value, ranking(data.value.resources.slice(0, 8).map(row => ({ label: `${row.kind === 'faq' ? 'FAQ' : '文档'} · ${row.title}`, count: row.count })), '#0ea5e9'))

  const distribution = data.value.latency[terminal.value]?.[metric.value]
  if (distribution) {
    create(latencyElement.value, {
      ...common,
      xAxis: { type: 'category', data: distribution.bin_labels, ...axisStyle },
      yAxis: { type: 'value', minInterval: 1, ...axisStyle },
      series: [{
        type: 'bar',
        data: distribution.bins,
        barMaxWidth: 48,
        itemStyle: { color: '#0d746b', borderRadius: [6, 6, 0, 0] },
      }],
    })
  }
}

async function load() {
  const revision = ++generation
  busy.value = true
  error.value = ''
  try {
    const query = new URLSearchParams({ period: period.value })
    if (owner.value) query.set('owner_id', owner.value)
    const [snapshot, scope] = await Promise.all([
      api<Dashboard>(`/analytics/dashboard?${query}`),
      api<{ users: typeof users.value }>('/analytics/scope'),
    ])
    if (revision !== generation) return
    users.value = scope.users
    data.value = snapshot
    await nextTick()
    draw()
  } catch (cause) {
    if (revision === generation) {
      error.value = (cause as Error).message
      data.value = undefined
      users.value = []
      draw()
    }
  } finally {
    if (revision === generation) busy.value = false
  }
}

onMounted(() => {
  void load()
  timer = setInterval(() => void load(), 30000)
  resize = new ResizeObserver(() => charts.forEach(chart => chart.resize()))
  if (viewElement.value) resize.observe(viewElement.value)
})

onUnmounted(() => {
  generation++
  if (timer) clearInterval(timer)
  resize?.disconnect()
  charts.forEach(chart => chart.dispose())
})
</script>

<template>
  <section ref="viewElement" class="analytics-view">
    <div class="analytics-toolbar">
      <div>
        <p class="eyebrow"><AppIcon name="chart" :size="13" /> OPERATIONS · ASIA/SHANGHAI</p>
        <h2>运营看板</h2>
        <p class="muted">访问、问答与知识使用观测。自然周从周一开始，数值仅反映当前授权范围。</p>
      </div>
      <div class="analytics-filters">
        <el-select v-model="period" aria-label="统计周期" @change="load">
          <el-option label="今天" value="day" />
          <el-option label="本周" value="week" />
          <el-option label="本月" value="month" />
        </el-select>
        <el-select v-model="owner" aria-label="运营范围" @change="load">
          <el-option label="全部授权范围" value="" />
          <el-option v-for="user in users" :key="user.id" :label="`${user.display_name} (${user.username})`" :value="user.id" />
        </el-select>
        <el-button :loading="busy" @click="load">刷新</el-button>
      </div>
    </div>

    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon />

    <template v-if="data">
      <el-alert
        :type="data.freshness.stale ? 'warning' : 'info'"
        :closable="false"
        show-icon
        class="freshness"
        :title="`${data.freshness.stale ? '数据可能延迟' : '异步投影'} · 更新 ${localTime(data.freshness.updated_at)} · 待处理 ${data.freshness.pending} · 最旧事件延迟 ${format(data.freshness.lag_seconds)} 秒 · 正常目标 ≤60秒${data.freshness.error ? ' · 投影失败，等待补偿' : ''}`"
      />

      <div class="metric-cards">
        <el-card v-for="[label, value] in cards" :key="label" shadow="never" class="kpi-card">
          <p>{{ label }}</p>
          <strong>{{ value }}</strong>
        </el-card>
      </div>

      <p class="window-note muted">{{ data.definitions.counts }} 数据窗口：{{ localTime(data.window.start) }} — {{ localTime(data.window.end) }}</p>
    </template>

    <div class="chart-panel">
      <h3>访问与问答趋势</h3>
      <div ref="trendElement" class="chart" role="img" aria-label="访问与问答趋势图" />
    </div>

    <div class="chart-grid">
      <div class="chart-panel">
        <h3>高频问题 · 完成轮次</h3>
        <p class="muted">全量实际依赖当前可读后聚合，同文簇版本固定。</p>
        <div ref="questionsElement" class="chart" role="img" aria-label="高频问题排行图" />
        <p v-if="data && !data.questions.length" class="muted">暂无授权问题样本</p>
        <ol v-if="data" class="ranking-list question-ranking">
          <li v-for="row in data.questions" :key="row.id">
            <span>{{ row.question }}</span>
            <strong>{{ row.count }}</strong>
          </li>
        </ol>
      </div>

      <div class="chart-panel">
        <h3>资源引用 · 每轮每资源一次</h3>
        <p class="muted">仅展示引用；文档、FAQ 分别保留身份。</p>
        <div ref="resourcesElement" class="chart" role="img" aria-label="资源引用排行图" />
        <p v-if="data && !data.resources.length" class="muted">暂无授权引用样本</p>
        <ol v-if="data" class="ranking-list resource-ranking">
          <li v-for="row in data.resources" :key="`${row.kind}:${row.resource_id}`">
            <span>{{ row.kind === 'faq' ? 'FAQ' : '文档' }} · {{ row.title }}</span>
            <strong>{{ row.count }}</strong>
          </li>
        </ol>
      </div>
    </div>

    <template v-if="data">
      <div class="chart-panel">
        <div class="analytics-toolbar panel-head">
          <h3>延时分布</h3>
          <div class="analytics-filters">
            <el-select v-model="terminal" aria-label="终态" @change="draw">
              <el-option label="成功完成" value="completed" />
              <el-option label="技术故障" value="failed" />
              <el-option label="取消" value="cancelled" />
            </el-select>
            <el-select v-model="metric" aria-label="延时类型" @change="draw">
              <el-option label="总响应" value="total_ms" />
              <el-option label="首个非空内容" value="first_output_ms" />
              <el-option label="检索" value="retrieval_ms" />
            </el-select>
          </div>
        </div>
        <div ref="latencyElement" class="chart" role="img" aria-label="延时分布图" />
        <p class="muted">{{ data.definitions.latency }}</p>
        <el-table :data="latencyRows" size="small" border>
          <el-table-column prop="state" label="终态" />
          <el-table-column prop="name" label="计时" min-width="150" />
          <el-table-column prop="n" label="样本" />
          <el-table-column prop="missing" label="缺失 / 旧口径" />
          <el-table-column v-for="name in ['mean', 'p50', 'p95']" :key="name" :label="`${name} (ms)`">
            <template #default="{ row }">{{ format(row[name]) }}</template>
          </el-table-column>
        </el-table>
      </div>

      <div class="chart-panel">
        <h3>模型用量 · 逐次调用</h3>
        <p class="muted">{{ data.definitions.usage }}</p>
        <el-table :data="usageRows" size="small" border>
          <el-table-column prop="kind" label="模型类型" />
          <el-table-column prop="source" label="来源" />
          <el-table-column prop="calls" label="记录数" />
          <el-table-column prop="input_tokens" label="已知输入 token" />
          <el-table-column prop="output_tokens" label="已知输出 token" />
          <el-table-column prop="input_unknown" label="输入未知次数" />
          <el-table-column prop="output_unknown" label="输出未知次数" />
        </el-table>
      </div>

      <el-collapse class="definitions">
        <el-collapse-item title="统计口径与复算明细" name="definitions">
          <p v-for="(definition, key) in data.definitions" :key="key">{{ definition }}</p>
          <p>问题簇：{{ data.cluster_version }}。去重访问仅来自认证工作台进入/刷新；SSE和请求重试不计作新提问。资料数量按当前读取权限计数。可通过 /api/analytics/details 相同参数复算，明细同样进行范围与完整依赖核验。标记 fixture 的记录为夹具，真实模型路径另行验证。</p>
        </el-collapse-item>
      </el-collapse>
    </template>
  </section>
</template>

<style scoped>
.analytics-view {
  max-width: 1440px;
  margin: 0 auto;
}

.analytics-toolbar {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 20px;
  flex-wrap: wrap;
  margin-bottom: 18px;
}

.panel-head {
  align-items: center;
  margin-bottom: 12px;
}

.analytics-toolbar h2 {
  margin: 4px 0 6px;
  font-size: 25px;
  font-weight: 700;
  letter-spacing: -0.02em;
}

.analytics-filters {
  display: flex;
  gap: 10px;
  flex-wrap: wrap;
  align-items: center;
}

.analytics-filters .el-select {
  width: 185px;
}

.metric-cards {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 14px;
  margin: 18px 0 12px;
}

.kpi-card {
  position: relative;
  overflow: hidden;
  border-radius: 16px;
}

.kpi-card::before {
  content: "";
  position: absolute;
  top: 0;
  left: 0;
  right: 0;
  height: 3px;
  background: linear-gradient(90deg, #0d746b, #38bdf8);
  opacity: 0.75;
}

.metric-cards p {
  color: #64748b;
  font-size: 13px;
  font-weight: 500;
  margin: 0 0 10px;
}

.metric-cards strong {
  font-size: 27px;
  font-weight: 750;
  letter-spacing: -0.02em;
  color: #0f172a;
  font-variant-numeric: tabular-nums;
}

.window-note {
  margin: 4px 0 18px;
  font-size: 13px;
}

.chart-panel {
  background: #ffffff;
  border: 1px solid rgba(226, 232, 240, 0.92);
  border-radius: 16px;
  padding: 20px 22px;
  margin: 18px 0;
  min-width: 0;
  box-shadow: var(--kp-shadow-sm);
}

h3 {
  margin: 0 0 8px;
  font-size: 16px;
  font-weight: 650;
  color: #0f172a;
}

.chart {
  width: 100%;
  height: 290px;
}

.chart-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 16px;
}

.chart-grid .chart-panel {
  margin: 0;
}

.freshness {
  margin: 14px 0;
}

.definitions {
  margin: 20px 0;
}

.ranking-list {
  list-style: none;
  margin: 8px 0 0;
  padding: 0;
}

.ranking-list li {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 16px;
  padding: 9px 4px;
  border-top: 1px solid #f1f5f9;
  font-size: 13.5px;
}

.ranking-list span {
  overflow-wrap: anywhere;
  color: #334155;
}

.ranking-list strong {
  color: #0d746b;
  background: #ecfdf8;
  padding: 2px 9px;
  border-radius: 999px;
  font-size: 12.5px;
  font-variant-numeric: tabular-nums;
}

@media (max-width: 900px) {
  .metric-cards {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .chart-grid {
    grid-template-columns: 1fr;
  }
  .analytics-filters .el-select {
    width: 155px;
  }
}
</style>
