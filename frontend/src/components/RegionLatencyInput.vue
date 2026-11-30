<script setup lang="ts">
const value = defineModel<string>({ required: true })
const preset = 'HK:100, MO:100, TW:120, SG:140, JP:160, KR:160, US:280, DE:330, GB:330, NL:330, FR:330'
const rule = String.raw`[a-zA-Z]{2}\s*[:：]\s*\d+(?:\.\d+)?`
const pattern = String.raw`\s*${rule}(?:\s*[,，]\s*${rule})*\s*`
</script>

<template>
  <div class="field span-2 region-latency-field">
    <label class="field">按地区延迟上限（ms）
      <input v-model="value" :pattern="pattern" maxlength="2048" placeholder="HK:100, US:280" spellcheck="false"
        title="按地区代码和毫秒数填写，用逗号分隔，例如 HK:100, US:280" />
    </label>
    <div class="toolbar">
      <button type="button" class="button" @click="value = preset">填入华南/广西推荐预设</button>
      <small class="muted">未列出的地区沿用全局最大延迟。</small>
    </div>
  </div>
</template>
