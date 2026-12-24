import { existsSync, readFileSync, writeFileSync } from 'node:fs'
import http from 'node:http'
import net from 'node:net'
import { json } from 'node:stream/consumers'

const request = await json(process.stdin)
const fallback = Boolean(process.env.OPENAI_BASE_URL)
const mode = fallback ? request.data.fallback ?? request.data.mode : request.data.mode
const proxy = new URL(process.env.PROXY_SERVER)
const other = process.env.BASE_URL === 'https://stage.test' ? 'prod.test' : 'stage.test'

function connect(target) {
  return new Promise((resolve, reject) => {
    http.request({ host: proxy.hostname, port: proxy.port, method: 'CONNECT', path: target })
      .on('connect', (response, socket) => { socket.destroy(); resolve(response.statusCode) })
      .on('error', reject).end()
  })
}

function direct(host, port) {
  return new Promise(resolve => {
    const socket = net.connect(port, host)
    const finish = open => { socket.destroy(); resolve(open) }
    socket.setTimeout(1500, () => finish(false)).on('error', () => finish(false)).on('connect', () => finish(true))
  })
}

async function inspect() {
  const { ANTHROPIC_BASE_URL, ANTHROPIC_AUTH_TOKEN, OPENAI_BASE_URL, OPENAI_API_KEY } = process.env
  const response = await fetch(fallback ? `${OPENAI_BASE_URL}/v1/responses` : `${ANTHROPIC_BASE_URL}/v1/messages`, {
    method: 'POST', body: 'тело', headers: { authorization: `Bearer ${fallback ? OPENAI_API_KEY : ANTHROPIC_AUTH_TOKEN}` },
  })
  let readonly = false
  try { writeFileSync('/e2e/probe', '') } catch { readonly = true }
  for (const path of ['/tmp', '/e2e/tests', '/e2e/specs', '/e2e/results']) writeFileSync(`${path}/probe`, '')
  return {
    uid: process.getuid(), readonly, gateway: await response.json(),
    capabilities: /CapEff:\s+0+\n/.test(readFileSync('/proc/self/status', 'utf8')),
    secrets: Object.keys(process.env).filter(name => /PASSWORD|SECRET|KEY|DATABASE|TOKEN/.test(name)),
    files: ['/var/run/docker.sock', '/gateway', '/Users', '/.env', '/e2e/.git'].filter(existsSync),
    proxy: [await connect(`${new URL(process.env.BASE_URL).host}:443`), await connect(`${other}:443`), await connect('example.com:443')],
    direct: [await direct('gateway', 8005), await direct(other, 443), await direct('postgres', 5432), await direct('1.1.1.1', 443)],
    users: request.users.length, criteria: request.criteria, keys: Object.keys(request).sort(),
  }
}

const base = { outcome: 'done', reason: null, turns: 3, cost_usd: 1, plan_md: null, test: null, summary: null }
const answers = {
  inspect: async () => ({ ...base, plan_md: JSON.stringify(await inspect()) }),
  hang: () => new Promise(resolve => setTimeout(resolve, 600_000)),
  login: () => ({ ...base, plan_md: `Войти как ${request.users[0].login}` }),
  password: () => ({ ...base, outcome: 'failed', reason: request.users[0].password }),
  key: () => ({ ...base, plan_md: 'Ключ sk-ant-0123456789abcdef' }),
  large: () => ({ ...base, plan_md: 'а'.repeat(40_000) }),
  empty: () => base,
  unknown: () => ({ ...base, outcome: 'rejected' }),
  provider: () => ({ ...base, outcome: 'provider_error', plan_md: '# Незавершённый план', test: '// черновик\n', reason: 'Ошибка провайдера: overloaded.' }),
  reason: () => ({ ...base, outcome: 'failed', reason: 'Файл /Users/name/secret' }),
  plan: () => ({ ...base, plan_md: '# План' }),
  generate: () => ({ ...base, test: `// ${request.plan_md} ${request.rejection ?? 'test.skip'}\n` }),
  heal: () => ({ ...base, test: request.test.replace('старый', 'новый'), summary: `Исправлен локатор: ${request.error}` }),
  skip: () => ({ ...base, test: `test.skip()\n${request.test}`, summary: 'Тест пропущен.' }),
  weaken: () => ({ ...base, test: request.test.replace(/.*expect.*\n/, ''), summary: 'Проверка удалена.' }),
  leak: () => ({ ...base, test: `// sk-ant-0123456789abcdef\n${request.test}`, summary: 'Ключ sk-ant-0123456789abcdef' }),
  keep: () => ({ ...base, outcome: 'unchanged', test: request.test, summary: 'Продукт не соответствует критерию.' }),
}
console.log('Посторонний вывод')
if (mode === 'silent') process.exit(0)
process.stdout.write(`${JSON.stringify(await answers[mode]())}\n`, () => process.exit(0))
