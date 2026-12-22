import { useEffect, type RefObject } from 'react'
import { flushSync } from 'react-dom'

type Find = () => HTMLElement | null

export function showTarget(node: HTMLElement | null | undefined) {
  node?.focus({ focusVisible: true })
}

export function showAfter(find: Find, change: () => void, focus: Find = find) {
  const before = find()?.getBoundingClientRect().top
  flushSync(change)
  const node = find()
  const kept = !!node && before !== undefined && before >= 0 && before < window.innerHeight
  if (kept) document.documentElement.scrollTop += node.getBoundingClientRect().top - before
  focus()?.focus({ focusVisible: true, preventScroll: kept })
}

function focusedHeading() {
  const node = document.activeElement
  if (!node?.matches('h2')) return null
  const { top } = node.getBoundingClientRect()
  return top >= 0 && top < window.innerHeight ? node : null
}

function reading(root: HTMLElement) {
  const found = focusedHeading()
    ?? document.elementFromPoint?.(window.innerWidth * 0.3, window.innerHeight / 2)?.closest('h2, h3, tr, li, .panel')
  const node = found && root.contains(found) ? found : null
  return { node, top: node?.getBoundingClientRect().top ?? 0, y: window.scrollY }
}

export function useStablePosition(area: RefObject<HTMLElement | null>) {
  useEffect(() => {
    const root = area.current
    if (!root || typeof MutationObserver === 'undefined') return
    let saved = reading(root)
    const keep = () => {
      if (saved.node?.isConnected && window.scrollY === saved.y) {
        document.documentElement.scrollTop += saved.node.getBoundingClientRect().top - saved.top
      }
      saved = reading(root)
    }
    const remember = () => {
      saved = reading(root)
    }
    const observer = new MutationObserver(keep)
    observer.observe(root, { childList: true, subtree: true, characterData: true })
    window.addEventListener('scroll', remember, { passive: true })
    window.addEventListener('resize', remember)
    document.documentElement.style.overflowAnchor = 'none'
    return () => {
      observer.disconnect()
      window.removeEventListener('scroll', remember)
      window.removeEventListener('resize', remember)
      document.documentElement.style.overflowAnchor = ''
    }
  }, [area])
}
