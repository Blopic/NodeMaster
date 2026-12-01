import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'
import ts from 'typescript'

const source = await readFile(new URL('../src/api.ts', import.meta.url), 'utf8')
const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } })
const { locationLabel, diagnosticLabel } = await import('data:text/javascript;base64,' + Buffer.from(outputText).toString('base64'))

test('mapped edge cities display Chinese location without duplicate country or unknown region', () => {
  for (const [colo, country, city, expected] of [
    ['SIN', 'SG', '新加坡', '新加坡 (SIN)'],
    ['NRT', 'JP', '东京', '日本 · 东京 (NRT)'],
    ['LAS', 'US', '拉斯维加斯', '美国 · 拉斯维加斯 (LAS)'],
    ['HAM', 'DE', '汉堡', '德国 · 汉堡 (HAM)'],
    ['FCO', 'IT', '罗马', '意大利 · 罗马 (FCO)'],
  ]) assert.equal(locationLabel({ colo, country, city, region: null, provider: 'cloudflare' }), expected)
})

test('TURN Connect response timeout has its own useful explanation', () => {
  assert.equal(diagnosticLabel('tcp_connect_peer_timeout'), '等待 TURN Connect 响应超时（未收到 STUN 错误码）')
  assert.equal(diagnosticLabel('relay_peer_non_public'), 'TCP 中继目标是非公网地址，已阻止发送给 TURN')
})
