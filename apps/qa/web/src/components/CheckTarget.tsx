import { useRef } from 'react'
import type { Target } from '@/api/types'
import { Button } from '@/components/ui'
import { showTarget } from '@/lib/focus'
import { shortSha } from '@/lib/labels'
import type { useCheckTarget } from '@/lib/use-check-target'

type Choice = ReturnType<typeof useCheckTarget>

function Version({ target, sha, choice, full }: { target?: Target | null; sha?: string; choice: Choice; full?: boolean }) {
  const hash = (value: string) => <code>{full ? value : shortSha(value)}</code>
  return (
    <>
      {choice.environment && <span>{choice.environment} · {target
        ? <>версия {target.version_no} · SHA {hash(target.commit_sha)}</>
        : 'сборка недоступна'}</span>}
      {choice.scenario && <span>{choice.scenario} · {sha ? <>SHA теста {hash(sha)}</> : 'тест недоступен'}</span>}
    </>
  )
}

export function CheckTarget({ choice, locked }: { choice: Choice; locked: boolean }) {
  const box = useRef<HTMLDivElement>(null)
  const { build, test, target, saved, changed } = choice
  if (!build && !test) return null
  const available = (!build || target) && (!test || saved?.test_sha)
  return (
    <div className="check-target" ref={box} tabIndex={-1}>
      {changed ? (
        <>
          <div role="alert" aria-atomic="true">
            <strong>{available ? 'Цель проверки изменилась' : 'Цель проверки недоступна'}</strong>
            <p><b>{locked ? 'В запросе' : 'Было'}</b> <Version choice={choice} target={build?.target} sha={test?.sha} full /></p>
            <p><b>Сейчас</b> <Version choice={choice} target={target} sha={saved?.test_sha} full /></p>
          </div>
          {!locked && (available ? (
            <Button variant="outline" key={`${target?.version_no}:${target?.commit_sha}:${saved?.test_sha}`}
              onClick={() => { choice.accept(); showTarget(box.current) }}>Принять новую цель</Button>
          ) : <p>Измените выбор или дождитесь обновления данных.</p>)}
        </>
      ) : (
        <details>
          <summary><span><Version choice={choice} target={build?.target} sha={test?.sha} /></span></summary>
          <p><Version choice={choice} target={build?.target} sha={test?.sha} full /></p>
        </details>
      )}
    </div>
  )
}
