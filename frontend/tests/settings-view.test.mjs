import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'

const source = await readFile(new URL('../src/views/SettingsView.vue', import.meta.url), 'utf8')

test('settings expose the location and staged CDN speed-test controls', () => {
  for (const key of ['location_priority', 'latency_metric', 'download_concurrency', 'download_duration', 'two_stage_speedtest']) {
    assert.match(source, new RegExp(key))
  }
  for (const label of ['极速初筛', '常规平衡', '精准测速']) assert.match(source, new RegExp(label))
})

test('download size is readable, has common presets, and tracks the Cloudflare URL', () => {
  for (const label of ['256 KiB', '1 MiB', '2 MiB', '5 MiB']) assert.match(source, new RegExp(label))
  assert.match(source, /speed\.cloudflare\.com/)
  assert.match(source, /URLSearchParams/)
})

test('advanced CDN values are collapsible and unsaved changes are visible', () => {
  assert.match(source, /<details[\s\S]*TLS SNI/)
  assert.match(source, /有未保存更改/)
})

test('settings expose dual-channel proxy, quality timeout, maintenance cleanup, and ttfb presets', () => {
  for (const key of ['cdn_direct_probe', 'quality_proxy_url', 'quality_timeout', 'backup_keep_count', 'history_retention_days', '/api/maintenance/cleanup']) {
    assert.ok(source.includes(key), 'missing ' + key)
  }
  assert.doesNotMatch(source, /latency_metric: 'tcp',/)
  assert.doesNotMatch(source, /本地代理地址[\s\S]{0,80}type="password"/)
})
