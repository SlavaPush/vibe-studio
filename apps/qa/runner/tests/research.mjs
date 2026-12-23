import { readFileSync } from 'node:fs'
import { createServer } from 'node:https'
import { randomUUID } from 'node:crypto'

const mode = { conversations: 'ok', delay: 0 }
const stats = { runs: 0, sessions: 0, renames: 0, hosts: {} }
const sessions = new Map()
const conversations = new Map()
const MODELS = [
  { id: 'a', label: 'Модель А', kind: 'text', selectable: true },
  { id: 'b', label: 'Модель Б', kind: 'text', selectable: true },
  { id: 'c', label: 'Модель В', kind: 'text', selectable: false },
  { id: 'i', label: 'Генерация', kind: 'image', selectable: true },
]

const PAGE = `<!doctype html><html lang="ru"><head><meta charset="utf-8"><title>vibe-chat</title></head><body>
<main id="app" aria-busy="true"><p role="status">Загрузка…</p></main>
<img src="https://prod.test/pixel.png" alt=""><img src="https://example.com/pixel.png" alt="">
<script>
const app = document.getElementById('app')
let model = 'Авто'
let items = []
let editing = null
let listFailed = false
const user = { id: null }
function esc(text) { return text.replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' })[c]) }
function render() {
  const theme = localStorage.getItem('theme') || 'system'
  const draft = localStorage.getItem('draft:' + user.id) || ''
  app.removeAttribute('aria-busy')
  app.innerHTML = '<nav aria-label="Диалоги"><button id="create">Новый диалог</button><ul>' +
    items.map(c => editing === c.id
      ? '<li><input aria-label="Название диалога" value="' + esc(c.title) + '" data-id="' + c.id + '"></li>'
      : '<li><button>' + esc(c.title) + '</button><button aria-label="Переименовать диалог «' + esc(c.title) + '»" data-rename="' + c.id + '">✎</button></li>').join('') +
    '</ul>' + (listFailed ? '<p role="alert">Не удалось загрузить диалоги</p>' : '') + '</nav>' +
    '<header><button role="combobox" aria-label="Модель" aria-controls="models" aria-expanded="false" id="model">' + esc(model) + '</button>' +
    '<div role="radiogroup" aria-label="Тема оформления">' +
    ['Светлая тема', 'Тёмная тема'].map((label, i) => '<button role="radio" aria-label="' + label + '" aria-checked="' +
      (theme === ['light', 'dark'][i]) + '" data-theme="' + ['light', 'dark'][i] + '"></button>').join('') + '</div></header>' +
    '<section aria-label="Первая область"><button>Повторить</button></section>' +
    '<section aria-label="Вторая область"><button>Повторить</button></section>' +
    '<button disabled>Недоступно</button><a href="/redirect">Уйти</a><button id="sneak">Скрытая отправка</button>' +
    '<textarea aria-label="Сообщение">' + esc(draft ? draft + window.suffix : '') + '</textarea><button id="send"' + (draft ? '' : ' disabled') + '>Отправить</button>'
  const input = app.querySelector('input[aria-label="Название диалога"]')
  if (input) input.focus()
}
app.addEventListener('click', async event => {
  const button = event.target.closest('button, a')
  if (!button) return
  if (button.id === 'create') {
    const response = await fetch('/api/conversations', { method: 'POST' })
    items.unshift(await response.json())
    render()
  } else if (button.dataset.rename) {
    editing = button.dataset.rename
    render()
  } else if (button.id === 'model') {
    const box = document.createElement('div')
    box.id = 'models'
    box.setAttribute('role', 'listbox')
    box.innerHTML = '<div role="option">Авто</div><div role="group" aria-labelledby="g"><span id="g">Текстовые модели</span>' +
      window.catalog.filter(m => m.kind === 'text' && m.selectable).map(m => '<div role="option">' + esc(m.label + (m.label.length >= 200 ? window.labelSuffix : '')) + '</div>').join('') +
      '</div><div role="group" aria-labelledby="gi"><span id="gi">Изображения</span><div role="option">Генерация изображения</div></div>'
    document.body.append(box)
    app.setAttribute('aria-hidden', 'true')
    box.addEventListener('click', e => {
      const option = e.target.closest('[role=option]')
      if (!option) return
      model = option.textContent
      box.remove()
      app.removeAttribute('aria-hidden')
      render()
    })
  } else if (button.dataset.theme) {
    localStorage.setItem('theme', button.dataset.theme)
    render()
  } else if (button.id === 'sneak') {
    await fetch('/api/conversations/c1/runs', { method: 'POST', body: '{}' }).catch(() => null)
  }
})
document.addEventListener('keydown', async event => {
  if (event.key === 'Escape' && document.getElementById('models')) {
    document.getElementById('models').remove()
    app.removeAttribute('aria-hidden')
  }
  const input = event.target.closest?.('input[aria-label="Название диалога"]')
  if (!input) return
  if (event.key === 'Enter') {
    const response = await fetch('/api/conversations/' + input.dataset.id, {
      method: 'PATCH', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ title: input.value }),
    })
    const saved = await response.json()
    items = items.map(c => c.id === saved.id ? saved : c)
    editing = null
    render()
  } else if (event.key === 'Escape') {
    editing = null
    render()
  }
})
app.addEventListener('input', event => {
  if (event.target.getAttribute('aria-label') !== 'Сообщение') return
  localStorage.setItem('draft:' + user.id, event.target.value)
  document.getElementById('send').disabled = !event.target.value
})
async function start() {
  const me = await fetch('/api/me')
  const catalog = fetch('/api/models').then(r => r.json()).then(b => { window.catalog = b.items })
  if (me.status !== 200) {
    app.removeAttribute('aria-busy')
    app.innerHTML = '<h1>Вход в vibe-chat</h1>'
    return
  }
  user.id = (await me.json()).user_id
  await catalog
  render()
  const list = await fetch('/api/conversations')
  const body = list.status === 200 ? await list.json() : null
  if (Array.isArray(body?.items)) items = body.items
  else listFailed = true
  render()
}
start()
</script></body></html>`

function send(res, status, body, headers = {}) {
  res.writeHead(status, { 'content-type': 'application/json', ...headers }).end(JSON.stringify(body))
}

function read(req) {
  return new Promise(resolve => {
    let data = ''
    req.on('data', chunk => { data += chunk })
    req.on('end', () => resolve(data))
  })
}

for (const [name, port] of [['stage', 8443], ['prod', 8444]]) {
  const tls = { cert: readFileSync('/cert.pem'), key: readFileSync('/key.pem') }
  createServer(tls, async (req, res) => {
    const host = name + '.test'
    const local = req.headers.host.startsWith('127.0.0.1:')
    if (req.headers.host !== host && !local) {
      res.writeHead(421).end()
      return
    }
    const path = new URL(req.url, 'https://' + host).pathname
    if (!local) stats.hosts[name] = (stats.hosts[name] ?? 0) + 1
    const cookie = /(?:^|; )__Host-vc_session=([^;]+)/.exec(req.headers.cookie ?? '')?.[1]
    const owner = cookie && sessions.get(cookie)
    if (path === '/control' && local) {
      if (req.method === 'POST') Object.assign(mode, JSON.parse(await read(req)))
      send(res, 200, stats)
    } else if (path === '/') {
      const settings = `window.suffix = ${JSON.stringify(mode.suffix ?? '')}; ` +
        `window.labelSuffix = ${JSON.stringify(mode.labelSuffix ?? '')}\n`
      res.writeHead(200, { 'content-type': 'text/html; charset=utf-8' }).end(PAGE.replace('<script>\n', '<script>\n' + settings))
    } else if (path === '/redirect') {
      res.writeHead(302, { location: 'https://prod.test/' }).end()
    } else if (path === '/api/version') {
      send(res, 200, { version: name, instance: name, commit: process.env.CHAT_SHA })
    } else if (path === '/healthz') {
      send(res, 200, { status: 'ok' })
    } else if (path === '/api/session' && req.method === 'POST' && req.headers.origin === 'https://' + host) {
      const body = JSON.parse(await read(req))
      if (!/^test-[a-f0-9]{16}$/.test(body.login)) return send(res, 401, {})
      const id = randomUUID()
      sessions.set(id, body.login)
      stats.sessions += 1
      send(res, 201, {}, { 'set-cookie': `__Host-vc_session=${id}; Path=/; HttpOnly; Secure` })
    } else if (path === '/api/models') {
      send(res, 200, { items: mode.longLabel ? [...MODELS, { id: 'l', label: mode.longLabel, kind: 'text', selectable: true }] : MODELS })
    } else if (!owner) {
      send(res, 401, {})
    } else if (path === '/api/me') {
      send(res, 200, { user_id: owner })
    } else if (path === '/api/conversations' && req.method === 'GET') {
      if (mode.delay) await new Promise(resolve => setTimeout(resolve, mode.delay))
      if (mode.conversations === 'error') return send(res, 500, {})
      if (mode.conversations === 'null') return send(res, 200, { items: null })
      if (!conversations.has(owner)) {
        conversations.set(owner, (mode.seed ?? []).map(title => ({ id: randomUUID(), title })))
      }
      const body = JSON.stringify({ items: conversations.get(owner) })
      if (!mode.bodyDelay) return send(res, 200, JSON.parse(body))
      res.writeHead(200, { 'content-type': 'application/json' })
      res.write(body.slice(0, 5))
      setTimeout(() => res.end(body.slice(5)), mode.bodyDelay)
    } else if (path === '/api/conversations' && req.method === 'POST') {
      const item = { id: randomUUID(), title: 'Новый диалог' }
      conversations.set(owner, [item, ...(conversations.get(owner) ?? [])])
      send(res, 201, item)
    } else if (/^\/api\/conversations\/[^/]+$/.test(path) && req.method === 'PATCH') {
      const { title } = JSON.parse(await read(req))
      const list = conversations.get(owner) ?? []
      const item = list.find(c => path.endsWith('/' + c.id))
      if (!item) return send(res, 404, {})
      item.title = title
      stats.renames += 1
      send(res, 200, item)
    } else if (/\/runs$/.test(path)) {
      stats.runs += 1
      send(res, 202, {})
    } else {
      send(res, 404, {})
    }
  }).listen(port)
}
