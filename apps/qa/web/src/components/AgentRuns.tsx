import { useEffect, useState } from 'react'
import type { AgentRun, Report, Task } from '@/api/types'
import { Icon } from '@/components/Icon'
import { Markdown } from '@/components/Markdown'
import { Section } from '@/components/ui'
import { agentActive, agentProgress } from '@/lib/agents'
import { reasonText } from '@/lib/describe'
import { runPath } from '@/lib/history'
import { AGENT_KIND, AGENT_OUTCOME, AGENT_STATUS, HEAL_RESULT, formatCost, formatDuration } from '@/lib/labels'

function Elapsed({ run }: { run: AgentRun }) {
  const [now, setNow] = useState(Date.now)
  const active = run.started_at !== null && run.finished_at === null
  useEffect(() => {
    if (!active) return
    const timer = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(timer)
  }, [active])
  if (run.started_at === null) return null
  const end = run.finished_at === null ? now : Date.parse(run.finished_at)
  const seconds = Math.max(0, Math.floor((end - Date.parse(run.started_at)) / 1000))
  return <>Время работы: {formatDuration(seconds * 1000)} · </>
}

function AgentFacts({ run }: { run: AgentRun }) {
  const cost = run.cost_usd === null && agentActive(run) ? 'пока неизвестен' : formatCost(run.cost_usd)
  return (
    <p className="text-muted-foreground">
      <Elapsed run={run} />Расход: {cost} · Модель: {run.model}
    </p>
  )
}

function AgentSignal({ run }: { run: AgentRun }) {
  if (run.outcome === null) {
    return (
      <span className={`signal neutral${run.status === 'running' ? ' live' : ''}`}>
        <Icon name={run.status === 'running' ? 'retry' : 'pending'} />{AGENT_STATUS[run.status]}
      </span>
    )
  }
  const kind = run.outcome === 'done' ? 'good' : run.outcome === 'unchanged' ? 'neutral' : 'bad'
  return (
    <span className={`signal ${kind}`}>
      <Icon name={kind === 'neutral' ? 'pending' : kind} />{AGENT_OUTCOME[run.outcome]}
    </span>
  )
}

function Fallback({ run }: { run: AgentRun }) {
  if (run.fallback_of === null) return null
  return <p>Основная модель недоступна, шаг {agentActive(run) ? 'выполняет' : 'выполняла'} резервная.</p>
}

export function AgentSection({ task, runs }: { task: Task; runs: AgentRun[] }) {
  const current = runs.filter((run) => run.plan_version === task.plan_version)
  if (current.length === 0) return null
  const progress = agentProgress(task, current)
  const plan = current.filter((run) => run.kind === 'planner' && run.plan_md !== null).at(-1)
  return (
    <Section id="task-agents-title" title="Работа агентов">
      <div className="grid gap-3 text-sm">
        <p role="status" className={progress ? 'font-medium' : 'sr-only'}>{progress}</p>
        <ol className="grid gap-3" aria-label="Шаги агентов">
          {current.map((run) => (
            <li key={run.id} className="grid gap-1 rounded-md border p-3">
              <div className="flagrow">
                <h3>{AGENT_KIND[run.kind]}</h3>
                <AgentSignal run={run} />
              </div>
              <AgentFacts run={run} />
              <Fallback run={run} />
              {run.reason && <p>Причина: {reasonText(run.reason)}</p>}
              {run.kind === 'healer' && run.run_id && (
                <a className="textlink" href={runPath({ id: run.run_id, task_id: run.task_id })}>Отчёт с итогом исправления<Icon name="next" /></a>
              )}
            </li>
          ))}
        </ol>
        {plan && (
          <details>
            <summary>План теста</summary>
            <Markdown source={plan.plan_md!} />
          </details>
        )}
      </div>
    </Section>
  )
}

function Diff({ value, title }: { value: string; title: string }) {
  return (
    <details open>
      <summary>{title}</summary>
      <pre className="diff" tabIndex={0} role="region" aria-label={title}>
        <code>
          {value.replace(/\n$/, '').split('\n').map((line, index) => {
            const kind = /^(\+\+\+|---|@@)/.test(line) ? 'mark' : line.startsWith('+') ? 'added' : line.startsWith('-') ? 'removed' : undefined
            return <span key={index} className={kind}>{line || ' '}</span>
          })}
        </code>
      </pre>
    </details>
  )
}

export function HealReport({ heal, nested = false }: { heal: Report['heal']; nested?: boolean }) {
  if (!heal) return null
  return (
    <div className="panel pad grid gap-2 text-sm">
      {nested
        ? <h5 className="font-medium">Исправление теста</h5>
        : <div className="sectionhead"><h2>Исправление теста</h2></div>}
      <p role="status">{HEAL_RESULT[heal.outcome ?? heal.status]}</p>
      <Fallback run={heal} />
      {heal.reason && <p>Причина: {reasonText(heal.reason)}</p>}
      {heal.summary && (
        <div>
          <strong>Вывод агента</strong>
          <p className="mt-1 whitespace-pre-line">{heal.summary}</p>
        </div>
      )}
      {heal.diff && <Diff value={heal.diff} title={heal.outcome === 'done' ? 'Изменения в файле теста' : 'Изменения, которые не применены'} />}
      <AgentFacts run={heal} />
      {heal.next_run_id && (
        <a className="btn solid" href={runPath({ id: heal.next_run_id, task_id: heal.task_id })}>Открыть новый запуск<Icon name="arrow" /></a>
      )}
    </div>
  )
}
