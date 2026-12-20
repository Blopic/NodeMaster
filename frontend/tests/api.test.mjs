import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'
import ts from 'typescript'

const source = await readFile(new URL('../src/api.ts', import.meta.url), 'utf8')
const nodesView = await readFile(new URL('../src/views/NodesView.vue', import.meta.url), 'utf8')
const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } })
const { locationLabel, locationSourceLabel, distinctAlternateLocation, diagnosticLabel, networkWarningMessage, protocols, sourceFileLinks, parseRegionLatencyRules, appendRegionLatencyRule, invalidRegionLatencyRules, regionFilterDiagnosticsLabel, suggestionEmptyMessage, isAbortError, lifecycleLabel, recommendationBadge, request, exportAppLogs } = await import('data:text/javascript;base64,' + Buffer.from(outputText).toString('base64'))

test('mapped edge cities display Chinese location without duplicate country or unknown region', () => {
  for (const [colo, country, city, expected] of [
    ['SIN', 'SG', '新加坡', '新加坡 (SIN)'],
    ['NRT', 'JP', '东京', '日本 · 东京 (NRT)'],
    ['LAS', 'US', '拉斯维加斯', '美国 · 拉斯维加斯 (LAS)'],
    ['HAM', 'DE', '汉堡', '德国 · 汉堡 (HAM)'],
    ['FCO', 'IT', '罗马', '意大利 · 罗马 (FCO)'],
  ]) assert.equal(locationLabel({ colo, country, city, region: null, provider: 'cloudflare' }), expected)
})

test('location source labels follow the selected main and alternate source without duplicating equal locations', () => {
  const edge = { country: 'JP', region: null, city: '东京', provider: 'cloudflare', colo: 'NRT' }
  const database = { country: 'JP', region: null, city: '东京', provider: 'dbip' }
  const differentDatabase = { country: 'SG', region: null, city: '新加坡', provider: 'offline' }
  assert.equal(locationSourceLabel(edge), '实测机房')
  assert.equal(locationSourceLabel(database), 'IP 归属库')
  assert.equal(locationSourceLabel({ country: 'JP', region: null, city: '东京' }), '')
  assert.equal(distinctAlternateLocation(edge, database), null)
  assert.equal(distinctAlternateLocation(edge, differentDatabase), differentDatabase)
  assert.equal(distinctAlternateLocation(edge, null), null)
})

test('node table uses the alternate source while remaining compatible with older responses', () => {
  assert.ok(nodesView.includes('row.alternate_location ?? row.database_location'))
  assert.ok(nodesView.includes('主来源：{{ locationSourceLabel(row.location) }}'))
  assert.ok(nodesView.includes('辅助来源：{{ locationSourceLabel(alternateLocation(row)) }}'))
})

test('TURN Connect response timeout has its own useful explanation', () => {
  assert.equal(diagnosticLabel('tcp_connect_peer_timeout'), '等待 TURN Connect 响应超时（未收到 STUN 错误码）')
  assert.equal(diagnosticLabel('relay_peer_non_public'), 'TCP 中继目标是非公网地址，已阻止发送给 TURN')
})

test('region latency rules accept Chinese punctuation and UK alias', () => {
  assert.deepEqual(Object.fromEntries(parseRegionLatencyRules(' HK：100； uk : 330, KR:160 ')), { HK: 100, GB: 330, KR: 160 })
  assert.equal(appendRegionLatencyRule('HK:100, KR:160', 'uk', 330), 'HK:100, KR:160, GB:330')
  assert.deepEqual(invalidRegionLatencyRules('HK:100, broken, KR:160'), ['broken'])
})

test('region filter diagnostics report actual status and latency reasons without mislabeling failures as over-limit', () => {
  const text = regionFilterDiagnosticsLabel({
    total_before: 5,
    filtered: 3,
    counts: { over_limit: 1, status: 1, missing_latency: 1 },
    regions: [
      { code: 'KR', limit: 160, count: 2, min_latency: 80, reasons: { status: 1, over_limit: 1 } },
      { code: 'JP', limit: 160, count: 1, min_latency: null, reasons: { missing_latency: 1 } },
    ],
  })
  assert.match(text, /当前共 5 个节点，其中 3 个/)
  assert.match(text, /KR（上限 160ms，最低实测 80ms，检测未通过 1 个、超过上限 1 个）/)
  assert.match(text, /JP（上限 160ms，无实测延迟，缺少实测延迟 1 个）/)
  assert.doesNotMatch(text, /最低实测 80ms > 上限/)
})

test('empty recommendation diagnostics retain the normal guidance message', () => {
  const empty = { total_before: 0, filtered: 0, counts: {}, regions: [] }
  assert.equal(suggestionEmptyMessage(empty, 'cdn'), '可运行所选项目的检测，或放宽推荐门槛。')
  assert.equal(suggestionEmptyMessage(empty, 'turn'), '请先完成 TURN 中继测试，或放宽推荐门槛。')
  assert.match(suggestionEmptyMessage({ total_before: 3, filtered: 2, counts: { over_limit: 2 }, regions: [] }, 'cdn'), /其中 2 个被「按地区延迟上限」过滤/)
})

test('granular CDN timeout diagnostics, pruned protocols, and TUN warning messages', async () => {
  assert.equal(diagnosticLabel('tcp_timeout'), 'TCP 建连超时')
  assert.equal(diagnosticLabel('tls_timeout'), 'TLS 握手超时')
  assert.equal(diagnosticLabel('http_timeout'), 'HTTP 响应超时')
  assert.deepEqual(protocols, ['cdn', 'turn', 'turns', 'stun'])
  assert.match(networkWarningMessage({ proxy_env: false, quality_proxy_configured: false, cdn_direct_probe: true, latency_metric: 'ttfb', suspected_tun_count: 5 }), /5 个已通过的 CDN 节点/)
  assert.match(networkWarningMessage({ proxy_env: true, quality_proxy_configured: false, cdn_direct_probe: true, latency_metric: 'tcp', suspected_tun_count: 0 }), /HTTP 首字节延迟/)
  assert.equal(networkWarningMessage({ proxy_env: true, quality_proxy_configured: false, cdn_direct_probe: true, latency_metric: 'ttfb', suspected_tun_count: 0 }), '')
  assert.ok(!nodesView.includes('advanced.value = true'))
  assert.ok(!nodesView.includes('saveFilters'))
  const overviewView = await readFile(new URL('../src/views/OverviewView.vue', import.meta.url), 'utf8')
  const nodeDetail = await readFile(new URL('../src/components/NodeDetail.vue', import.meta.url), 'utf8')
  const styleCss = await readFile(new URL('../src/style.css', import.meta.url), 'utf8')
  assert.ok(overviewView.includes('alternate_location'))
  assert.ok(overviewView.includes('thresholdCount'))
  assert.ok(nodeDetail.includes('alternate_location'))
  assert.ok(styleCss.includes('.filters > .toolbar'))
})

test('sourceFileLinks recognizes GitHub raw/blob/gist extensionless links and rejects unmatched brackets', () => {
  assert.equal(diagnosticLabel('proxy_error'), '代理连接失败或被拒绝')
  assert.equal(sourceFileLinks('https://raw.githubusercontent.com/org/repo/refs/heads/main/ips'), true)
  assert.equal(sourceFileLinks('<https://www.github.com/org/repo/blob/main/best.list>'), true)
  assert.equal(sourceFileLinks('`https://gist.githubusercontent.com/org/abc123/raw`'), true)
  assert.equal(sourceFileLinks('<https://example.com/ips.txt'), false)
  assert.equal(sourceFileLinks('https://github.com/org/repo/tree/main/dir'), false)
})

test('request preserves AbortError instead of turning cancellation into connection error', async () => {
  const originalFetch = globalThis.fetch
  const controller = new AbortController()
  globalThis.fetch = async (_url, opts) => {
    const err = new Error('The operation was aborted')
    err.name = 'AbortError'
    assert.equal(opts?.signal, controller.signal)
    throw err
  }
  try {
    controller.abort()
    await assert.rejects(
      () => request('/api/tasks', { signal: controller.signal }),
      err => isAbortError(err),
    )
  } finally {
    globalThis.fetch = originalFetch
  }
})

test('recommendationBadge aligns score formatting across all modes and lifecycleLabel formats states', () => {
  const row = { combined_score: 91.5, quality_score: 88, score: 77.2, level: 'full', relay_mode: 'tcp' }
  assert.equal(recommendationBadge(row, 'combined'), '综合 91.5')
  assert.equal(recommendationBadge(row, 'quality'), '风险 88')
  assert.equal(recommendationBadge(row, 'stability'), '稳定 91.5')
  assert.equal(recommendationBadge(row, 'overall'), '77.2')
  assert.match(recommendationBadge(row, 'latency'), /TCP/)
  assert.equal(lifecycleLabel('cooldown'), '冷却中')
  assert.equal(lifecycleLabel('quarantined'), '软隔离')
  assert.equal(lifecycleLabel('active'), '')
})

test('exportAppLogs rejects cleanly on desktop instead of calling nonexistent /api/maintenance/logs', async () => {
  const originalFetch = globalThis.fetch
  let fetched = false
  globalThis.fetch = async () => { fetched = true; return new Response('') }
  try {
    await assert.rejects(() => exportAppLogs(), /暂不支持/)
    assert.equal(fetched, false)
  } finally {
    globalThis.fetch = originalFetch
  }
})

test('picked relay exports retain the applied mode and status across pages', () => {
  const scope = nodesView.slice(nodesView.indexOf('const deliveryScopes'), nodesView.indexOf('const metadata ='))
  const picked = scope.slice(0, scope.indexOf('全部筛选结果'))
  assert.match(picked, /applied\.value\.relay_mode/)
  assert.match(picked, /applied\.value\.status/)
})
