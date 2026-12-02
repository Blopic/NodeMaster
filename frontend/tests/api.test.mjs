import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'
import ts from 'typescript'

const source = await readFile(new URL('../src/api.ts', import.meta.url), 'utf8')
const nodesView = await readFile(new URL('../src/views/NodesView.vue', import.meta.url), 'utf8')
const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } })
const { locationLabel, locationSourceLabel, distinctAlternateLocation, diagnosticLabel, parseRegionLatencyRules, appendRegionLatencyRule, invalidRegionLatencyRules, regionFilterDiagnosticsLabel, suggestionEmptyMessage } = await import('data:text/javascript;base64,' + Buffer.from(outputText).toString('base64'))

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
