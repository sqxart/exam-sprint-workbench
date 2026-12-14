import { useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { BookOpen, Check, ChevronRight, ClipboardCopy, FileSearch, FileText, FolderSearch, RefreshCw, ScanLine, Workflow } from 'lucide-react'
import { api, copyText, coursePath } from '../api'
import Modal, { useCourseModal } from '../components/Modal'
import type {
  ChapterNode, ChapterUpdateRequest, CourseProfile, EvidenceItem, OfflineBuildPromptResponse,
  ScanDirectoryRequest, ScanDirectoryResult as ScanResult, WorkspaceProps,
} from '../types'
import '../styles/syllabus-context.css'

type Syllabus = ChapterNode['syllabus_status']
type Mastery = ChapterNode['mastery_status']
type ChapterChange = Pick<ChapterUpdateRequest, 'syllabus_status' | 'mastery_status' | 'notes' | 'exclusion_reason'>
const groups: { value: Syllabus; label: string }[] = [
  { value: 'core', label: '必考核心' },
  { value: 'low_freq', label: '选考低频' },
  { value: 'excluded', label: '明确不考 · 跳过' },
]
const masteryLabels: Record<Mastery, string> = {
  not_started: '未开始', in_progress: '复习中', mastered: '已掌握',
}
const sourceLabels: Record<string, string> = {
  asr: '课堂转录', pdf: 'PDF 文档', markdown: 'Markdown 文档', manifest: '回放清单',
  txt: '文本资料', text: '文本资料', docx: 'Word 文档', subtitle: '字幕',
}

/** 逐条展示可回到原文件核实的定位和引用。 */
function EvidenceList({ items }: { items: EvidenceItem[] }) {
  if (!items.length) return <p className="sc-placeholder">尚无一手证据。可同步课堂回放，或通过离线建档补充文件、定位与原话。</p>
  return <ol className="sc-evidence-list">{items.map((item, index) =>
    <li key={item.id ?? index}>
      <div className="sc-meta"><FileText size={15} />{sourceLabels[item.source_type] ?? item.source_type}<span>·</span>{item.locator}</div>
      <blockquote>{item.quote}</blockquote>
      <code className="sc-path">{item.source_file}</code>
    </li>)}</ol>
}

/** 笔记草稿留在表单内，点击保存时只提交已编辑的字段。 */
function ChapterNotes({ chapter, busy, save }: { chapter: ChapterNode; busy: boolean; save: (patch: ChapterChange) => Promise<boolean> }) {
  const [draftNotes, setDraftNotes] = useState<string>()
  const [draftReason, setDraftReason] = useState<string>()
  const notes = draftNotes ?? chapter.notes
  const reason = draftReason ?? chapter.exclusion_reason
  const editedNotes = notes !== chapter.notes
  const editedReason = chapter.syllabus_status === 'excluded' && reason !== chapter.exclusion_reason
  async function submit(event: FormEvent) {
    event.preventDefault()
    if (busy || (!editedNotes && !editedReason)) return
    const patch: ChapterChange = {}
    if (editedNotes) patch.notes = notes
    if (editedReason) patch.exclusion_reason = reason
    if (await save(patch)) {
      // 只释放本次已保存的草稿；等待回包期间新输入的字仍留在表单里。
      if (editedNotes) setDraftNotes(current => current === notes ? undefined : current)
      if (editedReason) setDraftReason(current => current === reason ? undefined : current)
    }
  }
  return <form className="sc-notes" onSubmit={submit}>
    {chapter.syllabus_status === 'excluded' && <label className="field">不考依据
      <textarea rows={2} value={reason} onChange={e => setDraftReason(e.target.value)} placeholder="记录老师划定的考试边界" />
    </label>}
    <label className="field">章节笔记
      <textarea rows={2} value={notes} onChange={e => setDraftNotes(e.target.value)} placeholder="补充本章的复习提醒" />
    </label>
    <button className="btn" disabled={busy || (!editedNotes && !editedReason)} type="submit">保存修改</button>
  </form>
}

/** 读取后端基于当前档案生成的提示，并将外部模型的 JSON 回填到同一课程。 */
function OfflineWizard({ slug, close, applied }: { slug: string; close: () => void; applied: (course: CourseProfile) => Promise<void> }) {
  const [step, setStep] = useState<'prompt' | 'apply'>('prompt')
  const [prompt, setPrompt] = useState('')
  const [revision, setRevision] = useState(0)
  const [loadingPrompt, setLoadingPrompt] = useState(true)
  const [promptError, setPromptError] = useState('')
  const [draft, setDraft] = useState('')
  const [error, setError] = useState('')
  const [copied, setCopied] = useState(false)
  const [saving, setSaving] = useState(false)
  useEffect(() => {
    let current = true
    setLoadingPrompt(true)
    setPromptError('')
    api<OfflineBuildPromptResponse>(coursePath(slug, '/offline-build-prompt')).then(result => {
      if (current) setPrompt(result.prompt)
    }).catch(err => { if (current) setPromptError(err.message) })
      .finally(() => { if (current) setLoadingPrompt(false) })
    return () => { current = false }
  }, [slug, revision])

  async function copyPrompt() {
    try { await copyText(prompt); setCopied(true); setPromptError('') }
    catch { setPromptError('复制失败，请在提示词文本框中全选并复制。') }
  }
  async function apply(event: FormEvent) {
    event.preventDefault()
    if (saving) return
    setError('')
    let patch: unknown
    try {
      // 接受模型常见的 Markdown 代码围栏，保留 JSON 字符串内部的原始内容。
      const trimmed = draft.trim()
      const fenced = /^\x60{3}(?:json)?\s*\r?\n([\s\S]*?)\r?\n\x60{3}$/i.exec(trimmed)
      patch = JSON.parse(fenced?.[1] ?? trimmed)
      if (!patch || typeof patch !== 'object' || Array.isArray(patch) ||
          !Object.keys(patch).some(key => ['course', 'chapters', 'evidence_items'].includes(key))) {
        setError('请提供包含 course、chapters 或 evidence_items 的 JSON 对象。')
        return
      }
    } catch { setError('JSON 格式有误。请检查引号、逗号和括号，再试一次。'); return }
    setSaving(true)
    try {
      const updated = await api<CourseProfile>(coursePath(slug, '/offline-patch'), 'POST', patch)
      await applied(updated)
    } catch (err) { setError(err instanceof Error ? err.message : '回填失败，请重试。') }
    finally { setSaving(false) }
  }
  return <Modal title="离线 AI 建档" onClose={close}>
    <p className="sc-intro">把本课资料和已有证据交给外部 AI 整理，再把返回的 JSON 写入课程档案。</p>
    <div className="segmented sc-inline" aria-label="建档步骤">
      <button type="button" aria-pressed={step === 'prompt'} onClick={() => setStep('prompt')}>1 · 复制建档提示词</button>
      <button type="button" aria-pressed={step === 'apply'} onClick={() => setStep('apply')}>2 · 回填档案</button>
    </div>
    {step === 'prompt' ? <div className="sc-form">
      <label className="field">本课建档 Prompt<textarea className="sc-prompt-input" rows={10} readOnly value={prompt} placeholder={loadingPrompt ? '正在生成提示词…' : '暂无提示词'} /></label>
      {promptError && <div role="alert" className="error">{promptError} <button className="btn" onClick={() => setRevision(n => n + 1)}>重新读取</button></div>}
      <div className="sc-actions"><button className="btn primary" disabled={!prompt} onClick={copyPrompt}>{copied ? <Check size={16} /> : <ClipboardCopy size={16} />}{copied ? '已复制提示词' : '复制提示词'}</button>
        <button className="btn" onClick={() => setStep('apply')}>粘贴 AI 返回结果<ChevronRight size={15} /></button></div>
    </div> : <form className="sc-form" onSubmit={apply}>
      <label className="field">AI 返回的 JSON<textarea rows={10} required value={draft} onChange={e => { setDraft(e.target.value); setError('') }} placeholder="在此粘贴整理好的 JSON 对象" /></label>
      {error && <p className="error" role="alert">{error}</p>}
      <div className="sc-actions"><button type="submit" className="btn primary" disabled={saving || !draft.trim()}>{saving ? '正在写入…' : '写入课程档案'}</button></div>
    </form>}
  </Modal>
}

/** 以分行输入保留含空格的 Windows 路径，把文件扫描交给后端只读执行。 */
function DirectoryScan({ slug, close, completed }: { slug: string; close: () => void; completed: (result: ScanResult) => Promise<void> }) {
  const [directories, setDirectories] = useState('')
  const [manifest, setManifest] = useState('')
  const [incremental, setIncremental] = useState(true)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  async function submit(event: FormEvent) {
    event.preventDefault()
    if (busy) return
    const paths = directories.split(/\r?\n/).map(s => s.trim()).filter(Boolean)
    if (!paths.length && !manifest.trim()) { setError('请输入至少一个目录或清单文件路径。'); return }
    setError(''); setBusy(true)
    try {
      const result = await api<ScanResult>(coursePath(slug, '/scan'), 'POST', {
        target_dirs: paths, incremental, ...(manifest.trim() && { manifest_path: manifest.trim() }),
      } satisfies ScanDirectoryRequest)
      await completed(result)
    } catch (err) { setError(err instanceof Error ? err.message : '扫描失败，请检查路径后重试。') }
    finally { setBusy(false) }
  }
  return <Modal title="扫描本地资料" onClose={close}>
    <form className="sc-form" onSubmit={submit}>
      <label className="field">资料目录（每行一个）<textarea className="sc-path" rows={4} value={directories} onChange={e => setDirectories(e.target.value)} placeholder="粘贴本机目录的完整路径" /></label>
      <label className="field">回放清单路径（选填）<input className="sc-path" value={manifest} onChange={e => setManifest(e.target.value)} /></label>
      <label className="sc-check"><input type="checkbox" checked={incremental} onChange={e => setIncremental(e.target.checked)} />增量扫描，跳过未变更的文件</label>
      <p className="sc-meta">扫描仅读取源目录，识别到的资料与证据保存到当前课程。</p>
      {error && <p role="alert" className="error">{error}</p>}
      <div className="sc-actions"><button type="submit" className="btn primary" disabled={busy}>{busy ? '正在扫描…' : '开始扫描'}</button></div>
    </form>
  </Modal>
}

/** 按本校考纲范围维护章节，并将证据原文放在所选章节旁。 */
function Matrix({ course, mode, onRefresh }: WorkspaceProps) {
  const [selected, setSelected] = useState<number | 'course'>(course.chapters[0]?.id ?? 'course')
  const { modal, changeModal, isCurrentModal } = useCourseModal<'scan' | 'offline'>(course.slug)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [message, setMessage] = useState('')
  const [scanErrors, setScanErrors] = useState<string[]>([])
  const detail = useRef<HTMLElement>(null)
  const chapter = course.chapters.find(item => item.id === selected)
  const evidence = chapter?.evidence_items ?? course.evidence_items
  const path = coursePath(course.slug)
  async function update(id: number, changes: ChapterChange) {
    setBusy(true); setError(''); setMessage(''); setScanErrors([])
    try {
      await api<ChapterNode>(path + '/chapters/' + id, 'PATCH', changes)
      await onRefresh()
      setMessage('章节已更新。')
      return true
    } catch (err) {
      setError(err instanceof Error ? err.message : '更新失败，请重试。')
      return false
    }
    finally { setBusy(false) }
  }
  async function reportScan(result: ScanResult) {
    setMessage(`已扫描 ${result.scanned_files} 份文件，跳过 ${result.skipped_files} 份，新增 ${result.evidence_added} 条证据。`)
    setScanErrors(result.errors)
    await onRefresh()
  }
  async function sync() {
    setBusy(true); setMessage(''); setError(''); setScanErrors([])
    try { await reportScan(await api<ScanResult>(path + '/sync-replay', 'POST')) }
    catch (err) { setError(err instanceof Error ? err.message : '同步失败，请重试。') }
    finally { setBusy(false) }
  }
  function select(id: number | 'course') {
    setSelected(id)
    requestAnimationFrame(() => {
      detail.current?.focus({ preventScroll: true })
      detail.current?.scrollIntoView({ block: 'nearest' })
    })
  }
  return <div className="sc-workspace">
    <header className="view-header"><div><h1>考纲矩阵</h1><p>按本校考试范围整理章节，核对课堂原话与资料出处。</p></div></header>
    <div className="sc-toolbar">
      <button className="btn primary" disabled={busy} onClick={sync}><RefreshCw size={16} />{busy ? '正在更新…' : '同步课堂回放'}</button>
      <button className="btn" disabled={busy} onClick={() => changeModal('scan')}><FolderSearch size={16} />扫描本地目录</button>
      <button className="btn" disabled={busy} onClick={() => changeModal('offline')}><Workflow size={16} />离线 AI 建档</button>
    </div>
    {error && <p className="error" role="alert">{error}</p>}
    {message && <div className="sc-feedback" role="status"><Check size={16} />{message}</div>}
    {scanErrors.length > 0 && <details className="sc-notice"><summary>查看 {scanErrors.length} 条扫描异常</summary><ul>{scanErrors.map((err, i) => <li key={i}>{err}</li>)}</ul></details>}
    <div className="sc-matrix-layout">
      <section className="panel sc-matrix">
        <div className="sc-section-header"><div><h2><BookOpen size={19} />章节范围</h2><p>{mode === 'sprint' ? '速通冲刺 · 各组按重要度排列' : '深入伴学 · 各组按授课顺序排列'}</p></div><span className="sc-count">{course.chapters.length} 章</span></div>
        {!course.chapters.length ? <div className="sc-blank"><ScanLine size={28} /><h3>尚未建立章节</h3><p>先扫描课程资料，再用离线向导整理考纲。</p><button className="btn" onClick={() => changeModal('offline')}>开始建档</button></div> :
          groups.map(group => {
            const list = course.chapters.filter(c => c.syllabus_status === group.value).sort((a, b) =>
              (mode === 'sprint' ? b.importance - a.importance : 0) || a.sort_order - b.sort_order || a.id - b.id)
            return <section className="sc-group" key={group.value}>
              <h3 className={'sc-group-title sc-' + group.value}>{group.label}<span>{list.length} 章</span></h3>
              {!list.length && <p className="sc-group-empty">此范围暂无章节</p>}
              {list.map(c => <div key={c.id} className={'sc-chapter-row' + (selected === c.id ? ' is-selected' : '')}>
                <button className="sc-chapter-link" onClick={() => select(c.id)} aria-controls="chapter-evidence" aria-label={c.title + '，查看溯源'}>
                  <span><small>{c.chapter_code}</small><strong>{c.title}</strong></span>
                  <span className="sc-evidence-link"><FileSearch size={14} />{c.evidence_items.length} 条证据<ChevronRight size={13} /></span>
                </button>
                <div className="sc-row-controls">
                  <select aria-label={c.title + '的掌握状态'} disabled={busy} value={c.mastery_status} onChange={e => void update(c.id, { mastery_status: e.target.value as Mastery })}>
                    {Object.entries(masteryLabels).map(([value, title]) => <option key={value} value={value}>{title}</option>)}
                  </select>
                  <select aria-label={c.title + '的考纲范围'} disabled={busy} value={c.syllabus_status} onChange={e => void update(c.id, { syllabus_status: e.target.value as Syllabus })}>
                    {groups.map(g => <option key={g.value} value={g.value}>{g.label}</option>)}
                  </select>
                </div>
              </div>)}
            </section>
          })}
        <button className="sc-course-evidence" onClick={() => select('course')}><FileSearch size={16} />查看全课公共证据（{course.evidence_items.length}）<ChevronRight size={15} /></button>
      </section>
      <section className="panel sc-details" ref={detail} tabIndex={-1} id="chapter-evidence" aria-label="一手证据溯源">
        <div className="sc-section-header"><div><h2><FileSearch size={19} />一手证据溯源</h2><p>{chapter ? chapter.chapter_code + ' · ' + chapter.title : '全课公共证据'}</p></div></div>
        <div className="sc-detail-body">
          {!!chapter?.key_points.length && <div className="sc-concepts"><h3>本章考点</h3><p>{chapter.key_points.join('、')}</p></div>}
          {mode === 'deep' && !!chapter?.deep_prerequisites.length && <div className="sc-concepts"><h3>前置概念</h3><p>{chapter.deep_prerequisites.join('、')}</p></div>}
          <h3>原始依据 · {evidence.length} 条</h3><EvidenceList items={evidence} />
          {chapter && <ChapterNotes key={chapter.id} chapter={chapter} busy={busy} save={changes => update(chapter.id, changes)} />}
        </div>
      </section>
    </div>
    {modal?.kind === 'scan' && <DirectoryScan key={modal.session} slug={course.slug} close={() => changeModal(null)} completed={async result => {
      if (!isCurrentModal() || result.course_slug !== course.slug) return
      changeModal(null); setError('')
      await reportScan(result)
    }} />}
    {modal?.kind === 'offline' && <OfflineWizard key={modal.session} slug={course.slug} close={() => changeModal(null)} applied={async updated => {
      if (!isCurrentModal() || updated.slug !== course.slug) return
      changeModal(null); setError(''); setScanErrors([]); setMessage('课程档案已回填。'); await onRefresh()
    }} />}
  </div>
}

/** 切换课程时重新建立表单，避免把上一门课程的 JSON 带入新档案。 */
export default function SyllabusMatrixView(props: WorkspaceProps) {
  return <Matrix key={props.course.slug} {...props} />
}
