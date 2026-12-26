<script setup lang="ts">
function reload() {
  window.location.reload()
}
</script>

<template>
  <section class="panel empty-state" role="alert">
    <strong>页面加载失败</strong>
    <span>请确认本地服务正在运行，然后重新加载此页面。</span>
    <button type="button" class="button" @click="reload">重新加载页面</button>
  </section>
</template>
