import { ref } from 'vue'

export type ThemeMode = 'system' | 'light' | 'dark'
export type ResolvedTheme = 'light' | 'dark'

const STORAGE_KEY = 'nodemaster-theme'
const LIGHT_THEME_COLOR = '#f6f7f9'
const DARK_THEME_COLOR = '#0c0e14'

export const themeMode = ref<ThemeMode>('system')
export const resolvedTheme = ref<ResolvedTheme>('light')

let mediaQuery: MediaQueryList | null = null
let initialized = false

function readStoredMode(): ThemeMode {
  if (typeof window === 'undefined') return 'system'
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY)
    if (raw === 'light' || raw === 'dark' || raw === 'system') return raw
  } catch {
    // Ignore storage failures in restricted WebViews.
  }
  return 'system'
}

function writeStoredMode(mode: ThemeMode) {
  if (typeof window === 'undefined') return
  try {
    window.localStorage.setItem(STORAGE_KEY, mode)
  } catch {
    // Ignore storage failures in restricted WebViews.
  }
}

function resolveMode(mode: ThemeMode): ResolvedTheme {
  if (mode === 'light' || mode === 'dark') return mode
  if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
    return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'
  }
  return 'light'
}

function applyThemeToDom(mode: ThemeMode) {
  const next = resolveMode(mode)
  resolvedTheme.value = next
  if (typeof document === 'undefined') return
  const root = document.documentElement
  root.dataset.themeSwitching = '1'
  root.dataset.theme = next
  root.dataset.themeMode = mode
  const meta = document.querySelector('meta[name="theme-color"]')
  if (meta) meta.setAttribute('content', next === 'dark' ? DARK_THEME_COLOR : LIGHT_THEME_COLOR)
  void root.offsetHeight
  delete root.dataset.themeSwitching
}

export function setThemeMode(mode: ThemeMode) {
  themeMode.value = mode
  writeStoredMode(mode)
  applyThemeToDom(mode)
}

export function cycleThemeMode() {
  const order: ThemeMode[] = ['system', 'light', 'dark']
  const next = order[(order.indexOf(themeMode.value) + 1) % order.length]!
  setThemeMode(next)
}

export function initTheme() {
  const initial = readStoredMode()
  themeMode.value = initial
  applyThemeToDom(initial)
  if (initialized || typeof window === 'undefined' || typeof window.matchMedia !== 'function') return
  initialized = true
  mediaQuery = window.matchMedia('(prefers-color-scheme: dark)')
  const listener = () => {
    if (themeMode.value === 'system') applyThemeToDom('system')
  }
  if (typeof mediaQuery.addEventListener === 'function') {
    mediaQuery.addEventListener('change', listener)
  }
}
