import { useMemo, useState } from 'react'
import { ArrowDown, ArrowUp, Check, Download, FileStack, Plus, Trash2 } from 'lucide-react'
import { api, coursePath } from '../api'
import Modal from './Modal'
import type {
  ComposeExportRequest, ComposeExportResponse, ComposeItemInput, ComposeOutputFormat, ComposePreset,
  KbDocumentSummary, QuizQuestionItem,
} from '../types'

type Selection = { doc: KbDocumentSummary; pageRanges: string } | { question: QuizQuestionItem }

interface Props {
  courseSlug: string
  courseName: string
  docs: KbDocumentSummary[]
  onClose: () => void
}

const FORMAT_OPTIONS = [
  { id: 'md', label: 'Markdown (.md)', track: '轨道1 · 内容重排' },
  { id: 'html', label: '离线可打印 HTML (.html)', track: '轨道1 · 零外链可打印' },
  { id: 'docx', label: 'Pandoc Word (.docx)', track: '轨道1 · 无 Pandoc 自动降级 MD' },
  { id: 'pdf', label: 'Typst 排版 PDF (.pdf)', track: '轨道1 · 显式字体 / 无 Typst 降级 HTML' },
  { id: 'merge_pdf', label: '原件拼装 PDF (merge_pdf)', track: '轨道2 · 页码截取 + 书签目录 + 统一页码' },
] as const

const PRESETS: { id: ComposePreset; label: string; description: string }[] = [
  { id: 'concise-quiz', label: '零废话题库', description: '去除冗余前言与重复答案行，仅保留选项勾选标识与【对/错】，同步产出 Word + PDF。' },
  { id: 'mobile-commute', label: '手机通勤版', description: '105×186mm 手机竖屏高对比大字号 PDF，适配通勤单手通读。' },
  { id: 'chapter-split-bundle', label: '分章批注包', description: '按章拆出独立 PDF + 带逐章/逐题书签合订本 PDF + ZIP。' },
]
const MAX_ITEMS = 100

function selectionKey(item: Selection) {
  return 'doc' in item ? `doc:${item.doc.doc_id}` : `question:${item.question.id}`
}

/** 双轨文档汇编导出工作台弹窗（支撑 doc_composer 轨道 1 & 轨道 2）。 */
export default function ComposeDrawer({ courseSlug, courseName, docs, onClose }: Props) {
  const [selected, setSelected] = useState<Selection[]>(() =>
    docs.slice(0, 2).map(doc => ({ doc, pageRanges: '' })),
  )
  const [title, setTitle] = useState(`${courseName} · 期末复习汇编`)
  const [preset, setPreset] = useState<ComposePreset | null>(null)
  const [outputFormat, setOutputFormat] = useState<ComposeOutputFormat>('html')
  const [includeToc, setIncludeToc] = useState(true)
  const [includePageNumbers, setIncludePageNumbers] = useState(true)
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')
  const [result, setResult] = useState<ComposeExportResponse | null>(null)
  const [questions, setQuestions] = useState<QuizQuestionItem[]>([])
  const [questionLimit, setQuestionLimit] = useState(0)
  const [loadingQuestions, setLoadingQuestions] = useState(false)
  const [questionError, setQuestionError] = useState('')

  const selectedIds = useMemo(() => new Set(selected.map(selectionKey)), [selected])
  const concise = preset === 'concise-quiz'
  const activeItems = selected.filter(item => concise || 'doc' in item)
  const full = activeItems.length >= MAX_ITEMS
  const activePreset = PRESETS.find(item => item.id === preset)

  function addDoc(doc: KbDocumentSummary) {
    if (full || selectedIds.has(`doc:${doc.doc_id}`)) return
    setSelected(prev => [...prev, { doc, pageRanges: '' }])
  }

  function remove(key: string) {
    setSelected(prev => prev.filter(item => selectionKey(item) !== key))
  }

  function move(idx: number, delta: -1 | 1) {
    const nextIdx = idx + delta
    if (nextIdx < 0 || nextIdx >= activeItems.length) return
    setSelected(prev => {
      const copy = [...prev]
      const from = copy.indexOf(activeItems[idx])
      const to = copy.indexOf(activeItems[nextIdx])
      const item = copy[from]
      copy[from] = copy[to]
      copy[to] = item
      return copy
    })
  }

  /** 从本课题库读取真实题目，导出时只提交题号。 */
  async function loadQuestions(limit: number) {
    setLoadingQuestions(true)
    setQuestionError('')
    try {
      setQuestions(await api<QuizQuestionItem[]>(coursePath(courseSlug, `quiz/questions?mode=all&limit=${limit}`)))
      setQuestionLimit(limit)
    } catch (cause) {
      setQuestionError(cause instanceof Error ? cause.message : '加载自测题失败。')
    } finally {
      setLoadingQuestions(false)
    }
  }

  function choosePreset(next: ComposePreset | null) {
    setPreset(next)
    setError('')
    if (next === 'concise-quiz' && !questionLimit && !loadingQuestions) void loadQuestions(MAX_ITEMS)
  }

  /** 批量加入当前已载入的题目，遵守单次汇编 100 项的接口上限。 */
  function addQuestions() {
    const available = questions.filter(question => !selectedIds.has(`question:${question.id}`))
    setSelected(prev => [...prev, ...available.slice(0, MAX_ITEMS - activeItems.length).map(question => ({ question }))])
  }

  async function runCompose() {
    if (!activeItems.length || activeItems.length > MAX_ITEMS || submitting) return
    setSubmitting(true)
    setError('')
    setResult(null)
    try {
      const items: ComposeItemInput[] = activeItems.map(item => 'doc' in item
        ? { type: 'kb_doc', doc_id: item.doc.doc_id, title: item.doc.title, page_ranges: item.pageRanges.trim() }
        : { type: 'question', question_id: item.question.id })
      const payload: ComposeExportRequest = {
        items,
        ...(preset ? { preset } : { output_format: outputFormat }),
        title: title.trim() || `${courseName} · 资料汇编`,
        include_toc: includeToc,
        include_page_numbers: includePageNumbers,
        paper: 'A4',
      }
      const resp = await api<ComposeExportResponse>(coursePath(courseSlug, 'compose'), 'POST', payload)
      setResult(resp)
    } catch (err) {
      setError(err instanceof Error ? err.message : '汇编导出失败')
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <Modal title="双轨汇编导出工作台 (doc_composer)" onClose={onClose}>
      <div className="compose-grid">
        <section className="compose-pane">
          <h3>1. 选择本课知识库资料 ({docs.length})</h3>
          {!docs.length && <p className="muted">当前没有可选的知识库资料。</p>}
          <ul className="compose-source-list">
            {docs.map(doc => {
              const added = selectedIds.has(`doc:${doc.doc_id}`)
              return (
                <li key={doc.doc_id} className="compose-source-row">
                  <div>
                    <strong>{doc.title}</strong>
                    <small className="muted">{doc.category_label} · {doc.preview_kind.toUpperCase()}</small>
                  </div>
                  <button
                    type="button"
                    className="btn compact"
                    disabled={added || full || submitting}
                    onClick={() => addDoc(doc)}
                  >
                    {added ? <><Check size={13} /> 已选</> : <><Plus size={13} /> 加入</>}
                  </button>
                </li>
              )
            })}
          </ul>
          {concise && <>
            <h3>本课自测题</h3>
            {loadingQuestions && <p className="muted" role="status">正在读取自测题…</p>}
            {questionError && <p className="error" role="alert">{questionError} <button type="button" className="btn compact"
              disabled={loadingQuestions} onClick={() => void loadQuestions(questionLimit + MAX_ITEMS)}>重试</button></p>}
            {!loadingQuestions && !questionError && questionLimit > 0 && !questions.length && <p className="muted">本课暂无自测题。</p>}
            {!!questions.length && <>
              <button type="button" className="btn compact" disabled={full || submitting || questions.every(question => selectedIds.has(`question:${question.id}`))}
                onClick={addQuestions}>加入已加载的题目（剩余 {Math.max(0, MAX_ITEMS - activeItems.length)} 项）</button>
              <ul className="compose-source-list">{questions.map(question => {
                const key = `question:${question.id}`
                const added = selectedIds.has(key)
                return <li className="compose-source-row" key={key}><label className="compose-question-choice">
                  <input type="checkbox" checked={added} disabled={submitting || (!added && full)}
                    onChange={event => event.target.checked ? setSelected(prev => [...prev, { question }]) : remove(key)} />
                  <span><strong>#{question.id}</strong> {question.stem}</span>
                </label></li>
              })}</ul>
              {questions.length === questionLimit && !questionError && <button type="button" className="btn compact" disabled={loadingQuestions}
                onClick={() => void loadQuestions(questionLimit + MAX_ITEMS)}>加载更多题目</button>}
            </>}
          </>}
        </section>

        <section className="compose-pane">
          <h3>2. 排序、页码范围与导出格式 ({activeItems.length}/{MAX_ITEMS} 项)</h3>
          <label className="field">导出模式
            <select value={preset ?? ''} disabled={submitting} onChange={event => choosePreset((event.target.value || null) as ComposePreset | null)}>
              <option value="">标准双轨模式（不使用预设）</option>
              {PRESETS.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}
            </select>
          </label>
          {activePreset && <p className="muted compose-preset-description">{activePreset.description}</p>}
          <label className="field">
            汇编文档标题
            <input value={title} onChange={e => setTitle(e.target.value)} maxLength={120} />
          </label>
          {!preset && <label className="field">
            导出格式
            <select value={outputFormat} onChange={e => setOutputFormat(e.target.value as typeof outputFormat)}>
              {FORMAT_OPTIONS.map(opt => (
                <option key={opt.id} value={opt.id}>{opt.label} — {opt.track}</option>
              ))}
            </select>
          </label>}

          <div className="compose-toggles">
            <label className="bili-watch">
              <input type="checkbox" checked={includeToc} onChange={e => setIncludeToc(e.target.checked)} />
              生成目录 / PDF 书签 TOC
            </label>
            <label className="bili-watch">
              <input type="checkbox" checked={includePageNumbers} onChange={e => setIncludePageNumbers(e.target.checked)} />
              写入统一页码
            </label>
          </div>

          <ul className="compose-order-list">
            {activeItems.length === 0 && <li className="muted">请加入至少 1 {concise ? '项资料或题目' : '份资料'}。</li>}
            {activeItems.map((item, idx) => (
              <li key={selectionKey(item)} className="compose-order-row">
                <div className="compose-order-head">
                  <span>{idx + 1}. <strong>{'doc' in item ? item.doc.title : `#${item.question.id} ${item.question.stem}`}</strong></span>
                  <div className="compose-order-actions">
                    <button type="button" className="icon-btn" aria-label="上移" disabled={submitting || idx === 0} onClick={() => move(idx, -1)}><ArrowUp size={14} /></button>
                    <button type="button" className="icon-btn" aria-label="下移" disabled={submitting || idx === activeItems.length - 1} onClick={() => move(idx, 1)}><ArrowDown size={14} /></button>
                    <button type="button" className="icon-btn" aria-label="移除" disabled={submitting} onClick={() => remove(selectionKey(item))}><Trash2 size={14} /></button>
                  </div>
                </div>
                {'doc' in item && (item.doc.preview_kind === 'pdf' || item.doc.preview_kind === 'office' || (!preset && outputFormat === 'merge_pdf')) && (
                  <label className="field">
                    页码范围（可选，如 1-3,5）
                    <input
                      value={item.pageRanges}
                      disabled={submitting}
                      placeholder="留空导出全部页"
                      onChange={e => {
                        const val = e.target.value
                        setSelected(prev => prev.map(entry => entry === item ? { ...item, pageRanges: val } : entry))
                      }}
                    />
                  </label>
                )}
              </li>
            ))}
          </ul>
          {full && <p className="muted">每次最多汇编 {MAX_ITEMS} 项。</p>}
          {activeItems.length > MAX_ITEMS && <p className="error" role="alert">请移除多出的条目后再导出。</p>}

          {error && <p className="error" role="alert">{error}</p>}

          <div className="compose-footer">
            <button
              type="button"
              className="btn primary"
              disabled={!activeItems.length || activeItems.length > MAX_ITEMS || submitting}
              onClick={() => void runCompose()}
            >
              <FileStack size={15} /> {submitting ? '正在汇编导出…' : '立即生成导出文件'}
            </button>
          </div>

          {result && (
            <div className="compose-result" role="status">
              <div>
                <strong>导出完成：{result.filename}</strong>
                <small className="muted">
                  请求格式：{result.requested_format} · 实际产出：{result.actual_format}
                  {result.metadata?.font?.family ? ` · 字体：${result.metadata.font.family}` : ''}
                </small>
              </div>
              {result.warnings.length > 0 && (
                <p className="kb-warn-banner">{result.warnings.join('；')}</p>
              )}
              {result.download_url && (
                <a className="btn primary compact" href={result.download_url} download={result.filename}>
                  <Download size={14} /> 下载主文件
                </a>
              )}
              {result.extra_artifacts?.filter(artifact => artifact.download_url).map(artifact =>
                <a className="btn compact" key={artifact.download_url} href={artifact.download_url} download={artifact.filename}>
                  <Download size={14} /><span>{artifact.filename}</span>
                </a>)}
            </div>
          )}
        </section>
      </div>
    </Modal>
  )
}
