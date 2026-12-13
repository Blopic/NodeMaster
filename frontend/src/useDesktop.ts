import { onUnmounted, ref } from 'vue'

// Keep only the visible table or card tree mounted, including on rotation.
export function useDesktop() {
  const query = window.matchMedia('(min-width: 860px)')
  const desktop = ref(query.matches)
  const update = () => { desktop.value = query.matches }
  if (query.addEventListener) {
    query.addEventListener('change', update)
    onUnmounted(() => query.removeEventListener('change', update))
  } else {
    query.addListener(update)
    onUnmounted(() => query.removeListener(update))
  }
  return desktop
}
