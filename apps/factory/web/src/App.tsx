import { useCallback, useEffect, useLayoutEffect, useReducer, useRef, useState } from 'react'
import {
  ApiRequestError,
  STALE_MESSAGE,
  asApiError,
  getMergeQueue,
  getSlots,
  getReleaseQueue,
  getTask,
  isStale,
  isUnauthorized,
  listReleases,
  listTasks,
  logout,
  me,
  type Run,
} from '@/api/client'
import {
  RELEASE_DECISIONS,
  type Participant,
  type ReleaseCandidate,
  type Task,
  type TaskEvent,
} from '@/api/types'
import { AccessCard, AccessGate, CHECK_AGAIN } from '@/components/factory/AccessGate'
import { Brand, Icon } from '@/components/factory/Icon'
import { ProdReleases } from '@/components/factory/ProdReleases'
import { ReleaseQueue } from '@/components/factory/ReleaseQueue'
import { TaskCard } from '@/components/factory/TaskCard'
import { TaskForm } from '@/components/factory/TaskForm'
import { TaskStack } from '@/components/factory/TaskStack'
import { ThemeToggle } from '@/components/factory/ThemeToggle'
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from '@/components/ui/alert-dialog'
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogTitle,
  DialogTrigger,
} from '@/components/ui/dialog'
import { Button } from '@/components/ui/button'
import { AboutDialog } from '@/components/factory/AboutDialog'
import { connectFactoryEvents, type FactoryEvents, type StreamState } from '@/lib/events'
import { formatDateTime, unverifiedProd } from '@/lib/labels'
import {
  STAGE_POLL_MS,
  initialFactoryState,
  factoryReducer,
  focusSection,
  stageOpen,
  taskOnProd,
  taskUrl,
} from '@/lib/factory-state'
import { nextPulse, type TaskPulse } from '@/lib/pipeline'
import { clearAwaitedDecisions } from '@/lib/use-decision'
import { useProdReleases } from '@/lib/use-prod-releases'

const COALESCE_MS = 300
const SESSION_EXPIRED = 'Сеанс завершён. Войдите снова по логину и паролю.'

const STREAM_LABELS: Record<StreamState, string> = {
  connecting: 'Подключение',
  open: 'На связи',
  reconnecting: 'Связь потеряна',
}

const RELEASE_EVENTS = new Set<TaskEvent['type']>([
  'release_candidate',
  'deploy_status',
  'rollback_status',
  'release_blocked',
  'release_unblocked',
  'external_publish',
  'prod_status',
])

const MERGE_EVENTS = new Set<TaskEvent['type']>([
  'pr_merged',
  'checks_status',
  'owner_review',
  'release_blocked',
  'release_unblocked',
])

function touchesMergeQueue(event: TaskEvent): boolean {
  return MERGE_EVENTS.has(event.type) || (event.type === 'role_finished' && event.payload.step === 'merge_queue')
}

function touchesReleases(event: TaskEvent): boolean {
  if (RELEASE_EVENTS.has(event.type)) return true
  if ('release_id' in event.payload || 'revert_of' in event.payload) return true
  return (
    event.type === 'decision_recorded' &&
    (RELEASE_DECISIONS as readonly unknown[]).includes(event.payload.decision)
  )
}

function App() {
  const [participant, setParticipant] = useState<Participant | null>(null)
  const [checking, setChecking] = useState(true)
  const [verifying, setVerifying] = useState(false)
  const verification = useRef<Promise<boolean> | null>(null)
  const [gateNotice, setGateNotice] = useState<string | null>(null)
  const [sessionError, setSessionError] = useState<string | null>(null)
  const [state, dispatch] = useReducer(factoryReducer, initialFactoryState)
  const [leaving, setLeaving] = useState(false)
  const [logoutError, setLogoutError] = useState<string | null>(null)
  const [hash, setHash] = useState(window.location.hash)
  const origin = useRef<HTMLElement | null>(null)
  const focusAfterLogin = useRef(false)
  const lastTask = useRef<string | undefined>(undefined)
  const queueOrigin = useRef<{ hash: string; link: string } | null>(null)
  const [pulses, setPulses] = useState<Record<string, TaskPulse>>({})
  const generation = useRef(0)
  const timers = useRef(new Map<string, ReturnType<typeof setTimeout>>())
  const queueSeq = useRef(0)
  const mergeSeq = useRef(0)
  const slotsSeq = useRef(0)
  const stream = useRef<FactoryEvents | null>(null)
  const logoutButton = useRef<HTMLButtonElement>(null)
  const { reading: prod, read: readProd, reset: resetProd } = useProdReleases()

  useEffect(() => {
    if (logoutError) logoutButton.current?.focus({ focusVisible: true })
  }, [logoutError])

  const detail = hash.startsWith('#/tasks/')
  const spec = detail && hash.endsWith('/spec')
  const taskPath = spec ? hash.slice(0, -'/spec'.length) : hash
  const task = detail ? state.tasks.find((item) => taskUrl(item.id) === taskPath) : undefined
  const loaded = state.updatedAt !== null

  useEffect(() => {
    const navigate = () => setHash(window.location.hash)
    window.addEventListener('hashchange', navigate)
    return () => window.removeEventListener('hashchange', navigate)
  }, [])

  useLayoutEffect(() => {
    if (!loaded) return
    const afterLogin = focusAfterLogin.current
    focusAfterLogin.current = false
    if (detail) {
      lastTask.current = task?.id
      origin.current ??= document.getElementById('overview-heading')
      const fromQueue = queueOrigin.current?.hash === hash && document.getElementById(queueOrigin.current.link)
      queueOrigin.current = null
      if (fromQueue) {
        document.getElementById('root')?.scrollIntoView?.()
        fromQueue.focus({ focusVisible: true })
        return
      }
      if (spec && task?.id) {
        focusSection('task-tabs-heading')
        return
      }
      document.getElementById('task-heading')?.focus({ preventScroll: true })
      document.getElementById('root')?.scrollIntoView?.()
    } else if (hash === '#releases' || hash === '#prod') {
      const section = hash.slice(1)
      if (origin.current && document.getElementById(section)?.contains(origin.current)) {
        origin.current.focus({ focusVisible: true })
      } else {
        focusSection(`${section}-heading`)
      }
    } else if (afterLogin) {
      focusSection('overview-heading', false)
    } else if (origin.current) {
      const target = origin.current.isConnected ? origin.current : document.getElementById(`task-link-${lastTask.current}`)
      if (target) target.focus({ focusVisible: true })
      else focusSection('overview-heading')
      origin.current = null
    }
  }, [detail, hash, loaded, spec, task?.id])

  useEffect(() => {
    if (!checking) return
    let active = true
    me().then(
      (current) => {
        if (!active) return
        setSessionError(null)
        setParticipant(current)
      },
      (error: unknown) => {
        if (active) setSessionError(isUnauthorized(error) ? null : asApiError(error).message)
      },
    ).finally(() => {
      if (active) setChecking(false)
    })
    return () => {
      active = false
    }
  }, [checking])

  const endSession = useCallback((notice: string | null) => {
    generation.current += 1
    stream.current?.stop()
    verification.current = null
    setVerifying(false)
    for (const timer of timers.current.values()) clearTimeout(timer)
    timers.current.clear()
    clearAwaitedDecisions()
    resetProd()
    dispatch({ type: 'reset' })
    setPulses({})
    origin.current = null
    lastTask.current = undefined
    queueOrigin.current = null
    if (window.location.hash) {
      window.location.replace('#/')
      setHash('#/')
    }
    setParticipant(null)
    setSessionError(null)
    setGateNotice(notice)
    setLeaving(false)
    setLogoutError(null)
  }, [resetProd])

  const expire = useCallback(() => endSession(SESSION_EXPIRED), [endSession])

  const run: Run = useCallback(
    async <T,>(operation: () => Promise<T>): Promise<T> => {
      const started = generation.current
      try {
        const result = await operation()
        if (started !== generation.current) throw new ApiRequestError(0, 'stale', STALE_MESSAGE)
        return result
      } catch (error) {
        if (started !== generation.current) throw new ApiRequestError(0, 'stale', STALE_MESSAGE)
        if (isUnauthorized(error)) expire()
        throw error
      }
    },
    [expire],
  )

  const read: Run = useCallback(async <T,>(operation: () => Promise<T>) => {
    try {
      return await run(operation)
    } catch (error) {
      if (error instanceof ApiRequestError && error.code === 'access_unavailable') setSessionError(error.message)
      throw error
    }
  }, [run])

  const verifySession = useCallback(() => {
    if (verification.current) return verification.current
    setVerifying(true)
    const pending = read(me).then((current) => {
      if (verification.current !== pending) return false
      if (
        current.id === participant?.id && current.role === participant.role &&
        current.display_name === participant.display_name && current.expires_at === participant.expires_at
      ) return true
      endSession(null)
      focusAfterLogin.current = current.id !== participant?.id
      setChecking(true)
      return false
    }).finally(() => {
      if (verification.current === pending) {
        verification.current = null
        setVerifying(false)
      }
    })
    verification.current = pending
    return pending
  }, [endSession, participant, read])

  const verifyJournal = useCallback(() => verifySession().catch((error: unknown) => {
    if (!isStale(error) && !isUnauthorized(error)) stream.current?.recover()
  }), [verifySession])

  const load = useCallback(
    <T,>(operation: () => Promise<T>, apply: (value: T) => void): Promise<void> => {
      const started = generation.current
      return read(operation).then((value) => {
        if (started === generation.current) apply(value)
      })
    },
    [read],
  )

  const refresh = useCallback((job: () => Promise<unknown>) => {
    const started = generation.current
    job().then(() => {
      if (started === generation.current) dispatch({ type: 'updated', at: new Date().toISOString() })
    }).catch((error: unknown) => {
      if (!isStale(error) && !isUnauthorized(error)) stream.current?.recover()
    })
  }, [])

  const loadTask = useCallback(
    (id: string) => load(() => getTask(id), (task) => dispatch({ type: 'tasks', tasks: [task] })),
    [load],
  )

  const loadReleases = useCallback(() => {
    queueSeq.current += 1
    const seq = queueSeq.current
    return Promise.all([
      load(listReleases, (releases) => dispatch({ type: 'releases', releases })),
      load(getReleaseQueue, (queue) => dispatch({ type: 'queue', queue, seq })),
    ])
  }, [load])

  const loadProd = useCallback(() => readProd(load), [readProd, load])

  const loadMergeQueue = useCallback(() => {
    mergeSeq.current += 1
    const seq = mergeSeq.current
    return load(getMergeQueue, (mergeQueue) => dispatch({ type: 'merge_queue', seq, mergeQueue }))
  }, [load])

  const loadSlots = useCallback(() => {
    slotsSeq.current += 1
    const seq = slotsSeq.current
    return load(getSlots, (slots) => dispatch({ type: 'slots', seq, slots }))
  }, [load])

  const resync = useCallback(
    async () => {
      const started = generation.current
      void loadProd()
      await Promise.all([
        load(listTasks, (tasks) => dispatch({ type: 'tasks', tasks })),
        loadReleases(),
        loadMergeQueue(),
        loadSlots(),
      ])
      if (started === generation.current) dispatch({ type: 'updated', at: new Date().toISOString() })
    },
    [load, loadReleases, loadProd, loadMergeQueue, loadSlots],
  )

  const schedule = useCallback(
    (key: string, job: () => Promise<unknown>) => {
      if (timers.current.has(key)) return
      timers.current.set(
        key,
        setTimeout(() => {
          timers.current.delete(key)
          refresh(job)
        }, COALESCE_MS),
      )
    },
    [refresh],
  )

  const onEvent = useCallback(
    (event: TaskEvent) => {
      setPulses((current) => {
        const previous = current[event.task_id]
        const next = nextPulse(previous, event)
        return next === previous ? current : { ...current, [event.task_id]: next }
      })
      schedule(`task:${event.task_id}`, () => loadTask(event.task_id))
      if (event.type === 'status_changed') schedule('slots', loadSlots)
      if (touchesReleases(event)) {
        schedule('releases', loadReleases)
        schedule('prod', loadProd)
      }
      if (touchesMergeQueue(event)) schedule('merge_queue', loadMergeQueue)
    },
    [schedule, loadTask, loadSlots, loadReleases, loadProd, loadMergeQueue],
  )

  const stageWatch = state.stream === 'open' && state.releases.some(stageOpen)
  useEffect(() => {
    if (!participant || !stageWatch) return
    const timer = setInterval(() => refresh(loadReleases), STAGE_POLL_MS)
    return () => clearInterval(timer)
  }, [participant, stageWatch, refresh, loadReleases])

  useEffect(() => {
    if (!participant) return
    let first = true
    const events = connectFactoryEvents({
      resync: async () => {
        if (!first && !(await verifySession())) return
        first = false
        await resync()
      },
      onEvent,
      onState: (state) => {
        if (state === 'open') setSessionError(null)
        if (state === 'reconnecting') setPulses({})
        dispatch({ type: 'stream', stream: state })
      },
    })
    stream.current = events
    const pending = timers.current
    return () => {
      events.stop()
      if (stream.current === events) stream.current = null
      for (const timer of pending.values()) clearTimeout(timer)
      pending.clear()
    }
  }, [participant, resync, onEvent, verifySession])

  if (checking) {
    return (
      <main className="flex min-h-svh items-center justify-center p-4">
        <p role="status" className="text-sm text-muted-foreground">
          Проверяем сеанс…
        </p>
      </main>
    )
  }

  if (!participant && sessionError) {
    return (
      <AccessCard title="Сеанс Factory">
        <p id="session-error" role="alert" className="text-sm text-destructive">
          Не удалось проверить сеанс. {sessionError}
        </p>
        <Button type="button" autoFocus aria-describedby="session-error" onClick={() => {
          focusAfterLogin.current = true
          setChecking(true)
        }}>
          {CHECK_AGAIN}
        </Button>
      </AccessCard>
    )
  }

  if (!participant) {
    return (
      <AccessGate
        notice={gateNotice}
        onLogin={(current) => {
          focusAfterLogin.current = true
          setGateNotice(null)
          setParticipant(current)
        }}
      />
    )
  }

  const readOnly = state.stream !== 'open' || verifying
  const reconnecting = state.stream === 'reconnecting'
  const openTask = (id: string) => {
    window.location.hash = taskUrl(id)
  }
  const created = (item: Task) => {
    dispatch({ type: 'tasks', tasks: [item] })
    if (item.status !== 'rejected' && !detail) openTask(item.id)
  }
  const releaseChanged = (release: ReleaseCandidate) => {
    refresh(loadReleases)
    refresh(() => loadTask(release.task_id))
  }
  const leave = async () => {
    if (leaving) return
    setLeaving(true)
    setLogoutError(null)
    try {
      await run(logout)
    } catch (error) {
      if (!isStale(error) && !isUnauthorized(error)) {
        setLogoutError(asApiError(error).message)
        setLeaving(false)
      }
      return
    }
    endSession(null)
  }

  return (
    <div className="min-h-svh">
      <a className="skip" href="#content" onClick={(event) => {
        event.preventDefault()
        document.getElementById('content')?.focus()
      }}>К содержанию</a>
      <header className="masthead">
        <div className="wrap" id="header">
          <Brand />
          <nav aria-label="Приложения">
            <a href="/qa/"><Icon name="qa" />QA Studio</a>
            <a href="#/" aria-current="page"><Icon name="factory" />Factory</a>
          </nav>
          <div className="tools">
            <span role="status" className={`connection ${state.stream}`}>{STREAM_LABELS[state.stream]}</span>
            <ThemeToggle />
            <Dialog>
              <DialogTrigger className="profile" aria-label={`Профиль, ${participant.display_name}`}>
                <span className="avatar">{Array.from(participant.display_name)[0]}</span>
                <span>{participant.display_name}</span>
                <Icon name="down" />
              </DialogTrigger>
              <DialogContent>
                <DialogTitle>Профиль</DialogTitle>
                <DialogDescription>
                  {participant.display_name} ({participant.role === 'admin' ? 'администратор' : 'участник'})
                </DialogDescription>
                <p>Сеанс действует до {formatDateTime(participant.expires_at)}</p>
                <AboutDialog />
                <AlertDialog>
                  <AlertDialogTrigger asChild>
                    <Button ref={logoutButton} type="button" variant="outline" disabled={leaving} aria-describedby={logoutError ? 'logout-error' : undefined}>
                      {leaving ? 'Выходим…' : 'Выйти'}
                    </Button>
                  </AlertDialogTrigger>
                  <AlertDialogContent>
                    <AlertDialogHeader>
                      <AlertDialogTitle>Выйти из панели?</AlertDialogTitle>
                      <AlertDialogDescription>
                        Сеанс Factory и QA Studio в этом браузере завершится. Для повторного входа понадобятся логин и пароль.
                      </AlertDialogDescription>
                    </AlertDialogHeader>
                    <AlertDialogFooter>
                      <AlertDialogCancel>Остаться</AlertDialogCancel>
                      <AlertDialogAction onClick={() => void leave()}>Выйти</AlertDialogAction>
                    </AlertDialogFooter>
                  </AlertDialogContent>
                </AlertDialog>
                {logoutError && <p id="logout-error" role="alert" className="text-sm text-destructive">{logoutError}</p>}
                <DialogClose asChild><Button type="button">Закрыть</Button></DialogClose>
              </DialogContent>
            </Dialog>
          </div>
        </div>
      </header>
      <main id="content" className="wrap" tabIndex={-1}>
        {!loaded && (
          reconnecting
            ? <p className="panel empty" role="alert">Не удалось загрузить данные. {sessionError} Повторяем подключение…</p>
            : <p className="panel empty" role="status">Загружаем задачи и выпуски…</p>
        )}
        {state.updatedAt && (
          <>
            {state.stream === 'connecting' && (
              <p role="status" className="note">Синхронизируем данные. Пока доступен только просмотр.</p>
            )}
            {state.stream === 'open' && verifying && (
              <p role="status" className="note">Проверяем сеанс. Пока доступен только просмотр.</p>
            )}
            {reconnecting && (
              <p role="alert" className="note warn">
                {sessionError} Данные могут устареть. Восстанавливаем соединение автоматически. Пока доступен только просмотр.
              </p>
            )}
            <div
              hidden={detail}
              onClickCapture={(event) => {
                if (event.target instanceof Element && event.currentTarget.contains(event.target)) {
                  origin.current = event.target.closest('a,button')
                  queueOrigin.current = null
                  if (origin.current?.getAttribute('href') === '#releases' && window.location.hash === '#releases') {
                    event.preventDefault()
                    focusSection('releases-heading')
                  }
                }
              }}
            >
              <div className="topline">
                <div>
                  <h1 id="overview-heading" tabIndex={-1}>Задачи и выпуски</h1>
                  <div className="stamp">
                    Обновлено <span aria-hidden="true">·</span>
                    <time dateTime={state.updatedAt}>{formatDateTime(state.updatedAt)}</time>
                  </div>
                </div>
                <TaskForm run={run} onCreated={created} readOnly={readOnly} />
              </div>
              <TaskStack
                tasks={state.tasks}
                slots={state.slots}
                pulses={pulses}
                participant={participant}
                releases={state.releases}
                queue={state.queue}
                mergeQueue={state.mergeQueue}
                updatedAt={state.updatedAt}
                readOnly={readOnly}
                prod={
                  <ProdReleases
                    reading={prod}
                    releases={state.releases}
                    tasks={state.tasks}
                    run={run}
                    onRefresh={() => void loadProd()}
                    readOnly={readOnly}
                  />
                }
              />
              <div id="releases" tabIndex={-1}>
                <ReleaseQueue
                  releases={state.releases}
                  tasks={state.tasks}
                  queue={state.queue}
                  participant={participant}
                  run={run}
                  onRefresh={releaseChanged}
                  onOpenTask={openTask}
                  readOnly={readOnly}
                />
              </div>
            </div>
            {detail && (
              <>
                <div className="breadcrumb"><a href="#/"><Icon name="back" />Все задачи</a></div>
                {task ? (
                  <TaskCard
                    key={hash}
                    task={task}
                    participant={participant}
                    run={run}
                    verifySession={verifyJournal}
                    onRefresh={() => refresh(() => loadTask(task.id))}
                    lastEventId={pulses[task.id]?.eventId ?? 0}
                    releases={state.releases.filter((release) => release.task_id === task.id)}
                    readOnly={readOnly}
                    queue={state.queue}
                    mergeQueue={state.mergeQueue}
                    onOpenQueue={(event) => { queueOrigin.current = { hash, link: event.currentTarget.id } }}
                    onProd={taskOnProd(
                      task,
                      state.releases,
                      prod.state && !unverifiedProd(prod.state, prod.error) ? prod.state.prod_sha : null,
                    )}
                  />
                ) : (
                  <h1 id="task-heading" tabIndex={-1}>Задача не найдена</h1>
                )}
              </>
            )}
          </>
        )}
      </main>
    </div>
  )
}

export default App
