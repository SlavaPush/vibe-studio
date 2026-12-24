export interface ListItem {
  text: string
  children: Block[]
}

export type Block =
  | { kind: 'heading'; level: number; text: string }
  | { kind: 'text'; text: string }
  | { kind: 'code'; text: string }
  | { kind: 'list'; ordered: boolean; start: number; items: ListItem[] }

const HEADING = /^\s*(#{1,6})\s+(.*)$/
const ITEM = /^(\s*)(?:[-*+]|(\d+)[.)])\s+(.*)$/
const FENCE = /^\s*```/

const indentOf = (line: string) => line.length - line.trimStart().length

export function parseMarkdown(source: string): Block[] {
  return parse(source.replace(/\r\n?/g, '\n').replaceAll('\t', '    ').split('\n'))
}

function parse(lines: string[]): Block[] {
  const blocks: Block[] = []
  let at = 0
  while (at < lines.length) {
    const line = lines[at]
    if (!line.trim()) {
      at += 1
      continue
    }
    if (FENCE.test(line)) {
      let end = at + 1
      while (end < lines.length && !FENCE.test(lines[end])) end += 1
      const margin = indentOf(line)
      const body = lines.slice(at + 1, end).map((item) => item.slice(Math.min(margin, indentOf(item))))
      blocks.push({ kind: 'code', text: body.join('\n') })
      at = end + 1
      continue
    }
    const heading = HEADING.exec(line)
    if (heading) {
      blocks.push({ kind: 'heading', level: heading[1].length, text: heading[2] })
      at += 1
      continue
    }
    const item = ITEM.exec(line)
    if (item) {
      const base = item[1].length
      const ordered = item[2] !== undefined
      let end = at + 1
      while (end < lines.length && (!lines[end].trim() || indentOf(lines[end]) > base)) end += 1
      const entry = { text: item[3], children: parse(lines.slice(at + 1, end)) }
      const last = blocks.at(-1)
      if (last?.kind === 'list' && last.ordered === ordered) last.items.push(entry)
      else blocks.push({ kind: 'list', ordered, start: Number(item[2] ?? 1), items: [entry] })
      at = end
      continue
    }
    const from = at
    while (at < lines.length && lines[at].trim() && (at === from || ![FENCE, HEADING, ITEM].some((rule) => rule.test(lines[at])))) at += 1
    blocks.push({ kind: 'text', text: lines.slice(from, at).map((part) => part.trim()).join('\n') })
  }
  return blocks
}
