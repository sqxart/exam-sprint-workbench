import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  BookOpen, Check, Code2, Copy, Download, Eye, FileCode2, FileSpreadsheet, FileStack, FileText, FolderTree,
  Maximize2, Minimize2, RefreshCw, RotateCcw, RotateCw, Search, Sparkles, ZoomIn, ZoomOut,
} from 'lucide-react'
import { api, copyText, coursePath } from '../api'
import AssignmentPacketBox from '../components/AssignmentPacketBox'
import ComposeDrawer from '../components/ComposeDrawer'
import CourseDirectivesCard from '../components/CourseDirectivesCard'
import CourseSyncModal from '../components/CourseSyncModal'
import PdfPreviewModal, { ImagePreviewButton } from '../components/PdfPreviewModal'
import RichMarkdownView, { highlightSourceCode } from '../components/RichMarkdownView'
import type {
  KbDocumentAttachment, KbDocumentDetail, KbDocumentSummary, KbOfficePreviewMeta, KbPreviewKind, PromptEnvelopeResponse, WorkspaceProps,
} from '../types'

const categoryTabs = [
  { id: 'all', label: '全部' },
  { id: 'textbook', label: '教材' },
  { id: 'material', label: '资料' },
  { id: 'extracted', label: '解压文件' },
  { id: 'notice', label: '通知' },
  { id: 'assignment', label: '作业' },
  { id: 'replay', label: '回放转写' },
]

const kindBadgeLabel: Record<KbPreviewKind, string> = {
  pdf: 'PDF',
  office: 'Office',
  markdown_text: '文本',
  image: '图片',
  code_notebook: '代码',
  archive: '压缩包',
}

const assignmentStatusLabels: Record<string, string> = {
  graded: '已批改', submitted: '已提交', unsubmitted: '未提交', overdue: '已逾期', pending: '待处理',
}

/** 文件大小按常用单位显示，兼容接口省略大小的旧记录。 */
function attachmentSize(size?: number) {
  if (size === undefined || !Number.isFinite(size) || size < 0) return ''
  if (size < 1024) return `${size} B`
  if (size < 1024 ** 2) return `${(size / 1024).toFixed(1)} KB`
  return `${(size / 1024 ** 2).toFixed(1)} MB`
}

/** 在正文下呈现附件，并沿用阅览室的站内预览组件。 */
function DocumentAttachments({ attachments }: { attachments: KbDocumentAttachment[] }) {
  const [pdf, setPdf] = useState<{ attachment: KbDocumentAttachment; title: string } | null>(null)
  return <section className="kb-attachments-section">
    <h3>附件与原题材料 ({attachments.length})</h3>
    <div className="kb-att-gallery">
      {attachments.map(att => {
        const name = att.original_name || `附件 ${att.index + 1}`
        if (att.status === 'unresolved') return <article key={att.index} className="kb-att-unresolved">
          <strong>{att.original_name || '未命名内嵌附件'}</strong>
          <p>{att.reason || '原平台内嵌对象或外链受限，无法直接下载实体文件'}</p>
        </article>

        if (att.preview_kind === 'image') return <article key={att.index} className="kb-att-img-card">
          <ImagePreviewButton url={att.file_url} title={name}>
            <img src={att.file_url} alt={name} loading="lazy" />
          </ImagePreviewButton>
          <div className="kb-att-caption"><strong>{name}</strong><a href={att.download_url} download>下载</a></div>
        </article>

        return <article key={att.index} className="kb-att-file-card">
          <strong>{name}</strong>
          <div className="kb-att-caption">
            <span className={`kb-kind-badge ${att.preview_kind}`}>{att.preview_kind ? kindBadgeLabel[att.preview_kind] : '文件'}</span>
            <small className="muted">{attachmentSize(att.size_bytes)}</small>
          </div>
          <div className="kb-preview-controls">
            {att.preview_kind === 'pdf' && <button type="button" className="btn compact"
              onClick={() => setPdf({ attachment: att, title: name })}>站内预览</button>}
            <a className="btn compact" href={att.download_url} download>下载附件</a>
          </div>
        </article>
      })}
    </div>
    {pdf && <PdfPreviewModal kind="pdf" url={pdf.attachment.file_url} downloadUrl={pdf.attachment.download_url}
      title={pdf.title} onClose={() => setPdf(null)} />}
  </section>
}

/** 三栏阅览室集中呈现课程资料、附件、归档子文件及出处。 */
export default function KbReaderView({ course, onRefresh, pendingKbTarget, onConsumeKbTarget }: WorkspaceProps) {
  const [category, setCategory] = useState('all')
  const [query, setQuery] = useState('')
  const [searchInput, setSearchInput] = useState('')
  const [docs, setDocs] = useState<KbDocumentSummary[]>([])
  const [counts, setCounts] = useState<Record<string, number>>({})
  const [selectedId, setSelectedId] = useState('')
  const [detail, setDetail] = useState<KbDocumentDetail | null>(null)
  const [officeMeta, setOfficeMeta] = useState<KbOfficePreviewMeta | null>(null)
  const [pdfViewMode, setPdfViewMode] = useState<'embed' | 'text'>('embed')
  const [pdfPage, setPdfPage] = useState(1)
  const [previewDocId, setPreviewDocId] = useState('')
  const [imgZoom, setImgZoom] = useState(1)
  const [imgRotate, setImgRotate] = useState(0)
  const [loadingList, setLoadingList] = useState(true)
  const [loadingDoc, setLoadingDoc] = useState(false)
  const [error, setError] = useState('')
  const [mobilePane, setMobilePane] = useState<'tree' | 'preview' | 'ai'>('tree')
  const [composeOpen, setComposeOpen] = useState(false)
  const [syncOpen, setSyncOpen] = useState(false)
  const [detailRevision, setDetailRevision] = useState(0)
  const [pendingPage, setPendingPage] = useState<number | null>(null)
  const listRevision = useRef(0)

  const [taskKind, setTaskKind] = useState<'explain' | 'summarize' | 'formula_normalize' | 'check_solution'>('explain')
  const [instruction, setInstruction] = useState('')
  const [envelopeResp, setEnvelopeResp] = useState<PromptEnvelopeResponse | null>(null)
  const [copyStatus, setCopyStatus] = useState('')

  const loadList = useCallback(async () => {
    const request = ++listRevision.current
    setLoadingList(true); setError('')
    try {
      const qs = new URLSearchParams()
      if (category !== 'all') qs.set('category', category)
      if (query.trim()) qs.set('q', query.trim())
      const res = await api<{ items: KbDocumentSummary[]; categories: Record<string, number> }>(
        coursePath(course.slug, `kb/documents${qs.toString() ? `?${qs.toString()}` : ''}`),
      )
      if (request !== listRevision.current) return
      setDocs(res.items)
      setCounts(res.categories || {})
      setSelectedId(prev => (prev && res.items.some(i => i.doc_id === prev) ? prev : res.items[0]?.doc_id ?? ''))
    } catch (err) {
      if (request === listRevision.current) setError(err instanceof Error ? err.message : '加载知识库列表失败')
    } finally {
      if (request === listRevision.current) setLoadingList(false)
    }
  }, [course.slug, category, query])

  useEffect(() => {
    setDetail(null)
    setOfficeMeta(null)
    setEnvelopeResp(null)
    void loadList()
    return () => { listRevision.current++ }
  }, [loadList])

  useEffect(() => {
    if (!pendingKbTarget || pendingKbTarget.courseSlug !== course.slug) return
    setCategory('all')
    setQuery('')
    setSearchInput('')
    setSelectedId(pendingKbTarget.docId)
    setPendingPage(pendingKbTarget.page ?? null)
    setMobilePane('preview')
    onConsumeKbTarget?.()
  }, [pendingKbTarget, course.slug, onConsumeKbTarget])

  useEffect(() => {
    if (!selectedId) {
      setDetail(null)
      setOfficeMeta(null)
      return
    }
    let active = true
    setLoadingDoc(true)
    setOfficeMeta(null)
    setPreviewDocId('')
    setPdfPage(pendingPage && pendingPage > 0 ? pendingPage : 1)
    setPendingPage(null)
    setImgZoom(1)
    setImgRotate(0)
    setEnvelopeResp(null)
    setCopyStatus('')
    api<KbDocumentDetail>(coursePath(course.slug, `kb/documents/${encodeURIComponent(selectedId)}`))
      .then(async res => {
        if (!active) return
        setDetail(res)
        setPdfViewMode(res.has_file ? 'embed' : 'text')
        if (res.preview_kind === 'office' && res.office_preview_url) {
          try {
            const meta = await api<KbOfficePreviewMeta>(res.office_preview_url)
            if (active) setOfficeMeta(meta)
          } catch (officeErr) {
            if (active) {
              setOfficeMeta({
                mode: 'simplified_markdown',
                is_simplified: true,
                notice: officeErr instanceof Error ? officeErr.message : 'Office 预览降级为纯文本',
                markdown: res.content_text || '暂无可提取正文。',
                cached: false,
              })
            }
          }
        }
      })
      .catch(err => {
        if (active) setError(err instanceof Error ? err.message : '加载文档详情失败')
      })
      .finally(() => {
        if (active) setLoadingDoc(false)
      })
    return () => { active = false }
  }, [course.slug, selectedId, detailRevision])

  const highlightedCode = useMemo(() => {
    if (!detail || detail.preview_kind !== 'code_notebook' || detail.code_language === 'ipynb') return ''
    return highlightSourceCode(detail.content_text || '', detail.code_language)
  }, [detail])

  async function generateAndCopyEnvelope() {
    if (!detail) return
    setCopyStatus(''); setError('')
    try {
      const res = await api<PromptEnvelopeResponse>(coursePath(course.slug, 'kb/prompt-envelope'), 'POST', {
        task_kind: taskKind,
        instruction_markdown: instruction.trim(),
        doc_id: detail.doc_id,
      })
      setEnvelopeResp(res)
      await copyText(res.formatted_prompt)
      setCopyStatus('已复制 PromptEnvelope 至剪贴板（零 API Key）')
    } catch (err) {
      setError(err instanceof Error ? err.message : '生成 PromptEnvelope 失败')
    }
  }

  /** 归档子文件可从预览区直接进入，无需切回目录。 */
  function pickDoc(docId: string) {
    setSelectedId(docId)
    setMobilePane('preview')
  }

  /** 导入后刷新列表、当前预览与课程档案。 */
  async function refreshAfterImport() {
    await loadList()
    setDetailRevision(v => v + 1)
    await onRefresh()
  }

  const assignment = detail?.assignment_meta

  return <div className="kb-reader-page">
    <header className="view-header">
      <div>
        <h1>统一知识库阅览室</h1>
        <p>{course.name} · 阅览课程资料、查看附件与归档文件，支持汇编导出</p>
      </div>
      <div className="demo-cta-row">
        <button type="button" className="btn primary compact" onClick={() => setComposeOpen(true)}>
          <FileStack size={15} /> 汇编导出工作台
        </button>
        <button type="button" className="btn compact" onClick={() => setSyncOpen(true)}><RefreshCw size={15} /> 同步 / 导入资料</button>
        <div className="kb-mobile-switcher segmented" role="tablist" aria-label="移动视图切换">
        <button type="button" role="tab" aria-selected={mobilePane === 'tree'} onClick={() => setMobilePane('tree')}>
          <FolderTree size={14} /> 目录 ({docs.length})
        </button>
        <button type="button" role="tab" aria-selected={mobilePane === 'preview'} onClick={() => setMobilePane('preview')}>
          <Eye size={14} /> 预览
        </button>
        <button type="button" role="tab" aria-selected={mobilePane === 'ai'} onClick={() => setMobilePane('ai')}>
          <Sparkles size={14} /> AI 信封与规程
        </button>
      </div>
      </div>
    </header>

    {error && <p className="error" role="alert">{error}</p>}

    <div className="kb-three-col" data-mobile-pane={mobilePane}>
      {/* 左栏：课程分类筛选树 + 课内全文检索 */}
      <aside className="panel kb-col-left" aria-label="知识库资料树">
        <form className="kb-search-box" onSubmit={e => { e.preventDefault(); setQuery(searchInput) }}>
          <Search size={15} />
          <input type="search" value={searchInput} onChange={e => setSearchInput(e.target.value)}
            placeholder="课内中文检索（回车搜索）" aria-label="课内检索" />
          {query && <button type="button" className="btn compact" onClick={() => { setSearchInput(''); setQuery('') }}>清空</button>}
        </form>

        <div className="kb-cat-pills" role="group" aria-label="来源分类筛选">
          {categoryTabs.map(tab => {
            const totalAll = Object.values(counts).reduce((a, b) => a + b, 0)
            const count = tab.id === 'all' ? totalAll : (counts[tab.id] ?? 0)
            return <button key={tab.id} type="button" className={category === tab.id ? 'kb-cat active' : 'kb-cat'}
              onClick={() => setCategory(tab.id)}>
              <span>{tab.label}</span><small>{count}</small>
            </button>
          })}
        </div>

        <div className="kb-doc-list">
          {loadingList ? <p className="muted">正在索引文档…</p> : docs.length === 0 ? (
            <p className="muted">当前筛选下暂无文档。</p>
          ) : docs.map(doc => (
            <button key={doc.doc_id} type="button"
              className={doc.doc_id === selectedId ? 'kb-doc-item active' : 'kb-doc-item'}
              onClick={() => pickDoc(doc.doc_id)}>
              <div className="kb-doc-item-top">
                <span className={`kb-kind-badge ${doc.preview_kind}`}>{kindBadgeLabel[doc.preview_kind]}</span>
                <strong>{doc.title}</strong>
              </div>
              <small>{doc.category_label}{doc.anchor ? ` · ${doc.anchor}` : ''}</small>
              {(doc.attachment_count ?? 0) > 0 && <small>
                · 含 {doc.attachment_count} 个附件{doc.ready_attachment_count === 0 && ' · 待查看说明'}
              </small>}
            </button>
          ))}
        </div>
      </aside>

      {/* 中栏：文档、归档与附件预览 */}
      <section className="panel kb-col-center" aria-label="文档预览区">
        {loadingDoc ? (
          <p className="loading-state" role="status">正在加载文档预览…</p>
        ) : !detail ? (
          <div className="blank-state">
            <BookOpen size={28} />
            <h2>选择左侧任意资料开始阅览</h2>
            <p>支持 PDF 双模切换、Office 安全转 PDF 与简化降级、KaTeX/Mermaid 渲染、图片缩放旋转及 Notebook。</p>
          </div>
        ) : (
          <div className="kb-preview-shell">
            <div className="kb-preview-toolbar">
              <div className="kb-preview-title">
                <span className={`kb-kind-badge ${detail.preview_kind}`}>{kindBadgeLabel[detail.preview_kind]}</span>
                <h2>{detail.title}</h2>
              </div>
              <div className="kb-preview-controls">
                {detail.download_url && <a className="btn compact" href={detail.download_url} download><Download size={14} /> 下载原件</a>}
                {detail.preview_kind === 'pdf' && detail.has_file && (
                  <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'center' }}>
                    <div className="segmented" role="group" aria-label="PDF 预览模式">
                      <button type="button" aria-pressed={pdfViewMode === 'embed'} onClick={() => setPdfViewMode('embed')}>
                        原件 PDF
                      </button>
                      <button type="button" aria-pressed={pdfViewMode === 'text'} onClick={() => setPdfViewMode('text')}>
                        提取纯文本 ({detail.pages.length}页)
                      </button>
                    </div>
                    <button type="button" className="btn compact" onClick={() => setPreviewDocId(detail.doc_id)}>放大预览</button>
                    {previewDocId === detail.doc_id && <PdfPreviewModal title={detail.title}
                      url={`${detail.file_url}#page=${pdfPage}`} downloadUrl={detail.download_url || detail.file_url}
                      onClose={() => setPreviewDocId('')} />}
                  </div>
                )}
                {detail.preview_kind === 'image' && (
                  <div className="kb-img-controls">
                    <button type="button" className="btn compact" onClick={() => setImgZoom(z => Math.max(0.25, z - 0.25))} aria-label="缩小"><ZoomOut size={14} /></button>
                    <span className="muted">{Math.round(imgZoom * 100)}%</span>
                    <button type="button" className="btn compact" onClick={() => setImgZoom(z => Math.min(3, z + 0.25))} aria-label="放大"><ZoomIn size={14} /></button>
                    <button type="button" className="btn compact" onClick={() => setImgRotate(r => (r - 90) % 360)} aria-label="逆时针旋转"><RotateCcw size={14} /></button>
                    <button type="button" className="btn compact" onClick={() => setImgRotate(r => (r + 90) % 360)} aria-label="顺时针旋转"><RotateCw size={14} /></button>
                    <button type="button" className="btn compact" onClick={() => { setImgZoom(1); setImgRotate(0) }} aria-label="适应窗口">
                      {imgZoom === 1 && imgRotate === 0 ? <Maximize2 size={14} /> : <Minimize2 size={14} />} 重置
                    </button>
                  </div>
                )}
              </div>
            </div>

            {(detail.published_at || assignment) && <div className="kb-doc-meta-strip">
              {detail.published_at && <span>发布时间 {detail.published_at}</span>}
              {assignment?.status && <span className="kb-meta-pill">{assignmentStatusLabels[assignment.status] ?? assignment.status}</span>}
              {assignment?.score != null && <span className="kb-meta-pill">得分 {assignment.score}</span>}
              {assignment?.timed && <span className="kb-meta-pill">限时</span>}
              {(assignment?.deadline_at || assignment?.deadline_countdown_raw) &&
                <span>截止 {assignment.deadline_at || assignment.deadline_countdown_raw}</span>}
              {assignment?.redo_remaining != null && <span className="kb-meta-pill">剩余重做 {assignment.redo_remaining} 次</span>}
            </div>}

            <div className={`kb-preview-stage${detail.preview_kind === 'archive' || detail.preview_kind === 'markdown_text' ? ' kb-preview-stage-compact' : ''}`}>
              {detail.preview_kind === 'archive' && <section className="kb-archive-panel">
                <p>{detail.archive_status === 'extracted' ? '该归档已安全解压。' : '当前为归档原件，未解压或不含可提取子文件，可下载原件查看。'}</p>
                {!!detail.extracted_children?.length && <div className="kb-children-grid" aria-label="归档子文件">
                  {detail.extracted_children.map(child => <button key={child.doc_id} type="button" className="btn compact"
                    onClick={() => pickDoc(child.doc_id)}>
                    <span className={`kb-kind-badge ${child.preview_kind}`}>{kindBadgeLabel[child.preview_kind]}</span>
                    <span>{child.title}</span>
                  </button>)}
                </div>}
              </section>}
              {detail.preview_kind === 'pdf' && (
                pdfViewMode === 'embed' && detail.file_url ? (
                  <div className="kb-pdf-embed-wrap">
                    <iframe key={`${detail.doc_id}-${pdfPage}`} title={detail.title} src={`${detail.file_url}#page=${pdfPage}`} className="kb-pdf-iframe" />
                    {detail.pages.length > 0 && (
                      <div className="kb-page-jump">
                        <span>页码定位：</span>
                        {detail.pages.slice(0, 20).map(p => (
                          <button key={p.page_num} type="button" className={pdfPage === p.page_num ? 'btn primary compact' : 'btn compact'}
                            onClick={() => setPdfPage(p.page_num)}>P.{p.page_num}</button>
                        ))}
                      </div>
                    )}
                  </div>
                ) : (
                  <div className="kb-pdf-text-pages">
                    {detail.pages.length > 0 ? detail.pages.map(p => (
                      <article key={p.page_num} className="kb-pdf-page-card">
                        <header><strong>第 {p.page_num} 页</strong></header>
                        <pre>{p.text || '（本页为扫描图像，无可提取纯文本）'}</pre>
                      </article>
                    )) : <RichMarkdownView content={detail.content_text || '暂无纯文本内容。'} />}
                  </div>
                )
              )}

              {detail.preview_kind === 'office' && (
                officeMeta ? (
                  officeMeta.mode === 'pdf' && officeMeta.pdf_url ? (
                    <iframe title={detail.title} src={officeMeta.pdf_url} className="kb-pdf-iframe" />
                  ) : (
                    <div className="kb-simplified-office">
                      <div className="kb-warn-banner" role="status">
                        <FileSpreadsheet size={16} /> <strong>简化预览</strong> · {officeMeta.notice}
                      </div>
                      <RichMarkdownView content={officeMeta.markdown || detail.content_text} />
                    </div>
                  )
                ) : <p className="loading-state" role="status">正在准备 Office 安全预览（首次转换可能需数十秒）…</p>
              )}

              {detail.preview_kind === 'markdown_text' && (
                <RichMarkdownView content={detail.content_text || '暂无正文内容。'} />
              )}

              {detail.preview_kind === 'image' && (
                detail.file_url ? (
                  <div className="kb-image-viewport">
                    <img src={detail.file_url} alt={detail.title}
                      style={{ transform: `scale(${imgZoom}) rotate(${imgRotate}deg)` }} />
                  </div>
                ) : <p className="muted">图片原件路径不可用。</p>
              )}

              {detail.preview_kind === 'code_notebook' && (
                detail.code_language === 'ipynb' && detail.notebook_cells.length > 0 ? (
                  <div className="kb-notebook">
                    {detail.notebook_cells.map((cell, idx) => (
                      <div key={idx} className={`kb-nb-cell ${cell.cell_type}`}>
                        <div className="kb-nb-badge"><Code2 size={13} /> {cell.cell_type} [{idx + 1}]</div>
                        {cell.cell_type === 'markdown' ? (
                          <RichMarkdownView content={cell.source} />
                        ) : (
                          <>
                            <pre className="kb-code-block"><code className="hljs"
                              dangerouslySetInnerHTML={{ __html: highlightSourceCode(cell.source, 'python') }} /></pre>
                            {cell.outputs.length > 0 && (
                              <pre className="kb-nb-output">{cell.outputs.join('\n')}</pre>
                            )}
                          </>
                        )}
                      </div>
                    ))}
                  </div>
                ) : (
                  <div className="kb-source-code">
                    <div className="kb-nb-badge"><FileCode2 size={13} /> {detail.code_language || 'code'}</div>
                    <pre className="kb-code-block"><code className="hljs"
                      dangerouslySetInnerHTML={{ __html: highlightedCode }} /></pre>
                  </div>
                )
              )}
            </div>
            {!!detail.attachments?.length && <DocumentAttachments key={detail.doc_id} attachments={detail.attachments} />}
          </div>
        )}
      </section>

      {/* 右栏：出处锚点元数据 + 一键复制 PromptEnvelope（零 API Key） */}
      <aside className="panel kb-col-right" aria-label="元数据与 PromptEnvelope 助学">
        {!detail ? (
          <p className="muted">选中文档后，可查看出处锚点并一键复制 PromptEnvelope 给外部免费 AI。</p>
        ) : (
          <div className="kb-meta-stack">
            <section className="kb-meta-box">
              <h3><FileText size={15} /> 出处与元数据</h3>
              <dl>
                <div><dt>分类</dt><dd>{detail.category_label}</dd></div>
                <div><dt>可信等级</dt><dd>{detail.trust_level}</dd></div>
                <div><dt>位置锚点</dt><dd>{detail.anchor || '—'}</dd></div>
                {detail.sha256 && <div><dt>SHA-256</dt><dd><code>{detail.sha256.slice(0, 16)}…</code></dd></div>}
              </dl>
            </section>

            <section className="kb-ai-box">
              <h3><Sparkles size={15} /> 零 API Key 外部 AI 助学</h3>
              <p className="muted">一键生成符合 CourseKit 契约的 <code>PromptEnvelope v1.0</code> 并复制到剪贴板，永不含任何密钥。</p>
              <label className="field">任务类型
                <select value={taskKind} onChange={e => setTaskKind(e.target.value as typeof taskKind)}>
                  <option value="explain">概念讲解 (explain)</option>
                  <option value="summarize">要点浓缩 (summarize)</option>
                  <option value="formula_normalize">公式推导规范化 (formula_normalize)</option>
                  <option value="check_solution">解答核查 (check_solution)</option>
                </select>
              </label>
              <label className="field">补充提问（可选）
                <textarea rows={3} value={instruction} onChange={e => setInstruction(e.target.value)}
                  placeholder="如：请结合本校考纲边界，用通俗例题帮我理顺这页的推导步骤" />
              </label>
              <button type="button" className="btn primary" onClick={() => void generateAndCopyEnvelope()}>
                {copyStatus ? <Check size={15} /> : <Copy size={15} />} 一键复制 PromptEnvelope
              </button>
              {copyStatus && <p className="quiz-notice" role="status">{copyStatus}</p>}
              {envelopeResp && (
                <details className="kb-envelope-preview" open>
                  <summary>信封预览（clipboard 模式 · 无密钥）</summary>
                  <pre>{envelopeResp.formatted_prompt.slice(0, 800)}{envelopeResp.formatted_prompt.length > 800 ? '\n…' : ''}</pre>
                </details>
              )}
            </section>

            {(detail.category === 'assignment' || detail.kind === 'inbox_assignment') && detail.ref_id && (
              <section className="kb-meta-box">
                <h3><FileText size={15} /> 跨项目作业包交接</h3>
                <AssignmentPacketBox courseSlug={course.slug} source="inbox_item" itemId={detail.ref_id} />
              </section>
            )}
          </div>
        )}
        <CourseDirectivesCard course={course} compact />
      </aside>
    </div>
    {composeOpen && (
      <ComposeDrawer
        key={course.slug}
        courseSlug={course.slug}
        courseName={course.name}
        docs={docs}
        onClose={() => setComposeOpen(false)}
      />
    )}
    {syncOpen && <CourseSyncModal key={course.slug} courseSlug={course.slug} courseName={course.name}
      onClose={() => setSyncOpen(false)} onSynced={refreshAfterImport} />}
  </div>
}
