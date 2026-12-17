import http from 'node:http'
import net from 'node:net'
import { pipeline } from 'node:stream'

const target = process.env.TARGET
const { hostname: host, port } = new URL(`http://${target}`)

function check(method, address) {
  const allowed = address === target
  console.log(JSON.stringify({ time: new Date().toISOString(), allowed, method, address: address.slice(0, 200) }))
  return allowed
}

function addressOf(requestUrl) {
  if (!URL.canParse(requestUrl)) return 'invalid'
  const url = new URL(requestUrl)
  return url.protocol === 'http:' ? `${url.hostname}:${url.port || 80}` : url.protocol
}

const server = http.createServer((request, response) => {
  if (!check(request.method, addressOf(request.url))) {
    response.writeHead(403, { 'content-type': 'text/plain; charset=utf-8' }).end('Адрес запрещён\n')
    return
  }
  const { pathname, search } = new URL(request.url)
  const headers = { ...request.headers, host: target }
  delete headers['proxy-connection']
  delete headers['proxy-authorization']
  const upstream = http.request(
    { host, port, agent: false, method: request.method, path: pathname + search, headers },
    (answer) => {
      response.writeHead(answer.statusCode, answer.statusMessage, answer.rawHeaders)
      pipeline(answer, response, () => {})
    },
  )
  upstream.on('error', () => {
    if (response.headersSent) response.destroy()
    else response.writeHead(502, { 'content-type': 'text/plain; charset=utf-8' }).end('Среда недоступна\n')
  })
  response.on('close', () => upstream.destroy())
  request.pipe(upstream)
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
    upstream.write(head)
    upstream.pipe(client)
    client.pipe(upstream)
  })
  upstream.on('error', () => client.end(failure))
  upstream.on('close', () => client.end())
  client.on('close', () => upstream.destroy())
})

server.on('clientError', (error, client) => client.destroy())
server.listen(Number(process.env.PORT), () => console.log('ready'))
