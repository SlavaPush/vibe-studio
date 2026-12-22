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
