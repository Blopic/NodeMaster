<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { X } from 'lucide-vue-next'

defineProps<{ title: string; wide?: boolean }>()
const emit = defineEmits<{ close: [] }>()
const dialog = ref<HTMLDialogElement>()
onMounted(() => dialog.value?.showModal())
</script>

<template>
  <dialog ref="dialog" :class="{ 'dialog-wide': wide }" :aria-label="title" @cancel.prevent="emit('close')" @click.self="emit('close')">
    <div class="dialog-content">
      <header class="panel-heading"><h2>{{ title }}</h2><button type="button" class="button icon-button quiet" aria-label="关闭对话框" @click="emit('close')"><X :size="20" aria-hidden="true" /></button></header>
      <slot />
    </div>
  </dialog>
</template>
