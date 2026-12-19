import '@testing-library/jest-dom/vitest'
import { cleanup } from '@testing-library/react'
import { afterEach, beforeEach, vi } from 'vitest'
import { RECONNECT_DELAYS_MS } from '@/lib/stream'
import { clearPendingActions } from '@/lib/use-action'

if (!HTMLDialogElement.prototype.showModal) {
  HTMLDialogElement.prototype.showModal = function () { this.open = true }
  HTMLDialogElement.prototype.close = function () {
    this.open = false
    this.dispatchEvent(new Event('close'))
  }
}

beforeEach(() => {
  RECONNECT_DELAYS_MS.fill(5)
  window.location.hash = ''
})

afterEach(() => {
  cleanup()
  clearPendingActions()
  vi.unstubAllGlobals()
  vi.useRealTimers()
})
