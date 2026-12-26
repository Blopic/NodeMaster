<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, reactive, ref, shallowRef, watch } from 'vue'
import { useDesktop } from '../useDesktop'
import { Activity, ArrowDownToLine, ArrowRight, Check, ChevronLeft, ChevronRight, CircleCheck, Cloud, Copy, ListFilter, Network, Radio, Upload } from 'lucide-vue-next'
import FilterChoices from '../components/FilterChoices.vue'
import ExportDialog from '../components/ExportDialog.vue'
import NodeDetail from '../components/NodeDetail.vue'
import RegionLatencyInput from '../components/RegionLatencyInput.vue'
import RelayCapabilities from '../components/RelayCapabilities.vue'
import { copyText, copyableAddress, countryFilterKey, countryLabel, dateLabel, detectionLevelLabel, distinctAlternateLocation, errorMessage, filterParams, ipTypeLabel, ipTypes, isAbortError, isActive, localTimezoneLabel, locationLabel, locationSourceLabel, metric, networkWarningMessage, readFilterPreset, recommendationBadge, recommendationLabels, suggestionEmptyMessage, relayModeFilters, request, stateLabel, taskKinds, writeFilterPreset, type Filters, type NetworkNode, type RecommendationWeights, type RegionFilterDiagnostics, type SuggestionGroup, type SuggestionMode, type Summary, type Task } from '../api'

const emit = defineEmits<{ nodes: [filters?: Record<string, string | boolean>]; task: [id: number]; import: [] }>()
const stats = ref<Summary>()
const tasks = ref<Task[]>([])
const error = ref('')
type Suggestion = NetworkNode & { combined_score?: number; recommendation_parts?: Partial<RecommendationWeights> }
const desktop = useDesktop()
const suggestions = shallowRef<Suggestion[]>([])
const suggestionTotal = ref(0)
const suggestionError = ref('')
const filterDiagnostics = ref<RegionFilterDiagnostics>()
const presetError = ref('')
const group = ref<SuggestionGroup>('cdn')
const filterForm = ref<HTMLFormElement>()
const restoringPresets = ref(true)
const mobileFilterOpen = ref(false)
const copiedRowId = ref<number>()
let copyResetTimer = 0

const newPreset = () => ({
  mode: 'combined' as SuggestionMode,
  filters: {
    country: [] as string[], ip_type: [] as string[], max_latency: '', min_speed: '',
    min_success: '', min_quality_score: '', per_region_limit: '', region_latency_limits: '', relay_mode: '',
  },
})
const presets = reactive({ cdn: newPreset(), turn: newPreset(), turn_server: newPreset() })
const groups = Object.keys(presets) as SuggestionGroup[]
const presetPath = (key: SuggestionGroup) => '/api/suggestions/filter-preset?group=' + key
const mode = computed({
  get: () => presets[group.value].mode,
  set: value => { presets[group.value].mode = value },
})
const filters = computed(() => presets[group.value].filters)
const regionOptions = ref<{ value: string; label: string }[]>([])
const availableRegions = computed(() => {
  const options = new Map(regionOptions.value.map(row => [row.value, row.label]))
  for (const country of filters.value.country) {
    if (!options.has(country)) options.set(country, countryLabel(country))
  }
  return Array.from(options, ([value, label]) => ({ value, label }))
})
const weights = ref<RecommendationWeights>()
const detail = ref<number>()
const scores = computed(() => Object.entries(recommendationLabels) as [keyof RecommendationWeights, string][])
const visibleScores = computed(() => scores.value.filter(([key]) => key !== 'speed' || applied.value.group === 'cdn'))
const suggestionBusy = ref(true)
const page = ref(1)
const pageSize = ref(1)
const pages = computed(() => Math.max(1, Math.ceil(suggestionTotal.value / pageSize.value)))
const delivery = ref<'copy' | 'download'>()
const deliveryMessage = ref('')
const hideNetworkWarning = ref(false)
const networkWarning = computed(() => hideNetworkWarning.value ? '' : networkWarningMessage(stats.value?.network_status))

const thresholdCount = computed(() => {
  const f = filters.value
  const keys = group.value === 'cdn'
    ? (['max_latency', 'min_speed', 'region_latency_limits', 'min_success', 'min_quality_score', 'per_region_limit'] as const)
    : (['max_latency', 'min_success', 'min_quality_score', 'per_region_limit'] as const)
  return keys.reduce((count, key) => count + (String(f[key] ?? '').trim() !== '' ? 1 : 0), 0)
})

const alternateLocation = (row: NetworkNode) => distinctAlternateLocation(row.location, row.alternate_location ?? row.database_location)
const hasDbipAttribution = computed(() =>
  suggestions.value.some(row => row.location?.provider === 'dbip' || alternateLocation(row)?.provider === 'dbip'),
)

function makeQuery() {
  const fields = Object.entries(filters.value)
    .filter(([key, value]) => (Array.isArray(value) ? value.length : value !== '') && (key !== 'min_speed' || group.value === 'cdn') && !(group.value === 'cdn' && key === 'ip_type'))
    .map(([key, value]) => [key, Array.isArray(value) ? [...value] : value])
  return { group: group.value, mode: mode.value, filters: Object.fromEntries(fields) as Filters }
}

const applied = ref({ ...makeQuery(), offset: 0 })
function queryKey({ group, mode, filters }: ReturnType<typeof makeQuery>) {
  return JSON.stringify({ group, mode, filters })
}
const draftKey = computed(() => queryKey(makeQuery()))
const appliedKey = computed(() => queryKey(applied.value))
const hasUnappliedChanges = computed(() => !restoringPresets.value && !suggestionBusy.value && draftKey.value !== appliedKey.value)
let pendingQueryKey: string | undefined
let initialQueryComplete = false

const deliveryScopes = computed(() => [
  { label: '当前显示项（' + suggestions.value.length + ' 个）', selection: { recommendation: { ...applied.value, limit: pageSize.value } } },
  ...(suggestionTotal.value > suggestions.value.length ? [{
    label: '全部符合条件（' + suggestionTotal.value + ' 个）',
    selection: { recommendation: { ...applied.value, all_matches: true } },
  }] : []),
])

const view = new AbortController()
let suggestionRequest: AbortController | undefined
let timer = 0
let autoRecommendTimer = 0
let polling = false
const tzLabel = localTimezoneLabel()

const sum = (fn: (row: Summary['groups'][number]) => boolean) => stats.value?.groups.reduce((total, row) => total + (fn(row) ? row.count : 0), 0) ?? 0
const total = computed(() => sum(() => true))
const passed = computed(() => sum(row => row.status === 'passed'))
const partial = computed(() => sum(row => row.status === 'partial'))
const failed = computed(() => sum(row => row.status === 'failed'))
const average = computed(() => {
  const rows = stats.value?.groups.filter(row => row.status === 'passed' && row.latency != null) ?? []
  const count = rows.reduce((value, row) => value + row.count, 0)
  return count ? rows.reduce((value, row) => value + (row.latency ?? 0) * row.count, 0) / count : null
})
const latest = computed(() => stats.value?.groups.map(row => row.tested ?? '').sort().at(-1))
const active = computed(() => stats.value?.tasks.filter(item => isActive(item.state)).reduce((value, row) => value + row.count, 0) ?? 0)

const cards = computed(() => [
  { title: '节点总数', value: total.value, icon: Network, hint: '已保存的所有节点', tone: 'accent', filters: {} },
  { title: 'CDN 候选 IP', value: sum(row => row.protocol === 'cdn'), icon: Cloud, hint: 'IPv4 与 IPv6 候选', tone: 'blue', filters: { protocol: 'cdn' } },
  { title: 'TURN / STUN', value: sum(row => ['turn', 'turns', 'stun'].includes(row.protocol)), icon: Radio, hint: '中继与协议探测', tone: 'slate', filters: { group: 'turn' } },
  { title: '检测通过', value: passed.value, icon: CircleCheck, hint: '失败 ' + failed.value + ' · 部分通过 ' + partial.value, tone: 'green', filters: { status: 'passed' } },
])

const distribution = computed(() => [
  { label: '通过', value: passed.value, state: 'passed' },
  { label: '部分通过', value: partial.value, state: 'partial' },
  { label: '失败', value: failed.value, state: 'failed' },
  { label: '未检测或仅管理', value: Math.max(0, total.value - passed.value - partial.value - failed.value), state: 'untested' },
])

const distributionRects = computed(() => {
  const sumVal = distribution.value.reduce((acc, item) => acc + item.value, 0)
  if (!sumVal) return []
  let cursor = 0
  return distribution.value
    .filter(item => item.value > 0)
    .map(item => {
      const width = (item.value / sumVal) * 1000
      const rect = { state: item.state, x: cursor, width }
      cursor += width
      return rect
    })
})

function scheduleNextPoll() {
  window.clearTimeout(timer)
  if (view.signal.aborted || document.visibilityState === 'hidden') return
  const delay = active.value > 0 ? 4000 : 15000
  timer = window.setTimeout(async () => {
    await reload()
    scheduleNextPoll()
  }, delay)
}

function onVisibilityChange() {
  if (document.visibilityState === 'visible') {
    void reload().finally(scheduleNextPoll)
  } else {
    window.clearTimeout(timer)
  }
}

async function reload() {
  if (polling || view.signal.aborted) return
  polling = true
  try {
    const options = { signal: view.signal }
    const [summary, recent] = await Promise.all([request<Summary>('/api/summary', options), request<Task[]>('/api/tasks?progress_only=true', options)])
    stats.value = summary
    tasks.value = recent
    error.value = ''
  } catch (e) { if (!view.signal.aborted && !isAbortError(e)) error.value = errorMessage(e) }
  finally { polling = false }
}

async function persistCurrentPreset(query: ReturnType<typeof makeQuery>) {
  if (restoringPresets.value || !filterForm.value?.checkValidity()) return
  presetError.value = ''
  try { await writeFilterPreset(presetPath(query.group), { filters: query.filters, mode: query.mode }) }
  catch (e) { if (group.value === query.group) presetError.value = errorMessage(e) }
}

async function recommend(query: typeof applied.value, nextPage: number, persist = false): Promise<boolean> {
  suggestionRequest?.abort()
  const controller = new AbortController()
  suggestionRequest = controller
  pendingQueryKey = queryKey(query)
  suggestionBusy.value = true
  suggestionError.value = ''
  deliveryMessage.value = ''
  try {
    const params = filterParams({ group: query.group, mode: query.mode, offset: query.offset, ...query.filters })
    const data = await request<{ total: number; items: Suggestion[]; page_size: number; weights?: RecommendationWeights; filter_diagnostics?: RegionFilterDiagnostics }>('/api/suggestions?' + params, { signal: controller.signal })
    if (!controller.signal.aborted) {
      const lastPage = Math.max(1, Math.ceil(data.total / data.page_size))
      if (nextPage > lastPage) {
        return recommend({ ...query, offset: (lastPage - 1) * data.page_size }, lastPage, persist)
      }
      suggestions.value = data.items
      suggestionTotal.value = data.total
      page.value = nextPage
      pageSize.value = data.page_size
      weights.value = data.weights
      filterDiagnostics.value = data.filter_diagnostics
      applied.value = query
      initialQueryComplete = true
      if (persist) void persistCurrentPreset(query)
      return true
    }
  } catch (e) {
    if (!controller.signal.aborted && !isAbortError(e)) {
      suggestionError.value = errorMessage(e)
      if (query.group !== applied.value.group) { suggestions.value = []; suggestionTotal.value = 0 }
    }
  } finally {
    if (suggestionRequest === controller) {
      suggestionRequest = undefined
      pendingQueryKey = undefined
      suggestionBusy.value = false
    }
  }
  return false
}

function applyRecommendations() {
  window.clearTimeout(autoRecommendTimer)
  if (!filterForm.value || filterForm.value.reportValidity()) {
    const query = makeQuery()
    if (pendingQueryKey !== draftKey.value) void recommend({ ...query, offset: 0 }, 1, true)
  }
}

function scheduleAutoRecommend() {
  if (restoringPresets.value) return
  window.clearTimeout(autoRecommendTimer)
  if (pendingQueryKey === draftKey.value) return
  suggestionRequest?.abort()
  autoRecommendTimer = window.setTimeout(() => {
    if (restoringPresets.value || view.signal.aborted) return
    const query = makeQuery()
    if (initialQueryComplete && draftKey.value === appliedKey.value) return
    if (filterForm.value && !filterForm.value.checkValidity()) return
    if (pendingQueryKey !== draftKey.value) void recommend({ ...query, offset: 0 }, 1, true)
  }, 300)
}

async function openDelivery(kind: 'copy' | 'download') {
  window.clearTimeout(autoRecommendTimer)
  const query = makeQuery()
  if (draftKey.value !== appliedKey.value) {
    if (filterForm.value && !filterForm.value.reportValidity()) return
    if (!(await recommend({ ...query, offset: 0 }, 1, true))) return
    if (draftKey.value !== appliedKey.value || !suggestions.value.length) return
  }
  delivery.value = kind
}

watch(draftKey, scheduleAutoRecommend)

function resetRecommendations() {
  Object.assign(presets[group.value], newPreset())
  applyRecommendations()
}

function showPage(next: number) {
  void recommend({ ...applied.value, offset: (next - 1) * pageSize.value }, next)
}

function deliveryDone(text: string) {
  delivery.value = undefined
  deliveryMessage.value = text
}

async function copyAddress(row: NetworkNode) {
  const address = copyableAddress(row)
  try {
    await copyText(address)
    copiedRowId.value = row.id
    window.clearTimeout(copyResetTimer)
    copyResetTimer = window.setTimeout(() => { copiedRowId.value = undefined }, 1800)
  } catch (e) { deliveryMessage.value = errorMessage(e) }
}

let regionRequest: AbortController | null = null

async function loadRegions(current: SuggestionGroup) {
  regionRequest?.abort()
  const controller = new AbortController()
  regionRequest = controller
  regionOptions.value = []
  try {
    const regions = await request<{ country: string | null; count: number }[]>('/api/nodes/regions?workspace=' + (current === 'cdn' ? 'cdn' : 'turn'), { signal: controller.signal })
    if (!controller.signal.aborted && !view.signal.aborted && current === group.value) {
      regionOptions.value = regions.map(row => ({ value: row.country ?? 'unknown', label: countryLabel(row.country) }))
    }
  } catch (e) {
    if (!controller.signal.aborted && !view.signal.aborted && !isAbortError(e) && current === group.value) {
      suggestionError.value = errorMessage(e)
    }
  } finally {
    if (regionRequest === controller) regionRequest = null
  }
}

watch(group, current => {
  window.clearTimeout(autoRecommendTimer)
  void recommend({ ...makeQuery(), offset: 0 }, 1)
  void loadRegions(current)
})

async function restorePreset(current: SuggestionGroup) {
  const saved = await readFilterPreset<{ mode: SuggestionMode; filters: Filters }>(presetPath(current))
  const fields = presets[current].filters
  presets[current].mode = saved.mode
  for (const key of ['country', 'ip_type'] as const) {
    const value = saved.filters[key]
    const choices = Array.isArray(value) ? value : typeof value === 'string' ? [value] : []
    fields[key] = key === 'country' ? [...new Set(choices.map(countryFilterKey))] : choices
  }
  for (const key of ['max_latency', 'min_speed', 'min_success', 'min_quality_score', 'per_region_limit', 'region_latency_limits', 'relay_mode'] as const) {
    const value = saved.filters[key]
    if (typeof value === 'number' || typeof value === 'string') fields[key] = String(value)
  }
}

onMounted(async () => {
  document.addEventListener('visibilitychange', onVisibilityChange)
  void reload().finally(scheduleNextPoll)
  void loadRegions(group.value)
  const restored = await Promise.allSettled(groups.map(restorePreset))
  const failure = restored.find(result => result.status === 'rejected')
  if (failure?.status === 'rejected') presetError.value = errorMessage(failure.reason)
  await nextTick()
  if (view.signal.aborted) return
  restoringPresets.value = false
  void recommend({ ...makeQuery(), offset: 0 }, 1)
})

onUnmounted(() => {
  view.abort()
  suggestionRequest?.abort()
  regionRequest?.abort()
  document.removeEventListener('visibilitychange', onVisibilityChange)
  window.clearTimeout(timer)
  window.clearTimeout(autoRecommendTimer)
  window.clearTimeout(copyResetTimer)
})
</script>

<template>
  <p v-if="error" class="error-text" role="alert">{{ error }}</p>
  <div v-if="networkWarning" class="warning-banner" role="status">
    <span>{{ networkWarning }}</span>
    <button type="button" class="button quiet compact-btn" @click="hideNetworkWarning = true">忽略提示</button>
  </div>

  <div class="stat-grid">
    <button v-for="card in cards" :key="card.title" type="button" class="stat" @click="emit('nodes', card.filters as Record<string, string>)">
      <span class="stat-top">
        <span>{{ card.title }}</span>
        <span class="stat-icon" :data-tone="card.tone"><component :is="card.icon" :size="18" aria-hidden="true" /></span>
      </span>
      <strong>{{ stats ? card.value : '—' }}</strong>
      <small>{{ card.hint }}</small>
    </button>
  </div>

  <div class="overview-grid">
    <section class="panel status-panel">
      <div>
        <header class="panel-heading">
          <div><h2>检测概况</h2><p class="muted">基于每个节点的最近一次实测结果汇总</p></div>
          <span class="stat-icon" data-tone="accent"><Activity :size="17" aria-hidden="true" /></span>
        </header>
        <div class="status-summary">
          <strong>{{ total ? Math.round(passed / total * 100) + '%' : '—' }}</strong>
          <span class="muted">全部节点通过率</span>
        </div>
        <svg class="distribution-svg" viewBox="0 0 1000 10" preserveAspectRatio="none" aria-hidden="true">
          <rect
            v-for="seg in distributionRects"
            :key="seg.state"
            :x="seg.x"
            y="0"
            :width="seg.width"
            height="10"
            :data-state="seg.state"
          />
        </svg>
        <ul class="legend">
          <li v-for="item in distribution" :key="item.state">
            <i :data-state="item.state" aria-hidden="true"></i>{{ item.label }} <strong>{{ item.value }}</strong>
          </li>
        </ul>
      </div>
      <dl class="overview-notes">
        <div><dt>通过节点平均延迟</dt><dd>{{ metric(average, ' ms') }}</dd></div>
        <div><dt>最近检测（{{ tzLabel }}）</dt><dd>{{ dateLabel(latest) }}</dd></div>
        <div>
          <dt>IP 风险参考分 ≥ 80</dt>
          <dd><button class="text-button" type="button" @click="emit('nodes', { min_quality_score: '80', enabled: 'true' })">{{ stats?.high_ip_quality ?? '—' }}</button></dd>
        </div>
      </dl>
    </section>

    <section class="panel">
      <header class="panel-heading">
        <div><h2>近期任务</h2><p class="muted">当前有 {{ active }} 项等待或执行中</p></div>
        <a class="button quiet compact-btn" href="#tasks">查看全部 <ArrowRight :size="14" aria-hidden="true" /></a>
      </header>
      <ul v-if="tasks.length" class="activity-list">
        <li v-for="task in tasks.slice(0, 4)" :key="task.id">
          <button class="activity-row" type="button" @click="emit('task', task.id)">
            <span class="activity-icon"><Activity :size="16" aria-hidden="true" /></span>
            <span class="activity-name"><strong>{{ taskKinds[task.kind] }}</strong><small>{{ dateLabel(task.created) }} · #{{ task.id }}</small></span>
            <span class="state-chip" :data-state="task.state">{{ stateLabel(task.state) }}</span>
          </button>
        </li>
      </ul>
      <div v-else class="empty-state">
        <span class="empty-icon"><Activity :size="20" aria-hidden="true" /></span>
        <strong>暂无任务记录</strong>
        <span>导入节点后可按需启动连通与速度检测。</span>
        <button type="button" class="button" @click="emit('import')"><Upload :size="15" aria-hidden="true" /> 导入节点</button>
      </div>
    </section>
  </div>

  <section class="panel recommendation-panel">
    <header class="panel-heading">
      <div><h2>候选推荐</h2><p class="muted">仅展示最近一次对应检测通过的节点。</p></div>
      <a href="#settings-ranking" class="button quiet compact-btn">调整推荐权重 <ArrowRight :size="14" aria-hidden="true" /></a>
    </header>
    <form ref="filterForm" class="stack filters" :inert="restoringPresets" @submit.prevent="applyRecommendations">
      <div class="toolbar">
        <label class="field">推荐范围
          <select v-model="group">
            <option value="cdn">CDN / 优选节点</option>
            <option value="turn">TURN 中继</option>
            <option value="turn_server">TURN / STUN 服务</option>
          </select>
        </label>
        <label class="field">排序方式
          <select v-model="mode" @change="applyRecommendations">
            <option value="combined">综合候选推荐</option>
            <option value="overall">基础测速评分</option>
            <option value="latency">最低延迟</option>
            <option value="stability">最高稳定性</option>
            <option value="quality">IP 风险参考分</option>
          </select>
        </label>
        <div class="filter-bar-controls" :class="{ 'is-open': mobileFilterOpen }">
          <FilterChoices v-model="filters.country" label="地区" :options="availableRegions" />
          <FilterChoices v-if="group !== 'cdn'" v-model="filters.ip_type" label="IP 类型" :options="Object.entries(ipTypes).map(([value, label]) => ({ value, label }))" />
          <label v-if="group !== 'cdn'" class="inline-select-field">
            <span>验证方式</span>
            <select v-model="filters.relay_mode">
              <option value="">全部</option>
              <option v-for="(label, m) in relayModeFilters" :key="m" :value="m">{{ label }}</option>
            </select>
          </label>
        </div>
        <button type="button" class="button mobile-only" :aria-expanded="mobileFilterOpen" @click="mobileFilterOpen = !mobileFilterOpen">
          <ListFilter :size="15" aria-hidden="true" /> 更多条件
        </button>
        <button type="submit" class="button primary" :disabled="suggestionBusy">筛选推荐</button>
        <button v-if="thresholdCount || filters.country.length || filters.ip_type.length || filters.relay_mode" type="button" class="button" :disabled="suggestionBusy" @click="resetRecommendations">重置</button>
        <button type="button" class="button" :disabled="suggestionBusy || !suggestions.length" @click="openDelivery('copy')"><Copy :size="15" aria-hidden="true" /> 批量复制</button>
        <button type="button" class="button" :disabled="suggestionBusy || !suggestions.length" @click="openDelivery('download')"><ArrowDownToLine :size="16" aria-hidden="true" /> 批量导出</button>
      </div>
      <details>
        <summary>性能门槛与地区择优<span v-if="thresholdCount" class="filter-count">{{ thresholdCount }}</span></summary>
        <div class="form-grid advanced-filters">
          <label class="field">最大延迟（ms）<input v-model="filters.max_latency" type="number" min="0" step="any" /></label>
          <label v-if="group === 'cdn'" class="field">最低下载速度（Mbps）<input v-model="filters.min_speed" type="number" min="0" step="any" /></label>
          <label class="field">最低成功率（%）<input v-model="filters.min_success" type="number" min="0" max="100" step="any" /></label>
          <label class="field">最低 IP 风险参考分<input v-model="filters.min_quality_score" type="number" min="0" max="100" step="any" /></label>
          <label class="field span-2">每地区择优数量
            <input v-model="filters.per_region_limit" type="number" min="0" step="1" placeholder="留空或填 0 表示不限…" />
          </label>
          <RegionLatencyInput v-if="group === 'cdn'" v-model="filters.region_latency_limits" />
        </div>
      </details>
    </form>

    <div v-if="hasUnappliedChanges" class="unapplied-hint" role="status">
      <span>推荐筛选尚未生效。结果更新后会自动保存条件。</span>
      <button type="button" class="button primary compact-btn" @click="applyRecommendations">立即应用</button>
    </div>

    <p v-if="applied.mode === 'combined' && weights" class="muted">
      权重：{{ scores.map(([key, label]) => label + ' ' + weights?.[key]).join(' · ') }}。
    </p>
    <p v-if="presetError" class="error-text" role="alert">{{ presetError }}</p>
    <p v-if="suggestionError" class="error-text" role="alert">{{ suggestionError }}</p>
    <p v-if="deliveryMessage" class="notice" role="status">{{ deliveryMessage }}</p>
    <div v-if="suggestionBusy" class="empty-state" role="status">正在加载推荐…</div>

    <template v-else-if="suggestions.length">
      <p class="muted" role="status">已显示 {{ suggestions.length }} 个，共 {{ suggestionTotal }} 个符合条件</p>

      <div v-if="desktop" class="table-wrap desktop-only">
        <table class="data-table">
          <thead>
            <tr>
              <th>排名</th>
              <th>节点</th>
              <th>地区<span v-if="applied.group !== 'cdn'"> / IP 类型</span></th>
              <th>延迟</th>
              <th v-if="applied.group === 'cdn'">下载速度</th>
              <th>成功率</th>
              <th>{{ { combined: '综合分', overall: '测速评分', stability: '稳定性分', latency: '检测等级', quality: 'IP 风险参考分' }[applied.mode] }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(row, index) in suggestions" :key="row.id">
              <td>#{{ applied.offset + index + 1 }}</td>
              <td>
                <div class="node-cell-stack">
                  <button type="button" class="text-button" @click="detail = row.id">{{ row.name }}</button>
                  <button type="button" class="address-copy mono" title="复制节点地址" :aria-label="'复制 ' + copyableAddress(row)" @click="copyAddress(row)">
                    <span>{{ copyableAddress(row) }}</span>
                    <Check v-if="copiedRowId === row.id" :size="13" aria-hidden="true" />
                    <Copy v-else :size="13" aria-hidden="true" />
                    <span v-if="copiedRowId === row.id" class="copied-tag">已复制</span>
                  </button>
                  <RelayCapabilities v-if="row.protocol === 'turn' || row.protocol === 'turns'" :capabilities="row.relay_capabilities" />
                </div>
              </td>
              <td>
                <span>{{ row.location ? locationLabel(row.location) : '地区未知' }}</span>
                <small v-if="locationSourceLabel(row.location)" class="muted block">主来源：{{ locationSourceLabel(row.location) }}</small>
                <small v-if="alternateLocation(row) && locationSourceLabel(alternateLocation(row))" class="muted block">辅助来源：{{ locationSourceLabel(alternateLocation(row)) }} · {{ locationLabel(alternateLocation(row)) }}</small>
                <small v-if="applied.group !== 'cdn'" class="muted block">{{ ipTypeLabel(row.ip_type) }}</small>
              </td>
              <td>{{ metric(row.latency, ' ms') }}</td>
              <td v-if="applied.group === 'cdn'">{{ metric(row.speed, ' Mbps') }}</td>
              <td>{{ metric(row.success_rate, '%') }}</td>
              <td v-if="applied.mode === 'combined'">
                <strong>{{ metric(row.combined_score) }}</strong>
                <small v-for="([key, label]) in visibleScores" :key="key" class="muted block">
                  {{ label }} {{ row.recommendation_parts?.[key] == null ? '暂无数据' : metric(row.recommendation_parts[key]) }}
                </small>
              </td>
              <td v-else>{{ applied.mode === 'latency' ? detectionLevelLabel(row.level, row.relay_mode) : metric(applied.mode === 'quality' ? row.quality_score : applied.mode === 'stability' ? row.combined_score : row.score) }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-else class="mobile-card-list mobile-only">
        <article v-for="(row, index) in suggestions" :key="row.id" class="mobile-card">
          <div class="mobile-card-head">
            <button type="button" class="text-button mobile-card-title" @click="detail = row.id">#{{ applied.offset + index + 1 }} · {{ row.name }}</button>
            <span class="state-chip" data-state="passed">
              {{ recommendationBadge(row, applied.mode) }}
            </span>
          </div>
          <div class="mobile-card-address mono">
            <span>{{ copyableAddress(row) }}</span>
            <button type="button" class="button compact-btn" :aria-label="'复制 ' + copyableAddress(row)" @click="copyAddress(row)">
              <Check v-if="copiedRowId === row.id" :size="13" aria-hidden="true" />
              <Copy v-else :size="13" aria-hidden="true" />
              {{ copiedRowId === row.id ? '已复制' : '复制' }}
            </button>
          </div>
          <div class="mobile-card-metrics">
            <span>{{ row.location ? locationLabel(row.location) : '地区未知' }}</span>
            <span>延迟 <strong>{{ metric(row.latency, ' ms') }}</strong></span>
            <span v-if="applied.group === 'cdn'">下载 <strong>{{ metric(row.speed, ' Mbps') }}</strong></span>
            <span>成功率 <strong>{{ metric(row.success_rate, '%') }}</strong></span>
          </div>
        </article>
      </div>

      <p v-if="hasDbipAttribution" class="attribution-footnote">
        地区数据包含 <a href="https://db-ip.com" target="_blank" rel="noreferrer">IP Geolocation by DB-IP</a>（CC BY 4.0）
      </p>

      <footer v-if="pages > 1" class="table-footer">
        <span>第 {{ page }} / {{ pages }} 页 · 每页 {{ pageSize }} 条</span>
        <div class="toolbar">
          <button type="button" class="button icon-button" aria-label="上一页" :disabled="page <= 1" @click="showPage(page - 1)"><ChevronLeft :size="18" aria-hidden="true" /></button>
          <button type="button" class="button icon-button" aria-label="下一页" :disabled="page >= pages" @click="showPage(page + 1)"><ChevronRight :size="18" aria-hidden="true" /></button>
        </div>
      </footer>
    </template>

    <div v-else-if="!suggestionError" class="empty-state">
      <strong>暂无符合条件的候选</strong>
      <span>{{ suggestionEmptyMessage(filterDiagnostics, group) }}</span>
    </div>
  </section>

  <ExportDialog v-if="delivery" :action="delivery" :scopes="deliveryScopes" :relay="applied.group === 'turn'" @close="delivery = undefined" @done="deliveryDone" />
  <NodeDetail v-if="detail !== undefined" :id="detail" @close="detail = undefined" @quality-checked="showPage(page)" @updated="showPage(page)" />
</template>
