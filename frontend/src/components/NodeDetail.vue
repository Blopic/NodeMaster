<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { Copy, Check } from 'lucide-vue-next'
import ConfirmDialog from './ConfirmDialog.vue'
import Modal from './Modal.vue'
import RelayCapabilities from './RelayCapabilities.vue'
import { copyText, dateLabel, detectionLevelLabel, diagnosticLabel, endpoint, errorMessage, ipTypeLabel, isAbortError, locationLabel, metric, protocolLabel, qualityProviderLabel, request, send, stateLabel, tcpStepLabel,
  type NodeDetail, type QualityCheck, type QualityProfile } from '../api'

const props = defineProps<{ id: number }>()
const emit = defineEmits<{ close: []; qualityChecked: [] }>()
const node = ref<NodeDetail>()
const error = ref('')
const info = ref('')
const busy = ref(false)
const loading = ref(true)
const forceQuality = ref(false)
const tab = ref<'result' | 'history' | 'quality'>('result')
const range = reactive({ start: '', end: '' })
const history = ref<NodeDetail['history']>([])
const selectedResult = ref<number>()
const activeScope = ref('')
const scopeCopied = ref(false)
const showRevealConfirm = ref(false)
const config = ref<{ config: unknown; original: unknown }>()

const sampleKeys = [
  'http_status', 'cdn_colo', 'tcp_ms', 'tls_ms', 'ttfb_ms', 'proxy_suspected',
  'allocate_ok', 'relay_ok', 'relay_exit_ip', 'relay_exit_matches_entry', 'resolved_ip',
  'relay_peer', 'peer_local_addresses', 'peer_dns_source', 'peer_dns_warning', 'peer_dns_detail',
  'turn_error', 'turn_reason', 'error', 'binding_error',
] as const

const labels: Record<string, string> = {
  peer_local_addresses: '本地 DNS 结果', relay_peer_addresses: '公网目标地址', peer_dns_source: '目标解析方式',
  peer_dns_warning: 'DNS 诊断', peer_dns_detail: 'DoH 失败明细', proxy_suspected: '疑似经过代理/TUN',
  turn_reason: 'TURN 错误原因', protocol_detail: '协议错误详情',
  tcp_allocate_ok: 'TCP Allocate', permission_ok: 'CreatePermission', tcp_connect_ok: 'Connect',
  connection_bind_ok: 'ConnectionBind', tls_server_hello: '收到 TLS ServerHello',
  endpoint_reachable: '端点可达', protocol_response: '协议响应', binding_ok: 'STUN Binding',
  turn_response: 'TURN 响应', auth: '认证状态',
  allocate_ok: '已分配中继地址', channel_ok: '已绑定通道', relay_ok: '双向中继已验证',
  resolved_ip: '实际连接 IP', relay_address: '中继地址', relay_peer: '中继验证目标', relay_mapped_address: '目标观测到的中继出口', address_family: '地址版本', transport: '传输方式',
  dns_ms: 'DNS 解析（ms）', tcp_ms: 'TCP 建连（ms）', tls_ms: 'TLS 握手（ms）', ttfb_ms: '首字节（ms）',
  http_ms: 'HTTP 请求（ms）', protocol_ms: '协议响应（ms）', allocate_ms: 'Allocate（ms）', relay_ms: '中继验证（ms）',
  http_status: 'HTTP 状态码', download_bytes: '已下载字节数', speed_mbps: '下载速度（Mbps）',
  cdn_colo: 'Cloudflare 边缘机房', relay_exit_ip: '中继出口对外 IP', relay_exit_matches_entry: '中继出口与入口 IP 一致',
  error: '失败原因', binding_error: 'Binding 失败原因', turn_error: 'TURN 错误码', channel_error: '通道绑定错误码',
  country: '国家或地区', region: '省区', city: '城市', asn: 'ASN', isp: 'ISP', organization: '组织',
  network_type: '网络属性', abuse_risk: '滥用风险', total_reports: '报告次数', datacenter: '数据中心',
  hosting: '托管服务', proxy: '代理', vpn: 'VPN', tor: 'Tor', relay: '中继',
}
const reasons: Record<string, string> = {
  timeout: '超时', dns_failed: '域名解析失败', tls_certificate: '证书校验失败',
  authentication: '认证失败', echo_unconfigured: '未配置 UDP 回显端点', echo_family_mismatch: '回显地址与中继的 IP 版本不同',
  protocol_error: '协议错误', network_error: '网络连接失败', http_status: 'HTTP 响应状态不符合要求',
  verified: '已验证', required: '需要凭据', rejected: '凭据被拒绝', not_required: '未要求凭据',
}
const valueLabel = (value: unknown) => typeof value === 'boolean' ? (value ? '是' : '否') :
  typeof value === 'string' ? (reasons[value] ?? diagnosticLabel(value)) : Array.isArray(value) ? value.join(' · ') : value == null ? '—' : String(value)

const edgeLocation = computed(() => {
  if (node.value?.location?.colo) return node.value.location
  if (node.value?.alternate_location?.colo) return node.value.alternate_location
  return null
})
const dbLocation = computed(() => {
  if (node.value?.quality?.location) return node.value.quality.location
  if (node.value?.location && node.value.location.provider !== 'cloudflare') return node.value.location
  return node.value?.database_location ?? (node.value?.alternate_location?.provider !== 'cloudflare' ? node.value?.alternate_location : null) ?? null
})
const scopes = computed(() => [...new Set(history.value.flatMap(item => item.scope === null ? [] : [item.scope]))])
const sameScope = computed(() => history.value.filter(item => item.scope === activeScope.value))
const result = computed(() => sameScope.value.find(item => item.id === selectedResult.value) ?? sameScope.value[0])
const samples = computed(() => result.value?.data.samples ?? [])
const latest = computed(() => history.value.find(item => item.task_state === 'completed'))
const latestSample = computed(() => latest.value?.data.samples?.find(sample => sample.success) ?? latest.value?.data.samples?.[0])
const visibleSampleKeys = computed(() => {
  const s = latestSample.value
  return s ? sampleKeys.filter(key => s[key] != null) : []
})
const chart = computed(() => {
  const rows = sameScope.value.filter(item => item.task_state === 'completed' && item.latency != null).slice().reverse()
  const max = Math.max(1, ...rows.map(row => row.latency ?? 0))
  const points = rows.map((row, index) => ({ id: row.id, x: rows.length < 2 ? 300 : 16 + index * 568 / (rows.length - 1), y: 98 - (row.latency ?? 0) * 80 / max }))
  return { points, line: points.map(point => point.x + ',' + point.y).join(' '), max }
})

let detailRequest: AbortController | null = null

async function load(filter = false) {
  detailRequest?.abort()
  const controller = new AbortController()
  detailRequest = controller
  error.value = ''
  const params = new URLSearchParams()
  if (filter && range.start) params.set('start', new Date(range.start + 'T00:00:00+08:00').toISOString().replace('Z', '+00:00'))
  if (filter && range.end) {
    const nextDay = new Date(range.end + 'T00:00:00+08:00')
    nextDay.setUTCDate(nextDay.getUTCDate() + 1)
    params.set('end', nextDay.toISOString().replace('Z', '+00:00'))
  }
  try {
    const next = await request<NodeDetail>('/api/nodes/' + props.id + '?' + params, { signal: controller.signal })
    if (!controller.signal.aborted) {
      node.value = next
      history.value = next.history
      if (!scopes.value.includes(activeScope.value)) activeScope.value = scopes.value[0] ?? ''
    }
  } catch (e) {
    if (!controller.signal.aborted && !isAbortError(e)) error.value = errorMessage(e)
  } finally {
    if (detailRequest === controller) detailRequest = null
    if (!controller.signal.aborted) loading.value = false
  }
}

function resetDateRange() {
  range.start = ''
  range.end = ''
  void load(false)
}

async function copyActiveScope() {
  if (!activeScope.value) return
  try {
    await copyText(activeScope.value)
    scopeCopied.value = true
    window.setTimeout(() => { scopeCopied.value = false }, 1800)
  } catch (e) {
    error.value = errorMessage(e)
  }
}

watch(activeScope, () => { selectedResult.value = undefined })

async function refreshQuality() {
  if (!node.value || busy.value) return
  busy.value = true; error.value = ''; info.value = ''
  try {
    const res = await send<{ status: string; calls: number; address: string; ip_type?: string; profile?: QualityProfile; history: QualityCheck[] }>(
      '/api/nodes/' + props.id + '/ip-quality' + (forceQuality.value ? '?force=true' : ''))
    node.value.quality_ip = res.address
    node.value.quality = res.profile ?? node.value.quality
    if (res.ip_type) node.value.ip_type = res.ip_type
    node.value.quality_history = res.history
    info.value = diagnosticLabel(res.status) + (res.calls ? ' · 第三方请求 ' + res.calls + ' 次' : '')
    emit('qualityChecked')
  } catch (e) { error.value = errorMessage(e) }
  finally { busy.value = false }
}

function requestReveal() {
  if (config.value) { config.value = undefined; return }
  showRevealConfirm.value = true
}

async function confirmReveal() {
  showRevealConfirm.value = false
  try { config.value = await send('/api/nodes/' + props.id + '/configuration') }
  catch (e) { error.value = errorMessage(e) }
}

onMounted(() => void load())
onUnmounted(() => { detailRequest?.abort() })
</script>

<template>
  <Modal :title="node?.name ?? '节点详情'" wide @close="emit('close')">
    <p v-if="error" class="error-text" role="alert">{{ error }}</p>
    <p v-if="loading" class="empty-state" role="status">正在读取节点详情…</p>
    <div v-if="node" class="stack detail-stack">
      <div class="toolbar">
        <span class="state-chip" :data-state="node.status">{{ stateLabel(node.status) }}</span>
        <span>{{ protocolLabel(node.protocol) }} / {{ node.transport.toUpperCase() }}</span>
        <code>{{ endpoint(node.host, node.port) }}</code>
        <RelayCapabilities v-if="node.protocol === 'turn' || node.protocol === 'turns'" :capabilities="node.relay_capabilities" />
      </div>
      <div class="segmented" aria-label="详情类别">
        <button type="button" :aria-pressed="tab === 'result'" @click="tab = 'result'">检测结果</button>
        <button type="button" :aria-pressed="tab === 'history'" @click="tab = 'history'">历史</button>
        <button type="button" :aria-pressed="tab === 'quality'" @click="tab = 'quality'">IP 质量</button>
      </div>
      <section v-if="tab === 'result'" class="stack">
        <p v-if="!latest" class="muted">暂无测速结果。可在节点列表点击「测速」。</p>
        <template v-else>
          <p>{{ dateLabel(latest.tested) }} · {{ detectionLevelLabel(latest.level, latest.data.target?.relay_mode) }}</p>
          <dl class="details-grid">
            <div><dt>延迟</dt><dd>{{ metric(latest.latency, ' ms') }}</dd></div>
            <div v-if="node.protocol === 'cdn'"><dt>下载速度</dt><dd>{{ metric(latest.speed, ' Mbps') }}</dd></div>
            <div><dt>成功率</dt><dd>{{ metric(latest.success_rate, '%') }}</dd></div>
            <div><dt>评分</dt><dd>{{ metric(latest.score) }}</dd></div>
            <div v-for="key in visibleSampleKeys" :key="key">
              <dt>{{ labels[key] }}</dt>
              <dd>{{ valueLabel(latestSample?.[key]) }}</dd>
            </div>
          </dl>
          <ol v-if="Array.isArray(latestSample?.tcp_steps)" class="plain-list"><li v-for="(step, index) in latestSample.tcp_steps" :key="index">{{ tcpStepLabel(step) }}</li></ol>
        </template>
        <details>
          <summary>节点信息与配置</summary>
          <div class="stack section-grid">
            <dl class="details-grid">
              <div><dt>来源</dt><dd>{{ node.source_names.join('、') || '手动或未命名导入' }}</dd></div>
              <div><dt>标签</dt><dd>{{ node.tags.join('、') || '—' }}</dd></div>
            </dl>
            <p v-if="node.notes" class="note">{{ node.notes }}</p>
            <div class="toolbar">
              <button type="button" class="button compact-btn" @click="requestReveal">{{ config ? '隐藏敏感配置' : '查看原始配置' }}</button>
            </div>
            <pre v-if="config">{{ JSON.stringify(config, null, 2) }}</pre>
          </div>
        </details>
      </section>

      <section v-else-if="tab === 'history'" class="detail-section">
        <header class="panel-heading"><div><h3>检测历史与趋势</h3><p class="muted">同一目标和检测等级分开显示。</p></div></header>
        <form class="toolbar history-toolbar" @submit.prevent="load(true)">
          <label class="field">起始日期<input v-model="range.start" type="date" :max="range.end || undefined" /></label>
          <label class="field">结束日期<input v-model="range.end" type="date" :min="range.start || undefined" /></label>
          <button type="submit" class="button">查询</button>
          <button v-if="range.start || range.end" type="button" class="button" @click="resetDateRange">重置日期</button>
        </form>
        <div v-if="activeScope" class="scope-row">
          <label v-if="scopes.length > 1" class="field scope-field">检测条件
            <select v-model="activeScope">
              <option v-for="(scope, index) in scopes" :key="scope" :value="scope">
                条件 {{ index + 1 }} · {{ detectionLevelLabel(history.find(row => row.scope === scope)?.level ?? null, history.find(row => row.scope === scope)?.data.target?.relay_mode) }}
              </option>
            </select>
          </label>
          <button type="button" class="button compact-btn" :title="'条件标识：' + activeScope" @click="copyActiveScope">
            <Check v-if="scopeCopied" :size="14" aria-hidden="true" />
            <Copy v-else :size="14" aria-hidden="true" />
            {{ scopeCopied ? '已复制条件标识' : '复制检测条件标识' }}
          </button>
        </div>
        <div v-if="chart.points.length" class="chart"><span class="muted">{{ metric(chart.max, ' ms') }}</span>
          <svg viewBox="0 0 600 110" role="img" aria-label="同条件下历史延迟折线图"><path d="M16 98H584 M16 58H584 M16 18H584" class="chart-grid" /><polyline :points="chart.line" class="chart-line" /><circle v-for="point in chart.points" :key="point.id" :cx="point.x" :cy="point.y" r="3.5" class="chart-point" /></svg>
        </div>
        <div v-if="sameScope.length" class="table-wrap"><table class="data-table"><thead><tr><th>检测时间</th><th>等级</th><th>状态</th><th>延迟</th><th>成功率</th><th>评分</th></tr></thead>
          <tbody><tr v-for="item in sameScope" :key="item.id"><td><button class="text-button" type="button" @click="selectedResult = item.id">{{ dateLabel(item.tested) }}</button></td>
            <td>{{ detectionLevelLabel(item.level, item.data.target?.relay_mode) }}</td><td>{{ stateLabel(item.status) }}<small v-if="item.task_state !== 'completed'" class="muted block">任务{{ stateLabel(item.task_state) }} · 仅供查看</small></td><td>{{ metric(item.latency, ' ms') }}</td><td>{{ metric(item.success_rate, '%') }}</td><td>{{ metric(item.score) }}</td></tr></tbody></table></div>
        <p v-else class="empty-state">所选日期没有检测记录。</p>
        <details v-if="result"><summary>分阶段结果 · {{ dateLabel(result.tested) }}</summary>
          <p class="muted">平均延迟 {{ metric(result.data.average_ms as number | null, ' ms') }} · 波动 {{ metric(result.jitter, ' ms') }} · 超时 {{ result.data.timeouts ?? 0 }} 次</p>
          <div v-for="(sample, index) in samples" :key="index" class="sample"><strong>第 {{ index + 1 }} 次 · {{ sample.success ? '通过' : '未通过' }}</strong>
            <dl class="details-grid"><template v-for="(value, key) in sample" :key="key"><div v-if="labels[key]"><dt>{{ labels[key] }}</dt><dd>{{ valueLabel(value) }}</dd></div></template></dl>
            <ol v-if="Array.isArray(sample.tcp_steps)" class="plain-list"><li v-for="(step, stepIndex) in sample.tcp_steps" :key="stepIndex">{{ tcpStepLabel(step) }}</li></ol>
          </div>
        </details>
      </section>

      <section v-else class="detail-section">
        <header class="panel-heading"><div><h3>IP 质量</h3><p class="muted">{{ node.quality_ip ? '节点端点 IP：' + node.quality_ip : '查询时解析域名' }}</p></div><div class="toolbar"><label class="check"><input v-model="forceQuality" type="checkbox" /> 强制刷新缓存</label><button type="button" class="button" :disabled="busy" @click="refreshQuality">{{ busy ? '查询中…' : '查询 IP 质量' }}</button></div></header>
        <p class="muted">查询仅发送端点的公网 IP。数据源的判断可能不同。</p><p v-if="info" class="notice" role="status">{{ info }}</p>
        <dl class="details-grid">
          <div v-if="edgeLocation"><dt>实测 CDN 边缘</dt><dd>{{ locationLabel(edgeLocation) }}</dd></div>
          <div><dt>IP 数据库地区</dt><dd>{{ locationLabel(dbLocation) }}<small v-if="dbLocation?.provider" class="muted block">{{ qualityProviderLabel(dbLocation.provider) }}</small><a v-if="dbLocation?.provider === 'dbip'" class="muted block" href="https://db-ip.com" target="_blank" rel="noreferrer">IP Geolocation by DB-IP</a></dd></div>
          <div><dt>IP 类型</dt><dd>{{ ipTypeLabel(node.ip_type) }}</dd></div>
          <div><dt>ASN</dt><dd>{{ node.quality?.asn ?? '—' }}</dd></div><div><dt>风险参考评分</dt><dd>{{ node.quality?.score == null ? '数据不足' : metric(node.quality.score) }}</dd></div>
        </dl>
        <p v-if="node.ip_type === 'unknown'" class="muted">{{ node.quality ? '已有记录，但查询来源未提供可确认的网络用途。可在设置中配置支持用途查询的服务后重新查询。' : '这个地址还没有 IP 质量查询结果。' }}</p>
        <template v-if="node.quality">
          <ul class="plain-list"><li v-for="(item, provider) in node.quality.providers" :key="provider">{{ qualityProviderLabel(provider) }} · {{ diagnosticLabel(item.status) }} · {{ dateLabel(item.checked) }}<span v-if="item.observed && item.observed !== item.checked"> · 最近可用数据 {{ dateLabel(item.observed) }}</span></li></ul>
          <div v-if="Object.keys(node.quality.facts).length" class="table-wrap"><table class="data-table"><thead><tr><th>指标</th><th v-for="(_, provider) in node.quality.providers" :key="provider">{{ qualityProviderLabel(provider) }}</th></tr></thead>
            <tbody><template v-for="(values, key) in node.quality.facts" :key="key"><tr v-if="key !== 'ip'"><th scope="row">{{ labels[key] ?? key }}<small v-if="node.quality.differences[key]" class="muted block">结果有差异</small></th><td v-for="(_, provider) in node.quality.providers" :key="provider">{{ valueLabel(values[provider]) }}</td></tr></template></tbody></table></div>
          <details v-if="node.quality_history.length"><summary>查询历史</summary><ul class="plain-list">
            <li v-for="check in node.quality_history" :key="check.id">{{ qualityProviderLabel(check.provider) }} · {{ dateLabel(check.checked) }} · {{ diagnosticLabel(check.status) }}</li>
          </ul></details>
        </template>
        <div v-else class="empty-state">暂无查询记录。可先到设置页配置查询服务。</div>
      </section>
    </div>
  </Modal>

  <ConfirmDialog
    v-if="showRevealConfirm"
    title="显示原始敏感配置？"
    message="原始配置中可能包含明文用户名、密码或认证令牌。"
    detail="请确认当前屏幕未处于共享或录制状态。"
    confirm-label="显示配置"
    @confirm="confirmReveal"
    @cancel="showRevealConfirm = false"
  />
</template>
