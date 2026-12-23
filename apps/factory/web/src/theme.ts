import { useSyncExternalStore } from 'react'

export type ThemeChoice = 'system' | 'light' | 'dark'

export const THEME_KEY = 'vibe-theme'
const CHOICES: ThemeChoice[] = ['system', 'light', 'dark']

let current: ThemeChoice = 'system'
let systemQuery: MediaQueryList | null = null
const listeners = new Set<() => void>()

export function readTheme(): ThemeChoice {
  try {
    const value = window.localStorage.getItem(THEME_KEY)
    return CHOICES.find((choice) => choice === value) ?? 'system'
  } catch {
    return 'system'
  }
}

function applyTheme() {
  const dark = current === 'system' ? Boolean(systemQuery?.matches) : current === 'dark'
  document.documentElement.classList.toggle('dark', dark)
}

function selectChoice(choice: ThemeChoice) {
  current = choice
  systemQuery?.removeEventListener('change', applyTheme)
  systemQuery = null
  if (choice === 'system' && window.matchMedia) {
    systemQuery = window.matchMedia('(prefers-color-scheme: dark)')
    systemQuery.addEventListener('change', applyTheme)
  }
  applyTheme()
  listeners.forEach((listener) => listener())
}

export function initTheme() {
  selectChoice(readTheme())
}

window.addEventListener('storage', (event) => {
  if (event.key === THEME_KEY) initTheme()
})

export function setTheme(choice: ThemeChoice) {
  selectChoice(choice)
  try {
    window.localStorage.setItem(THEME_KEY, choice)
  } catch {
    return
  }
}

function subscribe(listener: () => void) {
  listeners.add(listener)
  return () => {
    listeners.delete(listener)
  }
}

export function useTheme(): ThemeChoice {
  return useSyncExternalStore(subscribe, () => current)
}
