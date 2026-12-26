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
  assert.match(styleCss, /@media \(max-width: 859\.98px\)\s*\{\s*\.desktop-only\s*\{\s*display:\s*none\s*!important;/)
  assert.doesNotMatch(styleCss, /max-width:\s*859px\b/, 'integer 859px breakpoint creates fractional-DPI gap')
})

test('large responsive lists mount one representation and cancel page-scoped requests', async () => {
  const [nodes, overview, tasks, responsive] = await Promise.all([
    readFile(new URL('../src/views/NodesView.vue', import.meta.url), 'utf8'),
    readFile(new URL('../src/views/OverviewView.vue', import.meta.url), 'utf8'),
    readFile(new URL('../src/views/TasksView.vue', import.meta.url), 'utf8'),
    readFile(new URL('../src/useDesktop.ts', import.meta.url), 'utf8'),
  ])

  assert.match(responsive, /matchMedia\('\(min-width: 860px\)'\)/)
  assert.match(responsive, /addEventListener\('change'/)
  assert.match(responsive, /removeEventListener\('change'/)
  for (const [name, source] of [['NodesView', nodes], ['OverviewView', overview], ['TasksView', tasks]]) {
    assert.match(source, /v-if="desktop" class="table-wrap desktop-only"/, name + ' should mount its table only on desktop')
    assert.match(source, /mobile-card-list mobile-only/, name + ' should retain its mobile card layout')
    assert.match(source, /new AbortController\(\)/, name + ' should own and cancel page-scoped requests')
    assert.match(source, /view\.abort\(\)/, name + ' should abort requests when unmounted')
  }
  assert.match(nodes, /shallowRef<NetworkNode\[]>\(\[\]\)/)
  assert.match(nodes, /controller\.signal\.aborted/)
  assert.match(nodes, /const lastPage = Math\.max\(1, Math\.ceil\(data\.total \/ pageSize\)\)/)
  assert.match(nodes, /if \(selectionKey\(filters\) !== selectionKey\(applied\.value\)\) picked\.clear\(\)/)
  assert.match(nodes, /pendingFilterKey === draftKey\.value/)
  assert.match(overview, /pendingQueryKey === draftKey\.value/)
  assert.match(tasks, /重试详情/)
  assert.match(tasks, /progress_only=true/)
  assert.match(overview, /shallowRef<Suggestion\[]>\(\[\]\)/)
  assert.match(tasks, /shallowRef<Task\[]>\(\[\]\)/)
  assert.match(tasks, /shallowRef<Task>\(\)/)
  assert.match(tasks, /return onlyProblems\.value \? rows\.filter/)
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
  assert.match(settingsView, /role="tab"/)
  assert.match(settingsView, /:aria-selected="tab === item\.id"/)
  assert.match(settingsView, /hashchange/)
})

test('P1-1 / P1-2 / P2-2: independent cancellation, fractional-DPI safety, single-DOM lists, and lifecycle badges', async () => {
  const [tasksView, overviewView, nodeDetail, sourcesView, schedulesView, filterChoices, nodesView] = await Promise.all([
    readFile(new URL('../src/views/TasksView.vue', import.meta.url), 'utf8'),
    readFile(new URL('../src/views/OverviewView.vue', import.meta.url), 'utf8'),
    readFile(new URL('../src/components/NodeDetail.vue', import.meta.url), 'utf8'),
    readFile(new URL('../src/views/SourcesView.vue', import.meta.url), 'utf8'),
    readFile(new URL('../src/views/SchedulesView.vue', import.meta.url), 'utf8'),
    readFile(new URL('../src/components/FilterChoices.vue', import.meta.url), 'utf8'),
    readFile(new URL('../src/views/NodesView.vue', import.meta.url), 'utf8'),
  ])

  assert.match(tasksView, /let detailRequest:\s*AbortController\s*\|\s*null/)
  assert.match(tasksView, /async function loadDetail\(/)
  assert.match(overviewView, /let regionRequest:\s*AbortController\s*\|\s*null/)
  assert.match(overviewView, /recommendationBadge\(row, applied\.mode\)/)
  assert.match(nodeDetail, /let detailRequest:\s*AbortController\s*\|\s*null/)
  assert.match(nodeDetail, /onUnmounted/)
  assert.match(sourcesView, /useDesktop\(\)/)
  assert.match(sourcesView, /v-if="desktop" class="table-wrap desktop-only"/)
  assert.match(sourcesView, /new AbortController\(\)/)
  assert.match(schedulesView, /useDesktop\(\)/)
  assert.match(schedulesView, /v-if="desktop" class="table-wrap desktop-only"/)
  assert.match(schedulesView, /new AbortController\(\)/)
  assert.doesNotMatch(filterChoices, /max-width:\s*859px\b/)
  assert.match(nodesView, /lifecycleLabel\(row\.lifecycle\)/)
})

test('Stage 3 UX & fixes: auto-apply + sortable headers, node edit, task ETA/cards, local timezone, draft echo-check, source edit, 5-tab nav', async () => {
  const [apiTs, appVue, nodesView, overviewView, tasksView, sourcesView, schedulesView, settingsView, nodeDetail] = await Promise.all([
    readFile(new URL('../src/api.ts', import.meta.url), 'utf8'),
    readFile(new URL('../src/App.vue', import.meta.url), 'utf8'),
    readFile(new URL('../src/views/NodesView.vue', import.meta.url), 'utf8'),
    readFile(new URL('../src/views/OverviewView.vue', import.meta.url), 'utf8'),
    readFile(new URL('../src/views/TasksView.vue', import.meta.url), 'utf8'),
    readFile(new URL('../src/views/SourcesView.vue', import.meta.url), 'utf8'),
    readFile(new URL('../src/views/SchedulesView.vue', import.meta.url), 'utf8'),
    readFile(new URL('../src/views/SettingsView.vue', import.meta.url), 'utf8'),
    readFile(new URL('../src/components/NodeDetail.vue', import.meta.url), 'utf8'),
  ])

  // U-12: local timezone instead of hardcoded Asia/Shanghai or +08:00
  assert.doesNotMatch(apiTs, /Asia\/Shanghai/)
  assert.match(apiTs, /localTimezoneLabel/)
  assert.match(apiTs, /localDayRangeIso/)
  assert.doesNotMatch(nodeDetail, /\+08:00/)
  assert.doesNotMatch(overviewView, /UTC\+8/)

  // U-01 & B-17: debounced auto-apply, sortable table headers, draft-guard, picked clear on enable/disable
  assert.match(nodesView, /scheduleAutoApply/)
  assert.match(nodesView, /ensureAppliedFilters/)
  assert.match(nodesView, /th-sort-btn/)
  assert.match(nodesView, /:aria-sort="columnAriaSort/)
  assert.match(nodesView, /action === 'delete' \|\| action === 'enable' \|\| action === 'disable'/)

  // U-02 & U-07: node edit tab, batch tag_mode/clear_notes, gist_protected_count warning, local.key notice
  assert.match(nodeDetail, /saveNodeEdit/)
  assert.match(nodeDetail, /PATCH/)
  assert.match(nodesView, /tag_mode:\s*metadata\.tagMode/)
  assert.match(nodesView, /gist_protected_count/)
  assert.match(settingsView, /local\.key/)

  // U-03 & P-11: TasksView clickable node detail, ETA/rate, lightweight active poll
  assert.match(tasksView, /detailNodeId/)
  assert.match(tasksView, /include_results=false/)
  assert.match(tasksView, /formatDuration/)

  // U-05 & P-11: SettingsView draft echo-check + parallel Promise.all without duplicate offline-geo fetch
  assert.match(settingsView, /\/api\/turn\/echo-check', draftBody/)
  assert.match(settingsView, /Promise\.all\(\[/)
  assert.doesNotMatch(settingsView, /\/api\/quality\/offline-geo'/)

  // U-06: SchedulesView shows last_run_at & next_run_at
  assert.match(schedulesView, /plan\.last_run_at/)
  assert.match(schedulesView, /plan\.next_run_at/)

  // B-18: SourcesView removes maxlength="2048" on textarea and adds edit modal
  assert.doesNotMatch(sourcesView, /<textarea[^>]*maxlength="2048"/)
  assert.match(sourcesView, /openEdit\(row\)/)

  // U-11: App.vue 5-item bottom navigation
  assert.match(appVue, /const bottomNav = \[nav\[0\], nav\[1\], nav\[2\], nav\[3\], nav\[5\]\]/)
})
