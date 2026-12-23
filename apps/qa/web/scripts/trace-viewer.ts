import { cpSync, createReadStream, statSync } from 'node:fs'
import { createRequire } from 'node:module'
import { dirname, extname, join, normalize } from 'node:path'
import type { Plugin } from 'vite'

const VIEWER = join(dirname(createRequire(import.meta.url).resolve('playwright-core/package.json')), 'lib/vite/traceViewer')
const TYPES: Record<string, string> = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'text/javascript',
  '.css': 'text/css',
  '.svg': 'image/svg+xml',
  '.ttf': 'font/ttf',
  '.webmanifest': 'application/manifest+json',
}

export function traceViewer(): Plugin {
  let target = ''
  return {
    name: 'qa-trace-viewer',
    configResolved(config) {
      target = join(config.root, config.build.outDir, 'trace')
    },
    configureServer(server) {
      server.middlewares.use('/qa/trace', (req, res, next) => {
        const path = normalize(decodeURIComponent(new URL(req.url ?? '/', 'http://localhost').pathname))
        const file = join(VIEWER, path === '/' ? 'index.html' : path)
        if (!statSync(file, { throwIfNoEntry: false })?.isFile()) return next()
        res.setHeader('Content-Type', TYPES[extname(file)] ?? 'application/octet-stream')
        createReadStream(file).pipe(res)
      })
    },
    writeBundle() {
      cpSync(VIEWER, target, { recursive: true })
    },
  }
}
