import { emptyReport } from './mock-reports.ts'

type Json = Record<string, any>

export const PLAN_MD = `# Лимит 4500 символов

## Application Overview

Проверяется один критерий: поле «Сообщение» принимает не больше 4500 символов.

Начальное состояние: выполнен вход тестового пользователя, открыт новый диалог.

## Test Scenarios

### 1. Поле сообщения

**Seed:** \`tests/seed-chat.spec.ts\`

#### 1.1. Нельзя ввести больше 4500 символов

**File:** \`tests/message-limit.spec.ts\`

**Steps:**
  1. Заполнить поле «Сообщение» 4501 символом «a», не нажимая «Отправить».
    - expect: В поле не больше 4500 символов.
    - expect: Счётчик показывает «4500 / 4500».
  2. Удалить один символ.
    - expect: Счётчик показывает «4499 / 4500».
`

const DIFF = `--- a/tests/message-limit.generated.users.ts
+++ b/tests/message-limit.generated.users.ts
@@ -5,6 +5,6 @@
 test('поле принимает не больше 4500 символов', async ({ page }) => {
   await page.goto('/')
-  const field = page.getByLabel('Текст сообщения')
+  const field = page.getByRole('textbox', { name: 'Сообщение' })
   await field.fill('a'.repeat(4501))
   await expect(field).toHaveValue('a'.repeat(4500))
 })
`

const REJECTED_DIFF = `--- a/tests/message-limit.generated.users.ts
+++ b/tests/message-limit.generated.users.ts
@@ -8,4 +8,3 @@
   await field.fill('a'.repeat(4501))
-  await expect(field).toHaveValue('a'.repeat(4500))
 })
`

export function agentRun(taskId: string, kind: string, extra: Json = {}): Json {
  return {
    id: `agr_${kind}_${taskId}`,
    task_id: taskId,
    plan_version: 1,
    run_id: null,
    kind,
    provider: 'anthropic',
    model: 'claude-sonnet-5-6',
    fallback_of: null,
    status: 'finished',
    outcome: 'done',
    reason: null,
    created_at: '2026-12-24T08:00:00Z',
    started_at: '2026-12-24T08:00:05Z',
    finished_at: '2026-12-24T08:03:17Z',
    turns: 14,
    cost_usd: 0.3142,
    plan_md: kind === 'planner' ? PLAN_MD : null,
    test_id: null,
    diff: null,
    summary: null,
    next_run_id: null,
    ...extra,
  }
}

const unfinished = { outcome: null, finished_at: null, turns: null, cost_usd: null, plan_md: null }
const providerError = { outcome: 'provider_error', reason: 'Провайдер отклонил запрос: перегрузка.', plan_md: null, cost_usd: 0.02 }

export function sampleAgents(examples: Json) {
  const now = Date.now()
  const at = (seconds: number) => new Date(now + seconds * 1000).toISOString().replace(/\.\d+Z$/, 'Z')
  const tasks: Json[] = []
  const plans: Json[] = []
  const runs: Json[] = []
  const agents: Json[] = []
  const tests: Json[] = []
  const reports = new Map<string, Json>()

  const add = (name: string, text: string, state: Json, steps: (id: string) => Json[]) => {
    const id = `tsk_${name}`
    const source = examples.Task[3]
    const target = { ...source.target, environment: 'prod' }
    tasks.push({ ...structuredClone(source), id, text, target, plan_version: 1, test_id: null, created_at: at(-600), updated_at: at(-60), ...state })
    plans.push({
      ...structuredClone(examples.Plan[0]), task_id: id, target, status: 'approved',
      approved_by: source.author, approved_at: at(-500),
    })
    agents.push(...steps(id))
    return { id, target }
  }

  add('wait', 'Ожидание агента', { step: 'research' }, (id) => [
    agentRun(id, 'planner', { ...unfinished, status: 'waiting', started_at: null }),
  ])
  add('planner', 'Работа planner', { step: 'research' }, (id) => [
    agentRun(id, 'planner', { ...unfinished, status: 'running', started_at: at(-75) }),
  ])
  add('generator', 'Работа generator и готовый план теста', { step: 'generate' }, (id) => [
    agentRun(id, 'planner'),
    agentRun(id, 'generator', { ...unfinished, status: 'running', started_at: at(-20), cost_usd: 0.0871 }),
  ])
  add('failed', 'Отказ шага', { status: 'failed', step: 'generate', reason: 'agent_timeout' }, (id) => [
    agentRun(id, 'planner'),
    agentRun(id, 'generator', { outcome: 'timeout', reason: 'Агент не завершил файл теста за 15 минут.', finished_at: '2026-12-24T08:15:05Z', cost_usd: 1.2 }),
  ])
  add('fallback', 'Резервный агент', { step: 'research' }, (id) => [
    agentRun(id, 'planner', providerError),
    agentRun(id, 'planner', {
      ...unfinished, id: `agr_fallback_${id}`, fallback_of: `agr_planner_${id}`, provider: 'openai', model: 'gpt-6.2-sol',
      status: 'running', started_at: at(-40),
    }),
  ])

  const addHeal = (name: string, text: string, heal: (id: string) => Json) => {
    const runId = `run_${name}`
    const testId = `tst_${name}`
    const extra = heal(`run_${name}_fixed`)
    const { id, target } = add(name, text, { status: 'ready', step: null, first_run_id: runId, test_id: extra.test_id ?? testId }, (task) => [
      agentRun(task, 'planner'),
      agentRun(task, 'generator', { test_id: testId }),
    ])
    const run = { ...structuredClone(examples.Run[1]), id: runId, task_id: id, test_id: testId, target, created_at: at(-400), started_at: at(-390), finished_at: at(-360) }
    runs.push(run)
    const failed = structuredClone(examples['Attempt[]'][0][0])
    const attempt = {
      ...failed, id: `att_${name}`, run_id: runId, scenario_id: id, category: 'test', assertion_id: null, expected: null, actual: null,
      reasons: ['Элемент «Текст сообщения» не найден за 10 секунд.'],
    }
    const healer = agentRun(id, 'healer', { run_id: runId, cost_usd: 0.1204, ...extra })
    agents.push(healer)
    reports.set(runId, {
      ...emptyReport(runId),
      attempts: [attempt],
      results: [{ scenario_id: id, result: 'failed', category: 'test', flaky: false, reasons: attempt.reasons }],
      heal: healer,
    })
    const test = {
      ...structuredClone(examples.Test[0]), id: testId, task_id: id, scenario_id: id, path: `tests/${id}.generated.users.ts`,
      assertions: [], observations: [], structure_ok: true, review_ok: null, review_reason: 'agent_check',
    }
    tests.push(test)
    if (healer.next_run_id) {
      tests.push({ ...test, id: healer.test_id })
      runs.push({ ...run, id: healer.next_run_id, test_id: healer.test_id, source_run_id: runId, conclusion: 'pass', reasons: [], created_at: at(-120), started_at: at(-110), finished_at: at(-90) })
      reports.set(healer.next_run_id, {
        ...emptyReport(healer.next_run_id),
        attempts: [{ ...attempt, id: `att_${name}_fixed`, run_id: healer.next_run_id, result: 'passed', category: null, reasons: [] }],
        results: [{ scenario_id: id, result: 'passed', category: null, flaky: false, reasons: [] }],
      })
    }
  }

  addHeal('healing', 'Healer работает', () => ({ ...unfinished, status: 'running', started_at: at(-30) }))
  addHeal('healed', 'Healer исправил тест', (next) => ({
    diff: DIFF, summary: 'Поле называется «Сообщение», а не «Текст сообщения». Исправлен только локатор.', test_id: 'tst_healed_fixed', next_run_id: next,
  }))
  addHeal('unchanged', 'Healer не изменил тест', () => ({
    outcome: 'unchanged', summary: 'Счётчик показывает предел 5000 символов, в критерии указано 4500.\nТест соответствует критерию, расхождение относится к продукту.',
  }))
  addHeal('rejected', 'Исправление healer отклонено', () => ({
    outcome: 'rejected', reason: 'Число вызовов expect уменьшилось с 1 до 0.', diff: REJECTED_DIFF, summary: 'Проверка значения поля удалена.',
  }))

  return { tasks, plans, runs, agents, tests, reports }
}
