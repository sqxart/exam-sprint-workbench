import { useEffect, useRef, useState, type KeyboardEvent } from 'react'
import { ArrowRight, BookOpen, Search, X } from 'lucide-react'
import { api } from '../api'
import type { GlobalSearchHit, GlobalSearchResponse, KbJumpTarget } from '../types'

interface Props {
  onClose: () => void
  onSelectHit: (target: KbJumpTarget) => void
}

const KIND_LABELS: Record<string, string> = {
  textbook_page: '教材',
  inbox_material: '资料',
  inbox_extracted: '解压',
  inbox_notice: '通知',
  inbox_assignment: '作业',
  replay_transcript: '转写',
  course_ppt: '课件',
}

/** 高亮匹配关键词片段，保持纯文本渲染防 XSS。 */
function HighlightSnippet({ text, query }: { text: string; query: string }) {
  const cleaned = query.trim()
  if (!cleaned) return <>{text}</>
  const idx = text.toLocaleLowerCase().indexOf(cleaned.toLocaleLowerCase())
  if (idx < 0) return <>{text}</>
  return (
    <>
      {text.slice(0, idx)}
      <mark className="gsearch-mark">{text.slice(idx, idx + cleaned.length)}</mark>
      {text.slice(idx + cleaned.length)}
    </>
  )
}

/** 从 anchor 文本提取首个 PDF 页码（如 ch01#p12 -> 12）。 */
function inferPageFromAnchor(anchor: string): number | null {
  const m = /#p(\d+)/i.exec(anchor || '')
  return m ? Number(m[1]) : null
}

/** 全局 Ctrl+K 跨课极速检索浮层（直连 global_kb_fts）。 */
export default function GlobalSearchModal({ onClose, onSelectHit }: Props) {
  const dialogRef = useRef<HTMLDialogElement>(null)
  const inputRef = useRef<HTMLInputElement>(null)
  const [query, setQuery] = useState('')
  const [hits, setHits] = useState<GlobalSearchHit[]>([])
  const [activeIdx, setActiveIdx] = useState(0)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    const dialog = dialogRef.current
    const prev = document.activeElement
    dialog?.showModal()
    inputRef.current?.focus()
    return () => {
      dialog?.close()
      if (prev instanceof HTMLElement && prev.isConnected) prev.focus()
    }
  }, [])

  useEffect(() => {
    const trimmed = query.trim()
    if (!trimmed) {
      setHits([])
      setActiveIdx(0)
      setError('')
      return
    }
    let live = true
    const timer = window.setTimeout(() => {
      setLoading(true)
      setError('')
      void api<GlobalSearchResponse>(`/api/search/global?${new URLSearchParams({ q: trimmed, limit: '20' })}`)
        .then(res => {
          if (!live) return
          setHits(res.hits)
          setActiveIdx(0)
        })
        .catch(err => {
          if (!live) return
          setError(err instanceof Error ? err.message : '检索失败')
        })
        .finally(() => {
          if (live) setLoading(false)
        })
    }, 140)
    return () => {
      live = false
      window.clearTimeout(timer)
    }
  }, [query])

  function choose(hit: GlobalSearchHit) {
    onSelectHit({
      courseSlug: hit.course_slug,
      docId: hit.doc_id,
      page: inferPageFromAnchor(hit.anchor),
    })
  }

  function onKeyDown(event: KeyboardEvent<HTMLDivElement>) {
    if (event.key === 'ArrowDown') {
      event.preventDefault()
      setActiveIdx(idx => (hits.length ? (idx + 1) % hits.length : 0))
    } else if (event.key === 'ArrowUp') {
      event.preventDefault()
      setActiveIdx(idx => (hits.length ? (idx - 1 + hits.length) % hits.length : 0))
    } else if (event.key === 'Enter' && hits[activeIdx]) {
      event.preventDefault()
      choose(hits[activeIdx])
    }
  }

  return (
    <dialog
      ref={dialogRef}
      className="modal gsearch-modal"
      aria-label="全局跨课检索"
      onCancel={e => {
        e.preventDefault()
        onClose()
      }}
      onClick={e => {
        if (e.target === e.currentTarget) onClose()
      }}
    >
      <div className="gsearch-shell" onKeyDown={onKeyDown}>
        <div className="gsearch-input-row">
          <Search size={17} className="muted" />
          <input
            ref={inputRef}
            type="search"
            value={query}
            onChange={e => setQuery(e.target.value)}
            placeholder="跨全部未归档课程检索：输入两字中文词、公式关键词、通知或考点…"
            aria-label="全局检索关键词"
          />
          <kbd className="gsearch-kbd">Esc</kbd>
          <button type="button" className="icon-btn" aria-label="关闭全局检索" onClick={onClose}>
            <X size={17} />
          </button>
        </div>

        <div className="gsearch-results" role="listbox" aria-label="检索结果">
          {!query.trim() && (
            <p className="muted gsearch-hint">
              支持 <code>↑/↓</code> 切换、<code>Enter</code> 直接跳入对应课程知识库阅览室并定位文档（已自动过滤归档课程）。
            </p>
          )}
          {loading && <p className="muted gsearch-hint" role="status">正在检索全文索引…</p>}
          {error && <p className="error gsearch-hint" role="alert">{error}</p>}
          {query.trim() && !loading && !error && hits.length === 0 && (
            <p className="muted gsearch-hint">未找到与「{query.trim()}」匹配的课程资料。</p>
          )}
          {hits.map((hit, idx) => (
            <button
              key={`${hit.course_slug}:${hit.doc_id}`}
              type="button"
              role="option"
              aria-selected={idx === activeIdx}
              className={'gsearch-item' + (idx === activeIdx ? ' active' : '')}
              onMouseEnter={() => setActiveIdx(idx)}
              onClick={() => choose(hit)}
            >
              <div className="gsearch-item-top">
                <span className="course-type-chip"><BookOpen size={11} /> {hit.course_short_name}</span>
                <span className="bili-tag">{KIND_LABELS[hit.kind] ?? hit.kind}</span>
                <strong>{hit.title}</strong>
                <ArrowRight size={14} className="gsearch-go" />
              </div>
              {hit.anchor && <small className="muted">定位：{hit.anchor}</small>}
              {hit.snippet && (
                <p className="gsearch-snippet">
                  <HighlightSnippet text={hit.snippet} query={query} />
                </p>
              )}
            </button>
          ))}
        </div>
      </div>
    </dialog>
  )
}
