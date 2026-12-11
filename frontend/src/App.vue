<script setup lang="ts">
import { onMounted, onUnmounted, ref, watch } from 'vue'
import { Activity, CalendarClock, Database, LayoutDashboard, Network, Plus, RefreshCw, Rss, Settings, Workflow } from 'lucide-vue-next'
import { request, type NodeWorkspace } from './api'
import ImportDialog from './components/ImportDialog.vue'
import OverviewView from './views/OverviewView.vue'
import NodesView from './views/NodesView.vue'
import TasksView from './views/TasksView.vue'
import SourcesView from './views/SourcesView.vue'
import SchedulesView from './views/SchedulesView.vue'
import SettingsView from './views/SettingsView.vue'

const nav = [
  { id: 'overview', label: '工作台', shortLabel: '工作台', icon: LayoutDashboard, text: '查看节点状态、近期检测与优选结果。' },
  { id: 'nodes', label: '节点管理', shortLabel: '节点', icon: Network, text: '筛选、标记、检测和导出你维护的节点。' },
  { id: 'tasks', label: '检测任务', shortLabel: '任务', icon: Activity, text: '运行检测并查看进度、诊断和每轮结果。' },
  { id: 'sources', label: '来源与订阅', shortLabel: '订阅', icon: Rss, text: '维护 Cloudflare 候选网段和你信任的节点列表。' },
  { id: 'schedules', label: '定时计划', shortLabel: '计划', icon: CalendarClock, text: '在本机服务运行期间定时刷新或检测。' },
  { id: 'settings', label: '设置', shortLabel: '设置', icon: Settings, text: '配置检测目标、评分权重、查询服务和代理出口。' },
] as const
const bottomNav = nav.slice(0, 4)
type Page = typeof nav[number]['id']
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
  if (location.hash === '#settings-ranking') return 'settings'
  return nav.find(item => item.id === location.hash.slice(1))?.id ?? 'overview'
}
const page = ref<Page>(fromHash())
const nodeWorkspace = ref<NodeWorkspace>(workspaceFromHash() ?? 'cdn')
const ready = ref<boolean>()
const version = ref('')
const showImport = ref(false)
const importLinks = ref(false)
const banner = ref('')
const focusId = ref(taskFromHash())
const revealTask = ref(focusId.value !== undefined)
const nodePreset = ref<Record<string, string | boolean>>({})
const nodeVersion = ref(0)
watch(page, id => { if (id !== 'nodes') nodePreset.value = {} })

function navigate(id: Page, workspace: NodeWorkspace = 'cdn', taskId?: number) {
  if (id === 'nodes') nodeWorkspace.value = workspace
  page.value = id
  const hash = id === 'nodes' ? nodeHashes[workspace] : taskId ? '#tasks/' + taskId : '#' + id
  if (location.hash !== hash) location.hash = hash
  window.scrollTo(0, 0)
}
function syncPage() {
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
  nodePreset.value = {}
  nodeVersion.value++
  navigate('nodes', workspace)
}
function showNodes(filters: Record<string, string | boolean> = {}) {
  nodePreset.value = filters
  nodeVersion.value++
  navigate('nodes', filters.group === 'turn' ? 'turn' : filters.protocol === 'cdn' ? 'cdn' : 'all')
}
function showTask(id: number) {
  focusId.value = id
  revealTask.value = false
  navigate('tasks')
}
function focusTask(id: number) {
  focusId.value = id
  revealTask.value = true
  navigate('tasks', 'cdn', id)
}
function clearTaskFocus() {
  if (taskFromHash() !== undefined) {
    focusId.value = undefined
    revealTask.value = false
    window.history.replaceState(null, '', '#tasks')
  }
}
function openImport(links = false) { importLinks.value = links; showImport.value = true }
function sourcesImported(id: number) { showImport.value = false; showTask(id) }
function imported(report: { added: number; duplicates: number; restored: number; truncated?: number; task_id?: number; targetWorkspace?: NodeWorkspace }) {
  showImport.value = false
  banner.value = '导入完成：新增 ' + report.added + '，重复 ' + report.duplicates + '，恢复 ' + report.restored +
    (report.truncated ? '。超出上限 ' + report.truncated + ' 条' : '') + '。' + (report.task_id ? ' 已加入检测队列。' : '')
  selectWorkspace(report.targetWorkspace ?? (page.value === 'nodes' ? nodeWorkspace.value : 'cdn'))
}
async function health() {
  try {
    version.value = (await request<{ version: string }>('/api/health')).version
    ready.value = true
  } catch { ready.value = false }
}
onMounted(() => {
  window.addEventListener('hashchange', syncPage)
  window.addEventListener('focus', health)
  void health()
})
onUnmounted(() => {
  window.removeEventListener('hashchange', syncPage)
  window.removeEventListener('focus', health)
})
</script>

<template>
  <div class="app-shell">
    <aside class="sidebar desktop-only">
      <a class="brand" href="#overview" @click.prevent="navigate('overview')">
        <span class="brand-mark"><Workflow :size="22" aria-hidden="true" /></span>
        <span>NodeMaster<small>网络节点工作台</small></span>
      </a>
      <nav aria-label="主要导航">
        <div class="nav-caption">工作区</div>
        <template v-for="(item, index) in nav" :key="item.id">
          <div v-if="index === 3" class="nav-caption nav-section">自动化与配置</div>
          <a :href="'#' + item.id" :aria-current="page === item.id ? 'page' : undefined" @click.prevent="item.id === 'nodes' ? navigate('nodes', nodeWorkspace) : navigate(item.id)">
            <component :is="item.icon" :size="18" aria-hidden="true" />{{ item.label }}
          </a>
        </template>
      </nav>
      <div class="sidebar-foot"><Database :size="17" aria-hidden="true" /><span>本机工作区<small>数据保存在此设备<span v-if="version"> · v{{ version }}</span></small></span></div>
    </aside>

    <main class="workspace" id="main">
      <header class="topbar">
        <a class="mobile-brand mobile-only" href="#overview" @click.prevent="navigate('overview')">
          <span class="brand-mark brand-mark-sm"><Workflow :size="16" aria-hidden="true" /></span>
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
          <a
            class="topbar-icon-link mobile-only"
            href="#schedules"
            :aria-current="page === 'schedules' ? 'page' : undefined"
            aria-label="定时计划"
            title="定时计划"
            @click.prevent="navigate('schedules')"
          >
            <CalendarClock :size="20" aria-hidden="true" />
          </a>
          <a
            class="topbar-icon-link mobile-only"
            href="#settings"
            :aria-current="page === 'settings' ? 'page' : undefined"
            aria-label="设置"
            title="设置"
            @click.prevent="navigate('settings')"
          >
            <Settings :size="20" aria-hidden="true" />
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
        <div v-if="banner" class="notice" role="status"><span>{{ banner }}</span><button type="button" class="button quiet" aria-label="关闭提示" @click="banner = ''">关闭</button></div>
        <OverviewView v-if="page === 'overview'" @nodes="showNodes" @task="showTask" @import="openImport()" />
        <NodesView v-else-if="page === 'nodes'" :key="nodeWorkspace + ':' + nodeVersion" :preset="nodePreset" :workspace="nodeWorkspace"
          @workspace="selectWorkspace" @task="showTask" @focus-task="focusTask" @import="openImport()" />
        <TasksView v-else-if="page === 'tasks'" :focus-id="focusId" :reveal-task="revealTask"
          @focus-task="focusTask" @clear-focus="clearTaskFocus" />
        <SourcesView v-else-if="page === 'sources'" @task="showTask" @batch="openImport(true)" />
        <SchedulesView v-else-if="page === 'schedules'" @task="showTask" @focus-task="focusTask" />
        <SettingsView v-else />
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
          <component :is="item.icon" :size="20" aria-hidden="true" />
        </span>
        <span class="bottom-nav-label">{{ item.shortLabel }}</span>
      </a>
    </nav>

    <ImportDialog v-if="showImport" :links-first="importLinks" @close="showImport = false" @imported="imported" @task="sourcesImported" />
  </div>
</template>
