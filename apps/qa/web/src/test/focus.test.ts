import { afterEach, describe, expect, it, vi } from 'vitest'
import { showAfter } from '@/lib/focus'

describe('переход к цели', () => {
  let scrolled = 0
  Object.defineProperty(document.documentElement, 'scrollTop', { configurable: true, get: () => scrolled, set: (value) => { scrolled = value } })

  afterEach(() => {
    scrolled = 0
    document.body.innerHTML = ''
  })

  const target = (...tops: number[]) => {
    const node = document.createElement('h2')
    node.tabIndex = -1
    document.body.append(node)
    const rect = vi.spyOn(node, 'getBoundingClientRect')
    for (const top of tops) rect.mockReturnValueOnce({ top } as DOMRect)
    return node
  }

  it('оставляет видимую цель на месте после смены данных и отмечает её видимым фокусом', () => {
    const node = target(300, 510)
    const focus = vi.spyOn(node, 'focus')
    const change = vi.fn()
    scrolled = 700
    showAfter(() => node, change)
    expect(change).toHaveBeenCalledOnce()
    expect(scrolled).toBe(910)
    expect(focus).toHaveBeenCalledWith({ focusVisible: true, preventScroll: true })
    expect(node).toHaveFocus()
  })

  it('не корректирует прокрутку, если цель была вне окна, и оставляет её браузеру', () => {
    const node = target(2400, 2600)
    const focus = vi.spyOn(node, 'focus')
    showAfter(() => node, () => undefined)
    expect(scrolled).toBe(0)
    expect(focus).toHaveBeenCalledWith({ focusVisible: true, preventScroll: false })
    expect(node).toHaveFocus()
  })

  it('держит на месте один элемент, а фокус ставит на другой', () => {
    const anchor = target(200, 640)
    const holder = document.createElement('section')
    holder.tabIndex = -1
    document.body.append(holder)
    scrolled = 100
    showAfter(() => anchor, () => undefined, () => holder)
    expect(scrolled).toBe(540)
    expect(holder).toHaveFocus()
  })
})
