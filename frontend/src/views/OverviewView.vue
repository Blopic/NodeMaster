<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { Activity, ArrowDownToLine, ArrowRight, ChevronLeft, ChevronRight, Cloud, Copy, Network, Radio, Upload } from 'lucide-vue-next'
import FilterChoices from '../components/FilterChoices.vue'
import ExportDialog from '../components/ExportDialog.vue'
import NodeDetail from '../components/NodeDetail.vue'
import RegionLatencyInput from '../components/RegionLatencyInput.vue'
import RelayCapabilities from '../components/RelayCapabilities.vue'
import { copyText, copyableAddress, countryFilterKey, countryLabel, dateLabel, detectionLevelLabel, distinctAlternateLocation, errorMessage, filterParams, ipTypeLabel, ipTypes, isActive, locationLabel, locationSourceLabel, metric, networkWarningMessage, protocolLabel, readFilterPreset, recommendationLabels, suggestionEmptyMessage, relayModeFilters, request, stateLabel, taskKinds, writeFilterPreset, type Filters, type NetworkNode, type RecommendationWeights, type RegionFilterDiagnostics, type SuggestionGroup, type SuggestionMode, type Summary, type Task } from '../api'

const emit = defineEmits<{ nodes: [filters?: Record<string, string | boolean>]; task: [id: number]; import: [] }>()
const stats = ref<Summary>()
const tasks = ref<Task[]>([])
const error = ref('')
type Suggestion = NetworkNode & { combined_score?: number; recommendation_parts?: Partial<RecommendationWeights> }
const suggestions = ref<Suggestion[]>([])
const suggestionTotal = ref(0)
const suggestionError = ref('')
const filterDiagnostics = ref<RegionFilterDiagnostics>()
const presetError = ref('')
const group = ref<SuggestionGroup>('cdn')
const filterForm = ref<HTMLFormElement>()
const restoringPresets = ref(true)
const newPreset = () => ({
  mode: 'combined' as SuggestionMode,
  filters: { country: [] as string[], ip_type: [] as string[], max_latency: '', min_speed: '',
    min_success: '', min_quality_score: '', per_region_limit: '', region_latency_limits: '', relay_mode: '' },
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
const applied = ref({ ...makeQuery(), offset: 0 })
const deliveryScopes = computed(() => [
  { label: '当前显示项（' + suggestions.value.length + ' 个）', selection: { recommendation: { ...applied.value, limit: pageSize.value } } },
  ...(suggestionTotal.value > suggestions.value.length ? [{ label: '全部符合条件（' + suggestionTotal.value + ' 个）',
    selection: { recommendation: { ...applied.value, all_matches: true } } }] : []),
])
let suggestionRequest = 0
let timer = 0
let polling = false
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
const kpiCards = computed(() => [
  { title: '节点总数', value: total.value, icon: Network, tone: 'purple', filters: {} },
  { title: 'CDN IP', value: sum(row => row.protocol === 'cdn'), icon: Cloud, tone: 'blue', filters: { protocol: 'cdn' } },
  { title: 'TURN·STUN', value: sum(row => ['turn', 'turns', 'stun'].includes(row.protocol)), icon: Radio, tone: 'violet', filters: { group: 'turn' } },
])
const distribution = computed(() => [
  { label: '通过', value: passed.value, state: 'passed' },
  { label: '部分', value: partial.value, state: 'partial' },
  { label: '失败', value: failed.value, state: 'failed' },
  { label: '未检', value: Math.max(0, total.value - passed.value - partial.value - failed.value), state: 'untested' },
])
async function reload() {
  if (polling) return
  polling = true
  try { [stats.value, tasks.value] = await Promise.all([request<Summary>('/api/summary'), request<Task[]>('/api/tasks?summary=true')]); error.value = '' }
  catch (e) { error.value = errorMessage(e) }
  finally { polling = false }
}
function makeQuery() {
  const fields = Object.entries(filters.value)
    .filter(([key, value]) => (Array.isArray(value) ? value.length : value !== '') && (key !== 'min_speed' || group.value === 'cdn') && !(group.value === 'cdn' && key === 'ip_type'))
    .map(([key, value]) => [key, Array.isArray(value) ? [...value] : value])
  return { group: group.value, mode: mode.value, filters: Object.fromEntries(fields) as Filters }
}
async function recommend(query: typeof applied.value, nextPage: number) {
  const latestRequest = ++suggestionRequest
  suggestionBusy.value = true
  suggestionError.value = ''
  deliveryMessage.value = ''
  try {
    const params = filterParams({ group: query.group, mode: query.mode, offset: query.offset, ...query.filters })
    const data = await request<{ total: number; items: Suggestion[]; page_size: number; weights?: RecommendationWeights; filter_diagnostics?: RegionFilterDiagnostics }>('/api/suggestions?' + params)
    if (latestRequest === suggestionRequest) {
      const lastPage = Math.max(1, Math.ceil(data.total / data.page_size))
      if (nextPage > lastPage) {
        void recommend({ ...query, offset: (lastPage - 1) * data.page_size }, lastPage)
        return
      }
      suggestions.value = data.items
      suggestionTotal.value = data.total
      page.value = nextPage
      pageSize.value = data.page_size
      weights.value = data.weights
      filterDiagnostics.value = data.filter_diagnostics
      applied.value = query
    }
  } catch (e) { if (latestRequest === suggestionRequest) { suggestionError.value = errorMessage(e); suggestions.value = [] } }
  finally { if (latestRequest === suggestionRequest) suggestionBusy.value = false }
}
function applyRecommendations() {
  if (filterForm.value?.reportValidity()) void recommend({ ...makeQuery(), offset: 0 }, 1)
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
  try { await copyText(address); deliveryMessage.value = '已复制 ' + address }
  catch (e) { deliveryMessage.value = errorMessage(e) }
}
async function loadRegions(current: SuggestionGroup) {
  regionOptions.value = []
  try {
    const regions = await request<{ country: string | null; count: number }[]>('/api/nodes/regions?workspace=' + (current === 'cdn' ? 'cdn' : 'turn'))
    if (current === group.value) regionOptions.value = regions.map(row => ({ value: row.country ?? 'unknown', label: countryLabel(row.country) }))
  } catch (e) { if (current === group.value) suggestionError.value = errorMessage(e) }
}
watch(group, current => {
  void recommend({ ...makeQuery(), offset: 0 }, 1)
  void loadRegions(current)
})
watch(makeQuery, async (query, previous) => {
  if (restoringPresets.value || query.group !== previous.group || !filterForm.value?.checkValidity()) return
  presetError.value = ''
  try { await writeFilterPreset(presetPath(query.group), { filters: query.filters, mode: query.mode }) }
  catch (e) { if (group.value === query.group) presetError.value = errorMessage(e) }
}, { flush: 'post' })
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
  void reload()
  timer = window.setInterval(reload, 4000)
  const restored = await Promise.allSettled(groups.map(restorePreset))
  const failure = restored.find(result => result.status === 'rejected')
  if (failure?.status === 'rejected') presetError.value = errorMessage(failure.reason)
  await nextTick()
  restoringPresets.value = false
  void recommend({ ...makeQuery(), offset: 0 }, 1)
  void loadRegions(group.value)
})
onUnmounted(() => window.clearInterval(timer))
</script>

<template>
  <p v-if="error" class="error-text" role="alert">{{ error }}</p>
  <div v-if="networkWarning" class="warning-banner" role="status">
    <span>{{ networkWarning }}</span>
    <button type="button" class="button quiet" @click="hideNetworkWarning = true">忽略提示</button>
  </div>

  <div class="overview-hero">
    <section class="panel status-panel overview-gauge-card">
      <div>
        <header class="panel-heading">
          <div>
            <h2>检测概况</h2>
            <p class="muted">按最近一轮检测结果实时汇总</p>
          </div>
          <button type="button" class="button quiet compact-btn" @click="emit('nodes', { status: 'passed' })">
            已通过 {{ stats ? passed : '—' }} <ArrowRight :size="14" aria-hidden="true" />
          </button>
        </header>
        <div class="status-summary">
          <strong>{{ total ? Math.round(passed / total * 100) + '%' : '—' }}</strong>
          <span class="muted">全部节点通过率</span>
        </div>
        <div class="distribution" aria-hidden="true">
          <span v-for="item in distribution" :key="item.state" v-show="item.value" :data-state="item.state" :style="{ flexGrow: item.value }"></span>
        </div>
        <ul class="legend">
          <li v-for="item in distribution" :key="item.state">
            <button type="button" class="legend-btn" @click="emit('nodes', { status: item.state })">
              <i :data-state="item.state" aria-hidden="true"></i>
              <span>{{ item.label }}</span>
              <strong>{{ item.value }}</strong>
            </button>
          </li>
        </ul>
      </div>
      <dl class="overview-notes">
        <div><dt>通过节点平均延迟</dt><dd>{{ metric(average, ' ms') }}</dd></div>
        <div><dt>最近检测（UTC+8）</dt><dd>{{ dateLabel(latest) }}</dd></div>
        <div>
          <dt>IP 风险参考分 ≥ 80</dt>
          <dd><button class="text-button tabular" type="button" @click="emit('nodes', { min_quality_score: '80', enabled: 'true' })">{{ stats?.high_ip_quality ?? '—' }}</button></dd>
        </div>
      </dl>
    </section>

    <div class="overview-side-col">
      <div class="overview-kpi-row">
        <button v-for="card in kpiCards" :key="card.title" type="button" class="stat" @click="emit('nodes', card.filters as Record<string, string>)">
          <span class="stat-top">
            <span>{{ card.title }}</span>
            <span class="stat-icon" :data-tone="card.tone"><component :is="card.icon" :size="16" aria-hidden="true" /></span>
          </span>
          <strong>{{ stats ? card.value : '—' }}</strong>
        </button>
      </div>

      <section class="panel">
        <header class="panel-heading">
          <div>
            <h2>近期任务</h2>
            <p class="muted">{{ active }} 项等待或执行中</p>
          </div>
          <a class="button quiet compact-btn" href="#tasks">全部 <ArrowRight :size="14" aria-hidden="true" /></a>
        </header>
        <ul v-if="tasks.length" class="activity-list">
          <li v-for="task in tasks.slice(0, 4)" :key="task.id">
            <button class="activity-row" type="button" @click="emit('task', task.id)">
              <span class="activity-icon"><Activity :size="16" aria-hidden="true" /></span>
              <span class="activity-name">
                <strong>{{ taskKinds[task.kind] }}</strong>
                <small>{{ dateLabel(task.created) }} · #{{ task.id }}</small>
              </span>
              <span class="state-chip" :data-state="task.state">{{ stateLabel(task.state) }}</span>
            </button>
          </li>
        </ul>
        <div v-else class="empty-state">
          <span class="empty-icon"><Activity :size="20" aria-hidden="true" /></span>
          <strong>暂无任务记录</strong>
          <span>导入节点后可按需启动检测。</span>
          <button type="button" class="button" @click="emit('import')"><Upload :size="15" aria-hidden="true" /> 导入节点</button>
        </div>
      </section>
    </div>
  </div>

  <section class="panel recommendation-panel">
    <header class="panel-heading">
      <div>
        <h2>候选推荐</h2>
        <p class="muted">进入榜单需通过该项目的最近一次检测。</p>
      </div>
      <a href="#settings-ranking" class="button quiet compact-btn">调整推荐权重 <ArrowRight :size="14" aria-hidden="true" /></a>
    </header>

    <form ref="filterForm" class="stack filters" :inert="restoringPresets" @submit.prevent="applyRecommendations">
      <div class="toolbar rec-filter-bar">
        <label class="field">推荐范围<select v-model="group"><option value="cdn">CDN / 优选节点</option><option value="turn">TURN 中继</option><option value="turn_server">TURN / STUN 服务</option></select></label>
        <label class="field">排序方式<select v-model="mode" @change="applyRecommendations"><option value="combined">综合候选推荐</option><option value="overall">基础测速评分</option><option value="latency">最低延迟</option><option value="stability">最高稳定性</option><option value="quality">IP 风险参考分</option></select></label>
        <FilterChoices v-model="filters.country" label="地区" :options="availableRegions" />
        <FilterChoices v-if="group !== 'cdn'" v-model="filters.ip_type" label="IP 类型" :options="Object.entries(ipTypes).map(([value, label]) => ({ value, label }))" />
        <label v-if="group !== 'cdn'" class="field">中继验证方式<select v-model="filters.relay_mode"><option value="">所有验证方式</option><option v-for="(label, mode) in relayModeFilters" :key="mode" :value="mode">{{ label }}</option></select></label>
        <div class="toolbar rec-action-row">
          <button type="submit" class="button primary" :disabled="suggestionBusy">筛选推荐</button>
          <button type="button" class="button" :disabled="suggestionBusy || !suggestions.length" @click="delivery = 'copy'"><Copy :size="15" aria-hidden="true" /> 复制</button>
          <button type="button" class="button" :disabled="suggestionBusy || !suggestions.length" @click="delivery = 'download'"><ArrowDownToLine :size="15" aria-hidden="true" /> 导出</button>
        </div>
      </div>
      <details>
        <summary>性能门槛与地区择优<span v-if="thresholdCount" class="filter-count">{{ thresholdCount }}</span></summary>
        <div class="form-grid advanced-filters">
          <label class="field">最大延迟（ms）<input v-model="filters.max_latency" type="number" min="0" step="any" /></label>
          <label v-if="group === 'cdn'" class="field">最低下载速度（Mbps）<input v-model="filters.min_speed" type="number" min="0" step="any" /></label>
          <RegionLatencyInput v-if="group === 'cdn'" v-model="filters.region_latency_limits" />
          <label class="field">最低成功率（%）<input v-model="filters.min_success" type="number" min="0" max="100" step="any" /></label>
          <label class="field">最低 IP 风险参考分<input v-model="filters.min_quality_score" type="number" min="0" max="100" step="any" /></label>
          <label class="field">每地区择优数量<input v-model="filters.per_region_limit" type="number" min="0" step="1" placeholder="不限" />
            <small class="muted">留空或填 0 表示不限。地区未知的节点视为同一组。</small></label>
        </div>
      </details>
    </form>

    <p v-if="applied.mode === 'combined' && weights" class="muted">{{ scores.map(([key, label]) => label + ' ' + weights?.[key]).join(' · ') }}。综合分按已有数据计算，稳定性取最近一轮成功率和延迟抖动。</p>
    <p v-if="presetError" class="error-text" role="alert">{{ presetError }}</p>
    <p v-if="suggestionError" class="error-text" role="alert">{{ suggestionError }}</p>
    <p v-if="deliveryMessage" class="notice" role="status">{{ deliveryMessage }}</p>
    <div v-if="suggestionBusy" class="empty-state" role="status">正在加载推荐…</div>

    <template v-else-if="suggestions.length">
      <p class="muted tabular" role="status">已显示 {{ suggestions.length }} 个，共 {{ suggestionTotal }} 个符合条件</p>

      <div class="table-wrap desktop-only">
        <table class="data-table">
          <thead><tr><th>排名</th><th>节点</th><th>地区<span v-if="applied.group !== 'cdn'"> / IP 类型</span></th><th>延迟</th><th v-if="applied.group === 'cdn'">下载速度</th><th>成功率</th><th>{{ { combined: '综合分', overall: '测速评分', stability: '稳定性分', latency: '检测等级', quality: 'IP 风险参考分' }[applied.mode] }}</th></tr></thead>
          <tbody>
            <tr v-for="(row, index) in suggestions" :key="row.id">
              <td>{{ applied.offset + index + 1 }}</td>
              <td>
                <button type="button" class="text-button" @click="detail = row.id">{{ row.name }}</button>
                <button type="button" class="address-copy mono" title="复制节点地址" :aria-label="'复制 ' + copyableAddress(row)" @click="copyAddress(row)">{{ copyableAddress(row) }}<Copy :size="13" aria-hidden="true" /></button>
                <RelayCapabilities v-if="row.protocol === 'turn' || row.protocol === 'turns'" :capabilities="row.relay_capabilities" />
              </td>
              <td>
                <span>{{ row.location ? locationLabel(row.location) : '地区未知' }}</span>
                <small v-if="locationSourceLabel(row.location)" class="muted block">主来源：{{ locationSourceLabel(row.location) }}</small>
                <small v-if="alternateLocation(row) && locationSourceLabel(alternateLocation(row))" class="muted block">辅助来源：{{ locationSourceLabel(alternateLocation(row)) }} · {{ locationLabel(alternateLocation(row)) }}</small>
                <small v-if="applied.group !== 'cdn'" class="muted block">{{ ipTypeLabel(row.ip_type) }}</small>
                <a v-if="row.location?.provider === 'dbip' || alternateLocation(row)?.provider === 'dbip'" class="muted block" href="https://db-ip.com" target="_blank" rel="noreferrer">IP Geolocation by DB-IP</a>
              </td>
              <td>{{ metric(row.latency, ' ms') }}</td>
              <td v-if="applied.group === 'cdn'">{{ metric(row.speed, ' Mbps') }}</td>
              <td>{{ metric(row.success_rate, '%') }}</td>
              <td v-if="applied.mode === 'combined'">
                <strong>{{ metric(row.combined_score) }}</strong>
                <small v-for="([key, label]) in scores" v-show="key !== 'speed' || applied.group === 'cdn'" :key="key" class="muted block">{{ label }} {{ row.recommendation_parts?.[key] == null ? '暂无数据' : metric(row.recommendation_parts[key]) }}</small>
              </td>
              <td v-else>{{ applied.mode === 'latency' ? detectionLevelLabel(row.level, row.relay_mode) : metric(applied.mode === 'quality' ? row.quality_score : applied.mode === 'stability' ? row.combined_score : row.score) }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <div class="mobile-card-list mobile-only">
        <article
          v-for="(row, index) in suggestions"
          :key="row.id"
          class="mobile-card clickable"
          @click="detail = row.id"
        >
          <div class="mobile-card-head">
            <div class="mobile-card-title-group">
              <span class="rank-badge">#{{ applied.offset + index + 1 }}</span>
              <span class="mobile-card-title">{{ row.location ? locationLabel(row.location) : row.name }}</span>
            </div>
            <div class="mobile-card-metrics">
              <span class="metric-pill ok">{{ metric(row.latency, ' ms') }}</span>
              <span v-if="applied.group === 'cdn' && row.speed != null" class="metric-pill">{{ metric(row.speed, ' Mbps') }}</span>
            </div>
          </div>

          <div class="mobile-card-host-row">
            <span class="mobile-card-host">{{ copyableAddress(row) }}</span>
            <button
              type="button"
              class="button icon-button quiet"
              title="复制节点地址"
              :aria-label="'复制 ' + copyableAddress(row)"
              @click.stop="copyAddress(row)"
            >
              <Copy :size="16" aria-hidden="true" />
            </button>
          </div>

          <div class="mobile-card-meta">
            <span>{{ protocolLabel(row.protocol) }}</span>
            <span>成功率 {{ metric(row.success_rate, '%') }}</span>
            <span v-if="applied.mode === 'combined'">综合分 <strong>{{ metric(row.combined_score) }}</strong></span>
            <span v-else>{{ applied.mode === 'latency' ? detectionLevelLabel(row.level, row.relay_mode) : metric(applied.mode === 'quality' ? row.quality_score : applied.mode === 'stability' ? row.combined_score : row.score) }}</span>
            <span v-if="applied.group !== 'cdn'">{{ ipTypeLabel(row.ip_type) }}</span>
            <span v-if="alternateLocation(row) && locationSourceLabel(alternateLocation(row))">{{ locationSourceLabel(alternateLocation(row)) }} · {{ locationLabel(alternateLocation(row)) }}</span>
            <a v-if="row.location?.provider === 'dbip' || alternateLocation(row)?.provider === 'dbip'" href="https://db-ip.com" target="_blank" rel="noreferrer" @click.stop>DB-IP</a>
          </div>
          <RelayCapabilities v-if="row.protocol === 'turn' || row.protocol === 'turns'" :capabilities="row.relay_capabilities" />
        </article>
      </div>

      <footer v-if="pages > 1" class="table-footer">
        <span>第 {{ page }} / {{ pages }} 页 · 每页 {{ pageSize }} 条</span>
        <div class="toolbar">
          <button type="button" class="button icon-button" aria-label="上一页" :disabled="page <= 1" @click="showPage(page - 1)"><ChevronLeft :size="18" aria-hidden="true" /></button>
          <button type="button" class="button icon-button" aria-label="下一页" :disabled="page >= pages" @click="showPage(page + 1)"><ChevronRight :size="18" aria-hidden="true" /></button>
        </div>
      </footer>
    </template>
    <div v-else-if="!suggestionError" class="empty-state"><strong>暂无符合条件的候选</strong><span>{{ suggestionEmptyMessage(filterDiagnostics, group) }}</span></div>
  </section>

  <ExportDialog v-if="delivery" :action="delivery" :scopes="deliveryScopes" :relay="applied.group === 'turn'" @close="delivery = undefined" @done="deliveryDone" />
  <NodeDetail v-if="detail !== undefined" :id="detail" @close="detail = undefined" @quality-checked="showPage(page)" />
</template>
