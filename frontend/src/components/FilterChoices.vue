<script setup lang="ts">
import { onMounted, onUnmounted, ref } from 'vue'

defineProps<{ label: string; options: { value: string; label: string }[] }>()
const selected = defineModel<string[]>({ required: true })
const menu = ref<HTMLDetailsElement>()

const isMobileViewport = () => typeof window !== 'undefined' && window.matchMedia('(max-width: 859.98px)').matches

function closeOutside(event: PointerEvent) {
  if (isMobileViewport()) return
  if (menu.value?.open && !event.composedPath().includes(menu.value)) menu.value.open = false
}

function closeOnBlur(event: FocusEvent) {
  if (isMobileViewport()) return
  const details = event.currentTarget as HTMLDetailsElement
  if (event.relatedTarget instanceof Node && !details.contains(event.relatedTarget)) details.open = false
}

onMounted(() => document.addEventListener('pointerdown', closeOutside))
onUnmounted(() => document.removeEventListener('pointerdown', closeOutside))

function closeOnEscape(event: KeyboardEvent) {
  const details = event.currentTarget as HTMLDetailsElement
  if (!details.open) return
  details.open = false
  details.querySelector('summary')?.focus()
}
</script>

<template>
  <details ref="menu" class="filter-choices" @focusout="closeOnBlur" @keydown.esc="closeOnEscape">
    <summary class="button">{{ label }} · {{ selected.length ? '已选 ' + selected.length : '全部' }}</summary>
    <div class="filter-options">
      <button type="button" class="text-button clear-choice" :disabled="!selected.length" @mousedown.prevent @click="selected = []">清除{{ label }}选择</button>
      <label v-for="option in options" :key="option.value" class="check">
        <input v-model="selected" type="checkbox" :value="option.value" />
        <span>{{ option.label }}</span>
      </label>
      <span v-if="!options.length" class="muted">暂无选项</span>
    </div>
  </details>
</template>

<style scoped>
.filter-choices { position: relative; }
summary.button { display: list-item; cursor: pointer; min-width: 112px; font-variant-numeric: tabular-nums; }
.filter-options {
  position: absolute;
  z-index: 15;
  inset-inline-start: 0;
  top: calc(100% + 4px);
  width: max-content;
  min-width: 196px;
  max-width: min(280px, 82vw);
  max-height: 260px;
  overflow: auto;
  padding: 8px 12px;
  background: var(--surface-elevated);
  color: var(--ink);
  border: 1px solid var(--line-strong);
  border-radius: 9px;
  box-shadow: var(--shadow-pop);
}
.filter-options .check { cursor: pointer; display: flex; width: 100%; }
.clear-choice { display: block; width: 100%; min-height: 30px; padding-block: 4px; text-align: left; }
.clear-choice:disabled { color: var(--muted); cursor: default; opacity: 0.55; }

@media (max-width: 859.98px) {
  .filter-choices { width: 100%; }
  summary.button {
    width: 100%;
    min-height: 42px;
    justify-content: flex-start;
    text-align: left;
  }
  .filter-options {
    position: static;
    width: 100%;
    min-width: 0;
    max-width: none;
    max-height: 230px;
    margin-top: 6px;
    padding: 6px 10px;
    background: var(--surface-subtle);
    box-shadow: none;
  }
  .filter-options .check { min-height: 40px; padding: 3px 2px; }
  .clear-choice { min-height: 40px; display: flex; align-items: center; }
}
</style>
