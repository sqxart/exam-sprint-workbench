import { useEffect, useMemo, useRef, useState } from 'react'
import DOMPurify from 'dompurify'
import katex from 'katex'
import 'katex/dist/katex.min.css'
import '../styles/rich-markdown.css'
import { marked } from 'marked'
import hljs from 'highlight.js/lib/core'
import bash from 'highlight.js/lib/languages/bash'
import c from 'highlight.js/lib/languages/c'
import cpp from 'highlight.js/lib/languages/cpp'
import css from 'highlight.js/lib/languages/css'
import javascript from 'highlight.js/lib/languages/javascript'
import jsonLang from 'highlight.js/lib/languages/json'
import python from 'highlight.js/lib/languages/python'
import sql from 'highlight.js/lib/languages/sql'
import typescript from 'highlight.js/lib/languages/typescript'
import xml from 'highlight.js/lib/languages/xml'
import 'highlight.js/styles/github.css'

hljs.registerLanguage('python', python)
hljs.registerLanguage('py', python)
hljs.registerLanguage('javascript', javascript)
hljs.registerLanguage('js', javascript)
hljs.registerLanguage('typescript', typescript)
hljs.registerLanguage('ts', typescript)
hljs.registerLanguage('json', jsonLang)
hljs.registerLanguage('bash', bash)
hljs.registerLanguage('sh', bash)
hljs.registerLanguage('sql', sql)
hljs.registerLanguage('c', c)
hljs.registerLanguage('cpp', cpp)
hljs.registerLanguage('css', css)
hljs.registerLanguage('html', xml)
hljs.registerLanguage('xml', xml)

const KATEX_TAGS = [
  'math', 'semantics', 'mrow', 'mi', 'mo', 'mn', 'mtext', 'mspace', 'msup', 'msub',
  'msubsup', 'mfrac', 'msqrt', 'mroot', 'mover', 'munder', 'munderover', 'mtable',
  'mtr', 'mtd', 'annotation', 'svg', 'path', 'line', 'rect',
]
const KATEX_ATTRS = ['class', 'style', 'aria-hidden', 'encoding', 'xmlns', 'viewBox', 'd', 'width', 'height']

/** 仅允许显式 HTTP(S) 链接离开阅览室。 */
function isWebLink(href: string) {
  if (!/^https?:\/\//i.test(href.trim())) return false
  try { return Boolean(new URL(href).hostname) } catch { return false }
}

/** 统一设置净化后链接的打开方式，覆盖 Markdown 和图表中的链接。 */
function allowExternalLink(link: Element) {
  if (!isWebLink(link.getAttribute('href') ?? '')) {
    link.removeAttribute('href')
    link.removeAttribute('xlink:href')
    return false
  }
  link.setAttribute('target', '_blank')
  link.setAttribute('rel', 'noreferrer')
  return true
}

function renderMathFormula(expr: string, displayMode: boolean): string {
  try {
    return katex.renderToString(expr.trim(), {
      displayMode,
      throwOnError: false,
      trust: false,
    })
  } catch {
    return expr
  }
}

/** 先剥离 fenced code 与 Mermaid 块保护内容，再处理 KaTeX 公式与 Markdown 清洗输出。 */
function compileSafeMarkdown(source: string): { html: string; mermaidBlocks: { id: string; code: string }[] } {
  // 统一导入正文的换行符，让代码围栏和普通段落使用相同的行边界。
  const normalized = source.replace(/\r\n?/g, '\n')
  const mermaidBlocks: { id: string; code: string }[] = []
  const codePlaceholders: string[] = []
  const mathPlaceholders: string[] = []

  // 1. 保护 fenced code blocks（其中 mermaid 替换为挂载锚点，其余交由 hljs 按需高亮）
  let working = normalized.replace(/```([a-zA-Z0-9_-]*)\n([\s\S]*?)```/g, (_full, lang: string, body: string) => {
    const normalizedLang = (lang || '').trim().toLowerCase()
    if (normalizedLang === 'mermaid') {
      const idx = mermaidBlocks.length
      const id = `coursehub-mermaid-${idx}`
      mermaidBlocks.push({ id, code: body.trim() })
      const slot = `COURSEHUBMERMAIDSLOT${idx}END`
      codePlaceholders.push(`<div class="mermaid-host" data-mermaid-slot="${id}"></div>`)
      return slot
    }
    let highlighted = ''
    try {
      if (normalizedLang && hljs.getLanguage(normalizedLang)) {
        highlighted = hljs.highlight(body, { language: normalizedLang }).value
      } else {
        highlighted = body.replace(/[&<>]/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[ch] || ch))
      }
    } catch {
      highlighted = body.replace(/[&<>]/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[ch] || ch))
    }
    const idx = codePlaceholders.length
    codePlaceholders.push(`<pre class="kb-code-block"><code class="hljs language-${normalizedLang || 'text'}">${highlighted}</code></pre>`)
    return `COURSEHUBCODESLOT${idx}END`
  })

  // 2. 保护行内代码
  working = working.replace(/`([^`\r\n]+)`/g, (_full, inlineCode: string) => {
    const escaped = inlineCode.replace(/[&<>]/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[ch] || ch))
    const idx = codePlaceholders.length
    codePlaceholders.push(`<code>${escaped}</code>`)
    return `COURSEHUBCODESLOT${idx}END`
  })

  // 3. 渲染块级公式 $$...$$ 与 \[...\]
  working = working.replace(/\$\$([\s\S]+?)\$\$/g, (_full, expr: string) => {
    const idx = mathPlaceholders.length
    mathPlaceholders.push(`<div class="kb-math-block">${renderMathFormula(expr, true)}</div>`)
    return `COURSEHUBMATHSLOT${idx}END`
  })
  working = working.replace(/\\\[([\s\S]+?)\\\]/g, (_full, expr: string) => {
    const idx = mathPlaceholders.length
    mathPlaceholders.push(`<div class="kb-math-block">${renderMathFormula(expr, true)}</div>`)
    return `COURSEHUBMATHSLOT${idx}END`
  })

  // 4. 渲染行内公式 $...$ 与 \(...\)
  working = working.replace(/\$([^\n$]+?)\$/g, (_full, expr: string) => {
    const idx = mathPlaceholders.length
    mathPlaceholders.push(renderMathFormula(expr, false))
    return `COURSEHUBMATHSLOT${idx}END`
  })
  working = working.replace(/\\\((.+?)\\\)/g, (_full, expr: string) => {
    const idx = mathPlaceholders.length
    mathPlaceholders.push(renderMathFormula(expr, false))
    return `COURSEHUBMATHSLOT${idx}END`
  })

  let rawHtml = marked.parse(working, { async: false, breaks: true, gfm: true }) as string
  rawHtml = rawHtml.replace(/COURSEHUBMERMAIDSLOT(\d+)END/g, (_m, n) => codePlaceholders[Number(n)] ?? '')
  rawHtml = rawHtml.replace(/COURSEHUBCODESLOT(\d+)END/g, (_m, n) => codePlaceholders[Number(n)] ?? '')
  rawHtml = rawHtml.replace(/COURSEHUBMATHSLOT(\d+)END/g, (_m, n) => mathPlaceholders[Number(n)] ?? '')

  const cleanHtml = DOMPurify.sanitize(rawHtml, {
    ADD_TAGS: KATEX_TAGS,
    ADD_ATTR: [...KATEX_ATTRS, 'data-mermaid-slot'],
  })

  return { html: cleanHtml, mermaidBlocks }
}

/** 高亮纯源码字符串（用于 .py/.ts/.json 等非 Markdown 源码预览）。 */
export function highlightSourceCode(code: string, language: string): string {
  let raw = ''
  try {
    if (language && hljs.getLanguage(language)) {
      raw = hljs.highlight(code, { language }).value
    } else {
      raw = code.replace(/[&<>]/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[ch] || ch))
    }
  } catch {
    raw = code.replace(/[&<>]/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[ch] || ch))
  }
  return DOMPurify.sanitize(raw)
}

/** 离线安全 Markdown + KaTeX + 按需动态 Mermaid 渲染器（仅被懒加载视图引用）。 */
export default function RichMarkdownView({ content }: { content: string }) {
  const containerRef = useRef<HTMLDivElement>(null)
  const [mermaidError, setMermaidError] = useState('')
  const compiled = useMemo(() => compileSafeMarkdown(content || ''), [content])

  useEffect(() => {
    const root = containerRef.current
    if (!root) return
    root.innerHTML = compiled.html
    root.querySelectorAll('a').forEach(allowExternalLink)
    if (compiled.mermaidBlocks.length === 0) {
      setMermaidError('')
      return
    }
    let cancelled = false
    void (async () => {
      try {
        const mermaid = (await import('mermaid')).default
        const isDark = document.documentElement.dataset.theme === 'dark'
        mermaid.initialize({
          startOnLoad: false,
          securityLevel: 'strict',
          htmlLabels: false,
          flowchart: { htmlLabels: false },
          theme: isDark ? 'dark' : 'default',
        })
        for (const block of compiled.mermaidBlocks) {
          if (cancelled) return
          const host = root.querySelector(`[data-mermaid-slot="${block.id}"]`)
          if (!host) continue
          const renderId = `${block.id}-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`
          const { svg } = await mermaid.render(renderId, block.code)
          if (cancelled) return
          host.innerHTML = DOMPurify.sanitize(svg, { USE_PROFILES: { svg: true, svgFilters: true } })
          host.querySelectorAll('a').forEach(allowExternalLink)
        }
        if (!cancelled) setMermaidError('')
      } catch (err) {
        if (!cancelled) setMermaidError(err instanceof Error ? err.message : 'Mermaid 图表渲染失败')
      }
    })()
    return () => { cancelled = true }
  }, [compiled])

  return <div className="rich-markdown-wrap">
    {mermaidError && <p className="kb-warn-banner" role="status">部分流程图未能解析：{mermaidError}</p>}
    <div ref={containerRef} className="rich-markdown-body"
      onClick={event => {
        const link = event.target instanceof Element ? event.target.closest('a') : null
        if (link && !allowExternalLink(link)) event.preventDefault()
      }} />
  </div>
}
