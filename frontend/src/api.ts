export type DetectionLevel = 'quick' | 'standard' | 'full'
export type TaskKind = 'detect' | 'refresh' | 'quality' | 'workflow' | 'watch'
export type DetectionGroup = 'all' | 'cdn' | 'turn' | 'turn_server' | 'turn_relay'
export type NodeWorkspace = 'cdn' | 'turn' | 'all'
export type DataFormat = 'auto' | 'txt' | 'csv' | 'json' | 'yaml' | 'cidr'
export type Filters = Record<string, string | number | boolean | string[]>
export type RecommendationWeights = Record<'stability' | 'speed' | 'latency' | 'quality', number>
export type SuggestionGroup = 'cdn' | 'turn' | 'turn_server'
export type SuggestionMode = 'combined' | 'overall' | 'latency' | 'stability' | 'quality'
export type RelayMode = 'echo' | 'stun' | 'tcp'
export type RelayCapability = { status: string; mode: RelayMode; error?: string | null; tested?: string | null }
export type ExportSelection = { filters: Filters | { workspace: NodeWorkspace; ids: number[] } } |
  { recommendation: { group: SuggestionGroup; mode: SuggestionMode; filters: Filters; offset?: number; limit?: number; all_matches?: boolean } } |
  { task_id: number }
export const recommendationLabels = { stability: '稳定性', speed: '下载速度', latency: '延迟表现', quality: 'IP 质量' }

export function filterParams(filters: Filters) {
  const params = new URLSearchParams()
  for (const [key, value] of Object.entries(filters)) {
    for (const item of Array.isArray(value) ? value : [value]) params.append(key, String(item))
  }
  return params
}

export interface JobOptions {
  group?: DetectionGroup
  level?: DetectionLevel
  fast?: boolean
  ids?: number[]
  source_ids?: number[]
  filters?: Filters
  only_expired?: boolean
  eliminate?: number
  subtasks?: ('detect' | 'refresh' | 'quality')[]
}

export interface TaskEvent {
  id: number
  task_id: number
  time: string
  event: string
  data: Record<string, unknown>
}

export interface ChangeSummary {
  scope: string
  new: number
  stable: number
  improved: number
  worse: number
  lost: number
  disappeared: number
  rank_changes?: { node_id: number; name: string | null; previous_rank: number | null; rank: number | null }[]
  recommendations_kept?: boolean
}

export interface Task {
  id: number
  kind: TaskKind
  state: string
  options: JobOptions
  created: string
  started: string | null
  finished: string | null
  total: number
  done: number
  succeeded: number
  failed: number
  report: { comparison?: ChangeSummary[]; results?: Record<string, unknown>[]; results_omitted?: boolean; results_count?: number; details?: Record<string, unknown>[]; auto_disabled?: number[]; message?: string; reason?: string;
    quality_summary?: { processed: number; updated: number; cached: number; calls: number; warnings: { ip?: string; host?: string; provider?: string; status: string }[] } } | null
  events?: TaskEvent[]
}

export interface Schedule {
  id: number
  name: string
  kind: TaskKind
  minutes: number
  cron: string | null
  enabled: boolean | number
  options: JobOptions
  last_run_at?: string | null
  last_task_id?: number | null
  next_run_at?: string | null
}

export interface Source {
  id: number
  name: string
  kind: 'nodes' | 'cdn' | 'official'
  format: DataFormat
  max_candidates: number
  enabled: boolean | number
  remote: boolean | number
  refreshed: string | null
  status: string | null
  report: { added?: number; duplicates?: number; restored?: number; excluded?: number; missing?: number; truncated?: number; message?: string; reason?: string; http_status?: number; unchanged?: boolean; eliminated?: number } | null
  node_count: number
}

export interface SourceDetail extends Source {
  input_preview: string
  input_lines: number
  input_chars: number
}

export interface Metrics {
  status: string
  level: string | null
  scope: string | null
  latency: number | null
  speed: number | null
  success_rate: number | null
  jitter: number | null
  score: number | null
  tested: string | null
}

export interface Location {
  country: string | null
  country_name?: string | null
  region: string | null
  city: string | null
  provider: string
  colo?: string
}

export interface SourceBatchReport {
  added: number
  duplicates: number
  errors: { row: number; message: string }[]
  task_id: number | null
}

export interface NetworkNode extends Metrics {
  id: number
  name: string
  protocol: string
  host: string
  port: number
  transport: string
  notes: string
  tags: string[]
  created: string
  enabled: number
  source_names: string[]
  last_available?: string | null
  rank: number | null
  quality_score: number | null
  location: Location | null
  database_location: Location | null
  alternate_location?: Location | null
  ip_type: string
  lifecycle?: 'active' | 'cooldown' | 'quarantined'
  fail_streak?: number
  cooldown_until?: string | null
  has_auth?: boolean
  relay_mode?: RelayMode | null
  relay_error?: string | null
  relay_capabilities?: Partial<Record<'udp' | 'tcp', RelayCapability>>
}

export interface DetectionResult extends Metrics {
  id: number
  task_id: number
  node_id: number
  task_state: string
  data: { samples?: Record<string, unknown>[]; target?: Record<string, unknown>; [key: string]: unknown }
}

export interface QualityProfile {
  score: number | null
  facts: Record<string, Record<string, unknown>>
  location: Location | null
  ip_type: string
  asn: string | null
  differences: Record<string, Record<string, unknown>>
  reasons: { metric: string; penalty: number; values: Record<string, unknown> }[]
  providers: Record<string, { status: string; checked: string; observed: string | null }>
}

export interface QualityCheck {
  id: number
  ip: string
  provider: string
  checked: string
  status: string
  data: Record<string, unknown>
  raw: Record<string, unknown>
}

export interface NodeDetail extends NetworkNode {
  history: DetectionResult[]
  quality_ip?: string | null
  quality: QualityProfile | null
  quality_history: QualityCheck[]
}

export interface NetworkStatus {
  proxy_env: boolean
  quality_proxy_configured: boolean
  cdn_direct_probe: boolean
  latency_metric: 'tcp' | 'ttfb'
  suspected_tun_count: number
}

export interface MaintenanceStatus {
  db_bytes: number
  backup_count: number
  backup_bytes: number
  backup_keep_count: number
  history_retention_days: number
  quality_retention_days: number
  deleted_total?: number
  deleted_cdn?: number
  deleted_turn?: number
  eliminated_count?: number
  cooldown_count?: number
  quarantined_count?: number
}

export interface Summary {
  groups: { protocol: string; status: string | null; count: number; latency: number | null; high_quality: number; tested: string | null }[]
  tasks: { state: string; count: number }[]
  high_ip_quality: number
  network_status?: NetworkStatus
}

const states: Record<string, string> = {
  passed: '通过', partial: '部分通过', failed: '失败', untested: '未检测', unsupported: '仅可管理',
  queued: '排队中', running: '执行中', completed: '已完成', cancelled: '已取消', interrupted: '已中断',
  skipped: '已跳过', cached: '使用缓存', rate_limited: '服务限流', no_providers: '未配置查询服务',
  non_public_ip: '非公网 IP', not_configured: '未配置',
}

export const protocols = ['cdn', 'turn', 'turns', 'stun']
export const ipTypes: Record<string, string> = { residential: '家宽', business: '商宽', education: '教育网', hosting: '数据中心 / CDN',
  mobile: '移动网络', isp: '运营商（用途未细分）', government: '政府机构', unknown: '未知' }
export const ipTypeLabel = (value?: string) => ipTypes[value ?? 'unknown'] ?? ipTypes.unknown

export type RegionLatencyEntry = { code: string; name: string; reference: number }
const commonRegionLatencyTuples = [
  ['HK', '中国香港', 100], ['MO', '中国澳门', 100], ['TW', '中国台湾', 120], ['SG', '新加坡', 140],
  ['JP', '日本', 160], ['KR', '韩国', 160], ['US', '美国', 280], ['CA', '加拿大', 300], ['GB', '英国', 330],
  ['DE', '德国', 330], ['FR', '法国', 330], ['NL', '荷兰', 330], ['IT', '意大利', 350], ['ES', '西班牙', 360],
  ['CH', '瑞士', 340], ['SE', '瑞典', 360], ['PL', '波兰', 360], ['RU', '俄罗斯', 300], ['AU', '澳大利亚', 220],
  ['IN', '印度', 180], ['VN', '越南', 170], ['TH', '泰国', 170], ['MY', '马来西亚', 160], ['ID', '印度尼西亚', 180],
  ['PH', '菲律宾', 180], ['AE', '阿联酋', 300], ['TR', '土耳其', 350], ['BR', '巴西', 420], ['AR', '阿根廷', 450],
  ['CL', '智利', 460], ['PY', '巴拉圭', 460], ['ZA', '南非', 420],
] as [string, string, number][]
export const commonRegionLatencyEntries: RegionLatencyEntry[] = commonRegionLatencyTuples.map(([code, name, reference]) => ({ code, name, reference }))

export const normalizeRegionCode = (value: string) => {
  const code = value.trim().toUpperCase()
  return code === 'UK' ? 'GB' : code
}

export function parseRegionLatencyRules(value: string) {
  const result = new Map<string, number>()
  for (const part of value.split(/[,，;；\n\r]+/)) {
    const match = /^\s*([A-Za-z]{2})\s*[:：]\s*(\d+(?:\.\d+)?)\s*$/.exec(part)
    if (!match) continue
    const limit = Number(match[2])
    if (!Number.isFinite(limit) || limit < 0) continue
    result.set(normalizeRegionCode(match[1]), limit)
  }
  return result
}

export function invalidRegionLatencyRules(value: string) {
  return value.split(/[,，;；\n\r]+/).map(item => item.trim()).filter(Boolean)
    .filter(item => !/^\s*[A-Za-z]{2}\s*[:：]\s*\d+(?:\.\d+)?\s*$/.test(item))
}

export function appendRegionLatencyRule(current: string, code: string, limit: number) {
  const rules = parseRegionLatencyRules(current)
  rules.set(normalizeRegionCode(code), limit)
  return [...rules].map(([key, value]) => key + ':' + value).join(', ')
}

export type RegionFilterDiagnostics = {
  total_before: number
  filtered?: number
  counts?: Record<string, number>
  regions?: { code: string; limit: number; count: number; min_latency: number | null; reasons?: Record<string, number> }[]
  region_latency?: { code: string; limit: number; count: number; min_latency: number | null; reasons?: Record<string, number> }
}

export function regionFilterDiagnosticsLabel(diagnostics?: RegionFilterDiagnostics | null) {
  if (!diagnostics || !diagnostics.filtered) return ''
  const reasonLabels: Record<string, string> = { over_limit: '超过上限', status: '检测未通过', missing_latency: '缺少实测延迟', other: '其他筛选条件' }
  const counts = Object.entries(diagnostics.counts ?? {}).map(([key, count]) => (reasonLabels[key] ?? key) + ' ' + count + ' 个')
  const regions = (diagnostics.regions?.length ? diagnostics.regions : diagnostics.region_latency ? [diagnostics.region_latency] : [])
    .map(region => {
      const detail = Object.entries(region.reasons ?? {}).map(([key, count]) => (reasonLabels[key] ?? key) + ' ' + count + ' 个').join('、')
      const latency = region.min_latency == null ? '无实测延迟' : '最低实测 ' + region.min_latency + 'ms'
      return region.code + '（上限 ' + region.limit + 'ms，' + latency + (detail ? '，' + detail : '') + '）'
    })
  return '当前共 ' + diagnostics.total_before + ' 个节点，其中 ' + diagnostics.filtered + ' 个被「按地区延迟上限」过滤。' +
    (regions.length ? '各地区：' + regions.join('；') + '。' : counts.length ? '原因：' + counts.join('、') + '。' : '')
}

export function suggestionEmptyMessage(diagnostics: RegionFilterDiagnostics | null | undefined, group: string) {
  return regionFilterDiagnosticsLabel(diagnostics) || (group === 'turn'
    ? '请先完成 TURN 中继测试，或放宽推荐门槛。'
    : '可运行所选项目的检测，或放宽推荐门槛。')
}
export const taskKinds: Record<TaskKind, string> = { detect: '节点检测', refresh: '来源刷新', quality: 'IP 质量查询', workflow: '完整流程', watch: '直链变更检测' }
export const detectionLevels: Record<DetectionLevel, string> = { quick: '基础连通', standard: 'TURN 服务测试', full: 'TURN 代理中继测试' }
export const detectionGroups: Record<DetectionGroup, string> = { all: '所有可测速节点', cdn: 'CDN IP 测速', turn: 'TURN / STUN（按等级）', turn_server: 'TURN 服务测试', turn_relay: 'TURN 代理中继测试' }
export const relayModes: Record<RelayMode, string> = { echo: 'UDP 原样回显', stun: 'STUN Binding 响应', tcp: 'TCP 中继 (RFC 6062)' }
export const relayModeFilters = { udp: 'UDP 中继（两种验证方式）', ...relayModes }
export const stateLabel = (value?: string | null) => value ? states[value] ?? value : '—'
export const qualityProviderLabel = (provider: string) => ({ ipinfo: 'IPinfo', abuseipdb: 'AbuseIPDB',
  ipapi: 'ipapi.is', ipwhois: 'IPWhois', ipquery: 'IPQuery', dbip: 'DB-IP', cloudflare: 'Cloudflare 边缘机房' } as Record<string, string>)[provider] ?? provider
const countryNames = new Intl.DisplayNames(['zh-CN'], { type: 'region' })
export function countryFilterKey(country?: string | null) {
  const value = country?.trim().toUpperCase()
  return !value || ['UNKNOWN', '未知', '地区未知'].includes(value) ? 'unknown' : value
}
export function countryLabel(country?: string | null) {
  const value = countryFilterKey(country)
  if (value === 'unknown') return '地区未知'
  return /^[A-Z]{2}$/.test(value) ? countryNames.of(value) ?? value : value
}
export function locationLabel(location?: Location | null) {
  if (!location) return '—'
  const country = location.country_name || countryLabel(location.country)
  if (location.colo) return [location.city && location.city !== country ? country : '',
    (location.city || country) + ' (' + location.colo + ')'].filter(Boolean).join(' · ')
  return [...new Set([country, location.region, location.city].filter(Boolean))].join(' · ')
}

export function locationSourceLabel(location?: Location | null) {
  if (!location?.provider) return ''
  return location.provider === 'cloudflare' ? '实测机房' : 'IP 归属库'
}

export function distinctAlternateLocation(primary?: Location | null, alternate?: Location | null) {
  if (!alternate) return null
  const withoutColo = (location: Location | null | undefined) => locationLabel(location).replace(/\s+\([A-Z0-9-]+\)$/, '')
  return primary && withoutColo(primary) === withoutColo(alternate) ? null : alternate
}
const diagnosticLabels: Record<string, string> = {
  node_changed: '测速期间节点已变更或移出，本次结果已跳过',
  timeout: '连接或响应超时', tcp_timeout: 'TCP 建连超时', tls_timeout: 'TLS 握手超时', http_timeout: 'HTTP 响应超时',
  dns_failed: '域名解析失败', tls_certificate: '证书校验失败', tls_failed: 'TLS 握手失败',
  timeout_cooldown: '服务连续超时，已暂时冷却',
  authentication: '认证失败', echo_unconfigured: '未配置 UDP 回显端点', echo_family_mismatch: '回显与中继的 IP 版本不同',
  protocol_error: '协议响应无效', network_error: '网络连接失败', http_status: 'HTTP 状态异常',
  http_error: '查询服务返回错误', invalid_config: '检测配置无效', invalid_source: '来源内容或地址无效',
  source_disabled: '来源已暂停', invalid_data: '查询服务返回的数据无效', provider_auth: '查询服务拒绝认证',
  no_location: '服务未返回地区',
  relay_peer_non_public: 'TCP 中继目标是非公网地址，已阻止发送给 TURN',
  relay_peer_dns_failed: '无法解析 TCP 中继目标的真实公网 IP',
  non_public_dns_answer: '本地 DNS 返回 Fake-IP 或非公网地址，已改用公网 DoH',
  local_dns_failed: '本地 DNS 解析失败，已改用公网 DoH',
  dns_timeout: '节点域名解析超时',
  tcp_peer_dns_timeout: '解析 TCP 中继目标公网 IP 超时',
  tcp_control_connect_timeout: '建立 TURN TCP 控制连接超时',
  tcp_allocate_timeout: '等待 TURN TCP Allocate 响应超时',
  tcp_permission_timeout: '等待 TURN CreatePermission 响应超时',
  tcp_connect_peer_timeout: '等待 TURN Connect 响应超时（未收到 STUN 错误码）',
  tcp_bind_timeout: '等待 TURN ConnectionBind 响应超时',
  allocate_timeout: 'TURN 分配中继地址超时',
  channel_timeout: 'TURN 通道绑定超时',
  channel_rejected: 'TURN 服务器拒绝绑定通道',
  echo_timeout: '未收到 UDP 原样回显',
  stun_peer_timeout: '未收到中继目标的 STUN 响应',
  relay_peer_unresolved: '中继验证目标未解析到与中继地址同版本的 IP',
  tcp_relay_unsupported: '不支持 RFC 6062 TCP 中继',
  tcp_allocate_rejected: 'TURN 服务器拒绝分配 TCP 中继地址',
  tcp_permission_rejected: 'TURN 服务器拒绝 TCP 目标权限',
  tcp_connect_rejected: 'TURN 服务器拒绝连接 TCP 中继目标',
  tcp_peer_unreachable: 'TURN 服务器无法连接 TCP 中继目标',
  tcp_bind_rejected: 'TURN 服务器拒绝绑定 TCP 数据连接',
  tcp_relay_probe_timeout: '等待 TCP 中继目标响应超时',
  tcp_relay_probe_invalid: 'TCP 中继目标未返回有效响应',
  tcp_relay_peer_tls_certificate: 'TCP 中继目标的 TLS 证书校验失败',
  proxy_error: '代理连接失败或被拒绝',
  proxy_config_invalid: '代理地址配置无效',
  proxy_connect_failed: '无法连接本机代理',
  proxy_connect_rejected: '代理拒绝建立到目标的连接',
  udp_proxy_required: '代理不支持转发 UDP',
  udp_proxy_failed: '代理无法转发 UDP 数据',
  no_providers: '未配置查询服务', non_public_ip: '非公网 IP', cancelled: '任务已取消',
  no_eligible_nodes: '没有匹配的已启用可测速节点。请检查协议、筛选条件和启用状态。',
  no_public_addresses: '没有可查询的公网 IP。请检查节点地址和域名解析。',
  no_remote_sources: '没有已启用的 HTTPS 直链来源。', no_sources: '没有已启用的来源。', not_remote_source: '不是 HTTPS 直链来源',
}
export const diagnosticLabel = (value: string) => diagnosticLabels[value] ?? stateLabel(value)
export function tcpStepLabel(step: Record<string, unknown>) {
  const status = ({ rejected: '拒绝', no_response: '未收到完整响应', protocol_error: '协议响应无效' } as Record<string, string>)[String(step.status)] ?? stateLabel(String(step.status))
  return [step.method, status, typeof step.turn_error === 'number' ? 'STUN ' + step.turn_error : '', step.turn_reason].filter(Boolean).join(' · ')
}
export function relayStatusLabel(status: string, error?: string | null) {
  return status === 'unsupported' && error ? diagnosticLabel(error) : stateLabel(status)
}
export function detectionLevelLabel(level: string | null, relayMode?: unknown) {
  if (level === 'full') {
    if (relayMode === 'tcp') return relayModes.tcp
    return relayMode === 'stun' ? 'UDP 中继（STUN）' : 'UDP 中继（原样回显）'
  }
  return level ? detectionLevels[level as DetectionLevel] ?? 'HTTP 测速' : '—'
}
export const protocolLabel = (value: string) => value === 'cdn' ? 'CDN 候选' : value.toUpperCase()
export const isActive = (value: Task | string) => ['queued', 'running'].includes(typeof value === 'string' ? value : value.state)
export const errorMessage = (value: unknown) => value instanceof Error ? value.message : '无法完成请求，请重试。'
export const dateLabel = (value?: string | null) => value ? new Date(value).toLocaleString('zh-CN', { hour12: false }) : '—'

export function localTimezoneLabel(date = new Date()): string {
  const offsetMin = -date.getTimezoneOffset()
  if (offsetMin === 0) return 'UTC'
  const sign = offsetMin > 0 ? '+' : '-'
  const abs = Math.abs(offsetMin)
  const hours = Math.floor(abs / 60)
  const mins = abs % 60
  return mins ? `UTC${sign}${hours}:${String(mins).padStart(2, '0')}` : `UTC${sign}${hours}`
}

export function localDayRangeIso(dateStr: string, addDays = 0): string {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(dateStr.trim())
  if (!match) return new Date(dateStr).toISOString().replace('Z', '+00:00')
  const dt = new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3]) + addDays, 0, 0, 0, 0)
  return dt.toISOString().replace('Z', '+00:00')
}

export function formatDuration(totalSeconds: number): string {
  const sec = Math.max(0, Math.round(totalSeconds))
  if (sec < 60) return `${sec}s`
  const mins = Math.floor(sec / 60)
  const remSec = sec % 60
  if (mins < 60) return `${mins}m ${String(remSec).padStart(2, '0')}s`
  const hours = Math.floor(mins / 60)
  const remMins = mins % 60
  return `${hours}h ${String(remMins).padStart(2, '0')}m`
}

export const metric = (value?: number | null, unit = '') => value == null ? '—' : String(Number(value.toFixed(1))) + unit

export const formatBytes = (bytes?: number | null) => {
  if (bytes == null || !Number.isFinite(bytes)) return '—'
  if (bytes >= 1024 * 1024) return (bytes / (1024 * 1024)).toFixed(2) + ' MB'
  if (bytes >= 1024) return (bytes / 1024).toFixed(1) + ' KB'
  return bytes + ' B'
}

export function networkWarningMessage(status?: NetworkStatus | null): string {
  if (!status) return ''
  if (status.suspected_tun_count > 0) {
    return `检测到 ${status.suspected_tun_count} 个已通过的 CDN 节点疑似经过代理 / TUN 透明接管（本地 TCP 建连 < 3 ms 而 TLS 握手 > 50 ms）：TCP 延迟与 Cloudflare Anycast 实测机房（如全员漂移到代理所在地区）会失真。建议保持 TTFB 延迟口径，并在优选本地直连 CDN IP 时关闭 TUN 或配置 Clash Verge 覆写分流。`
  }
  if (status.latency_metric === 'tcp' && status.proxy_env) {
    return '检测到当前进程存在代理环境变量且延迟口径为 TCP：在本地代理 / TUN 环境下 TCP 建连耗时可能仅反映到代理的回环延迟，建议前往「设置 → 任务与限制」切换为 HTTP 首字节延迟（TTFB）。'
  }
  return ''
}

export function endpoint(host: string, port: number) {
  return (host.includes(':') ? '[' + host + ']' : host) + ':' + port
}

export function copyableAddress(node: Pick<NetworkNode, 'host' | 'port' | 'protocol' | 'transport'>) {
  const address = endpoint(node.host, node.port)
  if (!['turn', 'turns', 'stun'].includes(node.protocol)) return address
  const transport = node.transport === (node.protocol === 'turns' ? 'tls' : 'udp') ? '' : '?transport=' + node.transport
  return node.protocol + '://' + address + transport
}

export function sourceFileLinks(content: string) {
  const lines = content
    .split(/\r?\n/)
    .map(raw => {
      const t = raw.trim()
      return /^<.*>$/.test(t) || /^`.*`$/.test(t) ? t.slice(1, -1).trim() : t
    })
    .filter(line => line && !line.startsWith('#'))
  return lines.length > 0 && lines.every(line =>
    /^https\\?:\/\/[^\s]+\.(?:txt|csv|json|ya?ml|conf|list|ips|cidr)(?:\?[^\s#]*)?\\?$/i.test(line)
    || /^https\\?:\/\/(?:raw\.githubusercontent\.com|raw\.github\.com)\/[^/\s]+\/[^/\s]+\/[^\s#]+\\?$/i.test(line)
    || /^https\\?:\/\/gist\.githubusercontent\.com\/[^/\s]+\/[^/\s]+\/raw(?:\/[^\s#]*)?\\?$/i.test(line)
    || /^https\\?:\/\/(?:www\.)?github\.com\/[^/\s]+\/[^/\s]+\/(?:blob|raw)\/[^\s#]+\\?$/i.test(line)
  )
}

export function isAbortError(error: unknown): boolean {
  return error instanceof Error && error.name === 'AbortError'
}

export function lifecycleLabel(lifecycle?: string | null): string {
  if (lifecycle === 'cooldown') return '冷却中'
  if (lifecycle === 'quarantined') return '软隔离'
  return ''
}

export function recommendationBadge(
  row: { combined_score?: number | null; quality_score?: number | null; score?: number | null; level?: string | null; relay_mode?: string | null },
  mode: SuggestionMode,
): string {
  if (mode === 'combined') return '综合 ' + metric(row.combined_score)
  if (mode === 'quality') return '风险 ' + metric(row.quality_score)
  if (mode === 'stability') return '稳定 ' + metric(row.combined_score)
  if (mode === 'latency') return detectionLevelLabel(row.level ?? null, row.relay_mode ?? null)
  return metric(row.score)
}

async function response(path: string, options?: RequestInit) {
  let result: Response
  try {
    result = await fetch(path, options)
  } catch (err) {
    if (options?.signal?.aborted || isAbortError(err)) throw err
    throw new Error('无法连接本机服务，请检查 NodeMaster 是否正在运行。')
  }
  if (!result.ok) {
    const body = await result.json().catch(() => null)
    throw new Error(typeof body?.detail === 'string' ? body.detail : '请求失败（' + result.status + '）。')
  }
  return result
}

export async function request<T>(path: string, options?: RequestInit): Promise<T> {
  return (await response(path, options)).json() as Promise<T>
}

export function send<T = unknown>(path: string, body?: unknown, method = 'POST'): Promise<T> {
  return request<T>(path, { method, ...(body === undefined ? {} : { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }) })
}

const presetWrites = new Map<string, Promise<unknown>>()

export async function readFilterPreset<T>(path: string): Promise<T> {
  await presetWrites.get(path)?.catch(() => {})
  return request<T>(path)
}

export function writeFilterPreset(path: string, preset: { filters: Filters; mode?: SuggestionMode }) {
  const write = () => request(path, {
    method: 'PUT', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(preset), keepalive: true,
  })
  const previous = presetWrites.get(path)
  const pending = previous ? previous.then(write, write) : write()
  presetWrites.set(path, pending)
  return pending.finally(() => {
    if (presetWrites.get(path) === pending) presetWrites.delete(path)
  })
}

export function fetchExport(body: unknown, signal?: AbortSignal) {
  return response('/api/export', { method: 'POST', signal, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
}

interface AndroidBridge {
  copyText?: (text: string) => boolean | void
  saveTextFile?: (filename: string, content: string, mimeType: string) => void
  saveTextFileWithResult?: (id: string, filename: string, content: string, mimeType: string) => void
  exportAppLog?: () => void
}

function getAndroidBridge(): AndroidBridge | undefined {
  if (typeof window === 'undefined') return undefined
  return (window as Window & { AndroidBridge?: AndroidBridge }).AndroidBridge
}

export async function copyText(text: string) {
  const bridge = getAndroidBridge()
  if (bridge?.copyText) {
    try {
      if (bridge.copyText(text) === false) throw new Error()
      return
    } catch {
      throw new Error('无法写入系统剪贴板，请重试。')
    }
  }
  try {
    await navigator.clipboard.writeText(text)
  } catch {
    throw new Error('无法写入剪贴板，请检查浏览器权限后重试。')
  }
}

let saveSequence = 0
function saveNative(start: (id: string) => void, signal?: AbortSignal) {
  const id = Date.now() + '-' + ++saveSequence
  return new Promise<'saved' | 'cancelled'>((resolve, reject) => {
    function cleanup() {
      window.removeEventListener('nodemaster-save-result', receive)
      signal?.removeEventListener('abort', cancel)
      clearTimeout(timeout)
    }
    function cancel() {
      cleanup()
      reject(new DOMException('操作已取消', 'AbortError'))
    }
    function receive(event: Event) {
      const detail = (event as CustomEvent<{ id: string; status: string }>).detail
      if (detail?.id !== id) return
      event.preventDefault() // Let the native side know that this page handled the result.
      cleanup()
      if (detail.status === 'saved' || detail.status === 'cancelled') resolve(detail.status)
      else if (detail.status === 'busy') reject(new Error('请先完成已打开的保存操作。'))
      else reject(new Error('文件保存失败，请检查保存位置和可用空间后重试。'))
    }
    const timeout = setTimeout(() => {
      cleanup()
      reject(new Error('尚未收到系统保存结果，请先检查目标文件。'))
    }, 5 * 60_000)
    window.addEventListener('nodemaster-save-result', receive)
    signal?.addEventListener('abort', cancel, { once: true })
    if (signal?.aborted) return cancel()
    try { start(id) } catch {
      cleanup()
      reject(new Error('无法打开系统保存窗口，请重试。'))
    }
  })
}

export async function downloadExport(result: Response, signal?: AbortSignal, onCommit?: () => void) {
  const filename = /filename="([^"]+)"/.exec(result.headers.get('Content-Disposition') ?? '')?.[1] ?? 'nodemaster.txt'
  const mimeType = (result.headers.get('Content-Type') ?? 'text/plain').split(';', 1)[0].trim() || 'text/plain'
  const bridge = getAndroidBridge()
  if (bridge?.saveTextFileWithResult || bridge?.saveTextFile) {
    const text = await result.text()
    if (signal?.aborted) throw new DOMException('操作已取消', 'AbortError')
    onCommit?.()
    if (bridge.saveTextFileWithResult) {
      return saveNative(id => bridge.saveTextFileWithResult!(id, filename, text, mimeType), signal)
    }
    bridge.saveTextFile!(filename, text, mimeType)
    return 'requested' as const
  }
  const blob = await result.blob()
  if (signal?.aborted) throw new DOMException('操作已取消', 'AbortError')
  onCommit?.()
  const url = URL.createObjectURL(blob)
  try {
    const link = document.createElement('a')
    link.href = url
    link.download = filename
    link.click()
    return 'downloaded' as const
  } finally {
    window.setTimeout(() => URL.revokeObjectURL(url), 1000)
  }
}

export async function exportAppLogs() {
  const bridge = getAndroidBridge()
  if (bridge?.exportAppLog) {
    bridge.exportAppLog()
    return
  }
  throw new Error('当前桌面端暂不支持一键导出应用日志，请直接在数据目录查看日志。')
}
