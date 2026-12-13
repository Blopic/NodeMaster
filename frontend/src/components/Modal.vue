<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { X } from 'lucide-vue-next'

defineProps<{ title: string; wide?: boolean; compact?: boolean }>()
const emit = defineEmits<{ close: [] }>()
const dialog = ref<HTMLDialogElement>()
let previousFocus: HTMLElement | null = null
let pointerDownOnBackdrop = false
let closed = false

function emitClose() {
  if (closed) return
  closed = true
  emit('close')
}

function onPointerDown(event: PointerEvent) {
  pointerDownOnBackdrop = event.target === dialog.value
}

function onClick(event: MouseEvent) {
  if (pointerDownOnBackdrop && event.target === dialog.value) {
    emitClose()
  }
  pointerDownOnBackdrop = false
}

onMounted(() => {
  previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null
  const el = dialog.value
  if (el && !el.open) {
    el.showModal()
  }
})

onBeforeUnmount(() => {
  const el = dialog.value
  if (el?.open) {
    try { el.close() } catch { /* ignore */ }
  }
  if (previousFocus && document.contains(previousFocus)) {
    try { previousFocus.focus({ preventScroll: true }) } catch { /* ignore */ }
  }
})
</script>

<template>
  <dialog
    ref="dialog"
    :class="{ 'dialog-wide': wide, 'dialog-compact': compact }"
    :aria-label="title"
    @cancel.prevent="emitClose"
    @close="emitClose"
    @pointerdown="onPointerDown"
    @click="onClick"
  >
    <div class="dialog-content">
      <header class="panel-heading">
        <h2>{{ title }}</h2>
        <button type="button" class="button icon-button quiet" aria-label="关闭对话框" @click="emitClose">
          <X :size="19" aria-hidden="true" />
        </button>
      </header>
      <slot />
    </div>
  </dialog>
</template>
