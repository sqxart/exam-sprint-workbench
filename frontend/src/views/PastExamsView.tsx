import { useEffect, useRef, useState, type FormEvent } from 'react'
import { Download, FileText, RefreshCw, Scissors, Upload } from 'lucide-react'
import { api, apiForm, coursePath, detectPastExamQuestions, splitPastExamToQuiz } from '../api'
import CornerEditorCanvas from '../components/CornerEditorCanvas'
import Modal from '../components/Modal'
import PdfPreviewModal from '../components/PdfPreviewModal'
import type {
  ChapterNode, PastExamDetectedBlock, PastExamDetectResponse, PastExamExtractRequest, PastExamPageItem,
  PastExamPageProcessRequest, PastExamPaperDetail, PastExamPaperSummary, PastExamQuestionItem, PastExamQuestionType,
  PastExamQuestionUpdate, PastExamSendRequest, PastExamSendResult, PastExamSplitBlockInput,
  PastExamSplitToQuizResult, Track1PdfResponse, Track2PdfResponse, WorkspaceProps,
} from '../types'

type RunAction = (label: string, work: () => Promise<string>) => Promise<void>
type PaperActions = { paper: PastExamPaperDetail; path: string; busy: boolean; run: RunAction; refresh: () => Promise<void> }
type Corners = NonNullable<PastExamPageProcessRequest['corners']>
type CleanSettings = Required<Pick<PastExamPageProcessRequest, 'remove_red' | 'remove_blue' | 'auto_deskew' | 'bleach_strength'>>
type PageDraft = CleanSettings & { corners: Corners | null }

// 与后端未检出纸边时的默认四角一致，原图各侧保留 1% 边距。
const defaultCorners: Corners = [[0.01, 0.01], [0.99, 0.01], [0.99, 0.99], [0.01, 0.99]]
const kindLabels: Record<PastExamQuestionType, string> = {
  single: '单选题', multi: '多选题', judge: '判断题', fill: '填空题', calc: '计算题', proof: '证明题', short_answer: '简答题',
}
const allowedFiles = '.jpg,.jpeg,.png,.webp,.zip,.pdf,.docx'

/** 空角点沿用后端自动找边，未经清洗的页面采用服务端的默认选项。 */
function pageDraft(page: PastExamPageItem): PageDraft {
  const options = page.options
  return {
    corners: page.corners.length === 4 ? [page.corners[0], page.corners[1], page.corners[2], page.corners[3]] : null,
    remove_red: typeof options.remove_red === 'boolean' ? options.remove_red : true,
    remove_blue: typeof options.remove_blue === 'boolean' ? options.remove_blue : false,
    auto_deskew: typeof options.auto_deskew === 'boolean' ? options.auto_deskew : true,
    bleach_strength: typeof options.bleach_strength === 'number' ? options.bleach_strength : 0.85,
  }
}

/** 四条相邻边的转向一致，才可按左上起点顺时针执行透视变换。 */
function validCorners(corners: Corners | null) {
  return !corners || corners.every(([ax, ay], index) => {
    const [bx, by] = corners[(index + 1) % 4]
    const [cx, cy] = corners[(index + 2) % 4]
    return (bx - ax) * (cy - by) - (by - ay) * (cx - bx) > 0
  })
}

/** 预览使用服务端内联响应，下载使用原有附件地址。 */
function PdfLinks({ url, title }: { url: string; title: string }) {
  const [open, setOpen] = useState(false)

  return <><div className="exam-actions">
    <button className="btn compact" type="button" onClick={() => setOpen(true)} aria-label={'预览 PDF · ' + title}>
      <FileText size={15} />预览 PDF</button>
    <a className="btn compact" href={url} download={title} aria-label={'下载' + title}><Download size={15} />下载 PDF</a>
  </div>{open && <PdfPreviewModal url={`${url}?inline=1`} title={title} downloadUrl={url} onClose={() => setOpen(false)} />}</>
}

/** 选择和拖入共用有序文件队列，按显示次序发送 multipart 的多个 files 字段。 */
function ImportPaper({ path, busy, run, onImported }: {
  path: string; busy: boolean; run: RunAction; onImported: (paper: PastExamPaperDetail) => void
}) {
  const [files, setFiles] = useState<File[]>([])
  const [error, setError] = useState('')
  const [dragging, setDragging] = useState(false)
  const [title, setTitle] = useState('')
  function addFiles(entries: File[]) {
    if (busy || !entries.length) return
    const unsupported = entries.find(file => !/\.(?:jpe?g|png|webp|zip|pdf|docx)$/i.test(file.name))
    if (unsupported) { setError('不支持此文件格式：' + unsupported.name); return }
    setError('')
    setFiles(old => [...old, ...entries])
    if (!title.trim() && !files.length) setTitle(entries[0].name.replace(/\.[^.]+$/, ''))
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!files.length || !title.trim()) { setError('请填写试卷标题并选择至少一份文件。'); return }
    setError('')
    const form = new FormData(event.currentTarget)
    form.set('title', title.trim())
    form.set('auto_process', String(form.has('auto_process')))
    files.forEach(file => form.append('files', file, file.name))
    await run('正在导入试卷…', async () => {
      const paper = await apiForm<PastExamPaperDetail>(path + '/upload', form)
      onImported(paper)
      return '已导入《' + paper.title + '》，共 ' + paper.page_count + ' 页。'
    })
  }
  return <form className="exam-section exam-import" onSubmit={submit}>
    <h2>导入往年真题卷</h2>
    <div className="form-grid exam-grid">
      <label className="field">试卷标题<input required name="title" value={title} onChange={e => setTitle(e.target.value)} disabled={busy} /></label>
      <label className="field">年份<input name="exam_year" inputMode="numeric" placeholder="如 2025" disabled={busy} /></label>
      <label className="field">学期<input name="semester" placeholder="如 秋季学期" disabled={busy} /></label>
      <label className="field">来源<input name="source_label" placeholder="如 学院资料室" disabled={busy} /></label>
    </div>
    <label className="field exam-drop" data-dragging={dragging}
      onDragOver={event => { event.preventDefault(); setDragging(true) }} onDragLeave={() => setDragging(false)}
      onDrop={event => { event.preventDefault(); setDragging(false); addFiles(Array.from(event.dataTransfer.files)) }}>
      选择文件或拖放至此<input type="file" accept={allowedFiles} multiple disabled={busy}
        onChange={event => { addFiles(Array.from(event.target.files ?? [])); event.target.value = '' }} />
      <small>JPG、JPEG、PNG、WebP、ZIP 图片包、PDF、DOCX，按文件顺序合成一卷。</small>
    </label>
    {!!files.length && <ol className="exam-files">{files.map((file, i) => <li key={i}><span>{file.name}</span>
      <button type="button" className="text-link" disabled={busy} aria-label={'移除第 ' + (i + 1) + ' 份文件'}
        onClick={() => setFiles(list => list.filter((_, index) => index !== i))}>移除</button></li>)}</ol>}
    <label><input type="checkbox" name="auto_process" defaultChecked disabled={busy} /> 导入时自动生成轨 1 清洗预览</label>
    {error && <p className="error" role="alert">{error}</p>}
    <div className="exam-actions"><button className="btn primary" disabled={busy || !files.length || !title.trim()}>
      <Upload size={16} />导入{files.length ? ' ' + files.length + ' 份文件' : '试卷'}</button></div>
  </form>
}

/** 逐页保存尚未应用的参数，生成整卷前先依页码落下这些校正。 */
function ScanPanel({ paper, busy, path, run, refresh }: PaperActions) {
  const [pageNum, setPageNum] = useState(paper.pages[0]?.page_num ?? 1)
  const [drafts, setDrafts] = useState<Record<number, PageDraft>>({})
  const [version, setVersion] = useState(Date.now)
  const page = paper.pages.find(item => item.page_num === pageNum) ?? paper.pages[0]
  if (!page) return <p className="empty">本卷尚无可清洗页面。</p>
  const draft = drafts[page.page_num] ?? pageDraft(page)
  const invalid = !validCorners(draft.corners)

  function change(patch: Partial<PageDraft>) {
    setDrafts(current => ({ ...current, [page.page_num]: { ...(current[page.page_num] ?? pageDraft(page)), ...patch } }))
  }
  async function process(num: number, next: PageDraft) {
    if (!validCorners(next.corners)) throw new Error('请将第 ' + num + ' 页四角沿纸边顺时针排列。')
    await api<PastExamPageItem>(path + '/pages/' + num + '/process', 'PATCH', next satisfies PastExamPageProcessRequest)
    setVersion(Date.now())
    setDrafts(current => { const remaining = { ...current }; delete remaining[num]; return remaining })
  }
  async function build() {
    await run('正在生成扫描印刷卷…', async () => {
      for (const [num, next] of Object.entries(drafts)) {
        if (!validCorners(next.corners)) { setPageNum(Number(num)); throw new Error('请先修正第 ' + num + ' 页的四角。') }
      }
      try {
        for (const [num, next] of Object.entries(drafts)) await process(Number(num), next)
        const result = await api<Track1PdfResponse>(path + '/build-track1', 'POST')
        return '已生成 ' + result.page_count + ' 页扫描印刷卷。'
      } finally { await refresh() }
    })
  }
  return <div className="exam-section">
    <div className="exam-actions"><h2>轨 1 · 扫描净化</h2>
      <label className="exam-page-select">页码 <select value={page.page_num} disabled={busy} onChange={e => setPageNum(Number(e.target.value))}>
        {paper.pages.map(item => <option key={item.id} value={item.page_num}>第 {item.page_num} 页{drafts[item.page_num] ? ' · 待应用' : ''}</option>)}
      </select> / {paper.page_count}</label></div>
    <div className="exam-compare">
      <section><h3>原图与纸张四角</h3><CornerEditorCanvas key={page.id} page={page} corners={draft.corners ?? defaultCorners}
        disabled={busy} onChange={corners => change({ corners })} />
        <button className="btn compact" disabled={busy} title="恢复距原图四边各 1% 的默认位置" onClick={() => change({ corners: defaultCorners })}>恢复默认四角</button>
      </section>
      <section><h3>净化预览</h3>{page.cleaned_image_url
        ? <img className="exam-preview" src={page.cleaned_image_url + '?v=' + version} alt={'第 ' + page.page_num + ' 页清洗结果'} />
        : <p className="empty">应用本页清洗后可对照预览。</p>}</section>
    </div>
    <div className="exam-checks">
      <label><input type="checkbox" checked={draft.remove_red} disabled={busy} onChange={e => change({ remove_red: e.target.checked })} /> 擦除红笔批改</label>
      <label><input type="checkbox" checked={draft.remove_blue} disabled={busy} onChange={e => change({ remove_blue: e.target.checked })} /> 擦除蓝笔手写</label>
      <label><input type="checkbox" checked={draft.auto_deskew} disabled={busy} onChange={e => change({ auto_deskew: e.target.checked })} /> 自动微角度纠偏</label>
    </div>
    <label className="field">去阴影漂白强度 · {Math.round(draft.bleach_strength * 100)}%
      <input type="range" min="0" max="100" step="1" disabled={busy} value={Math.round(draft.bleach_strength * 100)}
        onChange={event => change({ bleach_strength: Number(event.target.value) / 100 })} /></label>
    {invalid && <p className="error" role="alert">请沿纸张边缘依次摆放左上、右上、右下、左下四角，避免边线相交或重合。</p>}
    <div className="exam-actions">
      <button className="btn" disabled={busy || invalid} onClick={() => void run('正在重洗本页…', async () => {
        await process(page.page_num, draft)
        await refresh()
        return '第 ' + page.page_num + ' 页已重洗。'
      })}>实时应用并重洗本页</button>
      <button className="btn primary" disabled={busy || invalid} onClick={() => void build()}>生成轨 1 高保真 A4 300 DPI 扫描 PDF</button>
    </div>
    {paper.track1_pdf_url && <PdfLinks url={paper.track1_pdf_url} title="高保真扫描净化印刷卷.pdf" />}
  </div>
}

/** 校订直接作用于原卷题目；取消关联时发送显式的空章节编号。 */
function EditQuestion({ question, chapters, busy, onSave, onCancel }: {
  question: PastExamQuestionItem; chapters: ChapterNode[]; busy: boolean
  onSave: (changes: PastExamQuestionUpdate) => void; onCancel: () => void
}) {
  const [stem, setStem] = useState(question.stem)
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!stem.trim() || busy) return
    const data = new FormData(event.currentTarget)
    const chapter = String(data.get('chapter_id') ?? '')
    onSave({
      stem: stem.trim(), answer_text: String(data.get('answer_text') ?? ''), analysis_text: String(data.get('analysis_text') ?? ''),
      question_type: data.get('question_type') as PastExamQuestionType, chapter_id: chapter ? Number(chapter) : null,
    })
  }
  return <form className="course-form" onSubmit={submit}>
    <label className="field">题干<textarea rows={3} required value={stem} disabled={busy} onChange={e => setStem(e.target.value)} /></label>
    <div className="form-grid exam-grid">
      <label className="field">题型<select name="question_type" defaultValue={question.question_type} disabled={busy}>
        {Object.entries(kindLabels).map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></label>
      <label className="field">本校考纲章节<select name="chapter_id" defaultValue={question.chapter_id ?? ''} disabled={busy}>
        <option value="">未关联</option>{chapters.map(ch => <option key={ch.id} value={ch.id}>{ch.chapter_code} {ch.title}</option>)}</select></label>
      <label className="field">参考答案<textarea name="answer_text" rows={2} defaultValue={question.answer_text} disabled={busy} /></label>
      <label className="field">解析<textarea name="analysis_text" rows={2} defaultValue={question.analysis_text} disabled={busy} /></label>
    </div>
    <div className="exam-actions"><button className="btn primary compact" disabled={busy || !stem.trim()}>保存校订</button>
      <button className="btn compact" type="button" disabled={busy} onClick={onCancel}>取消</button></div>
  </form>
}

/** 按页预览自动检测的题号边界、微调归一化裁切框并一键批量切图入题库。 */
function SplitToQuizModal({ courseSlug, paper, chapters, onClose, onCompleted }: {
  courseSlug: string; paper: PastExamPaperDetail; chapters: ChapterNode[]
  onClose: () => void; onCompleted: (summary: string) => Promise<void>
}) {
  const [useCleaned, setUseCleaned] = useState(true)
  const [detecting, setDetecting] = useState(true)
  const [detectError, setDetectError] = useState('')
  const [detected, setDetected] = useState<PastExamDetectResponse | null>(null)
  const [blocks, setBlocks] = useState<PastExamDetectedBlock[]>([])
  const [activePage, setActivePage] = useState(1)
  const [activeBlockId, setActiveBlockId] = useState('')
  const [toWrongbook, setToWrongbook] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const [submitError, setSubmitError] = useState('')
  const [result, setResult] = useState<PastExamSplitToQuizResult | null>(null)
  const [detectSeq, setDetectSeq] = useState(0)

  useEffect(() => {
    let live = true
    setDetecting(true)
    setDetectError('')
    setSubmitError('')
    void detectPastExamQuestions(courseSlug, paper.id, { use_cleaned: useCleaned }).then(
      response => {
        if (!live) return
        setDetected(response)
        setBlocks(response.blocks)
        setActivePage(response.blocks[0]?.page_num ?? response.pages[0]?.page_num ?? 1)
        setActiveBlockId(response.blocks[0]?.block_id ?? '')
      },
      err => {
        if (live) setDetectError(err instanceof Error ? err.message : '题号边界检测失败，请重试。')
      },
    ).finally(() => { if (live) setDetecting(false) })
    return () => { live = false }
  }, [courseSlug, paper.id, useCleaned, detectSeq])

  const selectedBlocks = blocks.filter(item => item.selected)
  const existingCount = blocks.filter(item => item.already_in_quiz).length
  const currentPageInfo = detected?.pages.find(item => item.page_num === activePage) ?? detected?.pages[0]
  const pageBlocks = blocks.filter(item => item.page_num === (currentPageInfo?.page_num ?? activePage))

  function updateBlock(blockId: string, patch: Partial<PastExamDetectedBlock>) {
    setBlocks(list => list.map(item => item.block_id === blockId ? { ...item, ...patch } : item))
  }

  function updateBboxEdge(blockId: string, edgeIndex: 0 | 1 | 2 | 3, percentValue: string) {
    const parsed = Number(percentValue)
    if (!Number.isFinite(parsed)) return
    const clamped = Math.max(0, Math.min(100, parsed)) / 100
    setBlocks(list => list.map(item => {
      if (item.block_id !== blockId) return item
      const next: [number, number, number, number] = [...item.bbox] as [number, number, number, number]
      next[edgeIndex] = Number(clamped.toFixed(4))
      return { ...item, bbox: next }
    }))
  }

  async function commitSplit() {
    if (submitting || !selectedBlocks.length) return
    const invalid = selectedBlocks.find(b => !(b.bbox[0] >= 0 && b.bbox[0] < b.bbox[2] && b.bbox[2] <= 1 && b.bbox[1] >= 0 && b.bbox[1] < b.bbox[3] && b.bbox[3] <= 1))
    if (invalid) {
      setSubmitError(`第 ${invalid.question_no || '?'} 题的裁切框坐标无效（须满足 左 < 右 且 上 < 下）。`)
      setActivePage(invalid.page_num)
      setActiveBlockId(invalid.block_id)
      return
    }
    setSubmitting(true)
    setSubmitError('')
    try {
      const payloadBlocks: PastExamSplitBlockInput[] = blocks.map(item => ({
        page_num: item.page_num,
        question_no: item.question_no,
        section_title: item.section_title,
        question_type: item.question_type,
        bbox: item.bbox,
        stem: item.stem,
        options: item.options,
        answer_text: item.answer_text,
        analysis_text: item.analysis_text,
        chapter_id: item.chapter_id,
        selected: item.selected,
      }))
      const response = await splitPastExamToQuiz(courseSlug, paper.id, {
        blocks: payloadBlocks,
        to_wrongbook: toWrongbook,
        use_cleaned: useCleaned,
      })
      setResult(response)
      const byPageNo = new Map(response.items.map(item => [`${item.page_num}:${item.question_no}`, item.quiz_question_id]))
      setBlocks(list => list.map(item => {
        const qid = byPageNo.get(`${item.page_num}:${item.question_no.trim()}`)
        return qid ? { ...item, already_in_quiz: true, existing_quiz_id: qid } : item
      }))
      const summary = `按题切图入库完成：新增 ${response.added_count} 题，去重跳过 ${response.skipped_count} 题。`
      await onCompleted(summary)
    } catch (err) {
      setSubmitError(err instanceof Error ? err.message : '批量切图入库失败，请重试。')
    } finally {
      setSubmitting(false)
    }
  }

  return <Modal title={`一键按题切图入题库 · ${paper.title}`} onClose={onClose}>
    <div style={{ display: 'grid', gap: 14, minWidth: 'min(860px, 84vw)' }}>
      <div className="exam-actions">
        <label><input type="checkbox" checked={useCleaned} disabled={detecting || submitting}
          onChange={e => setUseCleaned(e.target.checked)} /> 扫描页优先使用清洗预览图</label>
        <button type="button" className="btn compact" disabled={detecting || submitting}
          onClick={() => setDetectSeq(n => n + 1)}><RefreshCw size={14} /> 重新检测题号</button>
        {detected && <span className="muted">共检测 {blocks.length} 题 · 已选 {selectedBlocks.length} 题 · 已在题库 {existingCount} 题</span>}
      </div>

      {detectError && <p className="error" role="alert">{detectError}</p>}
      {submitError && <p className="error" role="alert">{submitError}</p>}
      {result && <div className="exam-notice" role="status">
        <strong>切图入库完成：新增 {result.added_count} 题，去重跳过 {result.skipped_count} 题</strong>（共提交 {result.total_selected} 题）。
        {result.items.length > 0 && <div className="exam-figures" style={{ marginTop: 8 }}>
          {result.items.slice(0, 6).map(item => <div key={`${item.quiz_question_id}-${item.page_num}-${item.question_no}`} style={{ display: 'grid', gap: 2 }}>
            <img src={item.crop_image_url} alt={`第 ${item.question_no} 题切图`} loading="lazy" />
            <small>P{item.page_num} · 第 {item.question_no} 题（{item.status === 'added' ? '新增' : '去重'} #{item.quiz_question_id}）</small>
          </div>)}
        </div>}
      </div>}

      {detecting ? <p className="muted" role="status">正在基于本地 PyMuPDF / RapidOCR 检测逐题边界…</p> : detected && <>
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 340px), 1fr))', gap: 14, alignItems: 'start' }}>
          {currentPageInfo && <section style={{ display: 'grid', gap: 8, padding: 10, border: '1px solid var(--border)', borderRadius: 6, background: 'var(--surface)' }}>
            <div className="exam-actions">
              <strong>页图裁切框预览</strong>
              <label className="exam-page-select">页码 <select value={currentPageInfo.page_num}
                onChange={e => setActivePage(Number(e.target.value))}>
                {detected.pages.map(p => <option key={p.page_num} value={p.page_num}>第 {p.page_num} 页（{blocks.filter(b => b.page_num === p.page_num).length} 题）</option>)}
              </select></label>
            </div>
            <div style={{ position: 'relative', width: '100%', overflow: 'hidden', border: '1px solid var(--border)', background: '#fff' }}>
              <img className="exam-preview" src={currentPageInfo.image_url} alt={`第 ${currentPageInfo.page_num} 页`} />
              {pageBlocks.map(block => {
                const isActive = block.block_id === activeBlockId
                const [x0, y0, x1, y1] = block.bbox
                return <button type="button" key={block.block_id} onClick={() => setActiveBlockId(block.block_id)}
                  aria-label={`定位第 ${block.question_no} 题`}
                  style={{
                    position: 'absolute',
                    left: `${x0 * 100}%`, top: `${y0 * 100}%`,
                    width: `${Math.max(1, (x1 - x0) * 100)}%`, height: `${Math.max(1, (y1 - y0) * 100)}%`,
                    border: isActive ? '2px solid var(--accent)' : block.selected ? '1.5px dashed var(--accent)' : '1px dashed var(--muted)',
                    background: isActive ? 'rgba(37, 99, 235, 0.14)' : block.selected ? 'rgba(37, 99, 235, 0.05)' : 'rgba(120,120,120,0.06)',
                    padding: 0, cursor: 'pointer', textAlign: 'left',
                  }}>
                  <span style={{
                    position: 'absolute', top: 0, left: 0, fontSize: 11, fontWeight: 600, padding: '1px 5px',
                    background: isActive ? 'var(--accent)' : 'rgba(15, 23, 42, 0.72)', color: '#fff',
                  }}>第 {block.question_no || '?'} 题</span>
                </button>
              })}
            </div>
          </section>}

          <section style={{ display: 'grid', gap: 10, maxHeight: '62vh', overflow: 'auto', paddingInlineEnd: 4 }}>
            <div className="exam-actions">
              <button type="button" className="btn compact" disabled={submitting}
                onClick={() => setBlocks(list => list.map(b => ({ ...b, selected: true })))}>全选</button>
              <button type="button" className="btn compact" disabled={submitting}
                onClick={() => setBlocks(list => list.map(b => ({ ...b, selected: !b.already_in_quiz })))}>仅选未入库</button>
              <button type="button" className="btn compact" disabled={submitting}
                onClick={() => setBlocks(list => list.map(b => ({ ...b, selected: false })))}>全不选</button>
            </div>
            {blocks.length === 0 ? <p className="empty">当前试卷未检测到可切分的题目块。</p> : blocks.map((block, index) => (
              <article key={block.block_id} onClick={() => { setActivePage(block.page_num); setActiveBlockId(block.block_id) }}
                style={{
                  display: 'grid', gap: 8, padding: 10, borderRadius: 6,
                  border: block.block_id === activeBlockId ? '1.5px solid var(--accent)' : '1px solid var(--border)',
                  background: 'var(--panel)',
                }}>
                <div className="exam-meta">
                  <label><input type="checkbox" checked={block.selected} disabled={submitting}
                    onChange={e => updateBlock(block.block_id, { selected: e.target.checked })} /> 勾选入库</label>
                  <label style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>题号
                    <input type="text" value={block.question_no} disabled={submitting} style={{ width: 64 }}
                      aria-label={`第 ${index + 1} 块题号`}
                      onChange={e => updateBlock(block.block_id, { question_no: e.target.value })} />
                  </label>
                  <label style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>页码
                    <select value={block.page_num} disabled={submitting}
                      onChange={e => { const next = Number(e.target.value); updateBlock(block.block_id, { page_num: next }); setActivePage(next) }}>
                      {detected.pages.map(p => <option key={p.page_num} value={p.page_num}>P{p.page_num}</option>)}
                    </select>
                  </label>
                  <select value={block.question_type} disabled={submitting} aria-label="题型"
                    onChange={e => updateBlock(block.block_id, { question_type: e.target.value as PastExamQuestionType })}>
                    {Object.entries(kindLabels).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
                  </select>
                  {block.already_in_quiz && <strong className="exam-ready">已入题库 #{block.existing_quiz_id}（重复将幂等跳过）</strong>}
                </div>
                <div style={{ display: 'grid', gridTemplateColumns: 'repeat(4, minmax(0, 1fr))', gap: 6 }}>
                  {(['左 %', '上 %', '右 %', '下 %'] as const).map((label, edge) => (
                    <label key={label} className="field" style={{ fontSize: 12 }}>{label}
                      <input type="number" min={0} max={100} step={1} disabled={submitting}
                        value={Math.round(block.bbox[edge] * 100)}
                        onChange={e => updateBboxEdge(block.block_id, edge as 0 | 1 | 2 | 3, e.target.value)} />
                    </label>
                  ))}
                </div>
                <label className="field" style={{ fontSize: 12 }}>考纲章节
                  <select value={block.chapter_id ?? ''} disabled={submitting}
                    onChange={e => updateBlock(block.block_id, { chapter_id: e.target.value ? Number(e.target.value) : null })}>
                    <option value="">自动匹配 / 未关联</option>
                    {chapters.map(ch => <option key={ch.id} value={ch.id}>{ch.chapter_code} {ch.title}</option>)}
                  </select>
                </label>
                <label className="field" style={{ fontSize: 12 }}>题干摘要
                  <textarea rows={2} value={block.stem} disabled={submitting}
                    onChange={e => updateBlock(block.block_id, { stem: e.target.value })} />
                </label>
              </article>
            ))}
          </section>
        </div>

        <div className="exam-actions" style={{ justifyContent: 'space-between', paddingTop: 8, borderTop: '1px solid var(--border)' }}>
          <label><input type="checkbox" checked={toWrongbook} disabled={submitting}
            onChange={e => setToWrongbook(e.target.checked)} /> 切题入库的同时加入错题本</label>
          <div className="exam-actions">
            <button type="button" className="btn" disabled={submitting} onClick={onClose}>关闭</button>
            <button type="button" className="btn primary" disabled={submitting || selectedBlocks.length === 0}
              onClick={() => void commitSplit()}>
              <Scissors size={15} /> {submitting ? '正在切图入库…' : `一键切图并入库（已选 ${selectedBlocks.length} 题）`}
            </button>
          </div>
        </div>
      </>}
    </div>
  </Modal>
}

/** 原卷题型和题库题型分别以各自接口为准；整卷发送以 null 表示全部题号。 */
function QuestionsPanel({ paper, path, run, busy, refresh, chapters, isArchived, onOpenSplit }: PaperActions & {
  chapters: ChapterNode[]; isArchived: boolean; onOpenSplit: () => void
}) {
  const [selected, setSelected] = useState<number[]>([])
  const [editing, setEditing] = useState<number | null>(null)
  const [figure, setFigure] = useState<{ url: string; title: string } | null>(null)
  const questions = paper.questions
  const selectedIds = selected.filter(id => questions.some(q => q.id === id))
  const allSelected = !!questions.length && selectedIds.length === questions.length
  const wholePaper = allSelected || !selectedIds.length
  const scope = wholePaper ? '整卷' : '所选 ' + selectedIds.length + ' 题'

  async function extract() {
    await run('正在识别题目与裁切配图…', async () => {
      const items = await api<PastExamQuestionItem[]>(path + '/extract-questions', 'POST', { use_byom_vlm: false } satisfies PastExamExtractRequest)
      setEditing(null)
      setSelected([])
      await refresh()
      return '已提取 ' + items.length + ' 道题。'
    })
  }
  async function send(wrongbook: boolean) {
    await run('正在关联题卡…', async () => {
      const payload: PastExamSendRequest = { question_ids: wholePaper ? null : selectedIds, to_wrongbook: wrongbook }
      const result = await api<PastExamSendResult>(path + '/send-to-quiz', 'POST', payload)
      await refresh()
      return scope + '已' + (wrongbook ? '加入错题本' : '送入题库') + '。新增 ' + result.added_count + ' 题，已有 ' + result.skipped_count + ' 题。'
    })
  }
  return <div className="exam-section">
    <h2>轨 2 · 结构化切题</h2>
    <div className="exam-actions">
      <button className="btn primary" disabled={busy} onClick={() => void extract()}>运行 OCR / 原生文本切题与配图裁切</button>
      <button type="button" className="btn" disabled={busy || paper.page_count === 0 || isArchived}
        title={isArchived ? '课程已归档，请先取消归档后再切图入题库' : undefined} onClick={onOpenSplit}>
        <Scissors size={15} /> 一键按题切图入题库
      </button>
    </div>
    {questions.length ? <>
      <div className="exam-actions">
        <label><input type="checkbox" checked={allSelected} disabled={busy} onChange={() => setSelected(allSelected ? [] : questions.map(q => q.id))} /> 全选 {questions.length} 题</label>
        <button className="btn" disabled={busy} onClick={() => void send(false)}>{scope}送入题库</button>
        <button className="btn" disabled={busy} onClick={() => void send(true)}>{scope}加入错题本</button>
      </div>
      <div className="exam-questions">{questions.map((q, index) => <article className="exam-question" key={q.id}>
        {(index === 0 || questions[index - 1].section_title !== q.section_title) && <h3>{q.section_title || '试题'}</h3>}
        <div className="exam-meta">
          <label><input type="checkbox" checked={selectedIds.includes(q.id)} disabled={busy}
            onChange={e => setSelected(items => e.target.checked ? [...items, q.id] : items.filter(id => id !== q.id))} /> 第 {q.question_no || index + 1} 题</label>
          <span>{kindLabels[q.question_type]}</span><span>原卷第 {q.source_page} 页</span>
          <span>{q.chapter_label || chapters.find(ch => ch.id === q.chapter_id)?.title || '未关联考纲'}</span>
          {q.sent_to_quiz_id !== null && <strong className="exam-ready">已关联题卡 #{q.sent_to_quiz_id}</strong>}
        </div>
        {editing === q.id ? <EditQuestion question={q} chapters={chapters} busy={busy} onCancel={() => setEditing(null)}
          onSave={changes => void run('正在保存校订…', async () => {
            await api<PastExamQuestionItem>(path + '/questions/' + q.id, 'PATCH', changes)
            setEditing(null)
            await refresh()
            return '已保存第 ' + (q.question_no || index + 1) + ' 题的校订。'
          })} /> : <p className="exam-verbatim">{q.stem}</p>}
        {q.options.length > 0 && <ul className="exam-options">{q.options.map((option, i) => <li key={i}>{option.key}. {option.text}</li>)}</ul>}
        {q.figure_urls.length > 0 && <div className="exam-figures">{q.figure_urls.map((url, i) => {
          const title = '第 ' + (q.question_no || index + 1) + ' 题 · 配图 ' + (i + 1)
          return <button className="btn" key={url} disabled={busy} aria-label={'放大' + title} onClick={() => setFigure({ url, title })}>
            <img src={url} loading="lazy" alt={title} /></button>
        })}</div>}
        {editing !== q.id && <><details><summary>参考答案与解析</summary>
          <p className="exam-verbatim"><strong>参考答案　</strong>{q.answer_text || '原卷未附'}</p>
          <p className="exam-verbatim"><strong>解析　</strong>{q.analysis_text || '待补充'}</p></details>
          <button className="btn compact" disabled={busy} onClick={() => setEditing(q.id)}>校订本题</button></>}
      </article>)}</div>
    </> : <p className="empty">尚无结构化题目。运行切题后，可逐题核对题干、配图和考纲章节。</p>}
    {figure && <Modal title={figure.title} onClose={() => setFigure(null)}><img className="exam-preview" src={figure.url} alt={figure.title} /></Modal>}
  </div>
}

/** 根据后端就绪地址提供当前版本的扫描卷、刷题卷与解析卷。 */
function PrintPanel({ paper, path, busy, run, refresh }: PaperActions) {
  const documents = [
    { title: '高保真扫描净化印刷卷.pdf', note: '轨 1 · 保留原卷图形与版面', url: paper.track1_pdf_url },
    { title: '纯净印刷刷题卷.pdf', note: '轨 2-A · 保留答题空行', url: paper.track2_clean_pdf_url },
    { title: '考点与解析对照卷.pdf', note: '轨 2-B · 附本校考纲章节与解析', url: paper.track2_solution_pdf_url },
  ].filter(item => item.url)
  return <div className="exam-section">
    <h2>Typst 双卷重排</h2>
    <div className="exam-actions"><button className="btn primary" disabled={busy || !paper.questions.length}
      onClick={() => void run('正在编译两份印刷卷…', async () => {
        const result = await api<Track2PdfResponse>(path + '/build-track2', 'POST')
        await refresh()
        return '已排印 ' + result.question_count + ' 道题，刷题卷和解析卷均可下载。'
      })}>编译 Typst 标准印刷双卷 PDF</button></div>
    {!paper.questions.length && <p className="empty">请先在「结构化切题」提取本卷题目。</p>}
    {documents.length ? <div className="exam-pdf-grid">{documents.map(doc => <section className="exam-pdf" key={doc.title}>
      <FileText size={22} aria-hidden="true" /><p className="muted">{doc.note}</p><h3>{doc.title}</h3>
      <PdfLinks url={doc.url} title={doc.title} />
    </section>)}</div> : <p className="empty">生成后可在这里预览和下载印刷卷。</p>}
  </div>
}

/** 保留同一试卷跨分区的角点草稿与题目勾选，切卷时独立初始化。 */
function PaperWorkbench(props: PaperActions & { chapters: ChapterNode[]; isArchived: boolean; onOpenSplit: () => void }) {
  const [tab, setTab] = useState<'scan' | 'questions' | 'print'>('scan')
  const steps = [['scan', '扫描净化'], ['questions', '结构化切题'], ['print', '双卷输出']] as const
  return <>
    <div className="segmented exam-segments" role="group" aria-label="往年卷工作流">{steps.map(([id, label]) =>
      <button key={id} type="button" aria-pressed={tab === id} onClick={() => setTab(id)}>{label}</button>)}</div>
    <div hidden={tab !== 'scan'}><ScanPanel {...props} /></div>
    <div hidden={tab !== 'questions'}><QuestionsPanel {...props} /></div>
    <div hidden={tab !== 'print'}><PrintPanel {...props} /></div>
  </>
}

/** 将导入和加工结果同步到当前试卷与课程卷目；操作失败后仍可单独重读。 */
export default function PastExamsView({ course }: WorkspaceProps) {
  const path = coursePath(course.slug, 'past-exams')
  const [papers, setPapers] = useState<PastExamPaperSummary[]>([])
  const [paper, setPaper] = useState<PastExamPaperDetail | null>(null)
  const [importing, setImporting] = useState(false)
  const [splitOpen, setSplitOpen] = useState(false)
  const [reading, setReading] = useState(true)
  const [action, setAction] = useState('')
  const [notice, setNotice] = useState('')
  const [error, setError] = useState('')
  const [retry, setRetry] = useState(0)
  const desiredId = useRef<number | null>(null)
  const locked = useRef(false)
  const busy = reading || !!action
  useEffect(() => {
    let active = true
    setReading(true)
    setError('')
    async function load() {
      try {
        const list = await api<PastExamPaperSummary[]>(path)
        if (!active) return
        setPapers(list)
        const current = list.find(item => item.id === desiredId.current) ?? list[0]
        if (current) {
          const detail = await api<PastExamPaperDetail>(path + '/' + current.id)
          if (active) { setPaper(detail); desiredId.current = detail.id }
        } else { setPaper(null); setImporting(true) }
      } catch (err) { if (active) setError(err instanceof Error ? err.message : '试卷读取失败。') }
      finally { if (active) setReading(false) }
    }
    void load()
    return () => { active = false }
  }, [path, retry])

  function showPaper(detail: PastExamPaperDetail) {
    desiredId.current = detail.id
    setPaper(detail)
    setPapers(items => items.some(item => item.id === detail.id)
      ? items.map(item => item.id === detail.id ? detail : item) : [detail, ...items])
  }
  async function refresh() {
    if (!paper) return
    try { showPaper(await api<PastExamPaperDetail>(path + '/' + paper.id)) }
    catch {
      // 副作用可能已落地，旧版 PDF 已经失效时不能继续显示它的下载按钮。
      setPaper(null)
      throw new Error('未能读取最新试卷。请重新读取，查看当前题目与 PDF。')
    }
  }
  const run: RunAction = async (label, work) => {
    if (reading || locked.current) return
    locked.current = true
    setAction(label)
    setError('')
    setNotice('')
    try { setNotice(await work()) }
    catch (err) { setError(err instanceof Error ? err.message : '操作失败，请重试。') }
    finally { locked.current = false; setAction('') }
  }
  function paperDescription(item: PastExamPaperSummary) {
    return [item.exam_year, item.semester, item.source_label, item.page_count + ' 页', item.question_count + ' 题',
      item.track1_pdf_url ? '轨 1 已就绪' : '轨 1 未生成',
      item.track2_clean_pdf_url && item.track2_solution_pdf_url ? '轨 2 已就绪' : '轨 2 未生成'].filter(Boolean).join(' · ')
  }
  return <div className="exam-workspace">
    <header className="view-header"><div><h1>往年卷整编中心</h1><p>{course.name} · 已建档 {papers.length} 份试卷</p></div>
      <button className="btn" aria-expanded={importing} disabled={busy} onClick={() => setImporting(open => !open)}>
        <Upload size={16} />{importing ? '取消导入' : '导入往年真题卷'}</button></header>
    <div role="status" className={notice || busy ? 'exam-notice' : 'sr-only'}>{action || (reading ? '正在读取试卷…' : notice)}</div>
    {error && <div className="error feedback-bar" role="alert"><span>{error}</span>
      <button className="btn compact" disabled={busy} onClick={() => setRetry(n => n + 1)}>重新读取</button></div>}
    {importing && <ImportPaper path={path} busy={busy} run={run} onImported={detail => { showPaper(detail); setImporting(false) }} />}
    {!!papers.length && <div className="exam-section exam-catalog">
      <label className="field">当前试卷<select disabled={busy} value={paper?.id ?? ''} onChange={e => {
        const id = Number(e.target.value)
        desiredId.current = id
        void run('正在切换试卷…', async () => { showPaper(await api<PastExamPaperDetail>(path + '/' + id)); return '' })
      }}>
        {!paper && <option value="" disabled>选择试卷</option>}
        {papers.map(item => <option key={item.id} value={item.id}>{item.title} · {paperDescription(item)}</option>)}</select></label>
      {paper && <div className="exam-meta"><strong>{paper.title}</strong><span>{paper.exam_year || '年份未填'}</span>
        <span>{paper.semester || '学期未填'}</span><span>{paper.source_label || '来源未填'}</span>
        <span>{paper.page_count} 页 / {paper.question_count} 题</span>
        <span className={paper.track1_pdf_url ? 'exam-ready' : ''}>扫描卷{paper.track1_pdf_url ? '已就绪' : '待生成'}</span>
        <span className={paper.track2_clean_pdf_url && paper.track2_solution_pdf_url ? 'exam-ready' : ''}>
          重排双卷{paper.track2_clean_pdf_url && paper.track2_solution_pdf_url ? '已就绪' : '待生成'}</span>
        <button type="button" className="btn compact" disabled={busy || paper.page_count === 0 || Boolean(course.is_archived)}
          title={course.is_archived ? '课程已归档，请先取消归档后再切图入题库' : undefined}
          onClick={() => setSplitOpen(true)}><Scissors size={14} /> 一键按题切图入题库</button></div>}
    </div>}
    {paper && <PaperWorkbench key={paper.id} paper={paper} chapters={course.chapters} path={path + '/' + paper.id}
      run={run} busy={busy} refresh={refresh} isArchived={Boolean(course.is_archived)} onOpenSplit={() => setSplitOpen(true)} />}
    {paper && splitOpen && !course.is_archived && <SplitToQuizModal key={paper.id} courseSlug={course.slug} paper={paper} chapters={course.chapters}
      onClose={() => setSplitOpen(false)} onCompleted={async summary => { setNotice(summary); await refresh() }} />}
  </div>
}
