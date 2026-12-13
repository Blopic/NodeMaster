<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { X } from 'lucide-vue-next'
import { appendRegionLatencyRule, commonRegionLatencyEntries, invalidRegionLatencyRules, parseRegionLatencyRules, request, send, type RegionLatencyEntry } from '../api'

const value = defineModel<string>({ required: true })
const showCodes = ref(false)
const presetName = ref('')
const presets = ref<{ name: string; value: string }[]>([])
const pattern = '\\s*[a-zA-Z]{2}\\s*[:：]\\s*\\d+(?:\\.\\d+)?(?:\\s*[,，;；]\\s*[a-zA-Z]{2}\\s*[:：]\\s*\\d+(?:\\.\\d+)?)*\\s*'
const defaultPreset = commonRegionLatencyEntries.map(entry => entry.code + ':' + entry.reference).join(', ')
const parsed = computed(() => parseRegionLatencyRules(value.value))
const warning = ref('')
const error = ref('')
const busy = ref(false)

function choose(entry: RegionLatencyEntry) {
  const invalid = invalidRegionLatencyRules(value.value)
  if (invalid.length) {
    warning.value = '当前输入包含无法识别的规则（' + invalid.join('、') + '），请先修正后再追加。'
    return
  }
  warning.value = ''
  value.value = appendRegionLatencyRule(value.value, entry.code, entry.reference)
}

async function savePreset() {
  const name = presetName.value.trim()
  if (!name || !value.value.trim() || busy.value) return
  error.value = ''
  busy.value = true
  try {
    const next = presets.value.filter(item => item.name !== name)
    next.push({ name, value: value.value.trim() })
    presets.value = (await send<{ presets: { name: string; value: string }[] }>('/api/region-latency-presets', { presets: next.slice(-12) }, 'PUT')).presets
    presetName.value = ''
  } catch (e) { error.value = e instanceof Error ? e.message : '保存常用预设失败。' }
  finally { busy.value = false }
}

async function removePreset(name: string) {
  if (busy.value) return
  error.value = ''
  busy.value = true
  try {
    const next = presets.value.filter(item => item.name !== name)
    presets.value = (await send<{ presets: { name: string; value: string }[] }>('/api/region-latency-presets', { presets: next }, 'PUT')).presets
  } catch (e) { error.value = e instanceof Error ? e.message : '删除常用预设失败。' }
  finally { busy.value = false }
}

function usePresetIndex(event: Event) {
  const select = event.target as HTMLSelectElement
  const raw = select.value
  if (raw === '') return
  const index = Number(raw)
  if (Number.isInteger(index) && presets.value[index]) {
    value.value = presets.value[index].value
  }
  select.value = ''
}

async function loadPresets() {
  error.value = ''
  try { presets.value = (await request<{ presets: { name: string; value: string }[] }>('/api/region-latency-presets')).presets ?? [] }
  catch (e) { error.value = e instanceof Error ? e.message : '读取常用预设失败。' }
}
onMounted(loadPresets)
</script>

<template>
  <div class="field region-latency-field">
    <label class="field">按地区延迟上限（ms）
      <input
        v-model="value"
        :pattern="pattern"
        maxlength="2048"
        placeholder="例如 HK:100, SG:140, US:280…"
        spellcheck="false"
        title="按地区代码和毫秒数填写，用逗号分隔；支持中文标点和 UK→GB，例如 HK：100，GB:330"
      />
    </label>
    <div class="toolbar region-latency-actions">
      <button type="button" class="button compact-btn" @click="value = defaultPreset">填入华南/广西推荐预设</button>
      <button type="button" class="button compact-btn" :aria-expanded="showCodes" @click="showCodes = !showCodes">国家代码自查表</button>
      <button v-if="value.trim()" type="button" class="button quiet compact-btn" @click="value = ''">清空规则</button>
      <small class="muted">未列出的国家不受此项排除，仍遵循通用最大延迟。</small>
    </div>
    <p v-if="warning" class="error-text" role="alert">{{ warning }}</p>
    <p v-if="error" class="error-text" role="alert">{{ error }}</p>
    <div v-if="showCodes" class="region-code-panel" role="region" aria-label="国家代码自查表">
      <p class="muted">点击条目追加或更新规则；已填写的代码会显示当前上限。</p>
      <div class="region-code-grid">
        <button v-for="entry in commonRegionLatencyEntries" :key="entry.code" type="button" class="region-code-item" @click="choose(entry)">
          <strong>{{ entry.code }}</strong><span>{{ entry.name }}</span><small>{{ parsed.get(entry.code) ?? entry.reference }} ms</small>
        </button>
      </div>
    </div>
    <div class="toolbar region-preset-actions">
      <input
        v-model="presetName"
        class="preset-name"
        aria-label="常用预设名称"
        placeholder="输入预设名称…"
        maxlength="40"
        @keydown.enter.prevent="savePreset"
      />
      <button type="button" class="button compact-btn" :disabled="busy || !presetName.trim() || !value.trim()" @click="savePreset">保存为常用预设</button>
      <select v-if="presets.length" aria-label="选择常用预设" @change="usePresetIndex">
        <option value="">快速套用已保存预设…</option>
        <option v-for="(item, index) in presets" :key="item.name" :value="index">{{ item.name }}</option>
      </select>
    </div>
    <div v-if="presets.length" class="saved-preset-pills" aria-label="已保存地区规则预设">
      <span v-for="item in presets" :key="item.name" class="preset-pill">
        <button type="button" class="preset-pill-apply" :title="'套用预设：' + item.value" @click="value = item.value">{{ item.name }}</button>
        <button type="button" class="preset-pill-remove" :disabled="busy" :aria-label="'删除预设 ' + item.name" title="删除此预设" @click="removePreset(item.name)">
          <X :size="12" aria-hidden="true" />
        </button>
      </span>
    </div>
  </div>
</template>
