import assert from 'node:assert/strict'
import { readdir, readFile } from 'node:fs/promises'
import { join } from 'node:path'
import test from 'node:test'

const srcRoot = new URL('../src/', import.meta.url)

async function collectVueFiles(dirUrl) {
  const entries = await readdir(dirUrl, { withFileTypes: true })
  const files = []
  for (const entry of entries) {
    const child = new URL(entry.name + (entry.isDirectory() ? '/' : ''), dirUrl)
    if (entry.isDirectory()) files.push(...(await collectVueFiles(child)))
    else if (entry.name.endsWith('.vue')) files.push({ name: entry.name, content: await readFile(child, 'utf8') })
  }
  return files
}

test('strict CSP compliance: no inline :style, style=, v-show, or native window.confirm in any Vue component', async () => {
  const files = await collectVueFiles(srcRoot)
  assert.ok(files.length >= 12)
  for (const file of files) {
    assert.doesNotMatch(file.content, /\bwindow\.confirm\s*\(/, `${file.name} still uses blocking window.confirm`)
    assert.doesNotMatch(file.content, /\bv-show\s*=/, `${file.name} uses v-show which mutates inline style under CSP style-src 'self'`)
    assert.doesNotMatch(file.content, /(?::style|v-bind:style)\s*=/, `${file.name} uses dynamic inline :style blocked by CSP style-src 'self'`)
  }
})

test('three-state theme engine supports system, light, and dark with theme-color sync', async () => {
  const themeTs = await readFile(new URL('../src/theme.ts', import.meta.url), 'utf8')
  const appVue = await readFile(new URL('../src/App.vue', import.meta.url), 'utf8')
  const styleCss = await readFile(new URL('../src/style.css', import.meta.url), 'utf8')
  assert.match(themeTs, /nodemaster-theme/)
  assert.match(themeTs, /prefers-color-scheme:\s*dark/)
  assert.match(themeTs, /meta\[name="theme-color"\]/)
  assert.match(appVue, /themeOptions/)
  assert.match(styleCss, /:root\[data-theme="dark"\]/)
  assert.match(styleCss, /@media \(min-width: 860px\)\s*\{\s*\.mobile-only\s*\{\s*display:\s*none\s*!important;/)
  assert.match(styleCss, /@media \(max-width: 859px\)\s*\{\s*\.desktop-only\s*\{\s*display:\s*none\s*!important;/)
})

test('UX bug fixes: ImportDialog workspace alignment & GB18030 fallback, RegionLatencyInput empty select guard, NodesView 3-tab loop', async () => {
  const importDialog = await readFile(new URL('../src/components/ImportDialog.vue', import.meta.url), 'utf8')
  const regionInput = await readFile(new URL('../src/components/RegionLatencyInput.vue', import.meta.url), 'utf8')
  const nodesView = await readFile(new URL('../src/views/NodesView.vue', import.meta.url), 'utf8')
  const nodeDetail = await readFile(new URL('../src/components/NodeDetail.vue', import.meta.url), 'utf8')
  const settingsView = await readFile(new URL('../src/views/SettingsView.vue', import.meta.url), 'utf8')

  assert.match(importDialog, /gb18030/)
  assert.match(importDialog, /defaultWorkspace/)
  assert.match(regionInput, /if\s*\(raw\s*===\s*''\)\s*return/)
  assert.match(regionInput, /@keydown\.enter\.prevent="savePreset"/)
  assert.match(regionInput, /removePreset/)
  assert.match(nodesView, /all:\s*'全部节点'/)
  assert.match(nodesView, /hasUnappliedFilters/)
  assert.match(nodeDetail, /copyActiveScope/)
  assert.match(nodeDetail, /resetDateRange/)
  assert.match(settingsView, /revertChanges/)
  assert.match(settingsView, /data-tab="execution"/)
})
