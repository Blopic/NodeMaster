<script setup lang="ts">
import Modal from './Modal.vue'

withDefaults(defineProps<{
  title: string
  message: string
  detail?: string
  confirmLabel?: string
  cancelLabel?: string
  danger?: boolean
  busy?: boolean
}>(), {
  confirmLabel: '确认',
  cancelLabel: '取消',
  danger: false,
  busy: false,
})

const emit = defineEmits<{ confirm: []; cancel: [] }>()
</script>

<template>
  <Modal :title="title" compact :dismissible="!busy" @close="emit('cancel')">
    <div class="stack">
      <p>{{ message }}</p>
      <p v-if="detail" class="muted">{{ detail }}</p>
      <div class="dialog-actions">
        <button type="button" class="button" :disabled="busy" @click="emit('cancel')">{{ cancelLabel }}</button>
        <button
          type="button"
          :class="danger ? 'button danger-solid' : 'button primary'"
          :disabled="busy"
          @click="emit('confirm')"
        >
          {{ confirmLabel }}
        </button>
      </div>
    </div>
  </Modal>
</template>
