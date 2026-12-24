import { useMemo } from 'react'
import { parseMarkdown, type Block } from '@/lib/markdown'

function Inline({ text }: { text: string }) {
  return text.split(/(\*\*[^*]+\*\*|`[^`]+`)/).map((part, index) => {
    if (/^\*\*[^*]+\*\*$/.test(part)) return <strong key={index}>{part.slice(2, -2)}</strong>
    if (/^`[^`]+`$/.test(part)) return <code key={index}>{part.slice(1, -1)}</code>
    return part
  })
}

function Blocks({ blocks }: { blocks: Block[] }) {
  return blocks.map((block, index) => {
    if (block.kind === 'heading') {
      const Heading = `h${Math.min(6, block.level + 2)}` as 'h3' | 'h4' | 'h5' | 'h6'
      return <Heading key={index}><Inline text={block.text} /></Heading>
    }
    if (block.kind === 'code') return <pre key={index} tabIndex={0}><code>{block.text}</code></pre>
    if (block.kind === 'text') return <p key={index}><Inline text={block.text} /></p>
    const items = block.items.map((item, number) => (
      <li key={number}>
        <Inline text={item.text} />
        <Blocks blocks={item.children} />
      </li>
    ))
    return block.ordered ? <ol key={index} start={block.start}>{items}</ol> : <ul key={index}>{items}</ul>
  })
}

export function Markdown({ source }: { source: string }) {
  const blocks = useMemo(() => parseMarkdown(source), [source])
  return <div className="markdown"><Blocks blocks={blocks} /></div>
}
