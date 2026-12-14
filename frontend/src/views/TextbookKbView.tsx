import { useEffect, useRef, useState, type FormEvent } from 'react'
import { BookOpen, Copy, ExternalLink, FileSearch, Search, Upload } from 'lucide-react'
import { api, apiForm, copyText, coursePath } from '../api'
import Modal from '../components/Modal'
import type {
  AcquisitionLink, ConverterBackendInfo, IsbnImageResult, OfficialTocEntry, PdfVerificationReport,
  TextbookAcquisitionGuide, TextbookChapterDetail, TextbookClue, TextbookDetail, TextbookFileRequest,
  TextbookIngestRequest, TextbookIngestResult, TextbookLockRequest, TextbookSearchHit, WorkspaceProps,
} from '../types'

type Panel = 'edition' | 'acquire' | 'read' | 'search'
type BookDraft = Pick<TextbookDetail, 'title' | 'authors' | 'publisher' | 'edition' | 'isbn'> & { toc: string }
type Source = { path: string; file: File | null }
const panels: [Panel, string][] = [['edition', '定版与验真'], ['acquire', '获取与入库'], ['read', '章节阅读'], ['search', '全文检索']]
const fields: [Exclude<keyof BookDraft, 'toc'>, string][] = [
  ['title', '书名'], ['authors', '主编 / 作者'], ['publisher', '出版社'], ['edition', '版次'], ['isbn', 'ISBN'],
]
const statusNames = { verified: '同版次已验真', drift_warning: '版次偏移预警', skeleton_only: '目录骨架模式', unverified: '未验真' }
const chapterStatuses: Record<string, string> = { missing: '缺失', matched: '吻合', shifted: '章号偏移', partial: '部分匹配' }
const localBackend = 'local_pymupdf_rapidocr'
const ingestAction = '分片转换教材'
type PageProgress = Pick<TextbookDetail, 'id' | 'processed_pages' | 'total_pages'>

function errorText(error: unknown) {
  return error instanceof Error ? error.message : '读取失败，请重试。'
}

/** 只显示当前路径的结果，避免快速切章时较慢的旧请求覆盖正文。 */
function useRead<T>(path: string | null) {
  const [revision, setRevision] = useState(0)
  const [result, setResult] = useState<{ path: string; data?: T; error?: string } | null>(null)
  useEffect(() => {
    if (!path) return
    let current = true
    api<T>(path).then(data => { if (current) setResult({ path, data }) })
      .catch(cause => { if (current) setResult({ path, error: errorText(cause) }) })
    return () => { current = false }
  }, [path, revision])
  return {
    data: result?.path === path ? result?.data : undefined,
    error: result?.path === path ? result?.error : undefined,
    reload() { setResult(null); setRevision(n => n + 1) },
  }
}

/** 严格按“章节号 | 标题 | 起始页”逐行读入，报错指出原始行号。 */
function parseToc(value: string): OfficialTocEntry[] {
  return value.split(/\r?\n/).flatMap((line, i) => {
    if (!line.trim()) return []
    const parts = line.split(/[|｜]/).map(part => part.trim())
    const [code, title, page] = parts
    if (parts.length !== 3 || !title || !/^\d+$/.test(page) || !Number.isSafeInteger(Number(page)) || Number(page) < 1) {
      throw new Error(`目录第 ${i + 1} 行请填写“章节号 | 章节标题 | 起始页”，起始页须为正整数。`)
    }
    return [{ chapter_code: code, title, page_start: Number(page) }]
  })
}

/** 课堂原话可能只提到版次或书号，只覆盖能从该条原话识别的字段。 */
function clueFields(clue: TextbookClue): Partial<BookDraft> {
  const quote = clue.quote.normalize('NFKC').trim()
  const result: Partial<BookDraft> = {}
  const title = /《([^》]+)》/.exec(quote)?.[1] || /(?:书名|指定教材|教材)\s*[:：]\s*([^,，。;；（(]+)/.exec(quote)?.[1]
  const isbn = /(?:97[89](?:[ -]*\d){10}|\b\d(?:[ -]*\d){8}[ -]*[\dXx]\b)/.exec(quote)?.[0]
  const authors = /(?:主编|编著|作者)\s*[:：]\s*([^,，。;；]+)/.exec(quote)?.[1]
    || /([\u4e00-\u9fff]{2,4}(?:[、和][\u4e00-\u9fff]{2,4})*)\s*(?:主编|编著)/.exec(quote)?.[1]
  const publisher = /([\u4e00-\u9fffA-Za-z]{2,18}出版社)/.exec(quote)?.[1]
  const edition = /第\s*[一二两三四五六七八九十百\d]+\s*版/.exec(quote)?.[0]
  if (title?.trim()) result.title = title.trim()
  if (isbn) result.isbn = isbn.replace(/[ -]/g, '').toUpperCase()
  if (authors) result.authors = authors.trim()
  if (publisher) result.publisher = publisher
  if (edition) result.edition = edition
  if (!Object.keys(result).length || (!title && clue.locator === 'textbook')) {
    result.title = quote.replace(/\s*(?:第\s*[一二两三四五六七八九十百\d]+\s*版|\(ISBN\b).*$/i, '').trim() || quote
  }
  return result
}

/** 列表中的历史报告是字典，未验真的教材返回空对象。 */
function storedReport(book?: TextbookDetail): PdfVerificationReport | null {
  const report = book?.verification_report
  if (!report || (report.verification_status !== 'verified' && report.verification_status !== 'drift_warning')
    || typeof report.match_score !== 'number' || !Array.isArray(report.matched_chapters) || !Array.isArray(report.drift_warnings)) return null
  return {
    verification_status: report.verification_status, match_score: report.match_score,
    detected_isbn: String(report.detected_isbn ?? ''), detected_edition: String(report.detected_edition ?? ''),
    matched_chapters: report.matched_chapters, drift_warnings: report.drift_warnings,
  }
}

/** 文件输入和投放共用一份选中状态，路径与上传始终只选其中一种。 */
function SourcePicker({ source, change, verify, disabled }: { source: Source; change: (source: Source) => void; verify: boolean; disabled: boolean }) {
  const [error, setError] = useState('')
  function pick(file?: File) {
    if (!file || disabled) return
    const allowed = verify ? /\.pdf$/i : /\.(?:pdf|docx|md)$/i
    if (!allowed.test(file.name)) { setError(verify ? '请选择 PDF 文件。' : '请选择 PDF、DOCX 或 Markdown 文件。'); return }
    change({ path: '', file }); setError('')
  }
  return <div className="tb-fields">
    <label className="field">本机文件路径<input value={source.path} disabled={disabled} placeholder={verify ? '候选教材的 PDF 完整路径' : '教材的完整路径'} onChange={e => {
      change({ path: e.target.value, file: null }); setError('')
    }} /></label>
    <label className="tb-drop field" onDragOver={e => e.preventDefault()} onDrop={e => {
      e.preventDefault()
      if (e.dataTransfer.files.length > 1) { setError('请每次选择一份教材。'); return }
      pick(e.dataTransfer.files[0])
    }}><span><Upload size={15} /> {source.file?.name || (verify ? '拖入或选择候选 PDF' : '拖入或选择 PDF / DOCX / MD')}</span>
      <input type="file" disabled={disabled} aria-label={verify ? '上传验真 PDF' : '上传待转换教材'} accept={verify ? '.pdf' : '.pdf,.docx,.md'}
        onChange={e => { pick(e.currentTarget.files?.[0]); e.currentTarget.value = '' }} /></label>
    {error && <p className="error" role="alert">{error}</p>}
  </div>
}

/** 选择上传时由浏览器设置 multipart 边界，断点续跑也可直接复用服务端原件路径。 */
function sendSource<T>(url: string, source: Source, request: TextbookFileRequest | TextbookIngestRequest) {
  if (!source.file) return api<T>(url, 'POST', request)
  const data = new FormData()
  data.append('file', source.file)
  for (const [key, value] of Object.entries(request)) {
    if (key !== 'file_path' && value != null) data.append(key, String(value))
  }
  return apiForm<T>(url, data)
}

function Verification({ report, source }: { report: PdfVerificationReport; source: string }) {
  return <div className="tb-section">
    <div className="tb-toolbar"><strong>候选验真结果</strong><span className="tb-badge" data-state={report.verification_status}>{statusNames[report.verification_status]}</span>
      <span>匹配度 {(report.match_score * 100).toFixed(1)}%</span></div>
    {source && <p className="tb-path">{source}</p>}
    <p>检出 ISBN {report.detected_isbn || '未知'} · 检出版次 {report.detected_edition || '未知'}</p>
    {!!report.drift_warnings.length && <div className="tb-warning"><strong>版次与章节核对提示</strong>
      <ul>{report.drift_warnings.map((warning, i) => <li key={i}>{warning}</li>)}</ul></div>}
    {!!report.matched_chapters.length && <table className="tb-table"><caption>逐章指纹对照</caption>
      <thead><tr><th scope="col">本校考纲</th><th scope="col">PDF 章名</th><th scope="col">结果</th></tr></thead>
      <tbody>{report.matched_chapters.map((row, i) => <tr key={i}><td>{row.course_chapter}</td>
        <td>{row.pdf_heading || '未检出'}</td><td>{chapterStatuses[row.status] || row.status}</td></tr>)}</tbody></table>}
  </div>
}

/** 获取向导按课程锁定版本生成。切换到同课其他版次时沿用服务器给出的平台和检索入口，替换检索词。 */
function bookLinks(guide: TextbookAcquisitionGuide, book: TextbookDetail | undefined, libraries: boolean) {
  const links = libraries ? guide.library_links : guide.open_links
  const title = guide.library_links.find(link => link.name.includes('汇雅'))?.keyword
  if (!book || !title) return links
  return links.map(link => {
    const preferTitle = !libraries || /汇雅|CADAL|智慧教育/.test(link.name)
    const keyword = (preferTitle ? book.title : book.isbn || book.title)
    const old = link.keyword || title
    if (old === keyword) return link
    const url = new URL(link.url)
    for (const [key, value] of [...url.searchParams]) {
      if (value.includes(old)) url.searchParams.set(key, value.replace(old, () => keyword))
    }
    return { ...link, keyword, url: url.href }
  })
}

function LinkList({ links, copy, library }: { links: AcquisitionLink[]; copy: (text: string) => void; library?: boolean }) {
  return <ul className="tb-links">{links.map(link => <li key={link.name}>
    <a href={link.url} target="_blank" rel="noreferrer">{link.name} <ExternalLink size={13} /></a>
    {library && <><p className="tb-muted">{link.hint || '经学校图书馆或校园网登录后可查询本校馆藏。'}</p>
      <div className="tb-actions"><button type="button" className="btn compact" onClick={() => copy(link.keyword)}><Copy size={13} />复制检索词</button>
        {link.hint && link.platform_url && <a href={link.platform_url} target="_blank" rel="noreferrer">机构入口</a>}</div>
      <small>{link.keyword}</small></>}
  </li>)}</ul>
}

/** 后端返回纯文本片段，用 React 文本节点标记整词与 FTS 回退命中的中文二元词。 */
function Highlight({ snippet, query }: { snippet: string; query: string }) {
  const tokens = query.toLowerCase().match(/[\p{Script=Han}]+|[a-z0-9]+/gu) ?? []
  const pieces = [...tokens]
  for (const token of tokens) {
    if (!/\p{Script=Han}/u.test(token)) continue
    const chars = Array.from(token)
    chars.slice(1).forEach((char, i) => pieces.push(chars[i] + char))
  }
  const choices = [...new Set(pieces)].sort((a, b) => b.length - a.length)
  if (!choices.length) return <>{snippet}</>
  const parts = snippet.split(new RegExp('(' + choices.join('|') + ')', 'giu'))
  return <>{parts.map((part, i) => i % 2 ? <mark key={i}>{part}</mark> : part)}</>
}

type Run = (label: string, action: () => Promise<void>) => void
interface BookProps {
  course: WorkspaceProps['course']; book?: TextbookDetail; books: TextbookDetail[]
  base: string; backends: ConverterBackendInfo[]; panel: Panel; setPanel: (panel: Panel) => void
  chapter: number | null; openChapter: (id: number, index: number) => void; busy: string; run: Run
  saved: (book: TextbookDetail) => Promise<void>; refreshBooks: () => Promise<TextbookDetail[]>; notice: (message: string) => void
}

/** 把定版、验真与转换的未提交状态绑定到教材 ID，跨书阅读时清空上一册的路径和文件。 */
function BookWorkspace({ course, book, books, base, backends, panel, setPanel, chapter, openChapter, busy, run, saved, refreshBooks, notice }: BookProps) {
  const [draft, setDraft] = useState<BookDraft>(() => ({
    title: book?.title ?? (books.length ? '' : course.textbook), authors: book?.authors ?? '', publisher: book?.publisher ?? '',
    edition: book?.edition ?? '', isbn: book?.isbn ?? '', toc: book?.official_toc.map(row => [row.chapter_code, row.title, row.page_start].join(' | ')).join('\n') ?? '',
  }))
  const [clues, setClues] = useState<TextbookClue[] | null>(book?.clues.length ? book.clues : null)
  const [showClues, setShowClues] = useState(false)
  const [isbn, setIsbn] = useState<IsbnImageResult | null>(null)
  const [source, setSource] = useState<Source>({ path: book?.source_pdf_path || '', file: null })
  const [candidate, setCandidate] = useState<{ report: PdfVerificationReport; label: string } | null>(null)
  const [chunk, setChunk] = useState(String(book?.chunk_size || 12))
  const [budget, setBudget] = useState('')
  const [backend, setBackend] = useState(book?.pipeline_backend || localBackend)
  const [ingestResult, setIngestResult] = useState<TextbookIngestResult | null>(null)
  const [photoChapter, setPhotoChapter] = useState('')
  const [photoPage, setPhotoPage] = useState('')
  const [photo, setPhoto] = useState<File | null>(null)
  const photoInput = useRef<HTMLInputElement>(null)
  const [manualSummary, setManualSummary] = useState<string | null>(null)
  const [query, setQuery] = useState('')
  const [search, setSearch] = useState<{ query: string; hits: TextbookSearchHit[] } | null>(null)
  const guide = useRead<TextbookAcquisitionGuide>(panel === 'acquire' ? base + '/acquisition-guide' : null)
  const chosen = book?.chapters.find(row => row.chapter_index === chapter) || book?.chapters[0]
  const detail = useRead<TextbookChapterDetail>(panel === 'read' && chosen ? `${base}/${chosen.textbook_id}/chapters/${chosen.chapter_index}` : null)
  const syllabusName = (id: number | null) => course.chapters.find(node => node.id === id)?.title || '尚未关联考纲'
  const report = candidate?.report ?? storedReport(book)
  const sourceName = source.file?.name || source.path.trim()
  const selectedPhotoChapter = Number(photoChapter || book?.chapters[0]?.chapter_index || 0)
  const disabled = Boolean(busy)
  function copy(value: string) { run('复制中', async () => { await copyText(value); notice('已复制到剪贴板。') }) }
  /** 保留同一份完整摘要，剪贴板不可用时在当前教材内提供手动复制。 */
  function copySummary() {
    if (!book) return
    const summary = [book.title, ...book.chapters.map(row =>
      [row.chapter_code, row.title, `P.${row.page_start}–${row.page_end}`, row.excerpt.slice(0, 180)].filter(Boolean).join(' · ')
    )].join('\n')
    run('复制全书摘要', async () => {
      try { await copyText(summary); notice('已复制全书摘要。') }
      catch { setManualSummary(summary) }
    })
  }
  function lock(event: FormEvent) {
    event.preventDefault()
    run('锁定教材版本', async () => {
      const request: TextbookLockRequest = {
        ...(book ? { textbook_id: book.id } : {}), title: draft.title.trim(), authors: draft.authors.trim(),
        publisher: draft.publisher.trim(), edition: draft.edition.trim(), isbn: draft.isbn.trim(), official_toc: parseToc(draft.toc),
      }
      const locked = await api<TextbookDetail>(base + '/lock', 'POST', request)
      setCandidate(null); setClues(locked.clues); await saved(locked); notice('已锁定《' + locked.title + '》的教材版本。')
    })
  }
  function readIsbn(file?: File) {
    if (!file) return
    run('识别封底 ISBN', async () => {
      const data = new FormData(); data.append('file', file)
      const result = await apiForm<IsbnImageResult>(base + '/parse-isbn-image', data)
      setIsbn(result)
      if (result.isbn) setDraft(previous => ({ ...previous, isbn: result.isbn }))
    })
  }
  function verify(event: FormEvent) {
    event.preventDefault()
    if (!book) return
    run('核验 PDF 指纹', async () => {
      const report = await sendSource<PdfVerificationReport>(base + '/verify-pdf', source, { textbook_id: book.id, file_path: sourceName })
      setCandidate({ report, label: sourceName }); await refreshBooks()
    })
  }
  function ingest(event: FormEvent) {
    event.preventDefault()
    if (!book) return
    run(ingestAction, async () => {
      let result: TextbookIngestResult
      try {
        result = await sendSource<TextbookIngestResult>(base + '/ingest', source, {
          file_path: sourceName, textbook_id: book.id, chunk_size: Number(chunk), backend, ...(budget ? { max_pages: Number(budget) } : {}),
        })
      } catch (cause) {
        // 服务按片提交，报错之后也要读取已经持久化的页数。
        try { await refreshBooks() }
        catch (readError) {
          throw new Error(`教材入库失败。${errorText(cause)} 重新读取已保存的转换进度也失败了。${errorText(readError)}`)
        }
        throw cause
      }
      setIngestResult(result); setCandidate(null)
      notice(`已转换 ${result.processed_pages} / ${result.total_pages} 页。`)
      const stored = (await refreshBooks()).find(item => item.id === book.id)
      // 上传成功后使用服务端已保存的原件续跑，避免重复传输整本书。
      if (stored?.source_pdf_path) setSource({ path: stored.source_pdf_path, file: null })
    })
  }
  function supplement(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!book || !photo || disabled) return
    run('识别例题补页', async () => {
      const data = new FormData()
      data.append('chapter_index', String(selectedPhotoChapter)); data.append('page_label', photoPage.trim()); data.append('file', photo)
      const updated = await apiForm<TextbookChapterDetail>(`${base}/${book.id}/supplement-photo`, data)
      if (photoInput.current) photoInput.current.value = ''
      setPhoto(null); setPhotoPage('')
      await refreshBooks(); openChapter(book.id, updated.chapter_index); notice('补页已归入《' + updated.title + '》。')
    })
  }
  function find(event: FormEvent) {
    event.preventDefault()
    const term = query.trim()
    if (!term) return
    run('检索本课教材', async () => {
      const hits = await api<TextbookSearchHit[]>(base + '/search?' + new URLSearchParams({ q: term }))
      setSearch({ query: term, hits })
    })
  }
  function chooseSource(path: string, tab: Panel) {
    setSource({ path, file: null }); setPanel(tab)
    requestAnimationFrame(() => document.getElementById(tab === 'edition' ? 'tb-verify' : 'tb-ingest')?.focus())
  }
  return <>
    {panel === 'edition' && <div className="panel tb-panel">
      <section className="tb-section"><h2>课堂教材线索</h2>
        <button className="btn" disabled={disabled} onClick={() => run('挖掘教材线索', async () => {
          setClues(await api<TextbookClue[]>(base + '/clues')); setShowClues(true)
        })}><FileSearch size={15} />自动挖掘本课教材线索</button>
        {clues && (clues.length ? <details open={showClues} onToggle={e => setShowClues(e.currentTarget.open)}><summary>{clues.length} 条原话</summary><ul className="tb-list">{clues.map((clue, i) => <li key={i}>
          <blockquote>{clue.quote}</blockquote><small className="tb-path">{clue.source_file} · {clue.locator}</small>
          <button className="btn compact" disabled={disabled} onClick={() => { setDraft(current => ({ ...current, ...clueFields(clue) })); notice('线索已填入书目，请核对后锁定。') }}>填入书目</button>
        </li>)}</ul></details> : <p className="tb-muted">本课材料中尚未找到教材线索，可直接填写书目。</p>)}
      </section>
      <section className="tb-section"><h2>锁定教材版本</h2>
        <form className="tb-form" onSubmit={lock}><div className="tb-fields">{fields.map(([key, label]) =>
          <label key={key} className="field">{label}{key === 'title' ? '（必填）' : ''}<input value={draft[key]} required={key === 'title'} disabled={disabled}
            onChange={e => setDraft(current => ({ ...current, [key]: e.target.value }))} /></label>)}
          <label className="field">封底 ISBN 条码图<input type="file" aria-label="上传封底 ISBN 条码图识别" accept="image/*" disabled={disabled}
            onChange={e => { readIsbn(e.currentTarget.files?.[0]); e.currentTarget.value = '' }} /></label>
        </div>{isbn && <div className={isbn.valid ? 'tb-notice' : 'tb-warning'} role="status">
          {isbn.valid ? 'ISBN 校验通过' : isbn.isbn ? 'ISBN 校验位有误，请人工核对' : '未识别出 ISBN，可手动填写'} {isbn.isbn}
          {isbn.raw_text && <details><summary>识别原文</summary><p className="tb-content">{isbn.raw_text}</p></details>}</div>}
          <label className="field">官方目录骨架（选填）<small>每行一章，按章节号 | 章节标题 | 起始页填写。</small>
            <textarea rows={3} placeholder="第一章 | 绪论 | 1" value={draft.toc} disabled={disabled} onChange={e => setDraft(current => ({ ...current, toc: e.target.value }))} /></label>
          <div><button className="btn primary" disabled={disabled || !draft.title.trim()}>锁定此教材版本</button></div>
        </form>
      </section>
      <section className="tb-section" id="tb-verify" tabIndex={-1}><h2>候选 PDF 指纹验真</h2>
        {book ? <><form className="tb-form" onSubmit={verify}>
          <SourcePicker key="verify" source={source} change={setSource} verify disabled={disabled} />
          <div className="tb-actions"><button className="btn primary" disabled={disabled || !/\.pdf$/i.test(sourceName)}>核验候选 PDF</button>
            <button className="btn" type="button" disabled={disabled} onClick={() => setPanel('acquire')}>从本机候选选择</button></div>
        </form>{report && <Verification report={report} source={candidate?.label || String(book.verification_report.candidate_path || '')} />}</>
          : <p className="tb-muted">锁定书目后，可用候选 PDF 的 ISBN、版次和章节与课堂指纹比对。</p>}
      </section>
    </div>}
    {panel === 'acquire' && <div className="panel tb-panel">
      <section className="tb-section"><div className="tb-toolbar"><h2>1 · 本机只读资料</h2><button className="btn compact" disabled={disabled} onClick={guide.reload}>刷新候选与渠道</button></div>
        {guide.error && <p className="error" role="alert">{guide.error}</p>}
        {!guide.data && !guide.error && <p role="status">正在查找本课资料和教参渠道…</p>}
        {guide.data && (guide.data.local_files.length ? <ul className="tb-list">{guide.data.local_files.map(path => <li key={path}>
          <span className="tb-path">{path}</span><div className="tb-actions">{/\.pdf$/i.test(path) && <button className="btn compact" disabled={!book || disabled} onClick={() => chooseSource(path, 'edition')}>验真</button>}
            <button className="btn compact" disabled={!book || disabled} onClick={() => chooseSource(path, 'acquire')}>分片入库</button></div></li>)}</ul>
          : <p className="tb-muted">尚未发现本机候选文件，可在下方上传或填写已有文件路径。</p>)}
        {!book && <button className="btn compact" onClick={() => setPanel('edition')}>先锁定教材版本</button>}
      </section>
      <section className="tb-section"><h2>2 · 高校图书馆正版教参</h2>
        {guide.data && <LinkList links={bookLinks(guide.data, book, true)} copy={copy} library />}</section>
      <section className="tb-section" id="tb-ingest" tabIndex={-1}><h2>3 · 文件收件箱与分片转换</h2>
        {guide.data && <p>工作台收件箱 <code className="tb-path">{guide.data.inbox_path}</code> <button className="btn compact" onClick={() => copy(guide.data!.inbox_path)}>复制路径</button></p>}
        {book ? <form className="tb-form" onSubmit={ingest}>
          <SourcePicker key="ingest" source={source} change={setSource} verify={false} disabled={disabled} />
          <div className="tb-fields"><label className="field">每片页数（10–15）<input type="number" required min={10} max={15} step={1} value={chunk} onChange={e => setChunk(e.target.value)} /></label>
            <label className="field">本次页数预算（选填）<input type="number" min={1} step={1} value={budget} placeholder="留空处理全部剩余页" onChange={e => setBudget(e.target.value)} /></label>
            <label className="field">转换后端<select value={backend} onChange={e => setBackend(e.target.value)}>
              {!backends.some(b => b.name === backend) && <option value={backend}>{backend}</option>}
              {backends.map(item => <option key={item.name} value={item.name}>{item.name}{item.available ? ' · 可用' : ' · 不可用，将回退'}</option>)}
            </select></label></div>
          <div><button className="btn primary" disabled={disabled || !/\.(pdf|docx|md)$/i.test(sourceName)}>{book.processed_pages ? '断点续跑转换' : '开始分片转换'}</button></div>
          <p>已入库 {book.processed_pages} / {book.total_pages} 页{book.pipeline_backend ? ' · ' + book.pipeline_backend : ''}</p>
          {book.total_pages > 0 && <progress className="progress-track" aria-label="教材分片入库进度" value={book.processed_pages} max={book.total_pages} />}
          {ingestResult?.fallback_from && <p className="tb-warning">转换后端已从 {ingestResult.fallback_from} 回退至 {ingestResult.backend}。</p>}
        </form> : <p className="tb-muted">先锁定教材，即可将本地 PDF、DOCX 或 Markdown 按片入库。</p>}
      </section>
      <section className="tb-section"><h2>4 · 开源高校讲义与公开笔记</h2>{guide.data && <LinkList links={bookLinks(guide.data, book, false)} copy={copy} />}</section>
      <section className="tb-section"><h2>5 · 目录骨架与重点例题补页</h2>
        <p className="tb-muted">{guide.data?.skeleton_guide || '缺少整本 PDF 时，可用官方目录或本校考纲与课堂证据建库。'}</p>
        {book && <><button className="btn" disabled={disabled || book.processed_pages > 0 || (!book.official_toc.length && !course.chapters.length)} onClick={() => run('建立目录骨架', async () => {
          await api<TextbookIngestResult>(`${base}/${book.id}/build-skeleton`, 'POST')
          setCandidate(null); await refreshBooks(); notice('章节骨架已发布，可阅读课堂证据或补入实拍页。')
        })}>用目录骨架与课堂证据建库</button>
        {!!book.chapters.length && <form className="tb-form tb-section" onSubmit={supplement}><h3>重点例题拍照补页</h3><div className="tb-fields">
          <label className="field">归入章节<select disabled={disabled} value={selectedPhotoChapter} onChange={e => setPhotoChapter(e.target.value)}>
            {book.chapters.map(row => <option key={row.id} value={row.chapter_index}>{row.chapter_code} {row.title}</option>)}</select></label>
          <label className="field">原书页码标签<input required disabled={disabled} maxLength={80} placeholder="如 P.86" value={photoPage} onChange={e => setPhotoPage(e.target.value)} /></label>
          <label className="field">例题照片<input ref={photoInput} type="file" required disabled={disabled} accept=".jpg,.jpeg,.png,.webp,.tif,.tiff,.bmp" onChange={e => setPhoto(e.target.files?.[0] || null)} /></label></div>
          <div><button className="btn" disabled={disabled || !photo || !photoPage.trim() || /[\[\]]/.test(photoPage)}>上传并归入章节</button></div></form>}</>}
      </section>
    </div>}
    {panel === 'read' && <section className="panel tb-panel"><div className="tb-section tb-toolbar"><h2>章节目录与原文</h2>
      {book?.index_md_path && <div className="tb-actions"><button className="btn compact" onClick={() => copy(book.index_md_path)}><Copy size={14} />复制 INDEX.md 路径</button>
        <button className="btn compact" disabled={disabled} onClick={copySummary}>复制全书摘要</button></div>}</div>
      {book && chosen ? <div className="tb-reader"><nav aria-label="教材章节目录" className="tb-toc">
        {book.chapters.map(row => <button key={row.id} aria-current={row.chapter_index === chosen.chapter_index ? 'page' : undefined} onClick={() => openChapter(book.id, row.chapter_index)}>
          <strong>{row.chapter_code} {row.title}</strong><small>P.{row.page_start}–{row.page_end} · {syllabusName(row.matched_syllabus_chapter_id)}</small>
          <small className="tb-path" title={row.md_path}>{row.md_path.split(/[\\/]/).pop()}</small></button>)}
      </nav><article className="tb-section"><h3>{chosen.title}</h3><code className="tb-path">{chosen.md_path}</code>
        {chosen.excerpt && <p><button className="btn compact" onClick={() => copy(chosen.excerpt)}><Copy size={14} />复制本章摘要</button></p>}
        {detail.data ? <div className="tb-content">{detail.data.content_md}</div> : detail.error ? <p className="error" role="alert">{detail.error} <button className="btn compact" onClick={detail.reload}>重试</button></p>
          : <p role="status">正在读取章节正文…</p>}</article></div>
        : <div className="tb-section"><p>本册尚无章节。完成分片转换或建立目录骨架后即可阅读。</p><button className="btn" onClick={() => setPanel(book ? 'acquire' : 'edition')}>{book ? '获取与入库' : '锁定教材版本'}</button></div>}
    </section>}
    {manualSummary !== null && <Modal title="手动复制全书摘要" onClose={() => setManualSummary(null)}>
      <label className="field">自动复制失败，请全选下方摘要并复制。
        <textarea rows={10} readOnly autoFocus value={manualSummary} onFocus={event => event.currentTarget.select()} />
      </label>
    </Modal>}
    {panel === 'search' && <section className="panel tb-panel"><div className="tb-section"><h2>FTS5 中文全文检索</h2>
      <form className="tb-toolbar" onSubmit={find}><label className="field">检索本课所有教材<input type="search" required maxLength={512} value={query}
        placeholder="输入概念、定理或例题关键词" onChange={e => setQuery(e.target.value)} /></label>
        <button className="btn primary" disabled={disabled || !query.trim()}><Search size={15} />搜索</button></form>
      {search && <><p role="status">“{search.query}” · {search.hits.length} 条结果</p>{search.hits.length ? <ul className="tb-list">{search.hits.map((hit, i) =>
        <li key={i}><div className="tb-toolbar"><strong>{hit.chapter_title}</strong><span>{hit.page_range || '目录条目'}</span></div>
          <small>{books.find(b => b.id === hit.textbook_id)?.title} · {syllabusName(hit.matched_syllabus_chapter_id)}</small>
          <p className="tb-snippet"><Highlight snippet={hit.snippet} query={search.query} /></p>
          <button className="btn compact" onClick={() => openChapter(hit.textbook_id, hit.chapter_index)}><BookOpen size={14} />阅读本章</button></li>)}</ul>
        : <p className="tb-muted">未找到对应片段。可缩短关键词，或先将教材原文、例题补页入库。</p>}</>}
    </div></section>}
  </>
}

/** 课程维度保留教材选择；所有修改显式携带教材 ID，检索结果可直接跨书打开。 */
export default function TextbookKbView({ course, onRefresh }: WorkspaceProps) {
  const base = coursePath(course.slug, 'textbook')
  const initial = useRead<TextbookDetail[]>(base)
  const engines = useRead<ConverterBackendInfo[]>('/api/textbook/backends')
  const [updated, setUpdated] = useState<TextbookDetail[] | null>(null)
  const books = updated ?? initial.data
  const [selected, setSelected] = useState<number | 'new' | null>(null)
  const [panel, setPanel] = useState<Panel>('edition')
  const [chapter, setChapter] = useState<number | null>(null)
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const [message, setMessage] = useState('')
  const locked = books?.find(b => b.title + (b.edition ? ' ' + b.edition : '') + (b.isbn ? '（ISBN ' + b.isbn + '）' : '') === course.textbook)
  const selectedBook = selected === 'new' ? undefined : books?.find(b => b.id === selected) ?? locked ?? books?.[0]
  const convertingId = busy === ingestAction ? selectedBook?.id : undefined
  const [progress, setProgress] = useState<PageProgress | null>(null)
  const [progressError, setProgressError] = useState('')
  const book = selectedBook && progress && progress.id === convertingId ? { ...selectedBook, ...progress } : selectedBook
  const backends = engines.data ?? book?.backends ?? []
  // 转换请求按分片提交，只在任务执行期间读取页数；完成后以最终目录和回退信息为准。
  useEffect(() => {
    if (convertingId === undefined) return
    let active = true
    let timer = window.setTimeout(poll, 4000)
    async function poll() {
      try {
        const books = await api<TextbookDetail[]>(base)
        const current = books.find(item => item.id === convertingId)
        if (active && current) {
          setProgress({ id: current.id, processed_pages: current.processed_pages, total_pages: current.total_pages })
          setProgressError('')
        }
      } catch (cause) {
        if (active) setProgressError(`读取转换进度失败，4 秒后重试。${errorText(cause)}`)
      }
      if (active) timer = window.setTimeout(poll, 4000)
    }
    return () => { active = false; window.clearTimeout(timer) }
  }, [base, convertingId])
  async function run(label: string, action: () => Promise<void>) {
    if (busy) return
    setBusy(label); setError(''); setMessage(''); setProgress(null); setProgressError('')
    try { await action() } catch (cause) { setError(errorText(cause)) } finally { setBusy('') }
  }
  function choose(id: number | 'new') {
    setSelected(id); setChapter(null); setError(''); setMessage('')
    if (id === 'new') setPanel('edition')
  }
  return <div className="tb-workspace">
    <header className="view-header"><div><h1>教材知识库</h1><p>{course.name}</p></div>
      {!!books?.length && <div className="tb-actions"><label className="field">当前教材<select value={book?.id ?? 'new'} disabled={Boolean(busy)}
        onChange={e => choose(e.target.value === 'new' ? 'new' : Number(e.target.value))}>
        {books.map(item => <option key={item.id} value={item.id}>{item.title} {item.edition}{item.isbn ? ' · ' + item.isbn : ''}</option>)}<option value="new">新增教材版本</option></select></label></div>}
    </header>
    {!books ? initial.error ? <p className="error" role="alert">{initial.error} <button className="btn compact" onClick={initial.reload}>重试</button></p> : <p role="status">正在读取课程教材…</p> : <>
      <section className="panel tb-overview" aria-label="教材状态概览">
        {book ? <><div className="tb-toolbar"><h2>{book.title}</h2><span className="tb-badge" data-state={book.verification_status}>{statusNames[book.verification_status]}</span></div>
          <dl className="tb-facts">{[['主编', book.authors], ['出版社', book.publisher], ['版次', book.edition], ['ISBN', book.isbn],
            ['匹配度', (book.match_score * 100).toFixed(1) + '%'], ['分片进度', book.processed_pages + ' / ' + book.total_pages + ' 页']].map(([label, value]) =>
              <div key={label}><dt>{label}</dt><dd>{value || '未填写'}</dd></div>)}</dl></> : <h2>{books.length ? '新增教材版本' : '本课尚未锁定教材'}</h2>}
        <details className="tb-backends"><summary>转换后端 · {backends.filter(b => b.available).length} / {backends.length} 可用</summary>
          {engines.error && <p className="error" role="alert">{engines.error} <button className="btn compact" onClick={engines.reload}>重试</button></p>}
          <ul className="tb-list">{backends.map(b => <li key={b.name}><strong>{b.name} · {b.available ? '可用' : '不可用'}</strong><small>{b.description}</small></li>)}</ul>
        </details>
      </section>
      <div className="segmented" role="group" aria-label="教材工作区">{panels.map(([id, label]) =>
        <button key={id} aria-pressed={panel === id} disabled={Boolean(busy)} onClick={() => { setPanel(id); setError(''); setMessage('') }}>{label}</button>)}</div>
      {busy && <p role="status" className="tb-notice">{busy}…</p>}
      {convertingId !== undefined && progressError && <p role="alert" className="error">{progressError}</p>}
      {error && <p role="alert" className="error">{error}</p>}
      {message && <p role="status" className="tb-notice">{message}</p>}
      <BookWorkspace key={book?.id ?? 'new'} course={course} book={book} books={books}
        base={base} backends={backends} panel={panel} setPanel={setPanel} chapter={chapter}
        openChapter={(id, index) => { setSelected(id); setChapter(index); setPanel('read') }} busy={busy} run={run} notice={setMessage}
        refreshBooks={async () => {
          const items = await api<TextbookDetail[]>(base); setUpdated(items); return items
        }}
        saved={async item => {
          setUpdated([...books.filter(b => b.id !== item.id), item].sort((a, b) => a.id - b.id)); setSelected(item.id)
          await onRefresh()
        }} />
    </>}
  </div>
}
