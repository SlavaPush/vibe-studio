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
      {choice.test.sha && <span>Сценарии · {sha ? <>SHA тестов {hash(sha)}</> : 'тесты недоступны'}</span>}
    </>
  )
}

export function CheckTarget({ choice, locked, onAccepted }: { choice: Choice; locked: boolean; onAccepted?: () => void }) {
  const box = useRef<HTMLDivElement>(null)
  const { build, test, target, testSha, changed } = choice
  if (!build && !test.sha) return null
  const available = (!build || target) && (!test.sha || testSha)
  return (
    <div className="check-target" ref={box} tabIndex={-1}>
      {changed ? (
        <>
          <div role="alert" aria-atomic="true">
            <strong>{available ? 'Цель проверки изменилась' : 'Цель проверки недоступна'}</strong>
            <p><b>{locked ? 'В запросе' : 'Было'}</b> <Version choice={choice} target={build?.target} sha={test.sha} full /></p>
            <p><b>Сейчас</b> <Version choice={choice} target={target} sha={testSha} full /></p>
          </div>
          {!locked && (available ? (
            <Button variant="outline" key={`${target?.version_no}:${target?.commit_sha}:${testSha}`}
              onClick={() => { choice.accept(); showTarget(box.current); onAccepted?.() }}>Принять новую цель</Button>
          ) : <p>Измените выбор или дождитесь обновления данных.</p>)}
        </>
      ) : (
        <details>
          <summary><span><Version choice={choice} target={build?.target} sha={test.sha} /></span></summary>
          <p><Version choice={choice} target={build?.target} sha={test.sha} full /></p>
        </details>
      )}
    </div>
  )
}
