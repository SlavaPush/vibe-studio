import { useEffect, useState } from 'react'
import { asApiError, getTestFile } from '@/api/client'
import type { Plan, TestObservation, TestRecord } from '@/api/types'
import { Button, Muted, Section } from '@/components/ui'
import { TEST_STATUS, formatTime } from '@/lib/labels'

const FILE_ERROR: Record<string, string> = {
  file_withheld: 'Выдача файла запрещена проверкой: байты не совпали с записью, файл содержит похожие на ключ данные или хранится только в образе тестов.',
  not_found: 'Файл теста не найден.',
  unauthorized: 'Сеанс закончился. Войдите снова, чтобы открыть файл.',
}

type Loaded =
  | { state: 'loading' }
  | { state: 'error'; message: string }
  | { state: 'ready'; bytes: ArrayBuffer; text: string; sha256: string; name: string }

async function sha256(bytes: ArrayBuffer): Promise<string> {
  const digest = await crypto.subtle.digest('SHA-256', bytes)
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, '0')).join('')
}

function verdict(test: TestRecord): string {
  if (test.structure_ok === null) return 'Проверка структуры ещё не выполнена.'
  if (!test.structure_ok) return 'Структура отклонена до сверки моделью.'
  if (test.review_ok === null) return 'Структура принята. Сверки моделью не было.'
  return test.review_ok ? 'Структура принята, сверка с критерием положительная.' : 'Структура принята, сверка отклонила тест.'
}

function value(item: TestObservation['expected']): string {
  if (item === null) return 'нет'
  if (Array.isArray(item)) return item.join(', ')
  return typeof item === 'boolean' ? (item ? 'да' : 'нет') : `«${item}»`
}

function useTestFile(test: TestRecord): Loaded {
  const [loaded, setLoaded] = useState<Loaded>({ state: 'loading' })
  useEffect(() => {
    let active = true
    getTestFile(test.id)
      .then(async ({ bytes, name }) => {
        const text = new TextDecoder('utf-8', { fatal: true }).decode(bytes)
        const digest = await sha256(bytes)
        if (active) setLoaded({ state: 'ready', bytes, text, sha256: digest, name: name ?? test.path.split('/').at(-1)! })
      })
      .catch((error: unknown) => {
        const failure = asApiError(error)
        if (active) setLoaded({ state: 'error', message: FILE_ERROR[failure.code] ?? failure.message })
      })
    return () => {
      active = false
    }
  }, [test.id, test.path])
  return loaded
}

function Code({ test }: { test: TestRecord }) {
  const loaded = useTestFile(test)
  const [saved, setSaved] = useState('')
  if (loaded.state === 'loading') return <p role="status" className="text-sm">Загрузка кода теста…</p>
  if (loaded.state === 'error') return <p role="alert" className="text-sm">{loaded.message}</p>
  const matches = loaded.sha256 === test.file_sha256
  const save = () => {
    const url = URL.createObjectURL(new Blob([loaded.bytes], { type: 'text/plain;charset=utf-8' }))
    const link = document.createElement('a')
    link.href = url
    link.download = loaded.name
    document.body.append(link)
    link.click()
    link.remove()
    setTimeout(() => URL.revokeObjectURL(url), 10_000)
    setSaved(`Файл ${loaded.name} сохранён, ${loaded.bytes.byteLength} байт.`)
  }
  const lines = loaded.text.replace(/\n$/, '').split('\n')
  return (
    <div className="grid gap-2">
      <p className="text-sm" role={matches ? undefined : 'alert'}>
        {matches
          ? `SHA-256 полученных байтов совпадает с записью: ${loaded.sha256}.`
          : `SHA-256 полученных байтов ${loaded.sha256} не совпадает с записью ${test.file_sha256}. Файл не используйте.`}
      </p>
      <figure className="grid gap-1">
        <figcaption className="text-sm font-medium">Код теста {test.path}, только текст</figcaption>
        <pre className="max-h-[32rem] overflow-auto rounded-md border bg-muted p-3 text-xs" tabIndex={0}>
          <code>
            {lines.map((line, index) => (
              <span key={index} className="block whitespace-pre-wrap">
                <span aria-hidden="true" className="mr-3 inline-block w-6 select-none text-right text-muted-foreground">
                  {index + 1}
                </span>
                {line}
              </span>
            ))}
          </code>
        </pre>
      </figure>
      <div className="flex flex-wrap items-center gap-2">
        <Button variant="outline" onClick={save} disabled={!matches}>
          Скачать файл теста
        </Button>
        <span role="status" className="text-sm">
          {saved}
        </span>
      </div>
    </div>
  )
}

function Details({ test, plan }: { test: TestRecord; plan: Plan | undefined }) {
  const criteria = new Map((plan?.criteria ?? []).map((item) => [item.id, item]))
  return (
    <div className="grid gap-3 text-sm">
      <dl className="grid gap-1">
        <div>
          <dt className="inline font-medium">Состояние: </dt>
          <dd className="inline">{TEST_STATUS[test.status] ?? test.status}</dd>
        </div>
        <div>
          <dt className="inline font-medium">Файл: </dt>
          <dd className="inline font-mono break-all">
            {test.path}, SHA-256 {test.file_sha256}
          </dd>
        </div>
        <div>
          <dt className="inline font-medium">Версия критерия: </dt>
          <dd className="inline">план версии {test.plan_version}</dd>
        </div>
        <div>
          <dt className="inline font-medium">Результат проверки: </dt>
          <dd className="inline">
            {verdict(test)}
            {test.checked_at ? ` ${formatTime(test.checked_at)}.` : ''}
          </dd>
        </div>
      </dl>
      {test.review_reason && (
        <div>
          <h4 className="font-medium">Объяснение</h4>
          <p className="whitespace-pre-wrap">{test.review_reason}</p>
        </div>
      )}
      <table className="data-table w-full text-left">
        <caption className="text-left font-medium">Утверждения и критерии</caption>
        <thead>
          <tr>
            <th scope="col">Шаг</th>
            <th scope="col">Утверждение</th>
            <th scope="col">Критерий</th>
          </tr>
        </thead>
        <tbody>
          {test.assertions.map((item) => (
            <tr key={item.assertion_id} className="border-t align-top">
              <td data-label="Шаг">{item.step}</td>
              <td data-label="Утверждение">
                <span className="font-mono">{item.assertion_id}</span>: {item.condition}
              </td>
              <td data-label="Критерий">
                <span className="font-mono">{item.criterion_id}</span>
                {criteria.get(item.criterion_id) ? `: ${criteria.get(item.criterion_id)!.requirement}` : ''}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {test.observations.length > 0 && (
        <div>
          <h4 className="font-medium">Расхождения при исследовании</h4>
          <p className="text-muted-foreground">Ожидание теста взято из плана и не заменено наблюдением.</p>
          <ul className="list-disc pl-5">
            {test.observations.map((item) => (
              <li key={item.assertion_id}>
                Шаг {item.step} ({item.assertion_id}): ожидалось {value(item.expected)}, наблюдалось {value(item.observed)}
                {item.truncated ? ', значение показано не полностью' : ''}.
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  )
}

export function TestSection({ tests, plans, currentId }: { tests: TestRecord[]; plans: Plan[]; currentId: string | null }) {
  const current = tests.find((item) => item.id === currentId) ?? tests.at(-1) ?? null
  const earlier = tests.filter((item) => item !== current).reverse()
  return (
    <Section id="task-test-title" title="Тест">
      {current === null ? (
        <Muted>Файл теста ещё не создан.</Muted>
      ) : (
        <div className="grid gap-4">
          <h3 className="font-medium">
            {current.id === currentId ? 'Текущий тест' : 'Последний тест'} {current.id}, создан {formatTime(current.created_at)}
          </h3>
          <Details test={current} plan={plans.find((plan) => plan.version === current.plan_version)} />
          <Code key={current.id} test={current} />
          {earlier.length > 0 && (
            <div className="grid gap-1 text-sm">
              <h4 className="font-medium">Прежние файлы</h4>
              <ul className="list-disc pl-5">
                {earlier.map((item) => (
                  <li key={item.id}>
                    {item.id}, {TEST_STATUS[item.status] ?? item.status}, SHA-256{' '}
                    <span className="font-mono">{item.file_sha256.slice(0, 12)}</span>, {formatTime(item.created_at)}
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      )}
    </Section>
  )
}
