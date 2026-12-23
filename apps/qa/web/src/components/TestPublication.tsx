import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { ApiRequestError, confirmPublication, retryPublication } from '@/api/client'
import type { ConfirmPublication, Participant, Preview, Publication, RetryPublication, Run, Task, TestRecord } from '@/api/types'
import { Icon } from '@/components/Icon'
import { CopyLine, Dialog } from '@/components/Workspace'
import { runPath } from '@/lib/history'
import { formatTime, shortSha } from '@/lib/labels'
import { isAuthor } from '@/lib/permissions'
import { saveKey, type PublicationKey } from '@/lib/publication-key'
import { keepsKey, useAction } from '@/lib/use-action'
import { matchesPublication, samePreview, usePublication } from '@/lib/use-publication'

interface Props {
  run: Run
  task: Task
  test: TestRecord
  me: Participant
  writable: boolean
}

const PR = { draft: 'Черновик', open: 'Открыт', closed: 'Закрыт', merged: 'Слит' }
const CI = { pending: 'Ожидается', passed: 'Пройдено', failed: 'Не пройдено' }
const STATUS = {
  requested: 'Запрос принят. Публикация ждёт отправки или уже выполняется.',
  unknown: 'Ответ GitHub не получен. Исполнитель ищет ветку и PR. До окончания сверки повтор недоступен.',
  opened: 'PR найден в GitHub.',
  cancelled: 'Публикация отменена.',
  failed: 'Публикация не выполнена.',
}
const REASON: Record<string, string> = {
  github_rejected: 'GitHub отклонил запрос. PR в этой попытке не создан. Если отказ повторится, обратитесь к владельцу.',
  not_created: 'После потери ответа сверка подтвердила, что PR не создан.',
  branch_conflict: 'У ветки публикации другой коммит или PR. Перед повтором попросите владельца репозитория устранить конфликт. QA Studio не перезаписывает ветку.',
  diff_changed: 'Изменилась база или diff. Проверьте новое изменение перед подтверждением.',
  already_exists: 'Такой файл уже есть в репозитории тестов или в PR.',
  check_failed: 'При сверке файла, коммита, diff и публичных текстов обнаружено несовпадение. Повтор недоступен.',
  access_suspended: 'Доступ автора приостановлен. Файл не отправлен.',
  access_revoked: 'Доступ автора отозван. Файл не отправлен.',
}
const PROBLEM: Record<string, string> = {
  preview_pending: 'Изменение ещё не готово. Данные обновятся автоматически.',
  file_withheld: 'Проверка безопасности запретила публикацию файла или публичных текстов.',
  decision_not_allowed: 'Публикация для этого запуска недоступна.',
  forbidden_not_owner: 'Подтвердить публикацию может только автор задачи.',
  forbidden_origin: 'Доступ к публикации с этого адреса запрещён.',
  outcome_unknown: 'Результат отправки ещё не установлен. Дождитесь сверки с GitHub.',
  idempotency_conflict: 'Ключ запроса уже использован с другими данными. Обновите отчёт и проверьте состояние публикации.',
  validation_error: 'Не удалось проверить параметры публикации. Обновите отчёт.',
  internal_error: 'Сервер не смог обработать запрос. Обновите данные публикации.',
  not_found: 'Данных для публикации нет.',
  access_unavailable: 'Не удалось проверить доступ. Дождитесь восстановления связи.',
}

function GitHubLink({ url, existing }: { url: string; existing?: Preview }) {
  const path = /^https:\/\/github\.com\/[A-Za-z0-9][A-Za-z0-9_.-]*\/vibe-chat-e2e\/(.+)$/.exec(url)?.[1]
  const base = `blob/${existing?.base_sha}/`
  const file = existing && path?.startsWith(base) ? path.slice(base.length) : undefined
  const validFile = file && /^tests\/(?:[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*\/)*[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*\.ts$/.test(file)
  if (!path || url.includes('..') || (!validFile && !/^pull\/[1-9][0-9]*$/.test(path))) {
    return <p>Адрес GitHub не прошёл проверку.</p>
  }
  return (
    <>
      {existing && (file
        ? <p>Этот файл уже есть в репозитории тестов. Путь в базе <code>{shortSha(existing.base_sha)}</code> — <code>{file}</code>.</p>
        : <p>Для этого файла уже есть PR.</p>)}
      <a className="textlink" href={url} rel="noopener noreferrer" target="_blank">
        <Icon name={file ? 'file' : 'branch'} />Открыть {file ? 'файл' : `PR №${path.slice(5)}`} в GitHub
      </a>
    </>
  )
}

function PublicationStatus({ item }: { item: Publication }) {
  return (
    <div className="grid gap-2">
      <p>{STATUS[item.status]} {item.reason && (Object.hasOwn(REASON, item.reason) ? REASON[item.reason] : 'Причина не определена. Повтор недоступен.')}</p>
      {item.reason === 'branch_conflict' && <p>Ветка в GitHub — <code>{item.branch}</code></p>}
      {item.status === 'opened' && (
        <div className="flex flex-wrap items-center gap-2">
          {item.pr_url && <GitHubLink url={item.pr_url} />}
          <span className="signal neutral">PR · {item.pr_status ? PR[item.pr_status] : 'Нет данных'}</span>
          <span className={`signal ${item.ci_status === 'failed' ? 'bad' : item.ci_status === 'passed' ? 'good' : 'neutral'}`}>
            CI · {item.ci_status ? CI[item.ci_status] : 'Нет данных'}
          </span>
        </div>
      )}
      <p className="muted">Автор подтверждения — {item.initiator.display_name} · {formatTime(item.created_at)} · База <code>{shortSha(item.preview.base_sha)}</code></p>
    </div>
  )
}

function Change({ preview, run }: { preview: Preview; run: Run }) {
  return (
    <>
      <CopyLine label="Файл теста" value={preview.path} />
      <CopyLine label="SHA тестов при запуске" value={run.test_sha} />
      <CopyLine label="SHA-256 проверенного файла" value={preview.file_sha256} />
      <CopyLine label="Базовый SHA репозитория тестов" value={preview.base_sha} />
      {preview.diff && (
        <>
          <CopyLine label="Полный diff" value={preview.diff} />
          <CopyLine label="SHA-256 diff" value={preview.diff_sha256} />
          <h3>Публичные данные в GitHub</h3>
          <CopyLine label="SHA коммита" value={preview.commit_sha} />
          <CopyLine label="Сообщение коммита" value={preview.commit_message} />
          <CopyLine label="Заголовок PR" value={preview.pr_title} />
          <CopyLine label="Описание PR" value={preview.pr_body} />
        </>
      )}
    </>
  )
}

type Request = (ConfirmPublication | (RetryPublication & { publicationId: string })) & { key: PublicationKey; recovered?: string }

export function TestPublication({ task, run, me, test, writable }: Props) {
  const { state, refresh, checking } = usePublication(run, task, test, me)
  const { preview, publication, operation, error, otherRun, key, recovered } = state ?? {}
  const [review, setReview] = useState<{ preview: Preview; version: number; retry?: string }>()
  const [denied, setDenied] = useState<string>()
  const status = useRef<HTMLDivElement>(null)
  const action = useAction<Request, Publication>(`publish:${me.id}:${me.expires_at}:${task.id}:${run.id}`, async ({ key, recovered, ...body }) => {
    if (recovered) body.idempotency_key = recovered
    saveKey(key, body.idempotency_key)
    try {
      const result = 'publicationId' in body
        ? await retryPublication(body.publicationId, { expected_version: body.expected_version, idempotency_key: body.idempotency_key })
        : await confirmPublication(run.id, body)
      if (!preview || !matchesPublication(result, run, task, test) || !samePreview(result.preview, preview)
          || ('publicationId' in body && result.id !== body.publicationId)) throw new Error()
      saveKey(key)
      return result
    } catch (failure) {
      if (failure instanceof ApiRequestError && !keepsKey(failure)) {
        saveKey(key)
        if (failure.code === 'decision_not_allowed' || failure.code === 'outcome_unknown') setDenied(key.context)
      }
      throw failure
    }
  }, (result) => refresh(result.id), refresh)
  const { notice, pending, sending } = action
  const refused = notice?.kind === 'error' ? notice.error : undefined
  const unavailable = !!key && key.context === denied
  const blocked = unavailable || refused?.status === 403 || refused?.code === 'idempotency_conflict'
  const retry = operation === 'retry' ? publication : undefined
  const confirmed = publication && preview && (!preview.diff || samePreview(publication.preview, preview)) ? publication.preview : undefined
  const samePR = publication?.status === 'opened' && !!preview?.existing_url && preview.existing_url === publication.pr_url
  const withheld = refused?.code === 'file_withheld' || refused?.code === 'forbidden_origin'
  const author = isAuthor(task, me)
  const allowed = author && writable && !blocked && !otherRun && !!operation
  const version = retry?.version ?? run.version
  const changed = review && preview?.diff && (!samePreview(review.preview, preview) ||
    (allowed && (review.retry || !retry) && (review.version !== version || review.retry !== retry?.id)))
  const original = pending && pending.key.context === key?.context
  const resolved = pending && publication && ('publicationId' in pending
    ? publication.id === pending.publicationId && publication.version > pending.expected_version
    : publication.reason !== 'diff_changed' && publication.preview.base_sha === pending.base_sha
      && publication.preview.file_sha256 === pending.file_sha256 && publication.preview.diff_sha256 === pending.diff_sha256)
  useEffect(() => {
    if ((resolved && notice?.kind === 'lost') ||
        (refused?.code === 'outcome_unknown' && key && !unavailable)) action.dismiss()
  }, [resolved, notice, action, key, unavailable, refused])
  const needsReview = !blocked && operation &&
    (changed || (allowed && (notice?.kind === 'conflict' || (pending && !resolved && !original && !sending))))
  const lost = (original && notice?.kind === 'lost') || (recovered && !pending && !notice && !sending)
  const ready = allowed && !needsReview && !notice && !sending && !lost
  const resume = allowed && lost && !changed
  const open = () => {
    if (preview) setReview({ preview, version, retry: retry?.id })
  }
  const submit = () => {
    if ((!ready && !resume) || checking || !key || !preview?.diff_sha256) return
    if (pending) return action.retry()
    if (retry) action.submit({ publicationId: retry.id, expected_version: retry.version, key, recovered })
    else action.submit({
      key, recovered,
      expected_version: run.version,
      base_sha: preview.base_sha,
      file_sha256: preview.file_sha256,
      diff_sha256: preview.diff_sha256,
    })
  }

  useLayoutEffect(() => {
    const node = status.current
    const dialog = node?.closest('dialog')
    if (node && dialog?.open && (!dialog.contains(document.activeElement) || document.activeElement === dialog)) {
      node.focus({ preventScroll: true })
      node.scrollIntoView?.({ block: 'start' })
    }
  })

  const summary = (
    <div className="grid gap-2">
      {publication && <PublicationStatus item={publication} />}
      {sending && <p>Отправляем запрос в QA Studio…</p>}
      {!state && <p>Получаем данные публикации…</p>}
      {error && <p>{PROBLEM[error.code] ?? error.message}</p>}
      {unavailable && !refused && <p role="alert">Сервер запретил публикацию. Уточните у владельца доступ к отправке и наличие другой публикации этого файла.</p>}
      {refused && refused.code !== error?.code && <p role="alert">{PROBLEM[refused.code] ?? refused.message}</p>}
      {preview?.existing_url && !samePR && !withheld && (
        <>
          <GitHubLink url={preview.existing_url} existing={preview} />
          <p>Новый PR не нужен.</p>
        </>
      )}
      {otherRun && preview?.diff && <p>У этого файла уже есть публикация <a className="inline-action" href={runPath({ ...run, id: otherRun })}>в другом запуске</a>.</p>}
      {preview && operation && (
        <>
          <p>{test.scenario_id} · План версии {run.plan_version} · База тестов <code>{shortSha(preview.base_sha)}</code></p>
          {!author && <p>Подтвердить публикацию может только автор задачи — {task.author.display_name}.</p>}
          {!writable && <p>Доступен только просмотр. Дождитесь обновления отчёта и восстановления связи.</p>}
          {lost && <p>QA Studio не подтвердила приём запроса. Действие могло быть принято. Повтор того же запроса не создаст вторую публикацию.</p>}
          {needsReview && <p>Данные изменились. Проверьте актуальные версии и diff перед новым решением.</p>}
        </>
      )}
    </div>
  )
  return (
    <section className="panel pad grid gap-2 max-[55rem]:row-start-4" aria-label="Публикация теста">
      <div className="sectionhead">
        <h2>Публикация теста</h2>
        <span className="summary">GitHub · vibe-chat-e2e</span>
      </div>
      <div role="status">{summary}</div>
      <button className="textlink" onClick={preview ? open : () => refresh()}>
        <Icon name={preview ? 'branch' : 'retry'} />
        {!preview ? 'Обновить данные публикации' : withheld ? 'Причина отказа'
          : preview.existing_url ? 'Сверить версию файла' : 'Посмотреть изменение'}
      </button>
      <Dialog title="Публикация теста" wide open={!!review} onClose={() => setReview(undefined)}>
        {review && (
          <>
            <div ref={status} tabIndex={-1} role="status" className="scroll-mt-24">{summary}</div>
            {error && <button className="textlink" onClick={() => refresh()}>Обновить данные публикации</button>}
            {needsReview && preview && !blocked && !sending && (
              <>
                {review.preview.base_sha !== preview.base_sha && (
                  <>
                    <CopyLine label="Прежний базовый SHA" value={review.preview.base_sha} />
                    <CopyLine label="Текущий базовый SHA" value={preview.base_sha} />
                  </>
                )}
                <button className="btn" onClick={() => {
                  if (!original) action.dismiss()
                  open()
                }}>Сверить новое изменение</button>
              </>
            )}
            {preview && !needsReview && !withheld && (
              <>
                {resume && (
                  <button className="btn solid" aria-disabled={checking || undefined} onClick={submit}>
                    Повторить тот же запрос в QA Studio
                  </button>
                )}
                {ready && <p className="note">После подтверждения QA Studio отправит файл в публичный репозиторий тестов и запросит черновик PR со ссылкой на отчёт. Слияние и добавление в регресс выполняет владелец. Результат запуска сохранится.</p>}
                {confirmed && (
                  <>
                    {confirmed.base_sha !== preview.base_sha && <CopyLine label="Текущий базовый SHA" value={preview.base_sha} />}
                    <h3>Подтверждённое изменение</h3>
                  </>
                )}
                {publication && !confirmed && (
                  <>
                    <details className="fold">
                      <summary>Подтверждённое изменение · {shortSha(publication.preview.base_sha)}</summary>
                      <Change preview={publication.preview} run={run} />
                    </details>
                    <h3>Текущее изменение без подтверждения</h3>
                  </>
                )}
                <Change preview={confirmed ?? preview} run={run} />
                {ready && (
                  <button className="btn solid" aria-disabled={checking || undefined} onClick={submit}>
                    {retry ? 'Повторить публикацию без изменений' : 'Подтвердить и открыть черновик PR'}
                  </button>
                )}
              </>
            )}
          </>
        )}
      </Dialog>
    </section>
  )
}
