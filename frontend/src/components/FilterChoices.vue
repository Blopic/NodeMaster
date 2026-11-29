<script setup lang="ts">
import { onMounted, onUnmounted, ref } from 'vue'

defineProps<{ label: string; options: { value: string; label: string }[] }>()
const selected = defineModel<string[]>({ required: true })
const menu = ref<HTMLDetailsElement>()

function closeOutside(event: PointerEvent) {
  if (menu.value?.open && !event.composedPath().includes(menu.value)) menu.value.open = false
}

function closeOnBlur(event: FocusEvent) {
  const menu = event.currentTarget as HTMLDetailsElement
  if (event.relatedTarget instanceof Node && !menu.contains(event.relatedTarget)) menu.open = false
}

onMounted(() => document.addEventListener('pointerdown', closeOutside))
onUnmounted(() => document.removeEventListener('pointerdown', closeOutside))

function closeOnEscape(event: KeyboardEvent) {
  const menu = event.currentTarget as HTMLDetailsElement
  if (!menu.open) return
  menu.open = false
  menu.querySelector('summary')?.focus()
}
</script>

<template>
  <details ref="menu" class="filter-choices" @focusout="closeOnBlur" @keydown.esc="closeOnEscape">
    <summary class="button">{{ label }} · {{ selected.length ? '已选 ' + selected.length : '全部' }}</summary>
    <div class="filter-options">
      <button v-show="selected.length" type="button" class="text-button" @mousedown.prevent @click="selected = []">清除{{ label }}选择</button>
      <label v-for="option in options" :key="option.value" class="check">
        <input v-model="selected" type="checkbox" :value="option.value" /> {{ option.label }}
      </label>
      <span v-if="!options.length" class="muted">暂无选项</span>
    </div>
  </details>
</template>

<style scoped>
.filter-choices { position: relative; }
summary.button { display: list-item; cursor: pointer; }
.filter-options { position: absolute; z-index: 5; inset-inline-start: 0; top: calc(100% + 4px); width: max-content;
  max-width: min(270px, 80vw); max-height: 260px; overflow: auto; padding: 8px 12px; background: white;
  border: 1px solid var(--line); border-radius: 8px; box-shadow: 0 6px 20px #25284522; }
.filter-options .check { cursor: pointer; }
</style>
