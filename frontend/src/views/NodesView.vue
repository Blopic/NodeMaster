<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, reactive, ref, shallowRef, watch } from 'vue'
import { useDesktop } from '../useDesktop'
import { ArrowDownToLine, Check, ChevronLeft, ChevronRight, Copy, ListFilter, Play, Upload, X, Search } from 'lucide-vue-next'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import Modal from '../components/Modal.vue'
import NodeDetail from '../components/NodeDetail.vue'
import FilterChoices from '../components/FilterChoices.vue'
import ExportDialog from '../components/ExportDialog.vue'
import RegionLatencyInput from '../components/RegionLatencyInput.vue'
import RelayCapabilities from '../components/RelayCapabilities.vue'
import { copyText, copyableAddress, countryFilterKey, countryLabel, dateLabel, detectionGroups, detectionLevelLabel, distinctAlternateLocation, errorMessage, filterParams, ipTypeLabel, ipTypes, isAbortError, lifecycleLabel, locationLabel, locationSourceLabel, metric, networkWarningMessage, protocols, protocolLabel, readFilterPreset, regionFilterDiagnosticsLabel, relayModeFilters, request, send, stateLabel, writeFilterPreset,
  type DetectionGroup, type Filters, type NetworkNode, type NetworkStatus, type NodeWorkspace, type RegionFilterDiagnostics, type Source, type Summary } from '../api'

type RetainPreview = { kept: number; removed: number; mode?: 'disable' | 'delete'; token: string; gist_protected_count?: number }
const props = defineProps<{ preset: Record<string, string | boolean>; workspace: NodeWorkspace }>()
const emit = defineEmits<{ task: [id: number]; focusTask: [id: number]; import: []; workspace: [value: NodeWorkspace] }>()
const workspaces: Record<NodeWorkspace, string> = {
  cdn: 'CDN / 优选节点',
  turn: 'TURN / STUN',
  all: '全部节点',
}
const presetPath = '/api/nodes/filter-preset?workspace=' + props.workspace
const pageSize = 25
const desktop = useDesktop()
const rows = shallowRef<NetworkNode[]>([])
const sources = ref<Source[]>([])
type RegionCount = { country: string | null; count: number }
const regions = ref<RegionCount[]>([])
const filteredRegions = ref<RegionCount[]>()
const filterDiagnostics = ref<RegionFilterDiagnostics>()
const total = ref(0)
const page = ref(1)
const pages = computed(() => Math.max(1, Math.ceil(total.value / pageSize)))
const picked = reactive(new Set<number>())
const allPicked = computed(() => rows.value.length > 0 && rows.value.every(row => picked.has(row.id)))
const somePicked = computed(() => !allPicked.value && rows.value.some(row => picked.has(row.id)))
const detail = ref<number>()
const busy = ref(false)
const loading = ref(true)
const filterForm = ref<HTMLFormElement>()
const restoringPreset = ref(true)
const presetError = ref('')
const error = ref('')
const message = ref('')
const networkStatus = ref<NetworkStatus>()
const hideNetworkWarning = ref(false)
const networkWarning = computed(() => (props.workspace === 'turn' || hideNetworkWarning.value) ? '' : networkWarningMessage(networkStatus.value))
const advanced = ref(false)
const modal = ref<'detect' | 'quality' | 'metadata' | 'retain'>()
const showDeleteConfirm = ref(false)
const delivery = ref<'copy' | 'download'>()
const modalError = ref('')
const copiedRowId = ref<number>()
let copyResetTimer = 0

const defaultFilters = () => ({
  q: '', enabled: '', source: '', tag: '', family: '', port: '', scope: '',
  max_latency: '', region_latency_limits: '', per_region_limit: '', relay_mode: '',
  min_speed: '', min_success: '', max_jitter: '', min_score: '', min_quality_score: '', recommended: false, sort: 'recent', ascending: false,
})
const form = reactive(defaultFilters())
const choiceKeys = ['protocol', 'status', 'country', 'ip_type'] as const
const choices = reactive({ protocol: [] as string[], status: [] as string[], country: [] as string[], ip_type: [] as string[] })

for (const key of choiceKeys) {
  const value = props.preset[key]
  if (typeof value === 'string' && value) choices[key] = [value]
}
if (props.preset.recommended) form.recommended = true
if (typeof props.preset.enabled === 'string' && props.preset.enabled) form.enabled = props.preset.enabled
if (typeof props.preset.min_quality_score === 'string') {
  form.min_quality_score = props.preset.min_quality_score; form.sort = 'quality'
}

const applied = ref<Filters>(makeFilters())
const advancedKeys = [
  'enabled', 'source', 'tag', 'family', 'port', 'scope', 'max_latency', 'region_latency_limits', 'per_region_limit', 'min_speed',
  'min_success', 'max_jitter', 'min_score', 'min_quality_score', 'recommended', 'ascending', 'sort',
] as const
const presetKeys = [...advancedKeys, 'q', 'relay_mode'] as const

const hasFilter = computed(() => Object.keys(applied.value).some(key => !['workspace', 'sort', 'ascending'].includes(key)))
const draftKey = computed(() => JSON.stringify(makeFilters()))
const appliedKey = computed(() => JSON.stringify(applied.value))
const hasUnappliedFilters = computed(() => {
  if (restoringPreset.value || loading.value) return false
  return draftKey.value !== appliedKey.value
})
const advancedFilterCount = computed(() => advancedKeys.reduce((count, key) => {
  const value = form[key]
  return count + (key !== 'sort' && key !== 'ascending' && value !== '' && value !== false ? 1 : 0)
}, 0))
const barFilterCount = computed(() =>
  choiceKeys.reduce((acc, key) => acc + (choices[key].length ? 1 : 0), 0) + (form.relay_mode ? 1 : 0),
)
const totalFilterBadge = computed(() => advancedFilterCount.value + barFilterCount.value)

const retainPreview = ref<RetainPreview>()
const retainMode = ref<'disable' | 'delete'>('disable')
const rowGroups = computed(() => {
  if (applied.value.sort !== 'region') return [{ country: null, rows: rows.value }]
  const groups = new Map<string | null, NetworkNode[]>()
  for (const row of rows.value) {
    const country = countryFilterKey(row.location?.country)
    const group = groups.get(country)
    if (group) group.push(row)
    else groups.set(country, [row])
  }
  return Array.from(groups, ([country, rows]) => ({ country, rows }))
})
const alternateLocation = (row: NetworkNode) => distinctAlternateLocation(row.location, row.alternate_location ?? row.database_location)
const hasDbipAttribution = computed(() =>
  rows.value.some(row => row.location?.provider === 'dbip' || alternateLocation(row)?.provider === 'dbip'),
)

const detection = reactive({ group: 'all' as DetectionGroup, scope: 'filtered', onlyExpired: true, onlyPassed: false, fast: true })
const singleTarget = ref<NetworkNode>()
const speedGroups = ['all', 'cdn', 'turn_server', 'turn_relay'] as const
const isTurn = (protocol: unknown) => ['turn', 'turns', 'stun'].includes(String(protocol))
const visibleProtocols = protocols.filter(protocol => props.workspace === 'all' ||
  (props.workspace === 'cdn' ? protocol === 'cdn' : isTurn(protocol)))
const regionOptions = computed(() => {
  const counts = new Map((filteredRegions.value ?? regions.value).map(row => [countryFilterKey(row.country), row.count]))
  const values = new Set([...regions.value.map(row => countryFilterKey(row.country)), ...counts.keys(), ...choices.country])
  return [...values].map(value => ({ value, label: countryLabel(value === 'unknown' ? null : value) + '（' + (counts.get(value) ?? 0) + '）' }))
})
const statuses = ['untested', 'passed', 'partial', 'failed']
const allowedSpeedGroups = computed(() => {
  const protocol = singleTarget.value?.protocol
  if (protocol === 'cdn') return ['cdn'] as const
  if (protocol === 'stun') return ['turn_server'] as const
  if (isTurn(protocol) || props.workspace === 'turn') return ['turn_server', 'turn_relay'] as const
  if (props.workspace === 'cdn') return ['cdn'] as const
  return speedGroups
})
const deliveryScopes = computed(() => {
  const sort = String(applied.value.sort)
  const ascending = applied.value.ascending === true
  const current = { workspace: props.workspace, sort, ascending }
  return [
    ...(picked.size ? [{
      label: '已勾选的 ' + picked.size + ' 个节点',
      selection: { filters: { ...current, ids: [...picked] } },
    }] : []),
    { label: '全部筛选结果（' + total.value + ' 个，含其他页）', selection: { filters: applied.value } },
    { label: '当前分类的所有节点', selection: { filters: current } },
  ]
})
const metadata = reactive({ tags: '', tagMode: 'add' as 'add' | 'remove' | 'replace', notes: '', clearNotes: false })
const sortStatus = ref('')
const view = new AbortController()
let listRequest: AbortController | undefined
let pendingFilterKey: string | undefined
let initialLoadComplete = false
let autoApplyTimer = 0

function makeFilters(): Filters {
  const { recommended, ascending, sort, enabled, ...fields } = form
  const filters: Filters = { workspace: props.workspace, sort, ascending }
  for (const [key, value] of Object.entries(fields)) {
    const text = String(value).trim()
    if (key === 'relay_mode' && props.workspace === 'cdn') continue
    if (['region_latency_limits', 'per_region_limit'].includes(key) && !['cdn', 'all'].includes(props.workspace)) continue
    if (text) filters[key] = text
  }
  for (const key of choiceKeys) if (choices[key].length && !(props.workspace === 'cdn' && key === 'ip_type')) filters[key] = [...choices[key]]
  if (enabled) filters.enabled = enabled === 'true'
  if (recommended) filters.recommended = true
  return filters
}

// Sorting alone does not change membership unless it chooses the top rows per region.
function selectionKey(filters: Filters) {
  const { sort, ascending, ...scope } = filters
  return JSON.stringify(filters.per_region_limit ? filters : scope)
}

async function load(nextPage = page.value, filters = applied.value): Promise<boolean> {
  if (view.signal.aborted) return false
  listRequest?.abort()
  const controller = new AbortController()
  listRequest = controller
  const key = JSON.stringify(filters)
  pendingFilterKey = key
  loading.value = true
  error.value = ''
  const params = filterParams({ ...filters, limit: pageSize, offset: (nextPage - 1) * pageSize })
  try {
    const data = await request<{ items: NetworkNode[]; total: number; regions?: RegionCount[]; filter_diagnostics?: RegionFilterDiagnostics }>('/api/nodes?' + params, { signal: controller.signal })
    if (controller.signal.aborted) return false
    const lastPage = Math.max(1, Math.ceil(data.total / pageSize))
    if (nextPage > lastPage) return load(lastPage, filters)
    // Commit the page and batch-action scope only with their matching rows.
    if (key !== appliedKey.value) {
      if (selectionKey(filters) !== selectionKey(applied.value)) picked.clear()
      applied.value = filters
      void persistPreset(filters)
    }
    initialLoadComplete = true
    page.value = nextPage
    rows.value = data.items
    total.value = data.total
    filteredRegions.value = data.regions
    filterDiagnostics.value = data.filter_diagnostics
    return true
  } catch (e) {
    if (!controller.signal.aborted) error.value = errorMessage(e)
    return false
  }
  finally {
    if (listRequest === controller) {
      listRequest = undefined
      pendingFilterKey = undefined
      loading.value = false
    }
  }
}

function apply() {
  window.clearTimeout(autoApplyTimer)
  if (filterForm.value && !filterForm.value.reportValidity()) return
  if (pendingFilterKey === draftKey.value) return
  message.value = ''
  void load(1, makeFilters())
}

function scheduleAutoApply() {
  if (restoringPreset.value) return
  window.clearTimeout(autoApplyTimer)
  // Cancel an outdated request immediately, including when the user undoes a search
  // before the debounce period elapses and no replacement request will be made.
  if (pendingFilterKey === draftKey.value) return
  listRequest?.abort()
  autoApplyTimer = window.setTimeout(() => {
    if (restoringPreset.value || view.signal.aborted) return
    const next = makeFilters()
    if (pendingFilterKey === draftKey.value || (initialLoadComplete && draftKey.value === appliedKey.value)) return
    if (filterForm.value && !filterForm.value.checkValidity()) return
    message.value = ''
    void load(1, next)
  }, 300)
}

async function ensureAppliedFilters(): Promise<boolean> {
  window.clearTimeout(autoApplyTimer)
  const next = makeFilters()
  if (draftKey.value === appliedKey.value) return initialLoadComplete && !loading.value
  if (filterForm.value && !filterForm.value.reportValidity()) return false
  const hadSelection = picked.size > 0
  message.value = ''
  if (!(await load(1, next)) || draftKey.value !== appliedKey.value) return false
  if (hadSelection && !picked.size) {
    message.value = '筛选结果已更新，之前的勾选已清除。请重新确认操作范围。'
    return false
  }
  return true
}

const sortLabels: Record<string, string> = {
  name: '名称', latency: '延迟', speed: '下载速度', region: '地区', tested: '最近检测',
}

function columnAriaSort(key: string): 'ascending' | 'descending' | undefined {
  if (applied.value.sort !== key) return undefined
  return applied.value.ascending === true ? 'ascending' : 'descending'
}

function toggleSort(key: 'name' | 'latency' | 'speed' | 'region' | 'tested') {
  window.clearTimeout(autoApplyTimer)
  if (form.sort === key) {
    form.ascending = !form.ascending
  } else {
    form.sort = key
    form.ascending = key === 'latency' || key === 'name' || key === 'region'
  }
  sortStatus.value = `已按${sortLabels[key] ?? key}${form.ascending ? '升序' : '降序'}排列`
  apply()
}

watch(draftKey, scheduleAutoApply)

function clearSearch() {
  form.q = ''
  apply()
}

function resetFilters() {
  Object.assign(form, defaultFilters())
  for (const key of choiceKeys) choices[key] = []
  advanced.value = false
  apply()
}

function clearRegionLatencyLimit() {
  form.region_latency_limits = ''
  apply()
}

async function restoreFilters() {
  if (Object.keys(props.preset).some(key => key !== 'group')) return
  const { filters } = await readFilterPreset<{ filters: Filters }>(presetPath)
  for (const key of presetKeys) {
    const value = filters[key]
    if (key === 'recommended' || key === 'ascending') form[key] = value === true
    else if (value != null) form[key] = String(value)
  }
  for (const key of choiceKeys) {
    const value = filters[key]
    choices[key] = Array.isArray(value) ? value : typeof value === 'string' && value ? [value] : []
  }
  if (props.workspace === 'cdn') choices.ip_type = []
  choices.protocol = choices.protocol.filter(value => visibleProtocols.includes(value))
  choices.country = [...new Set(choices.country.map(countryFilterKey))]
  applied.value = makeFilters()
}

function presetFilters(current: Filters) {
  return Object.fromEntries([...presetKeys, ...choiceKeys].filter(key => !(props.workspace === 'cdn' && key === 'ip_type') && current[key] != null &&
    (key !== 'ascending' || current[key]) && (key !== 'sort' || current[key] !== 'recent')).map(key => [key, current[key]!]))
}

async function persistPreset(filters: Filters) {
  presetError.value = ''
  try { await writeFilterPreset(presetPath, { filters: presetFilters(filters) }) }
  catch (e) { presetError.value = errorMessage(e) }
}

async function previewRetain() {
  if (!(await ensureAppliedFilters()) || !total.value) return
  retainMode.value = 'disable'
  open('retain')
  return updateRetain()
}

async function openBatch(kind: 'detect' | 'quality') {
  if (!(await ensureAppliedFilters()) || !total.value) return
  open(kind)
}

async function openDelivery(kind: 'copy' | 'download') {
  if (!(await ensureAppliedFilters()) || !total.value) return
  delivery.value = kind
}

function changeRetainMode(mode: 'disable' | 'delete') {
  retainMode.value = mode
  return updateRetain()
}

function updateRetain(token?: string) {
  return run(async () => {
    retainPreview.value = undefined
    const mode = retainMode.value
    const result = await send<RetainPreview>('/api/nodes/retain', { filters: applied.value, token, mode })
    if (token === undefined) {
      retainPreview.value = result
      return
    }
    picked.clear()
    modal.value = undefined
    message.value = mode === 'disable'
      ? `已保留 ${result.kept} 个启用节点，停用其余 ${result.removed} 个（可随时重新启用，不阻塞订阅刷新）。`
      : `已保留 ${result.kept} 个节点，软删除移出 ${result.removed} 个（可在「设置 → 任务与限制」恢复或彻底清除）。`
    await Promise.all([load(), refreshRegions()])
  }, true)
}

function togglePage() {
  const select = !allPicked.value
  for (const row of rows.value) setPicked(row.id, select)
}

function setPicked(id: number, select: boolean) {
  if (select) picked.add(id)
  else picked.delete(id)
}

function open(kind: NonNullable<typeof modal.value>, target?: NetworkNode) {
  modalError.value = ''
  singleTarget.value = target
  detection.scope = picked.size ? 'picked' : 'filtered'
  detection.onlyExpired = true
  detection.onlyPassed = kind === 'quality' && props.workspace === 'turn' && !target
  const activeProtocols = applied.value.protocol
  detection.group = target?.protocol === 'stun' || (!target && Array.isArray(activeProtocols) && activeProtocols.length === 1 && activeProtocols[0] === 'stun') ? 'turn_server' :
    isTurn(target?.protocol) || props.workspace === 'turn' ? 'turn_relay' : allowedSpeedGroups.value[0]
  if (kind === 'metadata') { metadata.tags = ''; metadata.tagMode = 'add'; metadata.notes = ''; metadata.clearNotes = false }
  modal.value = kind
}

async function run(work: () => Promise<void>, isModal = false) {
  if (busy.value) return
  busy.value = true; error.value = ''; message.value = ''; modalError.value = ''
  try { await work() }
  catch (e) { (isModal ? modalError : error).value = errorMessage(e) }
  finally { busy.value = false }
}

function start() {
  const kind = modal.value === 'quality' ? 'quality' : 'detect'
  const target = singleTarget.value
  if (!target && detection.scope === 'picked' && !picked.size) {
    modalError.value = '请先勾选至少一个节点。'
    return
  }
  return run(async () => {
    const result = await send<{ task_id: number }>('/api/tasks', {
      kind,
      group: kind === 'detect' ? detection.group : 'all',
      only_expired: detection.onlyExpired,
      fast: kind === 'detect' && detection.fast,
      ...(target ? { ids: [target.id], filters: { workspace: props.workspace } } : selectedFilters(detection.scope)),
      ...(kind === 'quality' && detection.onlyPassed ? { only_passed: true } : {}),
    })
    modal.value = undefined
    if (kind === 'detect' && !target) emit('focusTask', result.task_id)
    else emit('task', result.task_id)
  }, true)
}

function requestDeletePicked() {
  if (!picked.size) return
  showDeleteConfirm.value = true
}

function confirmDeletePicked() {
  showDeleteConfirm.value = false
  void executeMutate('delete')
}

async function openMetadata() {
  if (await ensureAppliedFilters() && picked.size) open('metadata')
}

async function mutate(action: 'enable' | 'disable' | 'delete' | 'metadata') {
  if (busy.value || !(await ensureAppliedFilters()) || !picked.size) return
  if (action === 'delete') {
    requestDeletePicked()
    return
  }
  return executeMutate(action)
}

function executeMutate(action: 'enable' | 'disable' | 'delete' | 'metadata') {
  if (!picked.size) return
  return run(async () => {
    const result = await send<{ changed: number }>('/api/nodes/actions', {
      ids: [...picked],
      action,
      confirm: action === 'delete',
      ...(action === 'metadata' ? {
        tags: metadata.tags.split(/[,，]/).map(tag => tag.trim()).filter(Boolean),
        tag_mode: metadata.tagMode,
        notes: metadata.clearNotes ? null : (metadata.notes || null),
        clear_notes: metadata.clearNotes,
      } : {}),
    })
    if (action === 'delete' || action === 'enable' || action === 'disable') picked.clear()
    modal.value = undefined
    message.value = '已更新 ' + result.changed + ' 个节点。'
    await Promise.all([load(), refreshRegions()])
  }, action === 'metadata')
}

function selectedFilters(scope: string) {
  if (scope === 'picked') return { ids: [...picked], filters: { workspace: props.workspace } }
  return { filters: scope === 'all' ? { workspace: props.workspace } : applied.value }
}

async function copyAddress(row: NetworkNode) {
  const address = copyableAddress(row)
  try {
    await copyText(address)
    copiedRowId.value = row.id
    window.clearTimeout(copyResetTimer)
    copyResetTimer = window.setTimeout(() => { copiedRowId.value = undefined }, 1800)
  } catch (e) {
    error.value = errorMessage(e)
  }
}

function deliveryDone(text: string) {
  delivery.value = undefined
  message.value = text
}

function refreshRegions() {
  return request<typeof regions.value>('/api/nodes/regions?workspace=' + props.workspace, { signal: view.signal })
    .then(result => { if (!view.signal.aborted) regions.value = result })
    .catch(e => { if (!view.signal.aborted && !isAbortError(e)) error.value = errorMessage(e) })
}

function qualityChecked() {
  void load()
  void refreshRegions()
}

onMounted(async () => {
  void refreshRegions()
  void request<Source[]>('/api/sources', { signal: view.signal })
    .then(result => { if (!view.signal.aborted) sources.value = result })
    .catch(e => { if (!view.signal.aborted && !isAbortError(e)) error.value = errorMessage(e) })
  if (props.workspace !== 'turn') {
    void request<Summary>('/api/summary', { signal: view.signal }).then(result => { networkStatus.value = result.network_status }).catch(() => {})
  }
  try { await restoreFilters() } catch (e) { presetError.value = errorMessage(e) }
  finally { await nextTick(); restoringPreset.value = false }
  if (view.signal.aborted) return
  void load()
})

onUnmounted(() => {
  view.abort()
  listRequest?.abort()
  window.clearTimeout(autoApplyTimer)
  window.clearTimeout(copyResetTimer)
})
</script>

<template>
  <section class="panel node-panel">
    <header class="panel-heading">
      <div>
        <h2>节点列表</h2>
        <p class="muted tabular">共 {{ total }} 个节点<span v-if="picked.size"> · 已选 {{ picked.size }} 个</span></p>
      </div>
      <div class="segmented" role="group" aria-label="节点分类">
        <button
          v-for="(label, key) in workspaces"
          :key="key"
          type="button"
          :aria-pressed="workspace === key"
          @click="workspace !== key && emit('workspace', key)"
        >
          {{ label }}
        </button>
      </div>
    </header>

    <form ref="filterForm" class="stack filters" :aria-busy="loading" :inert="restoringPreset" @submit.prevent="apply">
      <div class="toolbar filter-line">
        <label class="search-field">
          <Search :size="16" aria-hidden="true" />
          <span class="sr-only">搜索节点</span>
          <input v-model="form.q" type="search" enterkeyhint="search" placeholder="搜索名称、IP 或备注…" />
          <button v-if="form.q" type="button" class="search-clear" aria-label="清除搜索" @click="clearSearch">
            <X :size="14" aria-hidden="true" />
          </button>
        </label>
        <div class="filter-bar-controls" :class="{ 'is-open': advanced }">
          <FilterChoices v-model="choices.protocol" label="协议" :options="visibleProtocols.map(value => ({ value, label: protocolLabel(value) }))" />
          <FilterChoices v-model="choices.status" label="检测状态" :options="statuses.map(value => ({ value, label: stateLabel(value) }))" />
          <FilterChoices v-model="choices.country" label="地区" :options="regionOptions" />
          <FilterChoices v-if="workspace !== 'cdn'" v-model="choices.ip_type" label="IP 类型" :options="Object.entries(ipTypes).map(([value, label]) => ({ value, label }))" />
          <label v-if="workspace === 'turn'" class="inline-select-field">
            <span>验证模式</span>
            <select v-model="form.relay_mode">
              <option value="">全部</option>
              <option v-for="(label, mode) in relayModeFilters" :key="mode" :value="mode">{{ label }}</option>
            </select>
          </label>
        </div>
        <button type="submit" class="button primary">应用筛选</button>
        <button v-if="hasFilter || hasUnappliedFilters" type="button" class="button desktop-only" @click="resetFilters">重置筛选</button>
        <button type="button" class="button advanced-toggle" :aria-expanded="advanced" @click="advanced = !advanced">
          <ListFilter :size="15" aria-hidden="true" />
          <span class="desktop-only">高级筛选</span>
          <span class="mobile-only">筛选</span>
          <span v-if="totalFilterBadge" class="filter-count">{{ totalFilterBadge }}</span>
        </button>
      </div>

      <div v-if="advanced" class="advanced-filters">
        <section class="filter-group" aria-labelledby="basic-filter-heading">
          <h3 id="basic-filter-heading">基础过滤</h3>
          <div class="filter-group-fields">
            <label class="field">节点启用状态<select v-model="form.enabled"><option value="">所有节点</option><option value="true">已启用</option><option value="false">已停用</option></select></label>
            <label class="field">来源<select v-model="form.source"><option value="">所有来源</option><option v-for="source in sources" :key="source.id" :value="String(source.id)">{{ source.name }}</option></select></label>
            <label class="field">标签<input v-model="form.tag" placeholder="按标签筛选…" /></label>
            <label v-if="workspace === 'cdn' || workspace === 'all'" class="field">CDN 地址版本<select v-model="form.family"><option value="">全部</option><option value="4">IPv4</option><option value="6">IPv6</option></select></label>
            <label class="field">端口<input v-model="form.port" type="number" min="1" max="65535" /></label>
            <label class="field">检测条件标识<input v-model="form.scope" placeholder="可在节点详情「历史」页一键复制…" /></label>
          </div>
        </section>
        <section class="filter-group" aria-labelledby="performance-filter-heading">
          <h3 id="performance-filter-heading">性能阈值与排序</h3>
          <div class="filter-group-fields">
            <label class="field">最低测速评分<input v-model="form.min_score" type="number" min="0" max="100" step="any" /></label>
            <label class="field">最低 IP 风险参考分<input v-model="form.min_quality_score" type="number" min="0" max="100" step="any" /></label>
            <label class="field">最大延迟（ms）<input v-model="form.max_latency" type="number" min="0" step="any" /></label>
            <label v-if="workspace === 'cdn' || workspace === 'all'" class="field">最低下载速度（Mbps）<input v-model="form.min_speed" type="number" min="0" step="any" /></label>
            <label class="field">最低成功率（%）<input v-model="form.min_success" type="number" min="0" max="100" step="any" /></label>
            <label class="field">最大抖动（ms）<input v-model="form.max_jitter" type="number" min="0" step="any" /></label>
            <label class="field"><span>排序依据</span><select v-model="form.sort"><option value="recent">最近导入</option><option value="tested">最近检测</option><option value="region">按地区分组</option><option value="name">名称</option><option value="latency">延迟</option><option value="speed">速度</option><option value="score">测速评分</option><option value="quality">IP 风险参考分</option><option value="success">成功率</option><option value="jitter">抖动</option></select></label>
            <div class="filter-checks"><label class="check"><input v-model="form.ascending" type="checkbox" />升序</label><label class="check"><input v-model="form.recommended" type="checkbox" />仅推荐列表</label></div>
          </div>
        </section>
        <section v-if="workspace === 'cdn' || workspace === 'all'" class="filter-group region-filter-group" aria-labelledby="region-filter-heading">
          <h3 id="region-filter-heading">地区规则</h3>
          <div class="filter-group-fields">
            <label class="field span-2">每地区择优数量<input v-model="form.per_region_limit" type="number" min="0" step="1" placeholder="留空或填 0 表示不限…" /></label>
            <RegionLatencyInput v-model="form.region_latency_limits" />
          </div>
        </section>
        <div class="toolbar advanced-actions mobile-only">
          <button type="button" class="button" @click="resetFilters">重置筛选</button>
          <button type="submit" class="button primary">应用筛选</button>
        </div>
      </div>
    </form>

    <div v-if="hasUnappliedFilters" class="unapplied-hint" role="status">
      <span>筛选条件尚未生效。批量操作前会先应用新条件，范围变化时会清除勾选。</span>
      <button type="button" class="button primary compact-btn" @click="apply">立即应用筛选</button>
    </div>

    <div v-if="networkWarning" class="warning-banner" role="status"><span>{{ networkWarning }}</span><button type="button" class="button quiet compact-btn" @click="hideNetworkWarning = true">忽略提示</button></div>
    <p v-if="presetError" class="error-text" role="alert">{{ presetError }}</p>
    <p v-if="error" class="error-text" role="alert">{{ error }}</p>
    <p v-if="message" class="notice" role="status">{{ message }}</p>

    <div class="toolbar table-actions">
      <button type="button" class="button primary" :disabled="busy || loading || !total" @click="openBatch('detect')"><Play :size="15" aria-hidden="true" /> {{ workspace === 'turn' ? '批量 TURN 测试' : picked.size ? '测速所选节点' : '批量测速' }}</button>
      <button type="button" class="button" :disabled="busy || loading || !total" @click="openBatch('quality')">查询 IP 质量</button>
      <button type="button" class="button" :disabled="busy || loading || !total" @click="openDelivery('copy')"><Copy :size="15" aria-hidden="true" /> 批量复制</button>
      <button type="button" class="button" :disabled="busy || loading || !total" @click="openDelivery('download')"><ArrowDownToLine :size="16" aria-hidden="true" /> 批量导出</button>
      <button v-if="hasFilter" type="button" class="button danger" :disabled="busy || loading || !total" @click="previewRetain">用筛选结果覆盖节点</button>
      <template v-if="picked.size">
        <button type="button" class="button compact-btn desktop-only" :disabled="busy || loading" @click="mutate('enable')">启用</button>
        <button type="button" class="button compact-btn desktop-only" :disabled="busy || loading" @click="mutate('disable')">停用</button>
        <button type="button" class="button compact-btn desktop-only" :disabled="busy || loading" @click="openMetadata">标签 / 备注</button>
        <button type="button" class="button danger compact-btn desktop-only" :disabled="busy || loading" @click="mutate('delete')">删除</button>
        <button type="button" class="button quiet compact-btn desktop-only" @click="picked.clear()">取消勾选</button>
      </template>
    </div>
    <span class="sr-only" role="status">{{ sortStatus }}</span>

    <template v-if="rows.length">
      <div v-if="desktop" class="table-wrap desktop-only" tabindex="0" role="region" aria-label="节点数据表格">
        <table class="data-table">
          <thead>
            <tr>
              <th scope="col"><input type="checkbox" :checked="allPicked" :indeterminate="somePicked" aria-label="选择本页" @change="togglePage" /></th>
              <th scope="col" :aria-sort="columnAriaSort('name')">
                <button type="button" class="th-sort-btn" aria-description="可排序" @click="toggleSort('name')">
                  <span>名称 / 地址</span><span class="th-sort-icon" aria-hidden="true"></span>
                </button>
              </th>
              <th scope="col">协议</th>
              <th scope="col">检测状态</th>
              <th scope="col" :aria-sort="columnAriaSort('latency')">
                <button type="button" class="th-sort-btn" aria-description="可排序" @click="toggleSort('latency')">
                  <span>延迟</span><span class="th-sort-icon" aria-hidden="true"></span>
                </button>
              </th>
              <th v-if="workspace === 'cdn' || workspace === 'all'" scope="col" :aria-sort="columnAriaSort('speed')">
                <button type="button" class="th-sort-btn" aria-description="可排序" @click="toggleSort('speed')">
                  <span>下载速度</span><span class="th-sort-icon" aria-hidden="true"></span>
                </button>
              </th>
              <th scope="col" :aria-sort="columnAriaSort('region')">
                <button type="button" class="th-sort-btn" aria-description="可排序" @click="toggleSort('region')">
                  <span>地区<span v-if="workspace === 'turn' || rowGroups.some(group => group.rows.some(row => row.protocol !== 'cdn'))"> / IP 类型</span></span><span class="th-sort-icon" aria-hidden="true"></span>
                </button>
              </th>
              <th scope="col" class="col-tested" :aria-sort="columnAriaSort('tested')">
                <button type="button" class="th-sort-btn" aria-description="可排序" @click="toggleSort('tested')">
                  <span>最近检测</span><span class="th-sort-icon" aria-hidden="true"></span>
                </button>
              </th>
              <th scope="col">操作</th>
            </tr>
          </thead>
          <tbody v-for="group in rowGroups" :key="group.country ?? 'unknown'">
            <tr v-if="applied.sort === 'region'"><th class="region-heading" scope="rowgroup" :colspan="workspace === 'cdn' || workspace === 'all' ? 9 : 8">{{ countryLabel(group.country) }}</th></tr>
            <tr v-for="row in group.rows" :key="row.id">
              <td><input type="checkbox" :checked="picked.has(row.id)" :aria-label="'选择 ' + row.name" @change="setPicked(row.id, ($event.target as HTMLInputElement).checked)" /></td>
              <td>
                <div class="node-cell-stack">
                  <button type="button" class="text-button" @click="detail = row.id">{{ row.name }}</button>
                  <button type="button" class="address-copy mono" :aria-label="'复制 ' + copyableAddress(row)" title="复制节点地址" @click="copyAddress(row)">
                    <span>{{ copyableAddress(row) }}</span>
                    <Check v-if="copiedRowId === row.id" :size="13" aria-hidden="true" />
                    <Copy v-else :size="13" aria-hidden="true" />
                    <span v-if="copiedRowId === row.id" class="copied-tag">已复制</span>
                  </button>
                  <small v-if="row.tags.length" class="muted block">{{ row.tags.join(' · ') }}</small>
                </div>
              </td>
              <td>{{ protocolLabel(row.protocol) }}<small class="muted block">{{ row.transport.toUpperCase() }}</small></td>
              <td>
                <div class="state-chip-group">
                  <span class="state-chip" :data-state="row.enabled ? row.status : 'untested'">{{ row.enabled ? stateLabel(row.status) : '已停用' }}</span>
                  <span v-if="lifecycleLabel(row.lifecycle)" class="state-chip lifecycle-chip" :data-lifecycle="row.lifecycle">{{ lifecycleLabel(row.lifecycle) }}</span>
                </div>
                <small v-if="row.level" class="muted block">{{ detectionLevelLabel(row.level, row.relay_mode) }}</small>
                <RelayCapabilities v-if="row.protocol === 'turn' || row.protocol === 'turns'" :capabilities="row.relay_capabilities" />
              </td>
              <td>{{ metric(row.latency, ' ms') }}</td>
              <td v-if="workspace === 'cdn' || workspace === 'all'">{{ metric(row.speed, ' Mbps') }}</td>
              <td>
                <span>{{ locationLabel(row.location) }}</span>
                <small v-if="locationSourceLabel(row.location)" class="muted block">主来源：{{ locationSourceLabel(row.location) }}</small>
                <small v-if="alternateLocation(row) && locationSourceLabel(alternateLocation(row))" class="muted block">辅助来源：{{ locationSourceLabel(alternateLocation(row)) }} · {{ locationLabel(alternateLocation(row)) }}</small>
                <small v-if="row.protocol !== 'cdn'" class="muted block">{{ ipTypeLabel(row.ip_type) }}</small>
                <small v-if="row.quality_score != null" class="muted block">风险参考分 {{ metric(row.quality_score) }}</small>
              </td>
              <td class="col-tested">{{ dateLabel(row.tested) }}</td>
              <td>
                <div class="toolbar">
                  <button type="button" class="button quiet" :aria-label="'查看 ' + row.name + ' 详情'" @click="detail = row.id">详情</button>
                  <button v-if="row.enabled && ['cdn', 'turn', 'turns', 'stun'].includes(row.protocol)" type="button" class="button quiet" :aria-label="'测速 ' + row.name" @click="open('detect', row)">测速</button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-if="!desktop" class="mobile-select-all mobile-only">
        <label class="check">
          <input type="checkbox" :checked="allPicked" :indeterminate="somePicked" aria-label="全选本页" @change="togglePage" />
          <span>全选本页（{{ rows.length }}）</span>
        </label>
        <button v-if="picked.size" type="button" class="button quiet compact-btn" @click="picked.clear()">清空已选（{{ picked.size }}）</button>
      </div>

      <div v-if="!desktop" class="mobile-card-list mobile-only">
        <template v-for="group in rowGroups" :key="group.country ?? 'unknown'">
          <div v-if="applied.sort === 'region'" class="mobile-region-header">{{ countryLabel(group.country) }}</div>
          <article v-for="row in group.rows" :key="row.id" class="mobile-card" :class="{ selected: picked.has(row.id) }">
            <div class="mobile-card-head">
              <div class="mobile-card-title-group">
                <label class="checkbox-hit">
                  <input type="checkbox" :checked="picked.has(row.id)" :aria-label="'选择 ' + row.name" @change="setPicked(row.id, ($event.target as HTMLInputElement).checked)" />
                </label>
                <button type="button" class="text-button mobile-card-title" @click="detail = row.id">{{ row.name }}</button>
              </div>
              <div class="state-chip-group">
                <span class="state-chip" :data-state="row.enabled ? row.status : 'untested'">{{ row.enabled ? stateLabel(row.status) : '已停用' }}</span>
                <span v-if="lifecycleLabel(row.lifecycle)" class="state-chip lifecycle-chip" :data-lifecycle="row.lifecycle">{{ lifecycleLabel(row.lifecycle) }}</span>
              </div>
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
              <span>{{ protocolLabel(row.protocol) }} · {{ row.transport.toUpperCase() }}</span>
              <span>{{ locationLabel(row.location) }}</span>
              <span>延迟 <strong>{{ metric(row.latency, ' ms') }}</strong></span>
              <span v-if="row.protocol === 'cdn'">下载 <strong>{{ metric(row.speed, ' Mbps') }}</strong></span>
            </div>
            <div class="mobile-card-foot">
              <small class="muted">{{ dateLabel(row.tested) }}</small>
              <div class="toolbar">
                <button type="button" class="button compact-btn" :aria-label="'查看 ' + row.name + ' 详情'" @click="detail = row.id">详情</button>
                <button v-if="row.enabled && ['cdn', 'turn', 'turns', 'stun'].includes(row.protocol)" type="button" class="button compact-btn" :aria-label="'测速 ' + row.name" @click="open('detect', row)">测速</button>
              </div>
            </div>
          </article>
        </template>
      </div>

      <p v-if="hasDbipAttribution" class="attribution-footnote">
        地区数据包含 <a href="https://db-ip.com" target="_blank" rel="noreferrer">IP Geolocation by DB-IP</a>（CC BY 4.0）
      </p>
    </template>

    <div v-else class="empty-state" role="status">
      <strong>{{ loading ? '正在读取节点…' : '没有符合条件的节点' }}</strong>
      <span v-if="!loading && filterDiagnostics">{{ regionFilterDiagnosticsLabel(filterDiagnostics) || '请检查当前筛选条件。' }}</span>
      <span v-if="!loading">{{ hasFilter ? '可尝试放宽或重置筛选条件。' : '当前分类尚未导入节点。' }}</span>
      <div v-if="!loading" class="toolbar empty-state-actions">
        <button v-if="total === 0 && filterDiagnostics?.filtered && applied.region_latency_limits" type="button" class="button primary" @click="clearRegionLatencyLimit">清除地区延迟上限</button>
        <button v-if="hasFilter" type="button" class="button" @click="resetFilters">重置筛选</button>
        <button v-else type="button" class="button primary" @click="emit('import')"><Upload :size="15" aria-hidden="true" /> 导入节点</button>
      </div>
    </div>

    <footer class="table-footer">
      <span>第 {{ page }} / {{ pages }} 页 · 每页 {{ pageSize }} 条</span>
      <div class="toolbar">
        <button type="button" class="button icon-button" aria-label="上一页" :disabled="page <= 1 || loading" @click="load(page - 1)"><ChevronLeft :size="18" aria-hidden="true" /></button>
        <button type="button" class="button icon-button" aria-label="下一页" :disabled="page >= pages || loading" @click="load(page + 1)"><ChevronRight :size="18" aria-hidden="true" /></button>
      </div>
    </footer>

    <div v-if="picked.size" class="sticky-bottom-bar mobile-only" role="region" aria-label="批量节点操作">
      <span class="sticky-bar-title">已选 {{ picked.size }} 项</span>
      <div class="toolbar">
        <button type="button" class="button compact-btn" :disabled="busy || loading" @click="mutate('enable')">启用</button>
        <button type="button" class="button compact-btn" :disabled="busy || loading" @click="mutate('disable')">停用</button>
        <button type="button" class="button compact-btn" :disabled="busy || loading" @click="openMetadata">标签</button>
        <button type="button" class="button danger compact-btn" :disabled="busy || loading" @click="mutate('delete')">删除</button>
      </div>
    </div>
  </section>

  <NodeDetail v-if="detail !== undefined" :id="detail" @close="detail = undefined" @quality-checked="qualityChecked" @updated="qualityChecked" />
  <ExportDialog v-if="delivery" :action="delivery" :scopes="deliveryScopes" :relay="workspace === 'turn'" @close="delivery = undefined" @done="deliveryDone" />

  <Modal v-if="modal" :dismissible="!busy" :title="{ detect: singleTarget ? '节点测速' : '批量测速', quality: '查询 IP 质量', metadata: '批量编辑标签与备注', retain: '用筛选结果覆盖节点' }[modal]" @close="modal = undefined">
    <p v-if="modalError" class="error-text" role="alert">{{ modalError }}</p>
    <form v-if="modal === 'detect' || modal === 'quality'" class="stack" @submit.prevent="start">
      <p v-if="singleTarget"><strong>{{ singleTarget.name }}</strong></p>
      <label v-else class="field">选择范围<select v-model="detection.scope">
        <option v-if="picked.size" value="picked">已勾选的 {{ picked.size }} 个节点</option>
        <option value="filtered">全部筛选结果（{{ total }} 个，包含其他页）</option>
        <option value="all">当前分类的所有节点</option>
      </select></label>
      <template v-if="modal === 'detect'">
        <label v-if="allowedSpeedGroups.length > 1" class="field">测试项目<select v-model="detection.group"><option v-for="group in allowedSpeedGroups" :key="group" :value="group">{{ detectionGroups[group] }}</option></select></label>
        <label class="field">测速方式<select v-model="detection.fast"><option :value="true">快速测速（单次采样、不重试、上限 64 KiB）</option><option :value="false">按设置完整测速</option></select></label>
        <label v-if="!singleTarget" class="check"><input :checked="!detection.onlyExpired" type="checkbox" @change="detection.onlyExpired = !($event.target as HTMLInputElement).checked" /> 穿透冷却期（强制复测处于自动冷却中的节点）</label>
        <p v-if="detection.group === 'turn_relay'" class="muted">中继测试使用「设置 → 检测目标」中保存的验证方式和目标。</p>
        <p v-else-if="!singleTarget" class="muted">只测试已启用且支持所选项目的节点。</p>
      </template>
      <label v-else class="check"><input v-model="detection.onlyExpired" type="checkbox" /> 仅更新过期或缺少的结果</label>
      <label v-if="modal === 'quality' && workspace === 'turn'" class="check"><input v-model="detection.onlyPassed" type="checkbox" /> 仅查询测速通过的 TURN 节点</label>
      <p v-if="modal === 'quality'" class="muted">相同公网 IP 只查一次；网络用途分类取自已启用的查询服务。</p>
      <div class="dialog-actions">
        <button type="button" class="button" :disabled="busy" @click="modal = undefined">取消</button>
        <button type="submit" class="button primary" :disabled="busy || (!singleTarget && detection.scope === 'picked' && !picked.size)">加入队列</button>
      </div>
    </form>
    <div v-else-if="modal === 'retain'" class="stack">
      <label class="field">处理方式<select :value="retainMode" :disabled="busy" @change="changeRetainMode(($event.target as HTMLSelectElement).value as 'disable' | 'delete')">
        <option value="disable">仅停用未命中节点（推荐，随时可启用且不阻塞订阅刷新）</option>
        <option value="delete">移出未命中节点（软删除，来源刷新默认跳过）</option>
      </select></label>
      <template v-if="retainPreview">
        <p>保留当前分类中符合条件的 <strong>{{ retainPreview.kept }}</strong> 个节点（含其他页），{{ retainMode === 'disable' ? '停用' : '移出' }}该分类其余 <strong>{{ retainPreview.removed }}</strong> 个{{ retainMode === 'disable' ? '启用' : '' }}节点。</p>
        <div v-if="retainMode === 'delete' && (retainPreview.gist_protected_count ?? 0) > 0" class="danger-banner" role="alert">
          <span>高危预警：将移出 <strong>{{ retainPreview.gist_protected_count }}</strong> 个线上 Gist 保护中的在用节点！移出后其 Gist 保护记录也会一并解除，建议优先使用「仅停用」模式。</span>
        </div>
        <p v-else-if="retainMode === 'disable' && (retainPreview.gist_protected_count ?? 0) > 0" class="notice" role="status">
          已自动额外保留 {{ retainPreview.gist_protected_count }} 个线上 Gist 保护中的在用节点。
        </p>
        <p v-if="retainPreview.kept && retainPreview.removed" class="muted">{{ retainMode === 'disable' ? '操作前会自动备份。未命中节点仅设为已停用，保留测速历史且后续订阅刷新不会跳过。' : '操作前会自动备份。节点为软删除（保留历史），后续可在「设置 → 任务与限制」恢复或彻底物理清除。' }}</p>
        <p v-else class="muted">{{ retainPreview.kept ? '所有节点都符合筛选条件，无需处理。' : '筛选结果为空，请调整条件后重试。' }}</p>
      </template>
      <p v-else-if="busy" class="muted" role="status">正在计算预览…</p>
      <div class="dialog-actions">
        <button type="button" class="button" :disabled="busy" @click="modal = undefined">取消</button>
        <button v-if="retainPreview" type="button" :class="retainMode === 'delete' ? 'button danger-solid' : 'button primary'" :disabled="busy || !retainPreview.kept || !retainPreview.removed" @click="updateRetain(retainPreview.token)">{{ retainMode === 'disable' ? '确认仅停用' : '确认移出' }}</button>
        <button v-else-if="!busy" type="button" class="button" @click="updateRetain()">重新预览</button>
      </div>
    </div>
    <form v-else class="stack" @submit.prevent="mutate('metadata')">
      <label class="field">标签处理方式
        <select v-model="metadata.tagMode">
          <option value="add">追加标签（保留原有标签）</option>
          <option value="remove">移除指定标签</option>
          <option value="replace">替换全部标签（留空则清空全部标签）</option>
        </select>
      </label>
      <label class="field">{{ { add: '追加标签（逗号分隔）', remove: '要移除的标签（逗号分隔）', replace: '替换为以下标签（逗号分隔，留空清空）' }[metadata.tagMode] }}
        <input v-model="metadata.tags" placeholder="例如：主力, 低延迟…" />
      </label>
      <label class="check"><input v-model="metadata.clearNotes" type="checkbox" /> 清空原有备注</label>
      <label class="field">备注（留空则保留原备注）<textarea v-model="metadata.notes" :disabled="metadata.clearNotes" maxlength="2000" rows="3" /></label>
      <div class="dialog-actions">
        <button type="button" class="button" :disabled="busy" @click="modal = undefined">取消</button>
        <button type="submit" class="button primary" :disabled="busy || !(metadata.tags.trim() || metadata.notes.trim() || metadata.clearNotes || metadata.tagMode === 'replace')">保存标记</button>
      </div>
    </form>
  </Modal>

  <ConfirmDialog
    v-if="showDeleteConfirm"
    :title="'删除选中的 ' + picked.size + ' 个节点？'"
    message="所选节点将从列表中软删除移出，历史测速记录会保留，操作前会自动备份数据库。"
    detail="后续可在「设置 → 任务与限制」中恢复或彻底物理清除。"
    confirm-label="确认删除"
    danger
    :busy="busy"
    @confirm="confirmDeletePicked"
    @cancel="showDeleteConfirm = false"
  />
</template>
