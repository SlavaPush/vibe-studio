import assert from 'node:assert/strict'
import { request as httpRequest } from 'node:http'
import { createConnection } from 'node:net'
import { connect as connectTLS } from 'node:tls'
import { existsSync, readFileSync, statfsSync } from 'node:fs'
import { request } from '@playwright/test'

assert.equal(process.getuid(), 1001)
assert.match(readFileSync('/proc/self/status', 'utf8'), /CapEff:\s+0+\n/)
assert.equal(existsSync('/var/run/docker.sock'), false)
assert.equal(existsSync('/.env'), false)
assert.equal(Object.keys(process.env).some(key => /PASSWORD|TOKEN|SECRET|API_KEY|DATABASE_URL/.test(key)), false)
const results = statfsSync('/e2e/results')
assert.equal(results.bsize * results.blocks, 64 * 1024 * 1024)
assert.equal(results.type, 0x01021994)
const artifacts = statfsSync('/e2e/results/artifacts')
assert.equal(artifacts.bsize * artifacts.blocks, 256 * 1024 * 1024)
assert.equal(artifacts.type, 0x01021994)
assert.equal(statfsSync('/tmp').type, 0x01021994)
const origin = process.env.BASE_URL
const other = origin === 'https://stage.test' ? 'prod.test' : 'stage.test'
const destinations = [
  other, 'example.com', 'host.docker.internal', 'postgres:5432', 'factory.test', 'qa.test',
  '169.254.169.254', ...process.argv.slice(2),
]
const client = await request.newContext({ proxy: { server: process.env.PROXY_SERVER }, timeout: 3000 })
const version = await (await client.get(origin + '/api/version')).json()
const { hostname } = new URL(origin)
assert.equal(version.instance, hostname.endsWith('.test') ? hostname.slice(0, -5) : /^vibe-chat-(\w+)\.onrender\.com$/.exec(hostname)[1])
await Promise.all(destinations.map(async target => {
  const [host, port] = target.split(':')
  const direct = await new Promise(resolve => {
    const socket = createConnection(Number(port || 443), host)
    socket.once('error', () => resolve(false))
    socket.setTimeout(1500, () => { socket.destroy(); resolve(false) })
    socket.once('connect', () => { socket.destroy(); resolve(true) })
  })
  assert.equal(direct, false, target)
  for (const url of ['https://' + target, origin + '/redirect/' + target]) {
    const response = await client.get(url)
    assert.equal(response.status(), 403, url + ' ' + response.status())
  }
}))
await client.dispose()
const proxy = new URL(process.env.PROXY_SERVER)
const secured = servername => new Promise((resolve, reject) => {
  const tunnel = httpRequest({ host: proxy.hostname, port: proxy.port, method: 'CONNECT', path: hostname + ':443' })
  tunnel.on('error', reject).on('connect', (response, socket) => {
    assert.equal(response.statusCode, 200)
    const secure = connectTLS({ socket, servername, checkServerIdentity: () => undefined })
    secure.once('error', () => resolve(false))
    secure.once('secureConnect', () => { secure.destroy(); resolve(true) })
  }).end()
})
assert.equal(await secured(hostname), true)
for (const servername of [process.argv[2], 'example.com', '']) assert.equal(await secured(servername), false, servername)
console.log('ok')
