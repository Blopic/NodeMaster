<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import Modal from './Modal.vue'
import { copyText, downloadExport, errorMessage, fetchExport, isAbortError, type ExportSelection } from '../api'

const props = defineProps<{
  action: 'copy' | 'download'
  scopes: { label: string; selection: ExportSelection }[]
  relay?: boolean
  startPaired?: boolean
}>()
const emit = defineEmits<{ close: []; done: [message: string] }>()
const scope = ref(0)
const form = reactive({
  format: props.startPaired ? 'relay' : 'txt',
  suffix: '',
  template: '$address',
  preferred: '',
  sensitive: false,
  confirm: false,
})

watch(() => form.sensitive, enabled => {
  if (!enabled) form.confirm = false
})

const formats = computed(() => [
  { value: 'txt', label: 'TXT' },
  { value: 'csv', label: 'CSV' },
  { value: 'json', label: 'JSON' },
  { value: 'yaml', label: 'YAML' },
  { value: 'template', label: '自定义模板' },
  ...(props.relay ? [{ value: 'relay', label: '优选 IP + TURN 中继' }] : []),
])
const suffixFields = [
  ['地区', '$location'],
  ['IP 类型', '$ip_type_label'],
  ['延迟', '$latency_ms ms'],
  ['下载速度', '$speed_mbps Mbps'],
  ['测速评分', '$score'],
  ['IP 风险参考分', '$quality_score'],
  ['综合分', '$combined_score'],
  ['序号', '$index'],
  ['节点名称', '$name'],
]
const busy = ref(false)
const committing = ref(false)
const status = ref('')
let active: AbortController | undefined
const error = ref('')
const isText = computed(() => form.format === 'txt' || form.format === 'relay')

function addField(field: string) {
  if (form.format === 'template') form.template += ' ' + field
  else form.suffix += (form.suffix ? ' · ' : '') + field
}

function close() {
  if (committing.value) return
  active?.abort()
  emit('close')
}

onBeforeUnmount(() => active?.abort())

async function submit() {
  if (busy.value) return
  const controller = new AbortController()
  const { signal } = controller
  const action = props.action
  active = controller
  busy.value = true
  error.value = ''
  status.value = action === 'copy' ? '正在准备复制内容…' : '正在生成导出文件…'
  try {
    const result = await fetchExport({
      ...props.scopes[scope.value]!.selection,
      format: form.format === 'relay' ? 'txt' : form.format,
      suffix: isText.value ? form.suffix.trim().replace(/^#/, '') : '',
      template: form.template,
      preferred_endpoint: form.format === 'relay' ? form.preferred : '',
      sensitive: form.sensitive,
      confirm: form.confirm,
      addresses_only: action === 'copy' && !form.sensitive,
    }, signal)
    if (signal.aborted) return
    if (action === 'copy') {
      const text = (await result.text()).trimEnd()
      if (signal.aborted) return
      committing.value = true
      status.value = '正在写入剪贴板…'
      await copyText(text)
      if (!signal.aborted) emit('done', '已复制导出内容。')
    } else {
      const outcome = await downloadExport(result, signal, () => {
        committing.value = true
        status.value = '请在系统窗口选择保存位置，等待保存完成。'
      })
      if (signal.aborted) return
      if (outcome === 'cancelled') status.value = '已取消保存，可重新选择保存位置。'
      else emit('done', { saved: '文件已保存。', requested: '已提交保存请求，请在系统中确认。', downloaded: '已开始下载文件。' }[outcome])
    }
  } catch (e) {
    status.value = ''
    if (!signal.aborted && !isAbortError(e)) error.value = errorMessage(e)
  } finally {
    active = undefined
    committing.value = false
    busy.value = false
  }
}
</script>

<template>
  <Modal :title="action === 'copy' ? '批量复制' : '批量导出'" :dismissible="!committing" @close="close">
    <form class="stack" @submit.prevent="submit">
      <fieldset class="stack export-fields" :disabled="busy">
        <div class="form-grid">
          <label class="field">范围<select v-model="scope"><option v-for="(item, index) in scopes" :key="index" :value="index">{{ item.label }}</option></select></label>
          <label class="field">格式<select v-model="form.format"><option v-for="item in formats" :key="item.value" :value="item.value">{{ item.label }}</option></select></label>
        </div>
        <template v-if="form.format === 'relay'">
          <label class="field">优选 IP 与端口<input v-model.trim="form.preferred" required maxlength="300" placeholder="192.0.2.10:8443…" spellcheck="false" /></label>
          <p class="muted mono">优选IP:端口#注释$turn://中继地址:端口</p>
        </template>
        <label v-if="isText" class="field">自定义注释<textarea v-model="form.suffix" rows="2" maxlength="500" spellcheck="false" placeholder="例如 $country · $ip_type_label · $latency_ms ms…" /></label>
        <label v-if="form.format === 'template'" class="field">每个节点的模板<textarea v-model="form.template" rows="3" required maxlength="1000" spellcheck="false" /><small class="muted">$address 保留 TURN / STUN 协议前缀，也可使用 $ip、$port、$protocol。</small></label>
        <div v-if="isText || form.format === 'template'" class="toolbar" role="group" aria-label="插入变量">
          <button v-for="[label, field] in suffixFields" :key="field" class="button chip-btn" type="button" @click="addField(field)">+ {{ label }}</button>
        </div>
        <label class="check"><input v-model="form.sensitive" type="checkbox" /> 包含认证信息</label>
        <label v-if="form.sensitive" class="check warning"><input v-model="form.confirm" type="checkbox" required /> 我确认内容可能包含明文密码、用户名或令牌。</label>
      </fieldset>
      <p v-if="status" class="muted" role="status">{{ status }}</p>
      <p v-if="error" class="error-text" role="alert">{{ error }}</p>
      <div class="dialog-actions">
        <button type="button" class="button" :disabled="committing" @click="close">取消</button>
        <button type="submit" class="button primary" :disabled="busy">{{ busy ? '处理中…' : action === 'copy' ? '复制到剪贴板' : '下载文件' }}</button>
      </div>
    </form>
  </Modal>
</template>

<style scoped>
.export-fields { margin: 0; padding: 0; min-width: 0; border: 0; }
</style>
