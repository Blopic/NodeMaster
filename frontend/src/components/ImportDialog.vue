<script setup lang="ts">
import { computed, reactive, ref } from 'vue'
import Modal from './Modal.vue'
import { errorMessage, protocols, protocolLabel, send, sourceFileLinks, type NodeWorkspace, type SourceBatchReport } from '../api'

type ImportReport = { added: number; duplicates: number; restored: number; truncated?: number; task_id?: number; errors?: { row: number; message: string }[]; targetWorkspace?: NodeWorkspace }
const emit = defineEmits<{ close: []; imported: [report: ImportReport]; task: [id: number] }>()
const props = defineProps<{ linksFirst?: boolean }>()
const mode = ref<'batch' | 'single' | 'links'>(props.linksFirst ? 'links' : 'batch')
const batch = reactive({ content: '', format: 'auto', kind: 'nodes', name: '' })
const single = reactive({ name: '', protocol: 'turn', host: '', port: 3478, transport: '', username: '', password: '', notes: '', tags: '' })
const busy = ref(false)
const error = ref('')
const report = ref<ImportReport>()
const linksReport = ref<SourceBatchReport>()
const links = reactive({ urls: '', kind: 'cdn', format: 'auto', name: '' })
const pastedLinks = computed(() => sourceFileLinks(batch.content))
const authenticated = computed(() => ['turn', 'turns'].includes(single.protocol))
const turn = computed(() => ['turn', 'turns', 'stun'].includes(single.protocol))
function changeProtocol() {
  single.transport = ''
  single.port = ({ turn: 3478, turns: 5349, stun: 3478 } as Record<string, number>)[single.protocol] ?? 443
}
async function readFile(event: Event) {
  const file = (event.target as HTMLInputElement).files?.[0]
  if (!file) return
  error.value = ''
  if (file.size > 2 * 1024 * 1024) { error.value = '文件超过 2 MiB。'; return }
  try {
    const text = new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer())
    if (mode.value === 'links') { links.urls = text; return }
    batch.content = text
    const ext = file.name.split('.').pop()?.toLowerCase()
    if (ext === 'yml') batch.format = 'yaml'
    else if (ext && ['txt', 'csv', 'json', 'yaml'].includes(ext)) batch.format = ext
  } catch { error.value = '无法读取文件。请使用 UTF-8 编码。' }
}
async function submit() {
  error.value = ''; report.value = undefined; linksReport.value = undefined; busy.value = true
  try {
    if (mode.value === 'batch' && pastedLinks.value) {
      Object.assign(links, { urls: batch.content, kind: batch.format === 'cidr' ? 'cdn' : batch.kind,
        format: batch.format, name: batch.name.trim().slice(0, 80) })
      mode.value = 'links'
    }
    if (mode.value === 'links') {
      const result = await send<SourceBatchReport>('/api/sources/batch', links)
      if (result.task_id && !result.errors.length && !result.duplicates) emit('task', result.task_id)
      else linksReport.value = result
    } else if (mode.value === 'batch') {
      const kind = batch.format === 'cidr' ? 'cdn' : batch.kind
      const result = await send<ImportReport>('/api/import', { ...batch, kind, name: batch.name.trim() || null })
      result.targetWorkspace = kind === 'cdn' ? 'cdn' : 'turn'
      if (result.errors?.length) report.value = result
      else emit('imported', result)
    } else {
      const { name, protocol, host, port, transport, notes, tags, username, password } = single
      const config: Record<string, string> = {}
      if (authenticated.value && username) config.username = username
      if (authenticated.value && password) config.password = password
      const res = await send<ImportReport>('/api/nodes', { name, protocol, host: host.trim(), port, transport: transport || null,
        config, notes, tags: tags.split(/[,，]/).map(tag => tag.trim()).filter(Boolean) })
      res.targetWorkspace = protocol === 'cdn' ? 'cdn' : 'turn'
      emit('imported', res)
    }
  } catch (e) { error.value = errorMessage(e) }
  finally { busy.value = false }
}
function chooseMode(value: typeof mode.value) {
  mode.value = value; report.value = undefined; linksReport.value = undefined; error.value = ''
}
</script>

<template>
  <Modal title="导入节点" @close="emit('close')">
    <div class="segmented" aria-label="导入方式">
      <button type="button" :aria-pressed="mode === 'batch'" @click="chooseMode('batch')">节点清单</button>
      <button type="button" :aria-pressed="mode === 'links'" @click="chooseMode('links')">文件直链</button>
      <button type="button" :aria-pressed="mode === 'single'" @click="chooseMode('single')">手动添加</button>
    </div>
    <p v-if="mode !== 'links'" class="notice">支持通过「来源与订阅 → 批量导入直链」导入文件，每行一个 HTTPS 链接。
      <button type="button" class="text-button" @click="chooseMode('links')">在此批量导入文件直链</button>
    </p>
    <p v-if="error" class="error-text" role="alert">{{ error }}</p>
    <div v-if="report" class="notice import-report" role="status">
      <p>新增 {{ report.added }}，重复 {{ report.duplicates }}，恢复 {{ report.restored }}。以下记录未导入：</p>
      <ul><li v-for="entry in report.errors" :key="entry.row">记录 {{ entry.row }}：{{ entry.message }}</li></ul>
      <button type="button" class="button" @click="emit('imported', report)">完成</button>
    </div>
    <div v-else-if="linksReport" class="notice import-report" role="status">
      <p>已添加 {{ linksReport.added }} 个来源 · 重复 {{ linksReport.duplicates }} · 无效 {{ linksReport.errors.length }}</p>
      <ul v-if="linksReport.errors.length"><li v-for="entry in linksReport.errors" :key="entry.row">第 {{ entry.row }} 行 · {{ entry.message }}</li></ul>
      <button v-if="linksReport.task_id" type="button" class="button" @click="emit('task', linksReport.task_id!)">查看读取结果</button>
      <button v-else type="button" class="button" @click="linksReport = undefined">返回编辑</button>
    </div>
    <form v-else class="stack" @submit.prevent="submit">
      <template v-if="mode === 'links'">
        <div class="form-grid">
          <label class="field">来源类型<select v-model="links.kind" @change="links.format = 'auto'"><option value="cdn">优选 IP 来源</option><option value="nodes">节点与订阅</option></select></label>
          <label class="field">文件格式<select v-model="links.format"><option value="auto">自动识别</option><option value="txt">TXT</option><option value="csv">CSV</option><option value="json">JSON</option><option value="yaml">YAML</option><option v-if="links.kind === 'cdn'" value="cidr">CIDR</option></select></label>
        </div>
        <label class="field">来源名称前缀（可选）<input v-model="links.name" maxlength="80" /></label>
        <label class="field">选择直链列表文件<input type="file" accept=".txt,text/plain" @change="readFile" /></label>
        <label class="field">HTTPS 文件链接<textarea v-model="links.urls" rows="6" required spellcheck="false" placeholder="每行一个链接，支持 GitHub 文件页面链接" /></label>
      </template>
      <template v-else-if="mode === 'batch'">
        <div class="form-grid">
          <label class="field">数据类型<select v-model="batch.kind" @change="batch.format = 'auto'"><option value="nodes">TURN / STUN 节点</option><option value="cdn">CDN 候选 IP 或域名</option></select></label>
          <label class="field">导入格式<select v-model="batch.format"><option value="auto">自动识别</option><option value="txt">TXT / URI</option><option value="csv">CSV</option><option value="json">JSON</option><option value="yaml">YAML</option><option v-if="batch.kind === 'cdn'" value="cidr">CIDR</option></select></label>
          <label class="field">为本次导入命名（可选）<input v-model="batch.name" maxlength="100" placeholder="例如：自用节点" /></label>
        </div>
        <label class="field">选择文本文件<input type="file" accept=".txt,.csv,.json,.yaml,.yml,.conf,text/plain" @change="readFile" /></label>
        <label class="field">节点内容<textarea v-model="batch.content" rows="6" maxlength="2097152" required spellcheck="false" :placeholder="batch.kind === 'cdn' ? '填写候选 IP 或所选格式的内容' : '每行一个 URI，或粘贴节点配置'" /><small v-if="pastedLinks" class="muted">已识别到文件直链，确认后将下载并导入节点。</small></label>
      </template>
      <template v-else>
        <div class="form-grid">
          <label class="field">节点名称（可选）<input v-model="single.name" maxlength="160" /></label>
          <label class="field">协议<select v-model="single.protocol" @change="changeProtocol"><option v-for="protocol in protocols" :key="protocol" :value="protocol">{{ protocolLabel(protocol) }}</option></select></label>
          <label class="field">IP 或域名<input v-model="single.host" required spellcheck="false" /></label>
          <label class="field">端口<input v-model.number="single.port" type="number" required min="1" max="65535" /></label>
          <label v-if="turn" class="field">传输方式<select v-model="single.transport"><option value="">协议默认</option><option v-if="single.protocol !== 'turns'" value="udp">UDP</option><option v-if="single.protocol !== 'turns'" value="tcp">TCP</option><option value="tls">TLS</option></select></label>
          <template v-if="authenticated">
            <label class="field">用户名（可选）<input v-model="single.username" autocomplete="off" /></label>
            <label class="field">密码（可选）<input v-model="single.password" type="password" autocomplete="new-password" /></label>
          </template>
          <label class="field">标签（逗号分隔）<input v-model="single.tags" /></label>
        </div>
        <label class="field">备注<textarea v-model="single.notes" rows="2" maxlength="2000" /></label>
      </template>
      <div class="dialog-actions"><button class="button" type="button" @click="emit('close')">取消</button><button class="button primary" :disabled="busy">{{ busy ? '正在导入…' : '确认导入' }}</button></div>
    </form>
  </Modal>
</template>
