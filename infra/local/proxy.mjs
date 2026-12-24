import http from 'node:http'
import net from 'node:net'

const HELLO_LIMIT = 16384
const HELLO_TIMEOUT = 10_000
const target = process.env.TARGET
const targetHost = target.slice(0, target.lastIndexOf(':'))
const { hostname: host, port } = new URL(`http://${process.env.UPSTREAM}`)

function log(allowed, method, address, details) {
  console.log(JSON.stringify({ time: new Date().toISOString(), allowed, method, address: address.slice(0, 200), ...details }))
}

function check(method, address) {
  const allowed = method === 'CONNECT' && address === target
  log(allowed, method, address)
  return allowed
}

function vector(data, offset, size) {
  const start = offset + size
  const end = start + data.readUIntBE(offset, size)
  if (end > data.length) throw new RangeError()
  return [data.subarray(start, end), end]
}

function parseHello(hello) {
  let offset = 38
  for (const size of [1, 2, 1]) offset = vector(hello, offset, size)[1]
  const [extensions, end] = vector(hello, offset, 2)
  const found = []
  for (let position = 0; position < extensions.length;) {
    const [body, next] = vector(extensions, position + 2, 2)
    if (extensions.readUInt16BE(position) === 0) found.push(body)
    position = next
  }
  if (end !== hello.length || found.length !== 1) throw new RangeError()
  const [list, listEnd] = vector(found[0], 0, 2)
  const [name, nameEnd] = vector(list, 1, 2)
  if (listEnd !== found[0].length || list[0] !== 0 || nameEnd !== list.length) throw new RangeError()
  return name.toString('latin1').toLowerCase()
}

function readServername(data) {
  let hello = Buffer.alloc(0)
  for (let offset = 0; offset < data.length;) {
    if (data[offset] !== 22) throw new RangeError()
    if (data.length < offset + 5) return
    const size = data.readUInt16BE(offset + 3)
    if (data[offset + 1] !== 3 || size === 0 || size > 16384) throw new RangeError()
    if (data.length < offset + 5 + size) return
    hello = Buffer.concat([hello, data.subarray(offset + 5, offset + 5 + size)])
    offset += 5 + size
    if (hello[0] !== 1 || offset > HELLO_LIMIT) throw new RangeError()
    if (hello.length < 4) continue
    const end = 4 + hello.readUIntBE(1, 3)
    if (hello.length > end) throw new RangeError()
    if (hello.length === end) return parseHello(hello)
  }
}

function checkServername(client, forward) {
  let received = Buffer.alloc(0)
  const finish = (servername = null) => {
    clearTimeout(timer)
    client.off('data', inspect).off('end', finish).off('close', cancel)
    const allowed = servername === targetHost
    log(allowed, 'TLS', target, { servername: servername?.slice(0, 200) ?? null })
    if (allowed) forward(received)
    else client.destroy()
  }
  const cancel = () => clearTimeout(timer)
  const inspect = chunk => {
    received = Buffer.concat([received, chunk])
    let servername
    try {
      servername = readServername(received)
    } catch {
      return finish()
    }
    if (servername !== undefined || received.length > HELLO_LIMIT) finish(servername)
  }
  const timer = setTimeout(finish, HELLO_TIMEOUT)
  client.on('data', inspect).on('end', finish).on('close', cancel)
}

const server = http.createServer((request, response) => {
  check(request.method, request.url)
  response.writeHead(403, { 'content-type': 'text/plain; charset=utf-8' }).end('Адрес запрещён\n')
})

server.on('connect', (request, client, head) => {
  client.on('error', () => {})
  if (!check('CONNECT', request.url)) {
    client.end('HTTP/1.1 403 Forbidden\r\n\r\n')
    return
  }
  let failure = 'HTTP/1.1 502 Bad Gateway\r\n\r\n'
  const upstream = net.connect(port, host, () => {
    failure = ''
    client.write('HTTP/1.1 200 Connection Established\r\n\r\n')
    client.unshift(head)
    checkServername(client, received => {
      upstream.write(received)
      upstream.pipe(client)
      client.pipe(upstream)
    })
  })
  upstream.on('error', () => client.end(failure))
  upstream.on('close', () => client.end())
  client.on('close', () => upstream.destroy())
})

server.on('clientError', (error, client) => client.destroy())
const listen = () => server.listen(Number(process.env.PORT), () => console.log('ready'))

const { GATEWAY, GATEWAY_PORT } = process.env
if (GATEWAY) {
  const [, gatewayHost, gatewayPort] = GATEWAY.match(/^([^/:]+):(\d+)$/) ?? []
  const address = gatewayHost ? { host: gatewayHost, port: Number(gatewayPort) } : { path: GATEWAY }
  net.createServer(client => {
    const upstream = net.connect(address)
    client.on('error', () => {}).on('close', () => upstream.destroy())
    upstream.on('error', () => {}).on('close', () => client.destroySoon())
    client.pipe(upstream)
    upstream.pipe(client)
  }).listen(Number(GATEWAY_PORT), listen)
} else listen()
