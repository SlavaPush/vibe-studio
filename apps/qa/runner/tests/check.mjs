import { createHash } from 'node:crypto'
import { buffer } from 'node:stream/consumers'

const bytes = await buffer(process.stdin)
const text = bytes.toString()
if (text.includes('сбой')) process.exit(2)
const ok = !text.includes('test.skip')
console.log(JSON.stringify({
  sha256: createHash('sha256').update(bytes).digest('hex'), ok, reason: ok ? null : 'forbidden_modifier',
  ...(ok ? { expects: text.split('expect(').length - 1 } : { line: 1, detail: 'Модификатор запрещён.' }),
}))
process.exitCode = ok ? 0 : 1
