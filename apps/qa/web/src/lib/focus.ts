import { flushSync } from 'react-dom'

export function showTarget(node: HTMLElement | null | undefined) {
  node?.focus({ focusVisible: true })
}

export function showAfter(find: () => HTMLElement | null, change: () => void) {
  const before = find()?.getBoundingClientRect().top
  flushSync(change)
  const node = find()
  if (node && before !== undefined && before >= 0 && before < window.innerHeight) {
    document.documentElement.scrollTop += node.getBoundingClientRect().top - before
  }
  showTarget(node)
}
