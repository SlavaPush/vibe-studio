import { useId, useRef, useState } from 'react'
import { createTask } from '@/api/client'
import type { CreateSavedTask, Overview, Task } from '@/api/types'
import { CheckTarget } from '@/components/CheckTarget'
import { CreateNotice, EnvironmentSelect, ScenarioSignal } from '@/components/common'
import { Button, Muted } from '@/components/ui'
import { stageBusy } from '@/lib/describe'
import { showTarget } from '@/lib/focus'
import { runPath, utcTime } from '@/lib/history'
import { formatTime } from '@/lib/labels'
import { useAction } from '@/lib/use-action'
import { useCheckTarget } from '@/lib/use-check-target'

interface ScenariosProps {
  overview: Overview
  now: number
  writable: boolean
  onCreated: (task: Task) => void
  onRefresh: () => void
}

export function Scenarios({ overview, now, writable, onCreated, onRefresh }: ScenariosProps) {
  const id = useId()
  const title = useRef<HTMLHeadingElement>(null)
  const action = useAction<CreateSavedTask, Task>('create-saved', createTask, onCreated)
  const [marked, setMarked] = useState(action.pending?.scenario_ids ?? [])
  const choice = useCheckTarget(overview, true, { environment: action.pending?.environment })
  const { environment, build, target, test } = choice
  const smoke = overview.saved.filter((item) => item.scenario_id === 'smoke')
  const others = overview.saved.filter((item) => item.scenario_id !== 'smoke')
  const chosen = others.filter((item) => marked.includes(item.scenario_id))
  const locked = action.sending || action.awaiting
  const ready = writable && !locked && !choice.changed && !!target && !!test.sha

  const start = () => {
    if (!ready) return
    action.submit({
      kind: 'saved',
      environment: target.environment,
      version_no: target.version_no,
      scenario_ids: [...smoke, ...(chosen.length ? chosen : others)].map((item) => item.scenario_id),
      test_sha: test.sha!,
    })
  }

  return (
    <section className="panel catalog" aria-labelledby={`${id}-title`} aria-busy={action.sending}>
      <div className="sectionhead">
        <h2 ref={title} tabIndex={-1} id={`${id}-title`}>Сценарии</h2>
        {(overview.saved.length > 0 || locked) && (
          <div className="launch">
            <EnvironmentSelect
              environments={overview.environments}
              busy={stageBusy(overview)}
              value={environment}
              onChange={choice.chooseEnvironment}
              label="Среда сценариев"
              disabled={locked}
            />
            <Button disabled={!ready} onClick={start}>
              {action.sending ? 'Ставим задачу…' : chosen.length ? `Запустить выбранные: ${chosen.length}` : 'Запустить все'}
            </Button>
          </div>
        )}
      </div>
      <CreateNotice action={action} onRefresh={onRefresh} />
      {choice.changed && (build?.target || target) && (
        <CheckTarget choice={choice} locked={locked} onAccepted={() => showTarget(title.current)} />
      )}
      {overview.saved.length === 0 ? <Muted>Сохранённых сценариев нет.</Muted> : (
        <ul>
          {[...smoke, ...others].map((item) => {
            const fixed = item.scenario_id === 'smoke'
            const latest = item.latest.find((entry) => entry.environment === environment)
            const input = `${id}-${item.scenario_id}`
            return (
              <li key={item.scenario_id}>
                <input
                  type="checkbox"
                  id={input}
                  checked={fixed || marked.includes(item.scenario_id)}
                  disabled={fixed || !writable || locked}
                  aria-describedby={fixed ? `${input}-hint` : undefined}
                  onChange={(event) => setMarked(event.target.checked
                    ? [...marked, item.scenario_id] : marked.filter((other) => other !== item.scenario_id))}
                />
                <div>
                  <label htmlFor={input}>{item.title}</label>
                  <code>{item.scenario_id}</code>
                  {fixed && <span id={`${input}-hint`} className="summary">Выполняется в каждом запуске один раз</span>}
                </div>
                {latest ? (
                  <a href={runPath({ id: latest.run_id, task_id: latest.task_id })}>
                    <span className="sr-only">Последний запуск «{item.title}» в {environment}: </span>
                    <ScenarioSignal value={latest.result} />
                    <time className="summary" dateTime={latest.finished_at} title={formatTime(latest.finished_at)}>
                      {utcTime(latest.finished_at, now)} UTC
                    </time>
                  </a>
                ) : <span className="summary">{environment ? 'Не запускался' : 'Среда не выбрана'}</span>}
              </li>
            )
          })}
        </ul>
      )}
    </section>
  )
}
