<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { X } from 'lucide-vue-next'

defineProps<{ title: string; wide?: boolean }>()
const emit = defineEmits<{ close: [] }>()
const dialog = ref<HTMLDialogElement>()
let pointerDownOnBackdrop = false
let closeEmitted = false

function emitCloseOnce() {
  if (closeEmitted) return
  closeEmitted = true
  emit('close')
}

function onPointerDown(event: PointerEvent) {
  pointerDownOnBackdrop = event.target === dialog.value
}

function onBackdropClick(event: MouseEvent) {
  if (pointerDownOnBackdrop && event.target === dialog.value) {
    emitCloseOnce()
  }
  pointerDownOnBackdrop = false
}

function onCancel() {
  emitCloseOnce()
}

function onNativeClose() {
  emitCloseOnce()
}

onMounted(() => {
  closeEmitted = false
  dialog.value?.showModal()
})
</script>

<template>
  <dialog
    ref="dialog"
    :class="{ 'dialog-wide': wide }"
    :aria-label="title"
    @cancel.prevent="onCancel"
    @close="onNativeClose"
    @pointerdown="onPointerDown"
    @click="onBackdropClick"
  >
    <div class="dialog-content">
      <div class="sheet-handle mobile-only" aria-hidden="true"></div>
      <header class="panel-heading dialog-header">
        <h2>{{ title }}</h2>
        <button type="button" class="button icon-button quiet" aria-label="关闭对话框" @click="emitCloseOnce">
          <X :size="20" aria-hidden="true" />
        </button>
      </header>
      <div class="dialog-body">
        <slot />
      </div>
    </div>
  </dialog>
</template>
