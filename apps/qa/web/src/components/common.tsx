import { useEffect, useId, useState } from 'react'
import type { ApiRequestError } from '@/api/client'
import type { EnvironmentName, EnvironmentState } from '@/api/types'
import { Button, fieldClass } from '@/components/ui'
import { environmentLabel } from '@/lib/describe'
import { ENVIRONMENT_STATUS } from '@/lib/labels'
import type { StreamState } from '@/lib/stream'

const STREAM_TEXT: Record<StreamState, string> = {
  connecting: 'Подключение к событиям…',
  open: 'События подключены.',
  lost: 'Связь с сервером потеряна. Проверяем сеанс и переподключаемся…',
  unavailable: 'Проверка доступа временно недоступна. Ждём восстановления…',
}

export function StreamStatus({ state }: { state: StreamState }) {
  const lost = state === 'lost' || state === 'unavailable'
  const [down, setDown] = useState(lost)
  const [restored, setRestored] = useState(false)
  if (lost && !down) {
    setDown(true)
    setRestored(false)
  } else if (state === 'open' && down) {
    setDown(false)
    setRestored(true)
  }
  useEffect(() => {
    if (!restored) return
    const timer = setTimeout(() => setRestored(false), 6000)
    return () => clearTimeout(timer)
  }, [restored])
  if (!lost && !down) return restored
    ? <div role="status" className="note stream">Связь восстановлена. Изменения снова доступны.</div>
    : <span role="status" className="sr-only">{STREAM_TEXT[state]}</span>
  return (
    <div role="status" className="note warn stream">
      <span>{STREAM_TEXT[state]}</span>
      Данные могут устареть. Новые проверки, решения, отмена и повтор запусков недоступны до восстановления связи.
    </div>
  )
}

export function LoadProblem({ error, hasData, onRetry }: { error: ApiRequestError | null; hasData: boolean; onRetry: () => void }) {
  if (!error) return null
  const text = hasData ? `Не удалось обновить данные. ${error.message}` : error.message
  return (
    <div role="alert" className="flex flex-wrap items-center gap-3 rounded-md border border-destructive/40 p-3 text-sm">
      <span>{text}</span>
      <Button variant="outline" onClick={onRetry}>
        Загрузить снова
      </Button>
    </div>
  )
}

interface EnvironmentSelectProps {
  environments: EnvironmentState[]
  busy: string | null
  value: EnvironmentName | ''
  onChange: (value: EnvironmentName | '') => void
  label: string
  disabled?: boolean
}

export function EnvironmentSelect({ environments, busy, value, onChange, label, disabled }: EnvironmentSelectProps) {
  const id = useId()
  const selected = environments.find((item) => item.environment === value)
  const ready = environments.some((item) => item.status === 'ready' && item.target)
  return (
    <div className="grid gap-1">
      <label htmlFor={id} className="text-sm font-medium">
        {label}
      </label>
      <select
        id={id}
        className={fieldClass}
        value={value}
        disabled={disabled || !ready}
        aria-describedby={`${id}-hint`}
        onChange={(event) => onChange(event.target.value as EnvironmentName | '')}
      >
        <option value="">Выберите среду</option>
        {value && !selected && <option value={value} disabled>{value} · Нет данных</option>}
        {environments.map((item) => (
          <option key={item.environment} value={item.environment} disabled={item.status !== 'ready' || !item.target}>
            {environmentLabel(item)}
          </option>
        ))}
      </select>
      <p id={`${id}-hint`} className="text-xs text-muted-foreground">
        {selected ? (selected.environment === 'stage' && selected.status === 'ready' && busy
          ? `stage занят: ${busy}` : ENVIRONMENT_STATUS[selected.status]) : value ? `Нет данных о среде ${value}.` :
          ready ? 'Можно запускать в доступных средах.' : 'Нет доступных сред. Дождитесь обновления данных.'}
      </p>
    </div>
  )
}
