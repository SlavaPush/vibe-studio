type Json = Record<string, any>

const clone = <T>(value: T): T => structuredClone(value)

export const emptyReport = (runId: string): Json => ({
  run_id: runId,
  attempts: [],
  results: [],
  files: [],
  explanation: null,
  analysis: { human_review: false, failures: [], explanation_state: 'none', explanation_reason: null },
  usage: { calls: [], cost_usd: 0, chat: null },
  timing: { queue_ms: null, generation_ms: null, execution_ms: null, human_wait_ms: null },
})

export function sampleReport(examples: Json): Json {
  const [smoke] = examples['Attempt[]'][1]
  const [first, second] = examples['Attempt[]'][0]
  const evidence = examples.Evidence[0]
  const file = (id: string, attemptId: string, kind: string, extra: Json) => ({
    ...clone(evidence),
    id,
    attempt_id: attemptId,
    kind,
    ...extra,
  })
  return {
    run_id: 'run_1',
    attempts: [clone(smoke), clone(first), clone(second)],
    results: [
      { scenario_id: 'smoke', result: 'passed', category: null, flaky: false, reasons: [] },
      clone(examples.ScenarioResult[0]),
    ],
    files: [
      clone(evidence),
      file('fil_2', first.id, 'screenshot', {
        size_bytes: 20480,
        created_at: '2026-12-18T10:00:31Z',
        available_at: null,
        expires_at: '2027-01-01T10:00:31Z',
        status: 'pending',
      }),
      file('fil_3', first.id, 'trace', {
        size_bytes: null,
        sha256: null,
        created_at: '2026-12-18T10:00:31Z',
        status: 'withheld',
        reason: 'unsafe',
      }),
      file('fil_4', second.id, 'report', {
        size_bytes: 4096,
        created_at: '2026-12-04T10:00:33Z',
        available_at: '2026-12-04T10:00:43Z',
        expires_at: '2026-12-18T10:00:33Z',
        status: 'expired',
        reason: 'expired',
      }),
      file('fil_5', second.id, 'trace', {
        size_bytes: 3_145_728,
        created_at: '2026-12-18T10:00:33Z',
        available_at: '2026-12-18T10:00:43Z',
        expires_at: null,
        status: 'available',
      }),
    ],
    explanation: 'После обновления вкладки в обеих попытках вместо «Модель 2» выбрано «Авто».',
    analysis: {
      human_review: false,
      failures: [first, second].map((item) => ({
        scenario_id: item.scenario_id, attempt_id: item.id, number: item.number, cause: 'product', step: null,
      })),
      explanation_state: 'ready',
      explanation_reason: null,
    },
    usage: {
      calls: [
        { model: 'qa-model-a', input_tokens: 1200, output_tokens: 300, cost_usd: 0.0123, outcome: 'ok' },
        { model: 'qa-model-a', input_tokens: null, output_tokens: null, cost_usd: null, outcome: 'unknown' },
      ],
      cost_usd: null,
      chat: null,
    },
    timing: { queue_ms: 1000, generation_ms: 42000, execution_ms: 16000, human_wait_ms: 30000 },
  }
}
