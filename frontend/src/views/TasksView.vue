<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref, shallowRef, watch } from 'vue'
import { useDesktop } from '../useDesktop'
import ExportDialog from '../components/ExportDialog.vue'
import NodeDetail from '../components/NodeDetail.vue'
import { dateLabel, detectionGroups, detectionLevelLabel, detectionLevels, diagnosticLabel, endpoint, formatDuration, isAbortError, isActive, locationLabel, metric, protocolLabel,
  qualityProviderLabel, request, send, stateLabel, taskKinds, tcpStepLabel,
  type DetectionGroup, type DetectionLevel, type Location, type Task, type TaskEvent, type TaskKind } from '../api'

const props = defineProps<{ focusId?: number; revealTask?: boolean }>()
const emit = defineEmits<{ focusTask: [id: number]; clearFocus: [] }>()
const desktop = useDesktop()
const view = new AbortController()
const tasks = shallowRef<Task[]>([])
const selected = ref<number>()
const scrollToDetail = ref(false)
const detail = shallowRef<Task>()
const detailNodeId = ref<number>()
const nowTick = ref(Date.now())
let clockTimer = 0
const listError = ref('')
const detailError = ref('')
const actionError = ref('')
const loadingDetail = ref(false)
const busy = ref(false)
const delivery = ref<'copy' | 'download'>()
const deliveryMessage = ref('')
let timer = 0
let polling = false
let detailRequest: AbortController | null = null
const kinds = taskKinds
const taskTypes: TaskKind[] = ['detect', 'refresh', 'quality', 'workflow']
const primaryDetectionGroups: Record<'all' | 'cdn' | 'turn', string> = {
  all: detectionGroups.all,
  cdn: detectionGroups.cdn,
  turn: detectionGroups.turn,
}
const pageSize = 25
const resultsPage = ref(1)
const onlyProblems = ref(false)
const results = computed(() => {
  const rows = detail.value?.report?.results ?? []
  return onlyProblems.value ? rows.filter(row => row.status !== 'passed') : rows
})
const pages = computed(() => Math.max(1, Math.ceil(results.value.length / pageSize)))
const visibleResults = computed(() => results.value.slice((resultsPage.value - 1) * pageSize, resultsPage.value * pageSize))
const relayPassed = computed(() => detail.value?.state === 'completed' ? detail.value.report?.results?.filter(row =>
  row.level === 'full' && row.status === 'passed' && (row.protocol === 'turn' || row.protocol === 'turns')).length ?? 0 : 0)
const hasActiveWork = computed(() => tasks.value.some(isActive) || (detail.value ? isActive(detail.value) : false))
const detailProgressMeta = computed(() => {
  const t = detail.value
  if (!t) return null
  const startRaw = t.started || t.created
  const startMs = startRaw ? Date.parse(startRaw) : NaN
  const endMs = t.finished ? Date.parse(t.finished) : nowTick.value
  const elapsedSec = Number.isFinite(startMs) && Number.isFinite(endMs) ? Math.max(0, (endMs - startMs) / 1000) : null
  const rate = elapsedSec != null && elapsedSec >= 1 && t.done > 0 ? t.done / elapsedSec : null
  const etaSec = isActive(t) && rate != null && rate > 0 && t.total > t.done ? (t.total - t.done) / rate : null
  return { elapsedSec, rate, etaSec }
})

function syncClock() {
  window.clearInterval(clockTimer)
  clockTimer = 0
  if (detail.value && isActive(detail.value) && !view.signal.aborted && document.visibilityState !== 'hidden') {
    nowTick.value = Date.now()
    clockTimer = window.setInterval(() => { nowTick.value = Date.now() }, 1000)
  }
}

const number = (value: unknown) => typeof value === 'number' ? value : null
const phase = (row: Record<string, unknown>) => detectionLevelLabel(typeof row.level === 'string' ? row.level : null, row.relay_mode)
const warningSummary = computed(() => {
  const counts = new Map<string, number>()
  for (const w of detail.value?.report?.quality_summary?.warnings ?? []) {
    const label = (w.provider ? qualityProviderLabel(w.provider) + ' · ' : '') + diagnosticLabel(w.status)
    counts.set(label, (counts.get(label) ?? 0) + 1)
  }
  return Array.from(counts, ([label, count]) => ({ label, count })).sort((a, b) => b.count - a.count)
})
const events: Record<string, string> = {
  progress: '进度', queued: '进入队列', started: '开始', diagnostic: '检测诊断', failed: '失败',
  cancelled: '已取消', finished: '结束', source_refresh: '来源刷新', quality: 'IP 质量', node_error: '节点错误',
  stage: '进入下一阶段', selection_limit: '已达到本轮处理上限', tcp_target: 'TCP 实际目标',
  tcp_step: 'TURN TCP 阶段', tcp_probe: '中继目标响应',
}
const form = reactive({
  kind: 'detect' as TaskKind,
  group: 'all' as DetectionGroup,
  level: 'standard' as DetectionLevel,
  only_expired: true,
  only_passed: false,
  fast: true,
})
const stages: Record<string, string> = { detect: '节点测速', turn_relay: 'TURN 分配、UDP 回显、STUN 与 TCP 中继（RFC 6062）', refresh: '读取来源', quality: 'IP 质量查询', ranking: '更新历史对比与推荐' }
const value = (data: Record<string, unknown>, key: string) => String(data[key] ?? '—')
const stats = (data: Record<string, unknown>) => ['added', 'duplicates', 'missing']
  .filter(key => typeof data[key] === 'number')
  .map(key => ({ added: '新增', duplicates: '重复', missing: '本次缺失' }[key] + ' ' + value(data, key)))

function reportSummary(data: Record<string, unknown>) {
  if (typeof data.message === 'string') return data.message
  if (typeof data.http_status === 'number') return 'HTTP ' + data.http_status
  if (typeof data.reason === 'string') return diagnosticLabel(data.reason)
  if (data.unchanged) return '文件未变化 · ' + value(data, 'current') + ' 个节点'
  const parts = data.candidates != null ? ['文件已更新', '上次 ' + value(data, 'previous') + ' 个', '本次 ' + value(data, 'current') + ' 个',
    '合并 ' + value(data, 'candidates') + ' 个', '淘汰 ' + value(data, 'eliminated') + ' 个', '保留 ' + value(data, 'retained') + ' 个'] : stats(data)
  if (typeof data.excluded === 'number' && data.excluded > 0) parts.push('跳过已移出或淘汰 ' + data.excluded + ' 条')
  if (typeof data.calls === 'number') parts.push('查询 ' + data.calls + ' 次')
  if (Array.isArray(data.errors) && data.errors.length) parts.push(data.errors.length + ' 条记录有格式错误')
  return parts.join(' · ') || '—'
}

function eventSummary(event: TaskEvent) {
  const d = event.data
  const state = typeof d.status === 'string' ? diagnosticLabel(d.status) : ''
  switch (event.event) {
    case 'stage': return (stages[value(d, 'step')] ?? stages[value(d, 'stage')] ?? '开始处理') + (typeof d.count === 'number' ? ' · ' + d.count + ' 项' : '')
    case 'progress': return [d.node ?? '节点 #' + value(d, 'node_id'), state,
      typeof d.latency === 'number' ? metric(d.latency, ' ms') : '',
      typeof d.score === 'number' ? metric(d.score) + ' 分' : ''].filter(Boolean).join(' · ')
    case 'diagnostic': return ['节点 #' + value(d, 'node_id'), state, ...new Set(Array.isArray(d.failures)
      ? d.failures.filter((reason): reason is string => typeof reason === 'string').map(diagnosticLabel) : [])].join(' · ')
    case 'source_refresh': return (d.source_name ?? '来源 #' + value(d, 'source')) + ' · ' + state
    case 'quality': return [d.ip ?? d.host ?? '—', state, ...Object.entries((d.providers ?? {}) as Record<string, string>).map(
      ([provider, status]) => qualityProviderLabel(provider) + '：' + diagnosticLabel(status))].join(' · ')
    case 'tcp_target': return ['节点 #' + value(d, 'node_id'), Array.isArray(d.relay_peer) ? d.relay_peer.join(':') : '',
      d.peer_dns_source === 'doh' ? '公网 DoH' : 'IP / 系统解析',
      typeof d.peer_dns_warning === 'string' ? diagnosticLabel(d.peer_dns_warning) : '',
      typeof d.peer_dns_error === 'string' ? diagnosticLabel(d.peer_dns_error) : ''].filter(Boolean).join(' · ')
    case 'tcp_step': return '节点 #' + value(d, 'node_id') + ' · ' + tcpStepLabel(d)
    case 'tcp_probe': return ['节点 #' + value(d, 'node_id'), d.http_status ? 'HTTP ' + d.http_status : '',
      d.tls_server_hello ? 'TLS ServerHello' : '', typeof d.error === 'string' ? diagnosticLabel(d.error) : ''].filter(Boolean).join(' · ')
    case 'finished': return '已处理 ' + value(d, 'count') + ' 项'
    case 'selection_limit': return '匹配 ' + value(d, 'matched') + ' 项，已处理 ' + value(d, 'processed') + ' 项'
    case 'node_error': return '节点 #' + value(d, 'node_id') + ' 检测异常'
    case 'failed': return typeof d.message === 'string' ? d.message : '任务执行异常'
    default: return ''
  }
}

function comparisonLabel(scope: string) {
  const protocol = ({ cdn: 'CDN', turn: 'TURN', turns: 'TURNS', stun: 'STUN' } as Record<string, string>)[scope.split(':')[0]] ?? '节点'
  return protocol + (scope.endsWith(':fast') ? ' · 快速测速' : '')
}

function scheduleNextPoll() {
  window.clearTimeout(timer)
  if (view.signal.aborted || document.visibilityState === 'hidden') return
  const delay = hasActiveWork.value ? 1500 : 10000
  timer = window.setTimeout(async () => {
    await poll()
    scheduleNextPoll()
  }, delay)
}

function onVisibilityChange() {
  syncClock()
  if (document.visibilityState === 'visible') {
    void poll().finally(scheduleNextPoll)
  } else {
    window.clearTimeout(timer)
  }
}

async function loadDetail(id: number, lightweight = false) {
  detailRequest?.abort()
  const controller = new AbortController()
  detailRequest = controller
  loadingDetail.value = true
  try {
    const query = lightweight ? '?include_results=false' : ''
    const next = await request<Task>('/api/tasks/' + id + query, { signal: controller.signal })
    if (!controller.signal.aborted && !view.signal.aborted && id === selected.value) {
      if (lightweight && !isActive(next) && next.report?.results_omitted) {
        if (detailRequest === controller) detailRequest = null
        await loadDetail(id, false)
        return
      }
      detail.value = next
      syncClock()
      detailError.value = ''
    }
  } catch (e) {
    if (!controller.signal.aborted && !view.signal.aborted && !isAbortError(e)) {
      detailError.value = e instanceof Error ? e.message : '无法加载任务详情'
    }
  } finally {
    if (detailRequest === controller) {
      detailRequest = null
      loadingDetail.value = false
    }
  }
}

async function poll() {
  if (polling || view.signal.aborted) return
  polling = true
  try {
    const alreadyLoading = detailRequest
    const next = await request<Task[]>('/api/tasks?progress_only=true', { signal: view.signal })
    if (view.signal.aborted) return
    tasks.value = next
    listError.value = ''
    const id = selected.value
    if (id !== undefined && !alreadyLoading && detailRequest === null && (detail.value?.id !== id || isActive(detail.value))) {
      const runningInList = tasks.value.find(item => item.id === id)
      const lightweight = detail.value?.id === id && isActive(detail.value) && (!runningInList || isActive(runningInList))
      await loadDetail(id, lightweight)
    }
  } catch (e) {
    if (!view.signal.aborted && !isAbortError(e)) {
      listError.value = e instanceof Error ? e.message : '无法加载任务'
    }
  } finally { polling = false }
}

function select(id?: number, reveal = false) {
  detailRequest?.abort()
  detailRequest = null
  detailError.value = ''
  loadingDetail.value = false
  delivery.value = undefined
  detailNodeId.value = undefined
  selected.value = id
  scrollToDetail.value = reveal
  detail.value = undefined
  syncClock()
  resultsPage.value = 1
  onlyProblems.value = false
  deliveryMessage.value = ''
  if (id !== undefined) {
    void loadDetail(id).finally(scheduleNextPoll)
  } else {
    void poll().finally(scheduleNextPoll)
  }
}

function deliveryDone(text: string) { delivery.value = undefined; deliveryMessage.value = text }

function closeDetail() {
  select()
  emit('clearFocus')
}

function openHistory(id: number) {
  if (props.focusId === id && props.revealTask) select(id, true)
  else emit('focusTask', id)
}

async function mutate(work: () => Promise<void>) {
  if (busy.value) return
  busy.value = true; actionError.value = ''
  try { await work(); await poll(); scheduleNextPoll() } catch (e) { actionError.value = e instanceof Error ? e.message : '任务操作失败' }
  finally { busy.value = false }
}

function start() {
  return mutate(async () => {
    const kind = form.kind
    const onlyExpired = kind === 'quality' || kind === 'workflow' ? form.only_expired : true
    const task = await send<{ task_id: number }>('/api/tasks', { ...form, fast: kind === 'detect' && form.fast, only_expired: onlyExpired })
    if (!view.signal.aborted) emit('focusTask', task.task_id)
  })
}

function cancel(id: number) {
  return mutate(async () => {
    await send('/api/tasks/' + id + '/cancel')
  })
}

watch(() => [props.focusId, props.revealTask] as const, ([id, reveal]) => {
  if (id !== selected.value || reveal) select(id, reveal)
}, { immediate: true })

watch(detail, entry => {
  if (entry && scrollToDetail.value) {
    scrollToDetail.value = false
    document.getElementById('task-detail')?.scrollIntoView({ block: 'start' })
  }
}, { flush: 'post' })

watch(() => form.kind, kind => {
  if ((kind === 'detect' || kind === 'workflow') && !['all', 'cdn', 'turn'].includes(form.group)) {
    form.group = 'turn'
  } else if (kind === 'quality' && form.group === 'turn_server') {
    form.group = 'turn'
  }
})

onMounted(async () => {
  document.addEventListener('visibilitychange', onVisibilityChange)
  await poll()
  scheduleNextPoll()
})

onUnmounted(() => {
  view.abort()
  detailRequest?.abort()
  document.removeEventListener('visibilitychange', onVisibilityChange)
  window.clearTimeout(timer)
  window.clearInterval(clockTimer)
})
</script>

<template>
  <section class="panel">
    <h2>新建任务</h2>
    <p class="muted">检测范围限于已启用的节点及来源。TURN 完整中继覆盖 UDP 回显、STUN 与 TCP 中继（RFC 6062）。</p>
    <p v-if="actionError" class="error-text" role="alert">{{ actionError }}</p>
    <p v-if="listError" class="error-text" role="alert">{{ listError }}</p>
    <form class="toolbar" @submit.prevent="start">
      <label class="field">任务类型<select v-model="form.kind"><option v-for="kind in taskTypes" :key="kind" :value="kind">{{ kinds[kind] }}</option></select></label>
      <template v-if="form.kind === 'detect' || form.kind === 'workflow'">
        <label class="field">检测对象<select v-model="form.group"><option v-for="(label, key) in primaryDetectionGroups" :key="key" :value="key">{{ label }}</option></select></label>
        <label v-if="form.group === 'all' || form.group === 'turn'" class="field">TURN 探测深度<select v-model="form.level"><option v-for="(label, key) in detectionLevels" :key="key" :value="key">{{ label }}</option></select></label>
        <label v-if="form.kind === 'detect'" class="field">测速方式<select v-model="form.fast"><option :value="true">快速测速（单次采样、上限 64 KiB）</option><option :value="false">按设置完整测速</option></select></label>
      </template>
      <label v-if="form.kind === 'quality'" class="field">IP 质量查询范围<select v-model="form.group">
        <option value="all">全部工作区</option><option value="cdn">CDN</option><option value="turn">TURN / STUN</option><option value="turn_relay">TURN / TURNS 中继</option>
      </select></label>
      <label v-if="form.kind === 'quality' || form.kind === 'workflow'" class="check"><input v-model="form.only_expired" type="checkbox" /> 仅查询过期或缺少的 IP 质量结果</label>
      <label v-if="form.kind === 'quality'" class="check"><input v-model="form.only_passed" type="checkbox" /> 仅查询测速通过的节点</label>
      <button type="submit" class="button primary" :disabled="busy">加入队列</button>
    </form>
  </section>

  <section v-if="detailError && selected !== undefined" class="panel toolbar" role="alert">
    <span class="error-text">任务 #{{ selected }} · {{ detailError }}</span>
    <button type="button" class="button compact-btn" :disabled="loadingDetail" @click="loadDetail(selected)">重试详情</button>
    <button v-if="!detail" type="button" class="button compact-btn" @click="closeDetail">关闭详情</button>
  </section>
  <p v-else-if="loadingDetail && !detail" class="muted" role="status">正在加载任务 #{{ selected }}…</p>
  <section v-if="detail" id="task-detail" class="panel stack">
    <header class="panel-heading">
      <div>
        <h2>任务 #{{ detail.id }} · {{ stateLabel(detail.state) }}</h2>
        <p class="muted tabular">{{ detail.done }} / {{ detail.total }} 项已处理 · {{ detail.succeeded }} 项成功 · {{ detail.failed }} 项失败</p>
        <div v-if="detail.total || detailProgressMeta?.elapsedSec != null" class="task-progress-row tabular">
          <progress v-if="detail.total" :value="detail.done" :max="detail.total" :aria-label="'任务 ' + detail.id + ' 进度'" />
          <span v-if="detailProgressMeta?.elapsedSec != null">已耗时 {{ formatDuration(detailProgressMeta.elapsedSec) }}</span>
          <span v-if="detailProgressMeta?.rate != null">· {{ detailProgressMeta.rate.toFixed(1) }} 项/秒</span>
          <span v-if="detailProgressMeta?.etaSec != null">· 预计剩余 {{ formatDuration(detailProgressMeta.etaSec) }}</span>
        </div>
      </div>
      <div class="toolbar">
        <button v-if="isActive(detail)" type="button" class="button danger compact-btn" :disabled="busy" @click="cancel(detail.id)">停止任务</button>
        <button type="button" class="button compact-btn" @click="closeDetail">关闭详情</button>
      </div>
    </header>

    <template v-if="detail.report?.quality_summary">
      <p>IP 质量：共处理 {{ detail.report.quality_summary.processed }} 个地址，成功更新地区 {{ detail.report.quality_summary.updated }} 个，使用本地缓存 {{ detail.report.quality_summary.cached }} 个，发起查询 {{ detail.report.quality_summary.calls }} 次。</p>
      <template v-if="detail.report.quality_summary.warnings.length">
        <p class="error-text" role="status">异常汇总（共 {{ detail.report.quality_summary.warnings.length }} 条）：{{ warningSummary.map(item => item.label + ' × ' + item.count).join('；') }}</p>
        <details><summary>展开异常明细（最多显示前 50 条）</summary>
          <ul class="plain-list error-text"><li v-for="(warning, index) in detail.report.quality_summary.warnings.slice(0, 50)" :key="index">{{ warning.ip ?? warning.host }} · {{ warning.provider ? qualityProviderLabel(warning.provider) + ' · ' : '' }}{{ diagnosticLabel(warning.status) }}</li></ul>
        </details>
      </template>
    </template>

    <div v-if="relayPassed" class="toolbar">
      <button type="button" class="button" @click="delivery = 'copy'">复制通过的中继（{{ relayPassed }}）</button>
      <button type="button" class="button" @click="delivery = 'download'">导出通过的中继</button>
    </div>
    <p v-if="deliveryMessage" class="notice" role="status">{{ deliveryMessage }}</p>
    <ExportDialog v-if="delivery" :action="delivery" :scopes="[{ label: '本轮通过的中继（' + relayPassed + ' 个）', selection: { task_id: detail.id } }]"
      relay start-paired @close="delivery = undefined" @done="deliveryDone" />
    <p v-if="detail.report?.message || detail.report?.reason" role="status">{{ detail.report.message || diagnosticLabel(detail.report.reason ?? '') }}</p>
    <p v-if="detail.report?.auto_disabled?.length" class="muted">已自动停用 {{ detail.report.auto_disabled.length }} 个长期失败的 CDN 节点，可在节点管理中重新启用。</p>
    <p v-if="detail.kind === 'workflow' && isActive(detail)" class="muted">进入下一阶段时会自动补充待处理数量。</p>

    <div v-if="detail.report?.results?.length" class="stack">
      <div class="toolbar">
        <h3>逐节点检测结果</h3>
        <label class="check"><input v-model="onlyProblems" type="checkbox" @change="resultsPage = 1" /> 只看未通过</label>
      </div>
      <template v-if="visibleResults.length">
        <div v-if="desktop" class="table-wrap desktop-only">
          <table class="data-table">
            <thead><tr><th>节点 / 地址</th><th>测试项目</th><th>结果</th><th>延迟</th><th>下载速度</th><th>评分</th></tr></thead>
            <tbody>
              <tr v-for="row in visibleResults" :key="String(row.node_id)">
                <td>
                  <button v-if="typeof row.node_id === 'number'" type="button" class="text-button" @click="detailNodeId = row.node_id">{{ row.node_name }}</button>
                  <span v-else>{{ row.node_name }}</span>
                  <small class="mono muted block">{{ typeof row.port === 'number' ? endpoint(String(row.host), row.port) : row.host }}</small>
                </td>
                <td>{{ protocolLabel(String(row.protocol)) }} · {{ phase(row) }}</td>
                <td><span class="state-chip" :data-state="row.status">{{ stateLabel(String(row.status)) }}</span><small v-if="row.http_status" class="muted block">HTTP {{ row.http_status }}</small><small v-if="row.failure" class="muted block">{{ diagnosticLabel(String(row.failure)) }}</small></td>
                <td>{{ metric(number(row.latency), ' ms') }}</td><td>{{ metric(number(row.speed), ' Mbps') }}</td><td>{{ metric(number(row.score)) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-else class="mobile-card-list mobile-only">
          <article v-for="row in visibleResults" :key="String(row.node_id)" class="mobile-card">
            <div class="mobile-card-head">
              <button v-if="typeof row.node_id === 'number'" type="button" class="text-button mobile-card-title" @click="detailNodeId = row.node_id">{{ row.node_name }}</button>
              <strong v-else class="mobile-card-title">{{ row.node_name }}</strong>
              <span class="state-chip" :data-state="row.status">{{ stateLabel(String(row.status)) }}</span>
            </div>
            <div class="mobile-card-address mono">
              <span>{{ typeof row.port === 'number' ? endpoint(String(row.host), row.port) : row.host }}</span>
            </div>
            <div class="mobile-card-metrics">
              <span>{{ protocolLabel(String(row.protocol)) }} · {{ phase(row) }}</span>
              <span>延迟 <strong>{{ metric(number(row.latency), ' ms') }}</strong></span>
              <span v-if="number(row.speed) != null">下载 <strong>{{ metric(number(row.speed), ' Mbps') }}</strong></span>
              <span>评分 <strong>{{ metric(number(row.score)) }}</strong></span>
            </div>
            <small v-if="row.failure || row.http_status" class="muted">
              <template v-if="row.http_status">HTTP {{ row.http_status }} </template>
              <template v-if="row.failure">{{ diagnosticLabel(String(row.failure)) }}</template>
            </small>
          </article>
        </div>
      </template>
      <p v-else class="muted">本次检测的节点均已通过。</p>
      <div v-if="pages > 1" class="table-footer">
        <span>第 {{ resultsPage }} / {{ pages }} 页 · {{ results.length }} 个节点</span>
        <div class="toolbar">
          <button type="button" class="button compact-btn" :disabled="resultsPage === 1" @click="resultsPage--">上一页</button>
          <button type="button" class="button compact-btn" :disabled="resultsPage >= pages" @click="resultsPage++">下一页</button>
        </div>
      </div>
    </div>

    <template v-if="detail.report?.comparison?.length">
      <div v-if="desktop" class="table-wrap desktop-only">
        <table class="data-table">
          <caption>同条件历史对比</caption>
          <thead><tr><th>检测条件</th><th>新增</th><th>仍可用</th><th>改善</th><th>下降</th><th>失效</th><th>未入本轮</th></tr></thead>
          <tbody>
            <tr v-for="group in detail.report.comparison" :key="group.scope">
              <td :title="group.scope">{{ comparisonLabel(group.scope) }}</td>
              <td>{{ group.new }}</td><td>{{ group.stable }}</td>
              <td>{{ group.improved }}</td><td>{{ group.worse }}</td><td>{{ group.lost }}</td><td>{{ group.disappeared }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-else class="mobile-card-list mobile-only">
        <h3>同条件历史对比</h3>
        <article v-for="group in detail.report.comparison" :key="group.scope" class="mobile-card">
          <div class="mobile-card-head"><strong class="mobile-card-title">{{ comparisonLabel(group.scope) }}</strong></div>
          <div class="mobile-card-metrics">
            <span>新增 <strong>{{ group.new }}</strong></span>
            <span>仍可用 <strong>{{ group.stable }}</strong></span>
            <span>改善 <strong>{{ group.improved }}</strong></span>
            <span>下降 <strong>{{ group.worse }}</strong></span>
            <span>失效 <strong>{{ group.lost }}</strong></span>
            <span>未入本轮 <strong>{{ group.disappeared }}</strong></span>
          </div>
        </article>
      </div>
    </template>

    <template v-for="group in detail.report?.comparison" :key="group.scope">
      <p v-if="group.recommendations_kept" class="muted">{{ comparisonLabel(group.scope) }} 本轮没有通过的结果，已保留上次推荐记录。</p>
      <details v-else-if="group.rank_changes?.length">
        <summary>排名变化（{{ group.rank_changes.length }}） · {{ comparisonLabel(group.scope) }}</summary>
        <ul><li v-for="item in group.rank_changes" :key="item.node_id">{{ item.name || ('节点 #' + item.node_id) }}：{{ item.previous_rank ?? '未入榜' }} → {{ item.rank ?? '未入榜' }}</li></ul>
      </details>
    </template>

    <template v-if="detail.report?.details?.length">
      <div v-if="desktop" class="table-wrap desktop-only">
        <table class="data-table">
          <caption>来源刷新与 IP 质量</caption>
          <thead><tr><th>对象</th><th>结果</th><th>说明</th></tr></thead>
          <tbody>
            <tr v-for="(item, index) in detail.report.details" :key="index">
              <td>{{ item.source ? (item.source_name ?? '来源 #' + item.source) : item.ip ?? item.host }}<small v-if="item.location" class="muted block">{{ locationLabel(item.location as Location) }}{{ item.asn ? ' · ' + item.asn : '' }}</small></td>
              <td>{{ diagnosticLabel(value(item, 'status')) }}</td>
              <td>
                {{ reportSummary(item) }}
                <ul v-if="item.providers && typeof item.providers === 'object'" class="plain-list">
                  <li v-for="(status, provider) in item.providers" :key="provider">{{ qualityProviderLabel(String(provider)) }} · {{ diagnosticLabel(String(status)) }}</li>
                </ul>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-else class="mobile-card-list mobile-only">
        <h3>来源刷新与 IP 质量</h3>
        <article v-for="(item, index) in detail.report.details" :key="index" class="mobile-card">
          <div class="mobile-card-head">
            <strong class="mobile-card-title">{{ item.source ? (item.source_name ?? '来源 #' + item.source) : item.ip ?? item.host }}</strong>
            <span class="state-chip" :data-state="String(item.status ?? 'untested')">{{ diagnosticLabel(value(item, 'status')) }}</span>
          </div>
          <small v-if="item.location" class="muted">{{ locationLabel(item.location as Location) }}{{ item.asn ? ' · ' + item.asn : '' }}</small>
          <p>{{ reportSummary(item) }}</p>
          <ul v-if="item.providers && typeof item.providers === 'object'" class="plain-list muted">
            <li v-for="(status, provider) in item.providers" :key="provider">{{ qualityProviderLabel(String(provider)) }} · {{ diagnosticLabel(String(status)) }}</li>
          </ul>
        </article>
      </div>
    </template>

    <details v-if="detail.events?.length">
      <summary>最近事件（{{ detail.events.length }}）</summary>
      <ol>
        <li v-for="event in detail.events" :key="event.id">
          <strong>{{ events[event.event] ?? event.event }}</strong> · <time>{{ dateLabel(event.time) }}</time>
          <span v-if="eventSummary(event)"> · {{ eventSummary(event) }}</span>
        </li>
      </ol>
    </details>
  </section>

  <section class="panel">
    <h2>任务记录</h2>
    <template v-if="tasks.length">
      <div v-if="desktop" class="table-wrap desktop-only">
        <table class="data-table">
          <thead><tr><th>任务</th><th>状态</th><th>进度</th><th>成功 / 失败</th><th>创建时间</th><th>操作</th></tr></thead>
          <tbody>
            <tr v-for="task in tasks" :key="task.id">
              <td>#{{ task.id }} · {{ kinds[task.kind] ?? task.kind }}</td>
              <td><span class="state-chip" :data-state="task.state">{{ stateLabel(task.state) }}</span></td>
              <td><progress v-if="task.total" :value="task.done" :max="task.total" :aria-label="'任务 ' + task.id + ' 进度'" /> {{ task.done }} / {{ task.total || '—' }}</td>
              <td>{{ task.succeeded }} / {{ task.failed }}</td>
              <td>{{ dateLabel(task.created) }}</td>
              <td>
                <div class="toolbar">
                  <button type="button" class="button quiet" @click="openHistory(task.id)">详情</button>
                  <button v-if="isActive(task)" type="button" class="button danger" :disabled="busy" @click="cancel(task.id)">停止</button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-else class="mobile-card-list mobile-only">
        <article v-for="task in tasks" :key="task.id" class="mobile-card">
          <div class="mobile-card-head">
            <button type="button" class="text-button mobile-card-title" @click="openHistory(task.id)">#{{ task.id }} · {{ kinds[task.kind] ?? task.kind }}</button>
            <span class="state-chip" :data-state="task.state">{{ stateLabel(task.state) }}</span>
          </div>
          <div class="mobile-card-metrics">
            <span>进度 <strong>{{ task.done }} / {{ task.total || '—' }}</strong></span>
            <span>成功 <strong>{{ task.succeeded }}</strong></span>
            <span>失败 <strong>{{ task.failed }}</strong></span>
          </div>
          <div class="mobile-card-foot">
            <small class="muted">{{ dateLabel(task.created) }}</small>
            <div class="toolbar">
              <button type="button" class="button compact-btn" @click="openHistory(task.id)">详情</button>
              <button v-if="isActive(task)" type="button" class="button danger compact-btn" :disabled="busy" @click="cancel(task.id)">停止</button>
            </div>
          </div>
        </article>
      </div>
    </template>
    <p v-else class="empty-state">暂无检测任务。</p>
  </section>

  <NodeDetail v-if="detailNodeId !== undefined" :id="detailNodeId" @close="detailNodeId = undefined" />
</template>
