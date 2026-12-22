import { act, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { StreamStatus } from '@/components/common'

afterEach(() => {
  vi.useRealTimers()
})

describe('состояние связи', () => {
  it('показывает одно закреплённое сообщение о потере связи с ограничениями и сообщение о восстановлении', () => {
    vi.useFakeTimers()
    const { rerender } = render(<StreamStatus state="open" />)
    expect(screen.queryByText(/Связь восстановлена/)).toBeNull()
    rerender(<StreamStatus state="lost" />)
    const lost = screen.getByRole('status')
    expect(lost).toHaveClass('note', 'warn', 'stream')
    expect(lost).toHaveTextContent('Связь с сервером потеряна')
    expect(lost).toHaveTextContent('Новые проверки, решения, отмена и повтор запусков недоступны до восстановления связи.')
    rerender(<StreamStatus state="connecting" />)
    expect(screen.getAllByRole('status')).toHaveLength(1)
    expect(screen.getByRole('status')).toHaveClass('warn', 'stream')
    expect(screen.getByRole('status')).toHaveTextContent(/^Подключение к событиям…\s*Данные могут устареть\./)
    rerender(<StreamStatus state="open" />)
    const restored = screen.getByRole('status')
    expect(restored).toHaveClass('note', 'stream')
    expect(restored).not.toHaveClass('warn')
    expect(restored).toHaveTextContent('Связь восстановлена. Изменения снова доступны.')
    act(() => vi.advanceTimersByTime(6000))
    expect(screen.queryByText(/Связь восстановлена/)).toBeNull()
    expect(screen.getByRole('status')).toHaveClass('sr-only')
  })

  it('не показывает сообщение о восстановлении при первом подключении', () => {
    const { rerender } = render(<StreamStatus state="connecting" />)
    rerender(<StreamStatus state="open" />)
    expect(screen.queryByText(/Связь восстановлена/)).toBeNull()
  })
})
