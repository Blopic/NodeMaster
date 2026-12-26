<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { RotateCcw, Route, Save, Shield } from 'lucide-vue-next'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import { dateLabel, diagnosticLabel, errorMessage, exportAppLogs, formatBytes, isAbortError, metric, recommendationLabels, relayModes, request, send, type MaintenanceStatus, type RecommendationWeights, type RelayMode } from '../api'

const emit = defineEmits<{ dirty: [value: boolean] }>()

type Section = 'cdn' | 'execution' | 'ranking' | 'quality'
type Numeric = { key: string; label: string; min: number; max: number; step?: number }
const sections: { id: Section; title: string }[] = [
  { id: 'cdn', title: '检测目标' },
  { id: 'execution', title: '任务与限制' },
  { id: 'ranking', title: '评分与更新' },
  { id: 'quality', title: 'IP 质量与出口' },
]
const executionCore: Numeric[] = [
  { key: 'connect_timeout', label: '连接超时（秒）', min: 0.05, max: 20, step: 0.05 },
  { key: 'request_timeout', label: '请求超时（秒）', min: 0.05, max: 30, step: 0.05 },
  { key: 'probe_timeout', label: '单次检测超时（秒）', min: 0.1, max: 90, step: 0.1 },
  { key: 'attempts', label: '每个节点的检测次数', min: 1, max: 8 },
  { key: 'retries', label: '失败重试次数', min: 0, max: 3 },
  { key: 'retry_delay', label: '重试间隔（秒）', min: 0, max: 10, step: 0.1 },
  { key: 'cdn_concurrency', label: 'CDN 初筛并发', min: 1, max: 50 },
  { key: 'download_concurrency', label: '下载测速并发', min: 1, max: 10 },
  { key: 'download_duration', label: '单次下载时限（秒）', min: 0.5, max: 15, step: 0.1 },
  { key: 'turn_concurrency', label: 'TURN 探测并发', min: 1, max: 20 },
]
const executionAdvanced: Numeric[] = [
  { key: 'max_candidates', label: 'CIDR 网段抽样数', min: 1, max: 256 },
  { key: 'backup_keep_count', label: '自动保留备份份数', min: 1, max: 50 },
  { key: 'history_retention_days', label: '历史事件与已删结果保留（天）', min: 1, max: 3650 },
  { key: 'fail_cooldown_threshold', label: '冷却连续失败阈值（硬错计2）', min: 1, max: 20 },
  { key: 'fail_quarantine_threshold', label: '软隔离连续失败阈值', min: 2, max: 50 },
  { key: 'cooldown_base_hours', label: '首次冷却时长（小时，1x/2x/6x）', min: 0.5, max: 168, step: 0.5 },
]
const ranking: Numeric[] = [
  { key: 'latency_target', label: '评分延迟基准（ms）', min: 1, max: 5000, step: 0.1 },
  { key: 'speed_target', label: '评分速度基准（Mbps）', min: 0.1, max: 1000, step: 0.1 },
  { key: 'jitter_target', label: '评分抖动基准（ms）', min: 0.1, max: 1000, step: 0.1 },
  { key: 'change_ms', label: '明显变化阈值（ms）', min: 1, max: 2000, step: 0.1 },
  { key: 'change_score', label: '明显变化阈值（分）', min: 1, max: 100, step: 0.1 },
  { key: 'top_n', label: '推荐列表 Top N', min: 1, max: 500 },
]
const qualityOptions: Numeric[] = [
  { key: 'quality_timeout', label: '质量查询超时（秒）', min: 1, max: 60, step: 0.5 },
  { key: 'source_timeout', label: '订阅/来源下载超时（秒）', min: 1, max: 60, step: 0.5 },
  { key: 'quality_cache_hours', label: '缓存有效期（小时）', min: 1, max: 8760 },
  { key: 'quality_retention_days', label: '查询记录保留（天）', min: 1, max: 3650 },
  { key: 'quality_interval_seconds', label: '同一服务查询间隔（秒）', min: 1, max: 60, step: 0.1 },
]
const weights = { latency: '延迟权重', speed: '下载权重', success: '成功率权重', jitter: '抖动权重' }
type Provider = 'ipinfo' | 'abuseipdb' | 'ipapi'
type Settings = Record<string, string | number | boolean> & {
  cdn_domain: string
  cdn_path: string
  download_bytes: number
  download_duration: number
  download_concurrency: number
  latency_metric: 'tcp' | 'ttfb'
  location_priority: 'edge_first' | 'database_first'
  two_stage_speedtest: boolean
  cdn_direct_probe: boolean
  quality_proxy_url: string
  quality_timeout: number
  source_timeout: number
  backup_keep_count: number
  history_retention_days: number
  weights: Record<keyof typeof weights, number>
  recommendation_weights: RecommendationWeights
  relay_mode: RelayMode
  relay_host: string
  relay_port: number
  relay_echo_timeout: number
  relay_tcp_host: string
  relay_tcp_port: number
  relay_tcp_probe: 'auto' | 'http' | 'tls' | 'http_ip'
  relay_tcp_path: string
}
type SettingsResponse = Omit<Settings, 'provider_keys'> & { provider_keys: Record<Provider, boolean> }
type ExitResult = { ip: string; family: number; latency_ms: number }
type OfflineGeoKind = 'country' | 'asn'
type OfflineGeoStatus = {
  available: boolean; country?: boolean; asn?: boolean; asn_available?: boolean;
  source_label?: string | null; source?: { country?: string; asn?: string }; license?: string; license_url?: string;
  country_count?: number | null; updated?: string | null; path?: string | null; message?: string | null;
  databases?: Record<OfflineGeoKind, { available: boolean; updated?: string | null }>;
  update?: { updated: Record<string, unknown>; errors: Record<string, string> }
}

const view = new AbortController()

function sectionFromHash(): Section {
  const match = /^#settings-(cdn|execution|ranking|quality)$/.exec(location.hash)
  return (match?.[1] as Section | undefined) ?? 'cdn'
}

const tab = ref<Section>(sectionFromHash())

function selectTab(next: Section) {
  tab.value = next
  const targetHash = next === 'cdn' ? '#settings' : '#settings-' + next
  if (location.hash !== targetHash) window.history.replaceState(null, '', targetHash)
}

function syncTabFromHash() {
  if (location.hash === '#settings' || location.hash.startsWith('#settings-')) {
    tab.value = sectionFromHash()
  }
}
const formRef = ref<HTMLFormElement>()
const settings = ref<Settings>()
const configured = ref<Record<Provider, boolean>>({ ipinfo: false, abuseipdb: false, ipapi: false })
const secret = reactive({ ipinfo: '', abuseipdb: '', ipapi: '' })
const clearSecret = reactive({ ipinfo: false, abuseipdb: false, ipapi: false })
const usage = ref<{ provider: string; status: string; count: number }[]>([])
const error = ref('')
const notice = ref('')
const presetHint = ref('')
const busy = ref(false)
const proxy = ref('')
const exitBusy = ref(false)
const exitError = ref('')
const directExit = ref<ExitResult>()
const proxyExit = ref<ExitResult>()
const providers = { ipinfo: 'IPinfo', abuseipdb: 'AbuseIPDB', ipapi: 'ipapi.is（可选）' }
const speedPresets = [
  { name: '极速初筛', summary: '采样 1 次 · 不重试 · 下载 256 KiB / 1s · 初筛并发 20 / 下载并发 2', values: { attempts: 1, retries: 0, latency_metric: 'ttfb', download_bytes: 262144, download_duration: 1, cdn_concurrency: 20, download_concurrency: 2, two_stage_speedtest: true } },
  { name: '常规平衡', summary: '采样 2 次 · 重试 1 次 · 下载 1 MiB / 2.5s · 初筛并发 10 / 下载并发 3', values: { attempts: 2, retries: 1, latency_metric: 'ttfb', download_bytes: 1048576, download_duration: 2.5, cdn_concurrency: 10, download_concurrency: 3, two_stage_speedtest: true } },
  { name: '精准测速', summary: '采样 3 次 · 重试 1 次 · 下载 5 MiB / 8s · 初筛并发 8 / 下载并发 2', values: { attempts: 3, retries: 1, latency_metric: 'ttfb', download_bytes: 5242880, download_duration: 8, cdn_concurrency: 8, download_concurrency: 2, two_stage_speedtest: true } },
] as const

const offlineGeo = ref<OfflineGeoStatus>()
const offlineGeoBusy = ref(false)
const maintenance = ref<MaintenanceStatus>()
const cleanupBusy = ref(false)
const nodeMaintScope = ref<'all' | 'cdn' | 'turn'>('turn')
const includeQuarantined = ref(false)
const targetBusy = ref(false)
const targetMessage = ref('')
const savedTarget = ref('')
const savedSettings = ref('')
const pendingMaintConfirm = ref<'restore' | 'purge' | null>(null)
const hasAndroidLogExport = typeof window !== 'undefined' && Boolean((window as Window & { AndroidBridge?: { exportAppLog?: unknown } }).AndroidBridge?.exportAppLog)

async function exportLogs() {
  error.value = ''; notice.value = ''
  try {
    await exportAppLogs()
    notice.value = '已触发排错日志导出。'
  } catch (e) { error.value = errorMessage(e) }
}

const target = computed(() => targetSettings(settings.value))
const canCheckTarget = computed(() => Boolean(target.value?.host?.trim()))
const isTargetDraftUnsaved = computed(() => Boolean(target.value?.host?.trim()) && JSON.stringify(target.value) !== savedTarget.value)
const hasUnsavedChanges = computed(() => Boolean(settings.value) && (JSON.stringify(settings.value) !== savedSettings.value ||
  Object.values(secret).some(value => value.trim()) || Object.values(clearSecret).some(Boolean)))

watch(hasUnsavedChanges, val => emit('dirty', val), { immediate: true })
onUnmounted(() => emit('dirty', false))

const downloadLimitMib = computed({
  get: () => Number(((Number(settings.value?.download_bytes) || 0) / 1048576).toFixed(3)),
  set: (value: number) => { if (settings.value) settings.value.download_bytes = Math.max(1, Math.round(value * 1048576)) },
})
const downloadLimitLabel = computed(() => {
  const bytes = Number(settings.value?.download_bytes) || 0
  return bytes >= 1048576 ? (Number((bytes / 1048576).toFixed(2)) + ' MiB') : (Number((bytes / 1024).toFixed(1)) + ' KiB')
})

function isSpeedPresetActive(preset: typeof speedPresets[number]) {
  const cur = settings.value
  if (!cur) return false
  return Object.entries(preset.values).every(([k, v]) => cur[k] === v)
}

function targetSettings(options?: Settings) {
  if (!options) return
  const mode = options.relay_mode
  if (mode === 'tcp') {
    return {
      mode, host: options.relay_tcp_host, port: options.relay_tcp_port, probe: options.relay_tcp_probe,
      path: options.relay_tcp_path, connect: options.connect_timeout, timeout: options.relay_echo_timeout,
    }
  }
  return { mode, host: options.relay_host, port: options.relay_port, timeout: options.relay_echo_timeout }
}
watch(target, () => { targetMessage.value = '' })

function receive(value: SettingsResponse) {
  const { provider_keys, offline_geo, ...options } = value as SettingsResponse & { offline_geo?: OfflineGeoStatus }
  configured.value = provider_keys
  if (offline_geo) offlineGeo.value = offline_geo
  settings.value = options as Settings
  savedSettings.value = JSON.stringify(settings.value)
  savedTarget.value = JSON.stringify(targetSettings(settings.value))
  targetMessage.value = ''
  presetHint.value = ''
}

function revertChanges() {
  if (!savedSettings.value) return
  settings.value = JSON.parse(savedSettings.value) as Settings
  for (const key of Object.keys(providers) as Provider[]) {
    secret[key] = ''
    clearSecret[key] = false
  }
  error.value = ''
  presetHint.value = ''
}

function syncCloudflareDownloadPath() {
  const current = settings.value
  if (!current || current.cdn_domain.toLowerCase() !== 'speed.cloudflare.com') return
  const [pathname, query] = current.cdn_path.split('?', 2)
  if (pathname !== '/__down' || !query) return
  const params = new URLSearchParams(query)
  if (!/^\d+$/.test(params.get('bytes') || '')) return
  params.set('bytes', String(current.download_bytes))
  const path = pathname + '?' + params.toString()
  if (path !== current.cdn_path) current.cdn_path = path
}

function setDownloadBytes(bytes: number) {
  if (settings.value) settings.value.download_bytes = bytes
}

function applySpeedPreset(preset: typeof speedPresets[number]) {
  if (!settings.value) return
  Object.assign(settings.value, preset.values)
  presetHint.value = `已套用「${preset.name}」（同步联动「任务与限制」参数：${preset.summary}），保存设置后生效。`
}

watch(() => [settings.value?.cdn_domain, settings.value?.cdn_path, settings.value?.download_bytes], syncCloudflareDownloadPath)

async function load() {
  error.value = ''
  const options = { signal: view.signal }
  try {
    const [loaded, usageResp, maintResp] = await Promise.all([
      request<SettingsResponse>('/api/settings', options),
      request<{ records: typeof usage.value }>('/api/ip-quality/usage', options),
      request<MaintenanceStatus>('/api/maintenance/status', options).catch(e => {
        if (view.signal.aborted || isAbortError(e)) throw e
        return undefined
      }),
    ])
    if (view.signal.aborted) return
    receive(loaded)
    usage.value = usageResp.records
    maintenance.value = maintResp
  } catch (e) { if (!view.signal.aborted && !isAbortError(e)) error.value = errorMessage(e) }
}

async function runCleanup() {
  if (cleanupBusy.value) return
  cleanupBusy.value = true; error.value = ''; notice.value = ''
  try {
    const res = await send<{ quality_deleted: number; results_deleted: number; events_deleted: number; backups_deleted: number; backups_freed_bytes: number; status: MaintenanceStatus }>('/api/maintenance/cleanup')
    maintenance.value = res.status
    notice.value = `清理完成：质量记录 ${res.quality_deleted} 条、历史结果 ${res.results_deleted} 条、任务事件 ${res.events_deleted} 条、旧备份 ${res.backups_deleted} 份（释放 ${formatBytes(res.backups_freed_bytes)}）。`
  } catch (e) { error.value = errorMessage(e) }
  finally { cleanupBusy.value = false }
}

const maintScopeLabel = computed(() => ({ all: '全部', cdn: 'CDN', turn: 'TURN / STUN' }[nodeMaintScope.value]))

async function executeMaintConfirm() {
  const mode = pendingMaintConfirm.value
  pendingMaintConfirm.value = null
  if (!mode || cleanupBusy.value) return
  cleanupBusy.value = true; error.value = ''; notice.value = ''
  try {
    if (mode === 'restore') {
      const res = await send<{ restored: number; reactivated: number; eliminated_cleared: number; status: MaintenanceStatus }>('/api/nodes/restore', {
        workspace: nodeMaintScope.value, include_quarantined: includeQuarantined.value,
      })
      maintenance.value = res.status
      notice.value = `恢复完成：已移出节点恢复 ${res.restored} 条，冷却/软隔离复活 ${res.reactivated} 条，清除淘汰标记 ${res.eliminated_cleared} 条。`
    } else {
      const res = await send<{ purged: number; results_deleted: number; sources_unlinked: number; eliminated_cleared: number; status: MaintenanceStatus }>('/api/nodes/purge', {
        workspace: nodeMaintScope.value, clear_eliminated: true, confirm: true,
      })
      maintenance.value = res.status
      notice.value = `物理清除完成（已先自动备份）：删除节点 ${res.purged} 条、关联历史 ${res.results_deleted} 条、来源关联 ${res.sources_unlinked} 条，清除淘汰标记 ${res.eliminated_cleared} 条。`
    }
  } catch (e) { error.value = errorMessage(e) }
  finally { cleanupBusy.value = false }
}

async function updateOfflineGeo() {
  if (offlineGeoBusy.value) return
  offlineGeoBusy.value = true; error.value = ''; notice.value = ''
  try {
    offlineGeo.value = await send<OfflineGeoStatus>('/api/quality/offline-geo/update')
    const failed = Object.keys(offlineGeo.value.update?.errors || {})
    notice.value = failed.length ? `离线 IP 地区库部分更新失败：${failed.join('、')}` : (offlineGeo.value.available ? '离线 IP 地区库已更新。' : (offlineGeo.value.message || '离线库暂不可用。'))
  }
  catch (e) { error.value = errorMessage(e) }
  finally { offlineGeoBusy.value = false }
}

function geoAvailable(kind: OfflineGeoKind) {
  return offlineGeo.value?.databases?.[kind]?.available ?? offlineGeo.value?.[kind] ?? false
}
function geoUpdated(kind: OfflineGeoKind) { return offlineGeo.value?.databases?.[kind]?.updated }

async function submitForm() {
  const formEl = formRef.value
  if (formEl) {
    const controls = Array.from(formEl.elements).filter(
      (el): el is HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement =>
        el instanceof HTMLInputElement || el instanceof HTMLSelectElement || el instanceof HTMLTextAreaElement,
    )
    for (const control of controls) {
      if (control.disabled) continue
      if (!control.checkValidity()) {
        const pane = control.closest<HTMLElement>('[data-tab]')
        const paneTab = pane?.dataset.tab as Section | undefined
        if (paneTab && paneTab !== tab.value) {
          tab.value = paneTab
          await nextTick()
        }
        const detailsEl = control.closest('details')
        if (detailsEl && !detailsEl.open) detailsEl.open = true
        await nextTick()
        control.focus()
        control.reportValidity()
        return
      }
    }
  }
  await save()
}

async function save() {
  if (!settings.value || busy.value) return
  busy.value = true; error.value = ''; notice.value = ''
  try {
    const payload = { ...settings.value } as Record<string, unknown>
    for (const key of Object.keys(providers) as Provider[]) {
      if (clearSecret[key]) payload[key + '_key'] = ''
      else if (secret[key].trim()) payload[key + '_key'] = secret[key].trim()
    }
    receive(await send<SettingsResponse>('/api/settings', payload, 'PUT'))
    for (const key of Object.keys(providers) as Provider[]) { secret[key] = ''; clearSecret[key] = false }
    notice.value = '设置已保存，新任务将使用这些参数。'
  } catch (e) { error.value = errorMessage(e) }
  finally { busy.value = false }
}

async function checkExit(kind: 'direct' | 'proxy') {
  if (exitBusy.value) return
  exitBusy.value = true; exitError.value = ''
  const result = kind === 'direct' ? directExit : proxyExit
  result.value = undefined
  try {
    result.value = await send<ExitResult>('/api/exit-ip', {
      kind,
      test_url: settings.value?.exit_url,
      ...(kind === 'proxy' ? { proxy_url: proxy.value.trim() } : {}),
    })
  } catch (e) { exitError.value = errorMessage(e) }
  finally { exitBusy.value = false }
}

async function checkTarget() {
  const cur = settings.value
  if (!cur || !canCheckTarget.value || targetBusy.value) return
  const checked = target.value
  const checkedKey = JSON.stringify(checked)
  targetBusy.value = true
  targetMessage.value = ''
  const draftBody = cur.relay_mode === 'tcp'
    ? {
        relay_mode: cur.relay_mode,
        relay_tcp_host: cur.relay_tcp_host,
        relay_tcp_port: cur.relay_tcp_port,
        relay_tcp_probe: cur.relay_tcp_probe,
        relay_tcp_path: cur.relay_tcp_path,
        relay_echo_timeout: cur.relay_echo_timeout,
        connect_timeout: cur.connect_timeout,
        request_timeout: cur.request_timeout,
      }
    : {
        relay_mode: cur.relay_mode,
        relay_host: cur.relay_host,
        relay_port: cur.relay_port,
        relay_echo_timeout: cur.relay_echo_timeout,
        connect_timeout: cur.connect_timeout,
        request_timeout: cur.request_timeout,
      }
  try {
    const result = await send<{ status: string; latency_ms?: number; tcp_reachable?: boolean; peer_ip?: string; peer_dns_source?: string; peer_dns_warning?: string }>('/api/turn/echo-check', draftBody)
    if (checkedKey !== JSON.stringify(target.value)) return
    if (result.status === 'passed' && checked) {
      const messages = { echo: '本机收到 UDP 原样回显', stun: '本机收到 STUN 响应', tcp: '本机收到有效 TCP 目标响应' }
      targetMessage.value = messages[checked.mode] + ' · ' + metric(result.latency_ms, ' ms')
    } else if (checked?.mode === 'echo' && result.tcp_reachable) {
      targetMessage.value = '该端口 TCP 可连但未返回 UDP 原样回显，可能是仅支持 TCP 的反代或业务端口。若需验证通过 TURN 访问此端口，请切换为「TCP 中继 (RFC 6062)」。'
    } else {
      targetMessage.value = diagnosticLabel(result.status)
    }
    if (result.peer_ip) targetMessage.value += ' · 实际目标 IP：' + result.peer_ip + (result.peer_dns_source === 'doh' ? '（公网 DoH）' : '')
    if (result.peer_dns_warning) targetMessage.value += ' · ' + diagnosticLabel(result.peer_dns_warning)
  } catch (e) { if (checkedKey === JSON.stringify(target.value)) targetMessage.value = errorMessage(e) }
  finally { targetBusy.value = false }
}

function useStunTarget() {
  if (!settings.value) return
  settings.value.relay_mode = 'stun'
  settings.value.relay_host = 'stun.cloudflare.com'
  settings.value.relay_port = 3478
  settings.value.relay_echo_timeout = Math.max(Number(settings.value.relay_echo_timeout), 3)
}

function useTcpTarget(host: string) {
  if (!settings.value) return
  settings.value.relay_mode = 'tcp'
  settings.value.relay_tcp_host = host
  settings.value.relay_tcp_port = 80
  settings.value.relay_tcp_probe = 'http'
  settings.value.relay_tcp_path = '/'
}

onMounted(() => {
  window.addEventListener('hashchange', syncTabFromHash)
  void load()
})
onUnmounted(() => {
  view.abort()
  window.removeEventListener('hashchange', syncTabFromHash)
})
</script>

<template>
  <section class="panel settings-panel">
    <header class="panel-heading">
      <div>
        <h2>应用设置</h2>
        <p class="muted">设置保存在本机，修改后请点击保存。</p>
        <p v-if="hasUnsavedChanges" class="settings-dirty" role="status">有未保存更改</p>
      </div>
      <div v-if="settings" class="toolbar">
        <button v-if="hasUnsavedChanges" type="button" class="button" :disabled="busy" @click="revertChanges">
          <RotateCcw :size="15" aria-hidden="true" /> 放弃更改
        </button>
        <button type="submit" form="settings-form" class="button primary" :disabled="busy">
          <Save :size="16" aria-hidden="true" /> {{ busy ? '保存中…' : '保存设置' }}
        </button>
      </div>
    </header>

    <p v-if="error" class="error-text" role="alert">{{ error }} <button v-if="!settings" type="button" class="button" @click="load">重试</button></p>
    <p v-if="notice" class="notice" role="status">{{ notice }}</p>

    <div v-if="settings" class="segmented settings-tabs" role="tablist" aria-label="设置类别">
      <button v-for="item in sections" :key="item.id" type="button" role="tab" :aria-selected="tab === item.id" @click="selectTab(item.id)">{{ item.title }}</button>
    </div>

    <form v-if="settings" id="settings-form" ref="formRef" class="stack" novalidate @submit.prevent="submitForm">
      <div class="stack" data-tab="cdn" :hidden="tab !== 'cdn'">
        <div class="settings-block">
          <h3>CDN 优选测速</h3>
          <p class="muted">连接实际候选 IP，并使用这里配置的域名与请求路径。默认端口用于新导入、未显式指定端口的 CDN 地址。</p>
          <div class="form-grid">
            <label class="field">测试域名<input v-model="settings.cdn_domain" required /></label>
            <label class="field">传输协议<select v-model="settings.cdn_scheme"><option value="https">HTTPS</option><option value="http">HTTP</option></select></label>
            <label class="field">默认端口<input v-model.number="settings.cdn_port" type="number" min="1" max="65535" required /></label>
            <label class="field">下载上限（MiB）<input v-model.number="downloadLimitMib" type="number" min="0.001" max="10" step="0.001" required /><small class="muted">当前 {{ downloadLimitLabel }}，最多 10 MiB</small></label>
            <label class="field span-2">请求路径<input v-model="settings.cdn_path" maxlength="1500" required /></label>
            <details class="settings-advanced span-2">
              <summary>高级选项（TLS SNI 与 Host 覆盖）</summary>
              <div class="form-grid">
                <label class="field">TLS SNI（留空使用测试域名）<input v-model="settings.cdn_sni" /></label>
                <label class="field">HTTP Host（留空使用测试域名）<input v-model="settings.cdn_host" /></label>
              </div>
            </details>
          </div>
          <div class="toolbar speed-presets">
            <span class="muted">测速预设</span>
            <button
              v-for="preset in speedPresets"
              :key="preset.name"
              type="button"
              class="button"
              :aria-pressed="isSpeedPresetActive(preset)"
              :disabled="busy"
              @click="applySpeedPreset(preset)"
            >
              {{ preset.name }}
            </button>
          </div>
          <p v-if="presetHint" class="notice" role="status">{{ presetHint }}</p>
          <div class="toolbar download-presets">
            <span class="muted">下载档位</span>
            <button
              v-for="option in [{ label: '256 KiB', bytes: 262144 }, { label: '1 MiB', bytes: 1048576 }, { label: '2 MiB', bytes: 2097152 }, { label: '5 MiB', bytes: 5242880 }]"
              :key="option.bytes"
              type="button"
              class="button"
              :aria-pressed="settings.download_bytes === option.bytes"
              :disabled="busy"
              @click="setDownloadBytes(option.bytes)"
            >
              {{ option.label }}
            </button>
          </div>
        </div>

        <div class="settings-block">
          <h3>TURN 中继验证</h3>
          <p v-if="settings.relay_mode === 'echo'" class="muted">请填写会原样回复 UDP 数据的公网靶机 IP；无自建回显靶机时可切换至 Cloudflare STUN 或 TCP 中继。</p>
          <p v-else-if="settings.relay_mode === 'tcp'" class="muted">通过 TURN 的 TCP 数据连接（RFC 6062）验证 HTTP 响应或 TLS 握手。</p>
          <p v-else class="muted">请填写可从 TURN 服务器访问的公网 STUN 服务。</p>
          <div class="form-grid">
            <label class="field">验证方式<select v-model="settings.relay_mode"><option v-for="(label, mode) in relayModes" :key="mode" :value="mode">{{ label }}</option></select></label>
            <template v-if="settings.relay_mode === 'tcp'">
              <label class="field">TCP 目标域名或 IP<input v-model.trim="settings.relay_tcp_host" spellcheck="false" required /></label>
              <label class="field">TCP 目标端口<input v-model.number="settings.relay_tcp_port" type="number" min="1" max="65535" required /></label>
              <label class="field">TCP 探测类型<select v-model="settings.relay_tcp_probe"><option value="auto">自动（按端口选择 HTTP / TLS）</option><option value="http">HTTP HEAD</option><option value="tls">TLS 握手</option><option value="http_ip">HTTP GET · 回显出口 IP</option></select></label>
              <label v-if="settings.relay_tcp_probe !== 'tls'" class="field span-2">TCP 目标 HTTP 路径<input v-model="settings.relay_tcp_path" spellcheck="false" maxlength="1500" required /></label>
            </template>
            <template v-else>
              <label class="field">{{ settings.relay_mode === 'stun' ? 'STUN 域名或 IP' : 'UDP 回显 IP' }}<input v-model.trim="settings.relay_host" spellcheck="false" /></label>
              <label class="field">{{ settings.relay_mode === 'stun' ? 'STUN 端口' : 'UDP 回显端口' }}<input v-model.number="settings.relay_port" type="number" min="1" max="65535" required /></label>
            </template>
            <label class="field">目标响应超时（秒）<input v-model.number="settings.relay_echo_timeout" type="number" min="0.05" max="15" step="0.05" required /></label>
          </div>
          <div class="toolbar">
            <template v-if="settings.relay_mode === 'tcp'">
              <button type="button" class="button" :disabled="targetBusy || busy" @click="useTcpTarget('1.1.1.1')">使用公网 IP 1.1.1.1:80（免 DNS）</button>
              <button type="button" class="button" :disabled="targetBusy || busy" @click="useTcpTarget('cp.cloudflare.com')">使用 cp.cloudflare.com:80</button>
            </template>
            <button v-else type="button" class="button" :disabled="targetBusy || busy" @click="useStunTarget">使用 Cloudflare STUN</button>
            <button type="button" class="button" :disabled="targetBusy || busy || !canCheckTarget" @click="checkTarget">{{ targetBusy ? '正在验证…' : '从本机验证目标' }}</button>
            <small v-if="isTargetDraftUnsaved" class="muted">将直接验证当前草稿目标（未保存，不影响后台计划任务）。</small>
          </div>
          <p v-if="targetMessage" class="notice" role="status">{{ targetMessage }}</p>
        </div>
      </div>

      <div class="stack" data-tab="execution" :hidden="tab !== 'execution'">
        <div class="settings-block">
          <h3>测速调度与地区口径</h3>
          <div class="form-grid">
            <label class="field">地区归类优先级<select v-model="settings.location_priority"><option value="edge_first">实测机房优先</option><option value="database_first">IP 归属库优先</option></select></label>
            <label class="field">延迟口径<select v-model="settings.latency_metric"><option value="ttfb">HTTP 首字节延迟（TTFB，推荐）</option><option value="tcp">TCP 连接延迟（代理/TUN 下会失真）</option></select></label>
            <label class="check span-2"><input v-model="settings.cdn_direct_probe" type="checkbox" /> 节点测速（CDN / TURN / STUN）强制直连（忽略本机 HTTP/HTTPS 代理环境变量；系统级 TUN 仍需关闭或分流）</label>
            <label class="check span-2"><input v-model="settings.two_stage_speedtest" type="checkbox" /> 批量 CDN 测速采用两阶段流程（高并发初筛，通过后低并发下载）</label>
          </div>
        </div>

        <div class="settings-block">
          <h3>常用并发与超时</h3>
          <div class="form-grid">
            <label v-for="field in executionCore" :key="field.key" class="field">
              {{ field.label }}
              <input v-model.number="settings[field.key]" type="number" :min="field.min" :max="field.max" :step="field.step ?? 1" required />
            </label>
          </div>
          <details class="settings-advanced">
            <summary>高级抽样、失败冷却与保留策略</summary>
            <div class="form-grid">
              <label v-for="field in executionAdvanced" :key="field.key" class="field">
                {{ field.label }}
                <input v-model.number="settings[field.key]" type="number" :min="field.min" :max="field.max" :step="field.step ?? 1" required />
              </label>
            </div>
          </details>
        </div>

        <div v-if="maintenance" class="offline-geo-status" role="status">
          <div>
            <strong>本地数据与备份维护</strong>
            <p class="muted">数据库：{{ formatBytes(maintenance.db_bytes) }} · 备份：{{ maintenance.backup_count }} 份（{{ formatBytes(maintenance.backup_bytes) }}）· 自动保留最近 {{ settings.backup_keep_count }} 份备份及 {{ settings.history_retention_days }} 天历史。</p>
            <p class="warning">密钥提示：数据库中的节点认证信息与 API 密钥均使用数据目录下的 <code>local.key</code> 加密；跨机迁移或手动归档 <code>backups/*.sqlite3</code> 时，务必一并妥善备份 <code>local.key</code>，否则备份无法解密。</p>
            <p class="muted">已移出（软删除）：{{ maintenance.deleted_total ?? 0 }} 条（CDN {{ maintenance.deleted_cdn ?? 0 }} / TURN {{ maintenance.deleted_turn ?? 0 }}）· 来源淘汰标记：{{ maintenance.eliminated_count ?? 0 }} · 冷却中：{{ maintenance.cooldown_count ?? 0 }} · 已软隔离：{{ maintenance.quarantined_count ?? 0 }}</p>
            <div class="toolbar">
              <label class="inline-select-field">
                <span>范围</span>
                <select v-model="nodeMaintScope"><option value="turn">仅 TURN / STUN</option><option value="cdn">仅 CDN</option><option value="all">全部节点</option></select>
              </label>
              <label class="check"><input v-model="includeQuarantined" type="checkbox" /> 恢复时一并复活冷却/软隔离节点</label>
              <button type="button" class="button" :disabled="cleanupBusy || busy" @click="pendingMaintConfirm = 'restore'">恢复已移出节点</button>
              <button type="button" class="button danger" :disabled="cleanupBusy || busy" @click="pendingMaintConfirm = 'purge'">彻底清除已移出</button>
            </div>
          </div>
          <div class="toolbar">
            <button type="button" class="button" :disabled="cleanupBusy || busy" @click="runCleanup">{{ cleanupBusy ? '清理中…' : '立即清理旧数据' }}</button>
            <button v-if="hasAndroidLogExport" type="button" class="button" :disabled="busy" @click="exportLogs">导出排错日志</button>
          </div>
        </div>
      </div>

      <div class="stack" data-tab="ranking" :hidden="tab !== 'ranking'">
        <div class="settings-block">
          <h3>综合候选推荐权重</h3>
          <p class="muted">各项以 0–100 分计，权重为 0 时关闭该项；缺失数据仅分摊到有实测结果的项目。</p>
          <div class="form-grid">
            <label v-for="(label, key) in recommendationLabels" :key="key" class="field">
              {{ label }}权重
              <input v-model.number="settings.recommendation_weights[key]" type="number" min="0" max="100" step="any" required />
            </label>
          </div>
        </div>
        <div class="settings-block">
          <h3>基础测速评分与历史更新</h3>
          <div class="form-grid">
            <label v-for="(label, key) in weights" :key="key" class="field">{{ label }}<input v-model.number="settings.weights[key]" type="number" min="0" max="100" step="any" required /></label>
            <label v-for="field in ranking" :key="field.key" class="field">{{ field.label }}<input v-model.number="settings[field.key]" type="number" :min="field.min" :max="field.max" :step="field.step ?? 1" required /></label>
            <label class="field">CDN 推荐列表策略<select v-model="settings.update_policy"><option value="top">按分数保留 Top N</option><option value="threshold">达到最低评分后取 Top N</option><option value="keep">优先保留未复测的旧推荐</option><option value="latest">仅保留本轮通过的 Top N</option><option value="successful">保留所有仍通过的节点</option><option value="archive_stale">保留 Top N，停用长期失败的节点</option></select></label>
            <label v-if="settings.update_policy === 'threshold'" class="field">最低推荐评分<input v-model.number="settings.min_recommend_score" type="number" min="0" max="100" step="any" required /></label>
            <label v-if="settings.update_policy === 'archive_stale'" class="field">连续失败至少（天）<input v-model.number="settings.stale_days" type="number" min="1" max="3650" required /><small class="muted">同条件本轮至少有一个节点通过才会停用，可随时手动恢复。</small></label>
            <label class="field">来源更新方式<select v-model="settings.refresh_mode"><option value="append">只添加和更新已见记录</option><option value="replace">刷新成功后标记本次未出现的来源关联</option></select></label>
          </div>
        </div>
      </div>

      <div class="stack" data-tab="quality" :hidden="tab !== 'quality'">
        <div class="settings-block">
          <h3><Shield :size="17" aria-hidden="true" /> 查询服务</h3>
          <p class="muted">公网 IP 会发送给已启用的查询服务，已保存的密钥不会回显。</p>
          <div class="offline-geo-status" role="status">
            <div>
              <strong>离线 IP 地区与 ASN 库</strong>
              <p class="muted">国家库：{{ geoAvailable('country') ? '可用' : '未安装' }} · ASN 库：{{ geoAvailable('asn') ? '可用' : '未安装' }}<span v-if="geoUpdated('country')"> · 国家库更新于 {{ dateLabel(geoUpdated('country')!) }}</span><span v-if="geoUpdated('asn')"> · ASN 库更新于 {{ dateLabel(geoUpdated('asn')!) }}</span></p>
              <p v-if="offlineGeo?.message" class="muted">{{ offlineGeo.message }}</p>
              <p v-if="offlineGeo?.source_label === 'DB-IP Lite MMDB'" class="muted">数据来源：DB-IP Lite，{{ offlineGeo.license || 'CC BY 4.0' }}。<a :href="offlineGeo.source?.country || 'https://db-ip.com'" target="_blank" rel="noreferrer">IP Geolocation by DB-IP</a><span v-if="offlineGeo.license_url"> · <a :href="offlineGeo.license_url" target="_blank" rel="noreferrer">许可条款</a></span></p>
            </div>
            <button type="button" class="button" :disabled="offlineGeoBusy" @click="updateOfflineGeo">{{ offlineGeoBusy ? '更新中…' : offlineGeo?.available ? '检查更新' : '下载离线库' }}</button>
          </div>
          <div class="form-grid">
            <label class="field span-2">质量查询 / 订阅刷新 / DoH 专用代理（可选，双通道）
              <input v-model.trim="settings.quality_proxy_url" type="text" maxlength="1024" spellcheck="false" autocomplete="off" placeholder="留空则沿用环境变量/系统代理，例如 http://127.0.0.1:7897…" />
              <small class="muted">仅作用于 IP 质量查询、远程订阅刷新、DoH 与离线库更新，不影响已开启“强制直连”的节点测速。</small>
            </label>
          </div>
          <label class="check"><input v-model="settings.quality_cdn_third_party_enabled" type="checkbox" /> CDN 优选节点测速时查询第三方 IP 质量</label>
          <div class="toolbar">
            <label class="check"><input v-model="settings.quality_dbip_enabled" type="checkbox" /> DB-IP（地区，无需密钥）</label>
            <label class="check"><input v-model="settings.quality_ipapi_enabled" type="checkbox" /> ipapi.is</label>
            <label class="check"><input v-model="settings.quality_ipwhois_enabled" type="checkbox" /> IPWhois（无需密钥）</label>
            <label class="check"><input v-model="settings.quality_location_fallback" type="checkbox" :disabled="!settings.quality_dbip_enabled || settings.quality_ipwhois_enabled === true" /> 无地区结果时用 IPWhois 补查</label>
            <label class="check"><input v-model="settings.quality_turn_type_fallback" type="checkbox" /> TURN / STUN 缺少 IP 类型时用 IPQuery 补查</label>
          </div>
          <div class="form-grid">
            <div v-for="(label, key) in providers" :key="key" class="stack secret-field">
              <label class="field">{{ label }}<input v-model="secret[key]" :placeholder="configured[key] ? '已配置，留空保持原密钥…' : '未配置…'" type="password" maxlength="512" autocomplete="new-password" :disabled="clearSecret[key]" /></label>
              <label v-if="configured[key]" class="check"><input v-model="clearSecret[key]" type="checkbox" /> 移除此密钥</label>
            </div>
            <label v-for="field in qualityOptions" :key="field.key" class="field">{{ field.label }}<input v-model.number="settings[field.key]" type="number" :min="field.min" :max="field.max" :step="field.step ?? 1" required /></label>
          </div>
          <details v-if="usage.length">
            <summary>本月服务查询记录</summary>
            <ul><li v-for="row in usage" :key="row.provider + row.status">{{ row.provider }} · {{ row.status }} · {{ row.count }}</li></ul>
          </details>
        </div>

        <div class="settings-block">
          <h3><Route :size="17" aria-hidden="true" /> 出口 IP 查询</h3>
          <p class="muted">直连出口和经本地代理的出口独立查询；此处代理地址仅用于本次即时测试。</p>
          <div class="form-grid">
            <label class="field">IP 查询 HTTPS 地址<input v-model="settings.exit_url" type="url" maxlength="1500" required /></label>
            <label class="field">本地代理地址（仅本次查询）<input v-model="proxy" type="text" spellcheck="false" autocomplete="off" placeholder="http://127.0.0.1:7897…" /></label>
          </div>
          <div class="toolbar">
            <button type="button" class="button" :disabled="exitBusy" @click="checkExit('direct')">查询直连出口</button>
            <button type="button" class="button" :disabled="exitBusy || !proxy.trim()" @click="checkExit('proxy')">查询代理出口</button>
          </div>
          <p v-if="exitError" class="error-text" role="alert">{{ exitError }}</p>
          <dl v-if="directExit || proxyExit" class="details-grid" aria-live="polite">
            <div v-if="directExit"><dt>本机直连出口</dt><dd>{{ directExit.ip }} · IPv{{ directExit.family }} · {{ metric(directExit.latency_ms, ' ms') }}</dd></div>
            <div v-if="proxyExit"><dt>本地代理出口</dt><dd>{{ proxyExit.ip }} · IPv{{ proxyExit.family }} · {{ metric(proxyExit.latency_ms, ' ms') }}</dd></div>
          </dl>
        </div>
      </div>
    </form>
    <p v-else-if="!error" class="empty-state" role="status">正在读取设置…</p>

    <div v-if="settings && hasUnsavedChanges" class="sticky-bottom-bar" role="region" aria-label="未保存设置操作">
      <span class="sticky-bar-title">有未保存更改</span>
      <div class="toolbar">
        <button type="button" class="button compact-btn" :disabled="busy" @click="revertChanges">
          <RotateCcw :size="14" aria-hidden="true" /> 放弃更改
        </button>
        <button type="submit" form="settings-form" class="button primary compact-btn" :disabled="busy">
          <Save :size="14" aria-hidden="true" /> {{ busy ? '保存中…' : '保存设置' }}
        </button>
      </div>
    </div>
  </section>

  <ConfirmDialog
    v-if="pendingMaintConfirm === 'restore'"
    :title="'恢复「' + maintScopeLabel + '」分类下已移出节点？'"
    :message="'将重新激活「' + maintScopeLabel + '」分类下所有软删除节点，并清除来源淘汰标记' + (includeQuarantined ? '（同时复活冷却与软隔离节点）' : '') + '。'"
    confirm-label="确认恢复"
    :busy="cleanupBusy"
    @confirm="executeMaintConfirm"
    @cancel="pendingMaintConfirm = null"
  />

  <ConfirmDialog
    v-if="pendingMaintConfirm === 'purge'"
    :title="'彻底物理清除「' + maintScopeLabel + '」已移出节点？'"
    :message="'将永久删除「' + maintScopeLabel + '」分类下所有已移出节点及其历史测速记录，并重置对应淘汰标记。'"
    detail="清除前会自动备份数据库，此操作不可撤销。"
    confirm-label="彻底物理清除"
    danger
    :busy="cleanupBusy"
    @confirm="executeMaintConfirm"
    @cancel="pendingMaintConfirm = null"
  />
</template>
