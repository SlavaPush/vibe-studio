import { readFileSync } from 'node:fs'
import { createServer } from 'node:https'
import { randomUUID } from 'node:crypto'

for (const [name, port] of [['stage', 8443], ['prod', 8444]]) {
  const tls = { cert: readFileSync('/cert.pem'), key: readFileSync('/key.pem') }
  createServer(tls, (req, res) => {
    const host = process.env[name.toUpperCase() + '_HOST'] ?? name + '.test'
    if (req.headers.host !== host && !req.headers.host.startsWith('127.0.0.1:')) {
      res.writeHead(421).end()
      return
    }
    if (req.url.startsWith('/redirect/')) {
      res.writeHead(302, { location: 'https://' + req.url.slice(10) }).end()
      return
    }
    if (req.url === '/') {
      res.writeHead(200, { 'content-type': 'text/html; charset=utf-8' })
      setTimeout(() => res.end(`
        <h1>${process.env.BROKEN_HEADING === '1' ? 'Ошибка' : 'Вход в vibe-chat'}</h1>
        <input aria-label="Код доступа">
        <input aria-label="Логин">
        <input aria-label="Пароль" type="password">
        <button>Войти</button>
        <script>window.addEventListener('load', () => { window.identifierPrefix = 'chat' })</script>
      `), 800)
      return
    }
    res.setHeader('content-type', 'application/json')
    if (req.url === '/api/version') {
      res.end(JSON.stringify({ version: name, instance: name, commit: process.env.CHAT_SHA }))
    } else if (req.url === '/healthz') {
      res.end(JSON.stringify({ status: 'ok' }))
    } else if (req.url === '/api/session' && req.method === 'POST' && req.headers.origin === 'https://' + host) {
      req.resume()
      res.setHeader('set-cookie', '__Host-vc_session=' + randomUUID() + '; Path=/; HttpOnly; Secure')
      setTimeout(() => res.writeHead(201).end('{}'), Number(process.env.LOGIN_DELAY))
    } else if (req.url === '/api/me' && req.headers.cookie && process.env.BROKEN_SESSION === '1') {
      res.writeHead(500).end('{}')
    } else if (req.url === '/api/me' && req.headers.cookie) {
      res.end(JSON.stringify({ user_id: req.headers.cookie.split('=')[1] }))
    } else {
      res.writeHead(404).end()
    }
  }).listen(port)
}
