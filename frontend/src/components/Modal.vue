<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { X } from 'lucide-vue-next'

const props = withDefaults(defineProps<{ title: string; wide?: boolean; compact?: boolean; dismissible?: boolean }>(), {
  dismissible: true,
})
const emit = defineEmits<{ close: [] }>()
const dialog = ref<HTMLDialogElement>()
let previousFocus: HTMLElement | null = null
let pointerDownOnBackdrop = false
let unmounting = false

function emitClose() {
  // The parent may keep the dialog open while confirming unsaved changes.
  if (!unmounting && props.dismissible) emit('close')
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
  unmounting = true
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
        <button type="button" class="button icon-button quiet" aria-label="关闭对话框" :disabled="!dismissible" @click="emitClose">
          <X :size="19" aria-hidden="true" />
        </button>
      </header>
      <slot />
    </div>
  </dialog>
</template>
