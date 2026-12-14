import { Fragment, useEffect, useRef, useState } from 'react'
import type { FormEvent, ReactNode } from 'react'
import { Check, ChevronRight, ClipboardCopy, FileText, History, ListChecks, SlidersHorizontal, Sparkles } from 'lucide-react'
import { api, copyText, coursePath } from '../api'
import type {
  ContextPackHistoryItem, ContextPackRequest, ContextPackResponse, CourseProfile, StudyMode, WorkspaceProps,
} from '../types'
import '../styles/syllabus-context.css'

interface Preview { pack: Pick<ContextPackResponse, 'mode' | 'content' | 'file_path' | 'agent_paths'>; excerpt: boolean }
const modeNames: Record<StudyMode, string> = { sprint: '期末速通', deep: '深入伴学' }
// 当前会话新生成的正文可直接回看；旧记录由接口提供预览和本地文件路径。
const generated = new Map<string, ContextPackResponse>()

/** 仅将网页链接、强调和行内代码渲染为 React 节点，资料中的 HTML 保持为文本。 */
function inline(text: string): ReactNode[] {
  const tokens = text.split(/(\[[^\]\n]+\]\(https?:\/\/[^)\s]+\)|\x60[^\x60]+\x60|\*\*[^*]+\*\*)/g)
  return tokens.map((token, i) => {
    const link = /^\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)$/.exec(token)
    if (link) return <a href={link[2]} key={i} target="_blank" rel="noreferrer">{link[1]}</a>
    if (token.startsWith('**') && token.endsWith('**')) return <strong key={i}>{token.slice(2, -2)}</strong>
    if (token.startsWith('\x60') && token.endsWith('\x60')) return <code key={i}>{token.slice(1, -1)}</code>
    return token
  })
}

/** 显示后端 Prompt 使用的标题、列表、引用与代码段；复制始终取原始 Markdown。 */
function MarkdownPreview({ content }: { content: string }) {
  const output: ReactNode[] = []
  const lines = content.split(/\r?\n/)
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i]
    if (!line.trim()) continue
    if (/^\x60{3}/.test(line)) {
      const block: string[] = []
      while (++i < lines.length && !/^\x60{3}/.test(lines[i])) block.push(lines[i])
      output.push(<pre key={i}><code>{block.join('\n')}</code></pre>)
      continue
    }
    const heading = /^(#{1,6})\s+(.+)$/.exec(line)
    if (heading) {
      output.push(heading[1].length === 1 ? <h3 key={i}>{inline(heading[2])}</h3> : <h4 key={i}>{inline(heading[2])}</h4>)
      continue
    }
    if (/^[-*]\s/.test(line)) {
      const items = [line]
      while (i + 1 < lines.length && /^[-*]\s/.test(lines[i + 1])) items.push(lines[++i])
      output.push(<ul key={i}>{items.map((item, n) => <li key={n}>{inline(item.slice(2))}</li>)}</ul>)
      continue
    }
    output.push(line.startsWith('> ') ? <blockquote key={i}>{inline(line.slice(2))}</blockquote> : <p key={i}>{inline(line)}</p>)
  }
  return <div className="sc-markdown" tabIndex={0} role="region" aria-label="Markdown 预览正文">{output}</div>
}

/** 可展开章节遵循后端的考纲边界，排除项由生成器自动作为禁区写入。 */
function defaults(course: CourseProfile, mode: StudyMode): number[] {
  return course.chapters.filter(c => c.syllabus_status !== 'excluded' && (mode === 'deep' || c.syllabus_status === 'core')).map(c => c.id)
}

/** 将路径和日期分开呈现，长文件名在移动端可完整换行。 */
function historyDate(value: string): string {
  return value.replace('T', ' ').replace(/(\d{2}:\d{2}):\d{2}.*$/, '$1')
}

/** 生成器支持本次模式覆盖；每次生成后从服务端重新读取历史。 */
function Generator({ course, mode, painPoint, onPainPoint }: WorkspaceProps & {
  painPoint: string; onPainPoint: (value: string) => void
}) {
  const [override, setOverride] = useState<StudyMode | ''>('')
  const currentMode = override || mode
  const [chapterIds, setChapterIds] = useState<number[]>(() => defaults(course, mode))
  const previewRef = useRef<HTMLDivElement>(null)
  const [busy, setBusy] = useState(false)
  const [preview, setPreview] = useState<Preview | null>(null)
  const [error, setError] = useState('')
  const [copyStatus, setCopyStatus] = useState('')
  const [history, setHistory] = useState<ContextPackHistoryItem[]>([])
  const [historyError, setHistoryError] = useState('')
  const [historyLoading, setHistoryLoading] = useState(true)
  const [revision, setRevision] = useState(0)
  const eligible = course.chapters.filter(c => c.syllabus_status !== 'excluded')
  const path = coursePath(course.slug)
  useEffect(() => {
    let current = true
    setHistoryLoading(true); setHistoryError('')
    api<ContextPackHistoryItem[]>(path + '/context-packs').then(items => { if (current) setHistory(items) })
      .catch(err => { if (current) setHistoryError(err.message) })
      .finally(() => { if (current) setHistoryLoading(false) })
    return () => { current = false }
  }, [path, revision])

  function setMode(next: StudyMode | '') {
    setOverride(next)
    setChapterIds(defaults(course, next || mode))
    setPreview(null); setCopyStatus(''); setError('')
  }
  function toggle(id: number) {
    setChapterIds(previous => previous.includes(id) ? previous.filter(other => other !== id) : [...previous, id])
  }
  /** 下一帧只定位到发起操作的课程预览，切课或切模式会卸载旧节点。 */
  function focusPreview(slug: string) {
    requestAnimationFrame(() => {
      const section = previewRef.current
      if (!section || section.dataset.courseSlug !== slug) return
      section.focus({ preventScroll: true })
      section.scrollIntoView({ block: 'nearest' })
    })
  }
  async function submit(event: FormEvent) {
    event.preventDefault()
    setBusy(true); setError(''); setCopyStatus('')
    try {
      const pack = await api<ContextPackResponse>(path + '/context-pack', 'POST', { mode: currentMode, chapter_ids: chapterIds, pain_point: painPoint.trim() } satisfies ContextPackRequest)
      if (pack.file_path) generated.set(pack.file_path, pack)
      if (pack.course_slug !== course.slug || !previewRef.current) return
      setPreview({ pack, excerpt: false })
      setRevision(n => n + 1)
      focusPreview(course.slug)
    } catch (err) { setError(err instanceof Error ? err.message : '生成失败，请重试。') }
    finally { setBusy(false) }
  }
  function openRecord(record: ContextPackHistoryItem) {
    if (record.course_slug !== course.slug) return
    const full = generated.get(record.file_path)
    setPreview({ pack: full ?? { mode: record.mode, content: record.preview, file_path: record.file_path, agent_paths: [] }, excerpt: !full })
    setCopyStatus(''); setError('')
    focusPreview(course.slug)
  }
  async function copy(text: string, done: string) {
    try { await copyText(text); setCopyStatus(done) }
    catch { setCopyStatus('复制失败，请手动选择并复制文本。') }
  }
  const paths = preview ? [...new Set([...preview.pack.agent_paths, preview.pack.file_path].filter(Boolean))] : []
  const allSelected = eligible.length > 0 && eligible.every(c => chapterIds.includes(c.id))
  return <div className="sc-workspace">
    <header className="view-header"><div><h1>AI 上下文包</h1><p>把本校考纲、课堂证据和眼前的难题整理成一份可以直接交给 AI 的提示词。</p></div></header>
    <div className="sc-pack-layout">
      <section className="panel">
        <div className="sc-section-header"><div><h2><SlidersHorizontal size={19} />生成配置</h2><p>{course.name}</p></div></div>
        <form onSubmit={submit} className="sc-form sc-config">
          <fieldset disabled={busy} className="sc-fieldset"><legend>学习模式</legend>
            <div className="segmented sc-mode" aria-label="上下文包学习模式">
              <button type="button" aria-pressed={!override} onClick={() => setMode('')}>跟随全局</button>
              <button type="button" aria-pressed={override === 'sprint'} onClick={() => setMode('sprint')}>期末速通</button>
              <button type="button" aria-pressed={override === 'deep'} onClick={() => setMode('deep')}>深入伴学</button>
            </div><p className="sc-meta">本次生成使用{modeNames[currentMode]}模式</p>
          </fieldset>
          <fieldset disabled={busy} className="sc-fieldset"><legend>目标章节</legend>
            <div className="sc-check-heading"><span>已选 {chapterIds.length} / {eligible.length} 章</span>{eligible.length > 0 && <button type="button" className="sc-text-btn" onClick={() => setChapterIds(allSelected ? [] : eligible.map(c => c.id))}>{allSelected ? '清空选择' : '全选'}</button>}</div>
            <div className="sc-chapter-choices">{eligible.length ? eligible.map(c =>
              <label className="sc-check" key={c.id}><input type="checkbox" checked={chapterIds.includes(c.id)} onChange={() => toggle(c.id)} /><span><small>{c.chapter_code}</small> {c.title}</span></label>
            ) : <p className="sc-placeholder">尚无可选章节，可先生成全课考纲和证据摘要。</p>}</div>
            {!!eligible.length && !chapterIds.length && <p className="sc-meta">未勾选时，当前模式会取{currentMode === 'sprint' ? '必考核心章节' : '全部可选章节'}。</p>}
            {course.chapters.some(c => c.syllabus_status === 'excluded') && <p className="sc-meta">明确不考的章节会自动列入提示词的禁区清单。</p>}
          </fieldset>
          <label className="field">当前卡点（选填）<textarea disabled={busy} rows={4} value={painPoint} onChange={e => onPainPoint(e.target.value)} placeholder="贴入题目，或写下卡在哪一步" /></label>
          {error && <p role="alert" className="error">{error}</p>}
          <button className="btn primary sc-generate" type="submit" disabled={busy}><Sparkles size={16} />{busy ? '正在生成…' : '生成防跑偏上下文包'}</button>
        </form>
      </section>
      <div className="panel sc-output" ref={previewRef} data-course-slug={course.slug} tabIndex={-1} role="region" aria-label="提示词与本地读取路径">
        <div className="sc-section-header"><div><h2><FileText size={19} />{preview?.excerpt ? '历史记录预览' : '提示词预览'}</h2>
          {preview && <p>{modeNames[preview.pack.mode]} · Markdown</p>}</div>
          {preview?.pack.content && <button className="btn" onClick={() => void copy(preview.pack.content, preview.excerpt ? '已复制历史预览' : '已复制完整提示词')}><ClipboardCopy size={15} />{preview.excerpt ? '复制预览' : '复制提示词'}</button>}</div>
        {preview ? <>
          {preview.excerpt && <p className="sc-excerpt">以下为存档预览，完整 Markdown 位于下方导出路径。</p>}
          {preview.pack.content ? <MarkdownPreview content={preview.pack.content} /> : <p className="sc-placeholder">此记录未提供正文预览，可从本地导出路径读取。</p>}
          {paths.length > 0 && <div className="sc-paths"><h3>本地读取路径</h3><p>Antigravity、Codex 或 ChatGPT 可在有本地文件访问权限时读取这些文件。</p>
            <dl>{paths.map(file => <Fragment key={file}>
              <dt>{/(?:^|[\\/])COURSE_BRIEF\.md$/i.test(file) ? '课程简报' : /(?:^|[\\/])profile\.json$/i.test(file) ? '结构化档案' : /(?:^|[\\/])INDEX\.md$/i.test(file) ? '教材目录' : '导出文件'}</dt><dd><code className="sc-path">{file}</code></dd>
            </Fragment>)}</dl>
            <button className="btn" onClick={() => void copy(paths.join('\n'), '已复制本地路径')}><ClipboardCopy size={15} />复制路径</button>
          </div>}
        </> : <div className="sc-blank sc-preview-empty"><FileText size={32} /><h3>等待生成上下文包</h3><p>选好章节后点击生成，也可以从下方打开已有记录。</p></div>}
        {copyStatus && <p role="status" className="sc-feedback">{copyStatus.startsWith('已') && <Check size={15} />}{copyStatus}</p>}
      </div>
    </div>
    <section className="panel sc-history">
      <div className="sc-section-header"><h2><History size={19} />生成历史</h2><span className="sc-count">{history.length} 份</span></div>
      {historyError ? <div className="sc-history-state" role="alert">{historyError} <button className="btn" onClick={() => setRevision(n => n + 1)}>重新读取</button></div> :
        history.length ? <ul>{history.map(item => <li key={item.id}><button type="button" disabled={busy} className="sc-history-row" aria-pressed={preview?.pack.file_path === item.file_path} onClick={() => openRecord(item)}>
          <ListChecks size={17} /><strong>{modeNames[item.mode]}上下文包</strong><time dateTime={item.created_at}>{historyDate(item.created_at)}</time><ChevronRight size={15} />
        </button></li>)}</ul> : <p className="sc-history-state">{historyLoading ? '正在读取生成记录…' : '尚无生成记录。生成后会在这里留下存档。'}</p>}
    </section>
    <p className="sc-meta">教材知识库中与目标考纲章节匹配的原文会自动附入上下文包，保留书名和页码。填写卡点可优先引用相关段落。</p>
  </div>
}

/** 卡点属于课程；切换全局模式时仅重建该模式的章节配置与预览。 */
function CourseDraft(props: WorkspaceProps) {
  const [painPoint, setPainPoint] = useState('')
  return <Generator key={props.mode} {...props} painPoint={painPoint} onPainPoint={setPainPoint} />
}

export default function ContextPackView(props: WorkspaceProps) {
  return <CourseDraft key={props.course.slug} {...props} />
}
