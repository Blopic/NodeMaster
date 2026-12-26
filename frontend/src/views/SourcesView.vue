<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'
import { useDesktop } from '../useDesktop'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import Modal from '../components/Modal.vue'
import { dateLabel, diagnosticLabel, errorMessage, isAbortError, request, send, sourceFileLinks, stateLabel, type Source, type SourceBatchReport, type SourceDetail } from '../api'

const emit = defineEmits<{ task: [id: number]; batch: [] }>()
const desktop = useDesktop()
const view = new AbortController()
const rows = ref<Source[]>([])
const form = reactive({ name: '', kind: 'cdn', format: 'auto', content: '' })
const family = ref('both')
const showForm = ref(false)
const busy = ref(false)
const error = ref('')
const editSource = ref<SourceDetail | null>(null)
const editLoading = ref(false)
const editDirty = ref(false)
const editError = ref('')
const editForm = reactive({ name: '', max_candidates: 32 })
let editRequest: AbortController | null = null
const pendingConfirm = ref<{
  title: string
  message: string
  detail?: string
  confirmLabel: string
  danger?: boolean
  run: () => Promise<void>
} | null>(null)

const sourceKinds: Record<string, string> = {
  cdn: '优选 IP 来源',
  nodes: '节点与订阅',
  official: 'Cloudflare 官方网段',
}
const contentLabel = computed(() =>
  form.kind === 'nodes'
    ? 'HTTPS 订阅链接、GitHub 文件链接或节点清单（支持每行一个直链批量添加）'
    : 'HTTPS 文件直链、IP、域名或 CIDR 网段（支持每行一个直链批量添加）',
)

async function action(work: () => Promise<void>) {
  busy.value = true
  error.value = ''
  try { await work() } catch (e) { if (!view.signal.aborted && !isAbortError(e)) error.value = e instanceof Error ? e.message : '操作失败' }
  finally { if (!view.signal.aborted) busy.value = false }
}

async function load() {
  const next = await request<Source[]>('/api/sources', { signal: view.signal })
  if (!view.signal.aborted) rows.value = next
}

function add() {
  return action(async () => {
    const official = form.kind === 'official'
    const content = form.content.trim()
    if (!official && content.includes('\n') && sourceFileLinks(content)) {
      const batch = await send<SourceBatchReport>('/api/sources/batch', {
        name: form.name.trim().slice(0, 80),
        kind: form.kind,
        format: form.format,
        urls: content,
      })
      if (!batch.task_id) throw new Error('没有可读取的新直链，请检查链接格式或启用已有来源。')
      form.name = ''; form.content = ''; showForm.value = false
      emit('task', batch.task_id)
      return
    }
    if (!official && content.length > 2048) {
      throw new Error('单条来源内容上限为 2048 字符；多行批量直链请确保每行均为有效 HTTPS 链接，大清单请改用顶部「导入节点」。')
    }
    const source = await send<{ id: number }>('/api/sources', {
      ...form,
      name: form.name.trim(),
      format: official ? 'cidr' : form.format,
      content: official ? family.value : content,
    })
    form.name = ''; form.content = ''; showForm.value = false
    const result = await send<{ task_id: number }>('/api/sources/' + source.id + '/refresh')
    emit('task', result.task_id)
  })
}

function closeEdit() {
  editRequest?.abort()
  editRequest = null
  editSource.value = null
  editLoading.value = false
  editDirty.value = false
  editError.value = ''
}

async function openEdit(row: Source) {
  editRequest?.abort()
  const controller = new AbortController()
  editRequest = controller
  editError.value = ''
  editDirty.value = false
  editLoading.value = true
  editForm.name = row.name
  editForm.max_candidates = row.max_candidates
  editSource.value = { ...row, input_preview: '正在读取来源详情…', input_lines: 0, input_chars: 0 }
  try {
    const detail = await request<SourceDetail>('/api/sources/' + row.id, { signal: controller.signal })
    if (!controller.signal.aborted && !view.signal.aborted && editSource.value?.id === row.id) {
      editSource.value = detail
      if (!editDirty.value) {
        editForm.name = detail.name
        editForm.max_candidates = detail.max_candidates
      }
    }
  } catch (e) {
    if (!controller.signal.aborted && !view.signal.aborted && !isAbortError(e) && editSource.value?.id === row.id) {
      editError.value = errorMessage(e)
    }
  } finally {
    if (editRequest === controller) editRequest = null
    if (!controller.signal.aborted && !view.signal.aborted && editSource.value?.id === row.id) {
      editLoading.value = false
    }
  }
}

async function saveEdit() {
  const current = editSource.value
  if (!current || busy.value) return
  editError.value = ''
  busy.value = true
  try {
    const payload: Record<string, unknown> = { name: editForm.name.trim() }
    if (current.kind === 'official' || current.format === 'cidr') {
      payload.max_candidates = Math.min(256, Math.max(1, Math.round(Number(editForm.max_candidates) || 32)))
    }
    await send('/api/sources/' + current.id, payload, 'PATCH')
    closeEdit()
    await load()
  } catch (e) {
    if (!view.signal.aborted && !isAbortError(e)) editError.value = errorMessage(e)
  } finally {
    if (!view.signal.aborted) busy.value = false
  }
}

function toggle(row: Source) {
  return action(async () => {
    await send('/api/sources/' + row.id, { enabled: !row.enabled }, 'PATCH')
    await load()
  })
}

function requestRemove(row: Source) {
  pendingConfirm.value = {
    title: `删除来源「${row.name}」？`,
    message: '此操作仅移除该订阅来源及其归属关联，已导入的节点和历史测速记录会继续保留。',
    confirmLabel: '删除来源',
    danger: true,
    run: async () => {
      await request('/api/sources/' + row.id, { method: 'DELETE' })
      await load()
    },
  }
}

function executeRefresh(row?: Source, restoreDeleted = false) {
  return action(async () => {
    const result = row
      ? await send<{ task_id: number }>('/api/sources/' + row.id + '/refresh' + (restoreDeleted ? '?restore_deleted=true' : ''))
      : await send<{ task_id: number }>('/api/tasks', { kind: 'refresh', ...(restoreDeleted ? { restore_deleted: true } : {}) })
    emit('task', result.task_id)
  })
}

function refresh(row?: Source, restoreDeleted = false) {
  if (!restoreDeleted) return executeRefresh(row, false)
  pendingConfirm.value = {
    title: row ? `重导来源「${row.name}」并恢复旧节点？` : '重导全部启用来源并恢复旧节点？',
    message: row
      ? `将重新读取「${row.name}」，并重新激活该来源中曾移出（软删除）或被计划淘汰的节点。`
      : '将刷新所有已启用来源，并重新激活其中曾移出（软删除）或被计划淘汰的节点。',
    confirmLabel: '确认重导并恢复',
    run: async () => {
      const result = row
        ? await send<{ task_id: number }>('/api/sources/' + row.id + '/refresh?restore_deleted=true')
        : await send<{ task_id: number }>('/api/tasks', { kind: 'refresh', restore_deleted: true })
      emit('task', result.task_id)
    },
  }
}

async function confirmPending() {
  const current = pendingConfirm.value
  if (!current) return
  pendingConfirm.value = null
  await action(current.run)
}

function sourceReportHint(row: Source) {
  const rep = row.report
  if (!rep) return ''
  if (rep.message || rep.reason) return rep.message || diagnosticLabel(rep.reason ?? '')
  const parts: string[] = []
  if (typeof rep.added === 'number' && rep.added > 0) parts.push(`新增 ${rep.added}`)
  if (typeof rep.restored === 'number' && rep.restored > 0) parts.push(`恢复 ${rep.restored}`)
  if (typeof rep.excluded === 'number' && rep.excluded > 0) parts.push(`跳过已移出/淘汰 ${rep.excluded}`)
  if (typeof rep.eliminated === 'number' && rep.eliminated > 0) parts.push(`淘汰 ${rep.eliminated}`)
  if (rep.unchanged) parts.push('内容未变化')
  return parts.join(' · ')
}

onMounted(() => action(load))
onUnmounted(() => {
  editRequest?.abort()
  view.abort()
})
</script>

<template>
  <section class="panel stack">
    <div class="toolbar">
      <button class="button primary" type="button" @click="showForm = !showForm">{{ showForm ? '收起添加表单' : '添加来源 / 直链' }}</button>
      <button class="button" type="button" :disabled="busy || !rows.some(row => row.enabled)" @click="refresh()">刷新启用来源</button>
      <button class="button" type="button" :disabled="busy || !rows.some(row => row.enabled)" @click="refresh(undefined, true)">重导启用来源（含已移出）</button>
    </div>
    <p v-if="error" class="error-text" role="alert">{{ error }}</p>

    <form v-if="showForm" class="stack filter-group" @submit.prevent="add">
      <div class="form-grid">
        <label class="field">来源名称<input v-model="form.name" required maxlength="100" placeholder="例如：Cloudflare 官方优选源…" /></label>
        <label class="field">来源类型<select v-model="form.kind" @change="form.format = 'auto'">
          <option v-for="(label, kind) of sourceKinds" :key="kind" :value="kind">{{ label }}</option>
        </select></label>
        <label v-if="form.kind === 'official'" class="field span-2">地址类型<select v-model="family">
          <option value="both">IPv4 和 IPv6</option><option value="ipv4">仅 IPv4</option><option value="ipv6">仅 IPv6</option>
        </select></label>
        <label v-else class="field span-2">文件格式<select v-model="form.format">
          <option value="auto">自动识别</option><option value="txt">TXT</option><option value="csv">CSV</option>
          <option value="json">JSON</option><option value="yaml">YAML</option><option v-if="form.kind === 'cdn'" value="cidr">本地 CIDR</option>
        </select></label>
        <label v-if="form.kind !== 'official'" class="field span-2">{{ contentLabel }}
          <textarea v-model="form.content" required rows="4" spellcheck="false" autocomplete="off" placeholder="粘贴 HTTPS 链接（支持多行批量直链，最多 2 MiB）或直接填入节点 / 网段文本…" />
        </label>
        <small class="muted span-2">
          {{ (form.kind === 'official' || form.format === 'cidr')
            ? 'CIDR 网段来源会按「设置 → 任务与限制 → CIDR 网段抽样数」抽取候选 IP。'
            : '普通清单（TXT / CSV / JSON / YAML）会全量导入已解析节点，不受 CIDR 网段抽样数限制。' }}
        </small>
      </div>
      <div class="toolbar">
        <button type="submit" class="button primary" :disabled="busy || !form.name.trim()">保存并读取节点</button>
        <button type="button" class="button" @click="emit('batch')">从文件批量上传直链…</button>
        <button type="button" class="button quiet" @click="showForm = false">取消</button>
      </div>
    </form>

    <template v-if="rows.length">
      <div v-if="desktop" class="table-wrap desktop-only">
        <table class="data-table">
          <thead><tr><th>来源</th><th>类型</th><th>节点数</th><th>刷新结果</th><th>最近刷新</th><th>操作</th></tr></thead>
          <tbody>
            <tr v-for="row in rows" :key="row.id">
              <td>
                <strong>{{ row.name }}</strong>
                <small class="muted block">{{ row.enabled ? '已启用' : '已暂停' }}</small>
              </td>
              <td>{{ sourceKinds[row.kind] ?? row.kind }}<small v-if="row.remote" class="muted block">HTTPS 直链</small></td>
              <td>{{ row.node_count }}</td>
              <td>
                <span class="state-chip" :data-state="row.status">{{ stateLabel(row.status) }}</span>
                <small v-if="sourceReportHint(row)" class="muted block">{{ sourceReportHint(row) }}</small>
              </td>
              <td>{{ dateLabel(row.refreshed) }}</td>
              <td>
                <div class="toolbar">
                  <button type="button" class="button quiet" :disabled="busy || !row.enabled" @click="refresh(row)">刷新</button>
                  <button v-if="row.remote" type="button" class="button quiet" :disabled="busy || !row.enabled" title="重新激活该来源中曾移出或淘汰的节点" @click="refresh(row, true)">含已移出重导</button>
                  <button type="button" class="button quiet" :disabled="busy" @click="openEdit(row)">编辑</button>
                  <button type="button" class="button quiet" :disabled="busy" @click="toggle(row)">{{ row.enabled ? '暂停' : '启用' }}</button>
                  <button type="button" class="button danger" :disabled="busy" @click="requestRemove(row)">删除</button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-else class="mobile-card-list mobile-only">
        <article v-for="row in rows" :key="row.id" class="mobile-card">
          <div class="mobile-card-head">
            <strong class="mobile-card-title">{{ row.name }}</strong>
            <span class="state-chip" :data-state="row.enabled ? row.status : 'untested'">{{ row.enabled ? stateLabel(row.status) : '已暂停' }}</span>
          </div>
          <div class="mobile-card-metrics">
            <span>{{ sourceKinds[row.kind] ?? row.kind }}<template v-if="row.remote"> · 直链</template></span>
            <span>节点 <strong>{{ row.node_count }}</strong></span>
          </div>
          <small v-if="sourceReportHint(row)" class="muted">{{ sourceReportHint(row) }}</small>
          <div class="mobile-card-foot">
            <small class="muted">{{ dateLabel(row.refreshed) }}</small>
            <div class="toolbar">
              <button type="button" class="button compact-btn" :disabled="busy || !row.enabled" @click="refresh(row)">刷新</button>
              <button v-if="row.remote" type="button" class="button compact-btn" :disabled="busy || !row.enabled" @click="refresh(row, true)">重导</button>
              <button type="button" class="button compact-btn" :disabled="busy" @click="openEdit(row)">编辑</button>
              <button type="button" class="button compact-btn" :disabled="busy" @click="toggle(row)">{{ row.enabled ? '暂停' : '启用' }}</button>
              <button type="button" class="button danger compact-btn" :disabled="busy" @click="requestRemove(row)">删除</button>
            </div>
          </div>
        </article>
      </div>
    </template>
    <p v-else-if="!busy" class="empty-state">暂无来源。可添加 Cloudflare 官方网段，或导入自己维护的节点订阅直链。</p>
  </section>

  <Modal v-if="editSource" title="编辑来源" @close="closeEdit">
    <p v-if="editError" class="error-text" role="alert">{{ editError }}</p>
    <form class="stack" @submit.prevent="saveEdit">
      <label class="field">来源名称<input v-model="editForm.name" required maxlength="100" @input="editDirty = true" /></label>
      <label v-if="editSource.kind === 'official' || editSource.format === 'cidr'" class="field">CIDR 网段抽样数
        <input v-model.number="editForm.max_candidates" type="number" min="1" max="256" required @input="editDirty = true" />
        <small class="muted">仅对官方网段与 CIDR 来源生效，控制每次刷新抽样上限（1–256）。</small>
      </label>
      <div class="field">
        <span>来源地址 / 内容摘要（已脱敏）</span>
        <pre>{{ editLoading ? '正在读取…' : editSource.input_preview }}</pre>
        <small v-if="!editLoading" class="muted">{{ editSource.remote ? 'HTTPS 直链（已隐藏查询凭据）' : ('共 ' + editSource.input_lines + ' 行 · ' + editSource.input_chars + ' 字符') }}</small>
      </div>
      <div class="dialog-actions">
        <button type="button" class="button" @click="closeEdit">取消</button>
        <button type="submit" class="button primary" :disabled="busy || !editForm.name.trim()">保存修改</button>
      </div>
    </form>
  </Modal>

  <ConfirmDialog
    v-if="pendingConfirm"
    :title="pendingConfirm.title"
    :message="pendingConfirm.message"
    :detail="pendingConfirm.detail"
    :confirm-label="pendingConfirm.confirmLabel"
    :danger="pendingConfirm.danger"
    :busy="busy"
    @confirm="confirmPending"
    @cancel="pendingConfirm = null"
  />
</template>
