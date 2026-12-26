<script setup lang="ts">
import { computed, defineAsyncComponent, onMounted, onUnmounted, provide, ref, watch, type Component } from 'vue'
import { nodeEditorKey, type NodeEditor } from './nodeEditor'
import { Activity, CalendarClock, Database, LayoutDashboard, Monitor, Moon, Network, Plus, RefreshCw, Rss, Settings, Sun, Workflow } from 'lucide-vue-next'
import { request, type NodeWorkspace } from './api'
import { cycleThemeMode, setThemeMode, themeMode, type ThemeMode } from './theme'
import ConfirmDialog from './components/ConfirmDialog.vue'
import ImportDialog from './components/ImportDialog.vue'
import OverviewView from './views/OverviewView.vue'
import ViewLoadError from './components/ViewLoadError.vue'

function lazyView<T extends Component>(loader: () => Promise<{ default: T }>) {
  return defineAsyncComponent<T>({ loader, errorComponent: ViewLoadError })
}

const NodesView = lazyView(() => import('./views/NodesView.vue'))
const TasksView = lazyView(() => import('./views/TasksView.vue'))
const SourcesView = lazyView(() => import('./views/SourcesView.vue'))
const SchedulesView = lazyView(() => import('./views/SchedulesView.vue'))
const SettingsView = lazyView(() => import('./views/SettingsView.vue'))

const nav = [
  { id: 'overview', label: '工作台', shortLabel: '工作台', icon: LayoutDashboard, text: '查看节点状态、近期检测与优选结果。' },
  { id: 'nodes', label: '节点管理', shortLabel: '节点', icon: Network, text: '筛选、标记、检测和导出你维护的节点。' },
  { id: 'tasks', label: '检测任务', shortLabel: '任务', icon: Activity, text: '运行检测并查看进度、诊断和每轮结果。' },
  { id: 'sources', label: '来源与订阅', shortLabel: '订阅', icon: Rss, text: '维护 Cloudflare 候选网段和你信任的节点列表。' },
  { id: 'schedules', label: '定时计划', shortLabel: '计划', icon: CalendarClock, text: '在本机服务运行期间定时刷新或检测。' },
  { id: 'settings', label: '设置', shortLabel: '设置', icon: Settings, text: '配置检测目标、评分权重、查询服务和代理出口。' },
] as const
const bottomNav = [nav[0], nav[1], nav[2], nav[3], nav[5]] as const
type Page = typeof nav[number]['id']

const themeOptions: { value: ThemeMode; label: string; icon: typeof Monitor }[] = [
  { value: 'system', label: '自动', icon: Monitor },
  { value: 'light', label: '浅色', icon: Sun },
  { value: 'dark', label: '深色', icon: Moon },
]
const mobileThemeLabel = computed(() => ({ system: '主题：跟随系统', light: '主题：浅色', dark: '主题：深色' }[themeMode.value]))
const mobileThemeIcon = computed(() => ({ system: Monitor, light: Sun, dark: Moon }[themeMode.value]))

const nodeHashes: Record<NodeWorkspace, string> = { cdn: '#nodes', turn: '#nodes-turn', all: '#nodes-all' }
const workspaceFromHash = () => (Object.keys(nodeHashes) as NodeWorkspace[]).find(key => nodeHashes[key] === location.hash)
const taskFromHash = () => {
  const match = /^#tasks\/([1-9]\d*)$/.exec(location.hash)
  const id = Number(match?.[1])
  return Number.isSafeInteger(id) ? id : undefined
}
const fromHash = (): Page => {
  if (workspaceFromHash()) return 'nodes'
  if (taskFromHash() !== undefined) return 'tasks'
  if (location.hash === '#settings' || location.hash.startsWith('#settings-')) return 'settings'
  return nav.find(item => item.id === location.hash.slice(1))?.id ?? 'overview'
}

const page = ref<Page>(fromHash())
const nodeWorkspace = ref<NodeWorkspace>(workspaceFromHash() ?? 'cdn')
const ready = ref<boolean>()
const version = ref('')
const showImport = ref(false)
const importLinks = ref(false)
const banner = ref('')
let keepBannerOnce = false
const focusId = ref(taskFromHash())
const revealTask = ref(focusId.value !== undefined)
const nodePreset = ref<Record<string, string | boolean>>({})
const nodeVersion = ref(0)
const settingsDirty = ref(false)
const nodeEditor: { current?: NodeEditor } = {}
provide(nodeEditorKey, nodeEditor)
const pendingNavigation = ref<(() => void) | null>(null)

const importDefaultWorkspace = computed<NodeWorkspace>(() =>
  page.value === 'nodes' && nodeWorkspace.value === 'turn' ? 'turn' : 'cdn',
)

watch(page, id => {
  if (id !== 'nodes') nodePreset.value = {}
  if (id !== 'settings') settingsDirty.value = false
  if (keepBannerOnce) {
    keepBannerOnce = false
  } else if (banner.value) {
    banner.value = ''
  }
})

function applyNavigate(id: Page, workspace: NodeWorkspace = 'cdn', taskId?: number) {
  if (id === 'nodes') nodeWorkspace.value = workspace
  page.value = id
  const hash = id === 'nodes' ? nodeHashes[workspace] : taskId ? '#tasks/' + taskId : '#' + id
  if (location.hash !== hash) location.hash = hash
  window.scrollTo(0, 0)
}

function guardLeave(action: () => void, targetPage: Page) {
  if (nodeEditor.current?.hasChanges()) {
    nodeEditor.current.requestLeave(action)
    return
  }
  if (page.value === 'settings' && targetPage !== 'settings' && settingsDirty.value) {
    pendingNavigation.value = action
    return
  }
  action()
}

function navigate(id: Page, workspace: NodeWorkspace = 'cdn', taskId?: number) {
  guardLeave(() => applyNavigate(id, workspace, taskId), id)
}

function confirmLeaveSettings() {
  const next = pendingNavigation.value
  pendingNavigation.value = null
  settingsDirty.value = false
  next?.()
}

function cancelLeaveSettings() {
  pendingNavigation.value = null
  if (page.value === 'settings' && !location.hash.startsWith('#settings')) {
    window.history.replaceState(null, '', '#settings')
  }
}

function syncPage(event: HashChangeEvent) {
  if (nodeEditor.current?.hasChanges()) {
    // The browser already navigated. Restore the editor URL and keep the requested
    // destination one step back until the user confirms the discard.
    window.history.pushState(null, '', event.oldURL)
    nodeEditor.current.requestLeave(() => window.history.back())
    return
  }
  const nextPage = fromHash()
  if (page.value === 'settings' && nextPage !== 'settings' && settingsDirty.value) {
    const targetHash = location.hash
    window.history.replaceState(null, '', '#settings')
    pendingNavigation.value = () => {
      location.hash = targetHash
      syncPageImmediate()
    }
    return
  }
  syncPageImmediate()
}

function syncPageImmediate() {
  const workspace = workspaceFromHash()
  if (workspace && workspace !== nodeWorkspace.value) {
    nodeWorkspace.value = workspace
    nodePreset.value = {}
  }
  const linkedTask = taskFromHash()
  if (linkedTask !== undefined) {
    focusId.value = linkedTask
    revealTask.value = true
  } else if (location.hash === '#tasks' && revealTask.value) {
    focusId.value = undefined
    revealTask.value = false
  }
  page.value = fromHash()
}

function selectWorkspace(workspace: NodeWorkspace) {
  guardLeave(() => {
    nodePreset.value = {}
    nodeVersion.value++
    applyNavigate('nodes', workspace)
  }, 'nodes')
}
function showNodes(filters: Record<string, string | boolean> = {}) {
  guardLeave(() => {
    nodePreset.value = filters
    nodeVersion.value++
    applyNavigate('nodes', filters.group === 'turn' ? 'turn' : filters.protocol === 'cdn' ? 'cdn' : 'all')
  }, 'nodes')
}
function focusTask(id: number) {
  guardLeave(() => {
    focusId.value = id
    revealTask.value = true
    applyNavigate('tasks', 'cdn', id)
  }, 'tasks')
}
function clearTaskFocus() {
  if (taskFromHash() !== undefined) {
    focusId.value = undefined
    revealTask.value = false
    window.history.replaceState(null, '', '#tasks')
  }
}
function openImport(links = false) { importLinks.value = links; showImport.value = true }
function sourcesImported(id: number) { showImport.value = false; focusTask(id) }
function imported(report: { added: number; duplicates: number; restored: number; truncated?: number; task_id?: number; targetWorkspace?: NodeWorkspace }) {
  showImport.value = false
  const nextTarget = report.targetWorkspace ?? (page.value === 'nodes' ? nodeWorkspace.value : 'cdn')
  keepBannerOnce = page.value !== 'nodes'
  banner.value = '导入完成：新增 ' + report.added + '，重复 ' + report.duplicates + '，恢复 ' + report.restored +
    (report.truncated ? '。超出上限 ' + report.truncated + ' 条' : '') + '。' + (report.task_id ? ' 已加入检测队列。' : '')
  selectWorkspace(nextTarget)
}
async function health() {
  try {
    version.value = (await request<{ version: string }>('/api/health')).version
    ready.value = true
  } catch { ready.value = false }
}
function onBeforeUnload(event: BeforeUnloadEvent) {
  if (!settingsDirty.value && !nodeEditor.current?.hasChanges()) return
  event.preventDefault()
  event.returnValue = ''
}
onMounted(() => {
  window.addEventListener('hashchange', syncPage)
  window.addEventListener('focus', health)
  window.addEventListener('beforeunload', onBeforeUnload)
  void health()
})
onUnmounted(() => {
  window.removeEventListener('hashchange', syncPage)
  window.removeEventListener('focus', health)
  window.removeEventListener('beforeunload', onBeforeUnload)
})
</script>

<template>
  <div class="app-shell">
    <aside class="sidebar desktop-only">
      <a class="brand" href="#overview" @click.prevent="navigate('overview')">
        <span class="brand-mark"><Workflow :size="20" aria-hidden="true" /></span>
        <span>NodeMaster<small>网络节点工作台</small></span>
      </a>
      <nav aria-label="主要导航">
        <div class="nav-caption">工作区</div>
        <template v-for="(item, index) in nav" :key="item.id">
          <div v-if="index === 3" class="nav-caption nav-section">自动化与配置</div>
          <a
            :href="'#' + item.id"
            :aria-current="page === item.id ? 'page' : undefined"
            @click.prevent="item.id === 'nodes' ? navigate('nodes', nodeWorkspace) : navigate(item.id)"
          >
            <component :is="item.icon" :size="17" aria-hidden="true" />{{ item.label }}
          </a>
        </template>
      </nav>

      <div class="sidebar-bottom">
        <div class="theme-switcher" role="group" aria-label="界面主题">
          <button
            v-for="opt in themeOptions"
            :key="opt.value"
            type="button"
            :aria-pressed="themeMode === opt.value"
            :title="'切换主题：' + opt.label"
            @click="setThemeMode(opt.value)"
          >
            <component :is="opt.icon" :size="13" aria-hidden="true" />
            <span>{{ opt.label }}</span>
          </button>
        </div>
        <div class="sidebar-foot">
          <Database :size="16" aria-hidden="true" />
          <span>本机工作区<small>本地存储<span v-if="version"> · v{{ version }}</span></small></span>
        </div>
      </div>
    </aside>

    <main class="workspace" id="main">
      <header class="topbar">
        <a class="mobile-brand mobile-only" href="#overview" @click.prevent="navigate('overview')">
          <span class="brand-mark brand-mark-sm"><Workflow :size="15" aria-hidden="true" /></span>
          <span class="mobile-brand-name">NodeMaster</span>
          <span
            class="status-dot"
            :data-state="ready === false ? 'failed' : ready ? 'passed' : 'unknown'"
            :title="ready === false ? '服务未连接' : ready ? '本机服务在线' : '正在连接'"
            :aria-label="ready === false ? '服务未连接' : ready ? '本机服务在线' : '正在连接'"
          ></span>
        </a>

        <span class="connection desktop-only" :data-state="ready === false ? 'failed' : ready ? 'passed' : 'unknown'">
          <span class="connection-dot" aria-hidden="true"></span>{{ ready === false ? '服务未连接' : ready ? '本机服务在线' : '正在连接' }}
        </span>

        <div class="topbar-actions">
          <button class="button primary topbar-import" type="button" @click="openImport()">
            <Plus :size="16" aria-hidden="true" />
            <span class="desktop-only">导入节点</span>
            <span class="mobile-only">导入</span>
          </button>
          <button
            type="button"
            class="topbar-icon-link mobile-only"
            :aria-label="mobileThemeLabel"
            :title="mobileThemeLabel"
            @click="cycleThemeMode()"
          >
            <component :is="mobileThemeIcon" :size="18" aria-hidden="true" />
          </button>
          <a
            class="topbar-icon-link mobile-only"
            href="#schedules"
            :aria-current="page === 'schedules' ? 'page' : undefined"
            aria-label="定时计划"
            title="定时计划"
            @click.prevent="navigate('schedules')"
          >
            <CalendarClock :size="19" aria-hidden="true" />
          </a>
        </div>
      </header>

      <div
        v-if="ready !== true"
        class="connection-banner mobile-only"
        :data-state="ready === false ? 'failed' : 'unknown'"
        role="status"
      >
        <span class="connection-banner-text">
          <span class="status-dot" :data-state="ready === false ? 'failed' : 'unknown'" aria-hidden="true"></span>
          {{ ready === false ? '本机服务未连接，请检查后端运行状态' : '正在连接本机服务…' }}
        </span>
        <button v-if="ready === false" type="button" class="button quiet compact-btn" @click="health()">
          <RefreshCw :size="14" aria-hidden="true" />重试
        </button>
      </div>

      <div class="content">
        <div class="page-intro">
          <h1>{{ nav.find(item => item.id === page)?.label }}</h1>
          <p>{{ nav.find(item => item.id === page)?.text }}</p>
        </div>
        <div v-if="banner" class="notice" role="status">
          <span>{{ banner }}</span>
          <button type="button" class="button quiet compact-btn" aria-label="关闭提示" @click="banner = ''">关闭</button>
        </div>
        <OverviewView v-if="page === 'overview'" @nodes="showNodes" @task="focusTask" @import="openImport()" />
        <NodesView
          v-else-if="page === 'nodes'"
          :key="nodeWorkspace + ':' + nodeVersion"
          :preset="nodePreset"
          :workspace="nodeWorkspace"
          @workspace="selectWorkspace"
          @task="focusTask"
          @focus-task="focusTask"
          @import="openImport()"
        />
        <TasksView
          v-else-if="page === 'tasks'"
          :focus-id="focusId"
          :reveal-task="revealTask"
          @focus-task="focusTask"
          @clear-focus="clearTaskFocus"
        />
        <SourcesView v-else-if="page === 'sources'" @task="focusTask" @batch="openImport(true)" />
        <SchedulesView v-else-if="page === 'schedules'" @task="focusTask" @focus-task="focusTask" />
        <SettingsView v-else @dirty="settingsDirty = $event" />
      </div>
    </main>

    <nav class="bottom-nav mobile-only" aria-label="底部导航">
      <a
        v-for="item in bottomNav"
        :key="item.id"
        :href="'#' + item.id"
        class="bottom-nav-item"
        :aria-current="page === item.id ? 'page' : undefined"
        @click.prevent="item.id === 'nodes' ? navigate('nodes', nodeWorkspace) : navigate(item.id)"
      >
        <span class="bottom-nav-icon">
          <component :is="item.icon" :size="19" aria-hidden="true" />
        </span>
        <span class="bottom-nav-label">{{ item.shortLabel }}</span>
      </a>
    </nav>

    <ImportDialog
      v-if="showImport"
      :links-first="importLinks"
      :default-workspace="importDefaultWorkspace"
      @close="showImport = false"
      @imported="imported"
      @task="sourcesImported"
    />

    <ConfirmDialog
      v-if="pendingNavigation"
      title="放弃未保存的设置更改？"
      message="当前设置页面存在尚未保存的修改，离开页面将丢失这些更改。"
      confirm-label="放弃更改并离开"
      cancel-label="留在当前页"
      danger
      @confirm="confirmLeaveSettings"
      @cancel="cancelLeaveSettings"
    />
  </div>
</template>
