import { useEffect, useLayoutEffect, useState } from 'react'
import { Icon } from '@/components/Icon'

const themes = [
  ['system', 'Системная тема'],
  ['light', 'Светлая тема'],
  ['dark', 'Тёмная тема'],
] as const
const themeKey = 'vibe-theme'

type Theme = (typeof themes)[number][0]

function readTheme(): Theme {
  try {
    const saved = localStorage.getItem(themeKey)
    return themes.find(([key]) => key === saved)?.[0] ?? 'system'
  } catch {
    return 'system'
  }
}

export function useTheme() {
  const [theme, setTheme] = useState(readTheme)

  useLayoutEffect(() => {
    const system = window.matchMedia?.('(prefers-color-scheme: dark)')
    const apply = () => document.documentElement.classList.toggle('dark', theme === 'dark' || (theme === 'system' && !!system?.matches))
    apply()
    if (theme !== 'system') return
    system?.addEventListener('change', apply)
    return () => system?.removeEventListener('change', apply)
  }, [theme])

  useEffect(() => {
    const sync = (event: StorageEvent) => {
      if (event.key === themeKey) setTheme(readTheme())
    }
    window.addEventListener('storage', sync)
    return () => window.removeEventListener('storage', sync)
  }, [])

  return (
    <div className="theme" role="group" aria-label="Тема оформления">
      {themes.map(([key, label]) => (
        <button key={key} aria-pressed={theme === key} title={label} aria-label={label} onClick={() => {
          setTheme(key)
          try {
            localStorage.setItem(themeKey, key)
          } catch {
            return
          }
        }}>
          <Icon name={key} />
        </button>
      ))}
    </div>
  )
}
