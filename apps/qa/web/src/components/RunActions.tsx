import { useState, type FormEvent } from 'react'
import { cancelRun, repeatRun } from '@/api/client'
import type { Actor, CancelRun, Overview, RepeatRun, Run } from '@/api/types'
import { CheckTarget } from '@/components/CheckTarget'
import { EnvironmentSelect } from '@/components/common'
import { ActionAlert, Button } from '@/components/ui'
import { stageBusy } from '@/lib/describe'
import { canCancelRun, canRepeat, runActive } from '@/lib/permissions'
import { useAction } from '@/lib/use-action'
import { useCheckTarget } from '@/lib/use-check-target'

export function RunCancel({ run, me, onDone, onRefresh, compact }: { run: Run; me: Actor; onDone: () => void; onRefresh: () => void; compact?: boolean }) {
  const action = useAction<CancelRun, Run>(`cancel-run:${run.id}`, (body) => cancelRun(run.id, body), onDone)
  if ((!runActive(run) || run.cancel) && !action.notice) return null
  const allowed = canCancelRun(run, me)
  const hint = `cancel-run-hint-${run.id}`
  const forbidden = action.notice?.kind === 'error' && action.notice.error.code === 'forbidden_not_initiator'
  return (
    <div className="grid gap-2">
      {runActive(run) && !run.cancel && (
        <div className="flex flex-wrap items-center gap-3">
          <Button
            variant="destructive"
            disabled={!allowed}
            aria-disabled={action.sending || action.awaiting || undefined}
            aria-describedby={allowed ? undefined : hint}
            onClick={() => action.submit({ expected_version: run.version })}
          >
            {action.sending ? 'Отменяем…' : compact ? 'Отменить запуск' : `Отменить запуск ${run.id}`}
          </Button>
          {!allowed && (
            <span id={hint} className="text-sm text-muted-foreground">
              Отменить запуск может только инициатор, {run.initiator.display_name}.
            </span>
          )}
        </div>
      )}
      <ActionAlert
        notice={action.notice}
        sending={action.sending}
        onRetry={action.retry}
        onRefresh={onRefresh}
        onDismiss={action.dismiss}
        extra={forbidden ? ` Инициатор: ${run.initiator.display_name}.` : undefined}
      />
    </div>
  )
}

export function RunRepeat({ run, overview, writable, onDone, onRefresh, compact }: { run: Run; overview: Overview; writable: boolean; onDone: (run: Run) => void; onRefresh: () => void; compact?: boolean }) {
  const choice = useCheckTarget(overview, writable)
  const [invalid, setInvalid] = useState<string | null>(null)
  const action = useAction<RepeatRun, Run>(`repeat-run:${run.id}`, (body) => repeatRun(run.id, body), onDone)
  if (!canRepeat(run)) return null
  const locked = action.sending || action.awaiting

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (!writable || locked || choice.changed) return
    const { target } = choice
    if (!target) {
      setInvalid('Выберите доступную среду.')
      return
    }
    setInvalid(null)
    action.submit({ expected_version: run.version, environment: target.environment, version_no: target.version_no })
  }

  return (
    <form className="grid gap-2" onSubmit={submit} noValidate aria-label={`Повтор запуска ${run.id}`}>
      <EnvironmentSelect
        environments={overview.environments}
        busy={stageBusy(overview)}
        value={choice.environment}
        onChange={(value) => { choice.chooseEnvironment(value); setInvalid(null) }}
        label={compact ? 'Среда для нового запуска' : `Среда для повтора ${run.id}`}
        disabled={locked}
      />
      {invalid && (
        <p role="alert" className="text-sm text-destructive">
          {invalid}
        </p>
      )}
      <ActionAlert
        notice={action.notice}
        sending={action.sending}
        onRetry={action.retry}
        onRefresh={onRefresh}
        onDismiss={action.dismiss}
      />
      <CheckTarget choice={choice} locked={locked} />
      <Button type="submit" variant="outline" disabled={choice.changed} aria-disabled={locked || undefined} className="justify-self-start">
        {action.sending ? 'Создаём запуск…' : compact ? 'Создать новый запуск' : 'Повторить на выбранной среде'}
      </Button>
    </form>
  )
}
