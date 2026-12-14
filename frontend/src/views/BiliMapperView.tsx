import { useEffect, useRef, useState, type FormEvent } from 'react'
import { ArrowDownToLine, ArrowRight, BookOpen, Check, ChevronDown, ExternalLink, Film, Link2, ListVideo, NotebookPen, Plus, RotateCcw, Search, SlidersHorizontal, Sparkles, Trash2, Video } from 'lucide-react'
import { api, copyText, coursePath, getBiliMatchRules, saveBiliMatchRules, suggestBiliMatchRules } from '../api'
import Modal from '../components/Modal'
import { ImagePreviewButton } from '../components/PdfPreviewModal'
import { usePendingKeys } from '../usePendingKeys'
import type {
  BiliAiRefinePromptRequest, BiliAiRefinePromptResponse, BiliAutoComposePlan, BiliAutoComposeRequest,
  BiliChapterBoostRule, BiliDeepVerifyRequest, BiliDeepVerifyResult, BiliExclusionBoundaryRule,
  BiliImportRequest, BiliImportResult, BiliMapRequest, BiliMatchRules, BiliMatchRulesSuggestResponse,
  BiliPartMapping, BiliPartProgressRequest, BiliQueriesResponse, BiliSearchCandidate, BiliSearchRequest,
  BiliSearchResponse, BiliSegmentCreateRequest, BiliSegmentItem, BiliSegmentUpdateRequest,
  BiliTopicGroupRule, BiliUpPreferenceCreateRequest, BiliUpPreferenceItem, BiliUpPreferenceKind,
  BiliVideoMapping, BiliVideoRole, BiliVideoUpdateRequest, BiliWarningItem,
  CapabilitiesResponse, CapabilityItem, ChapterNode, CourseProfile, StudyMode, WorkspaceProps,
} from '../types'
import '../styles/bili-settings.css'

type Verdict = BiliPartMapping['part_verdict']
type Filter = Verdict | 'all'

const filters: { key: Filter; label: string }[] = [
  { key: 'all', label: '全部' }, { key: 'must_watch', label: '仅看必看' },
  { key: 'optional', label: '补弱选看' }, { key: 'skip', label: '已跳过' },
]
const labels: Record<Verdict, string> = {
  must_watch: '必看（对应本校考点）', optional: '补弱选看', skip: '跳过（本校不考）',
}
const verdictNames: Record<Verdict, string> = { must_watch: '必看', optional: '选看', skip: '跳过' }
const roleNames: Record<BiliVideoRole, string> = { primary: '主课', gap_filler: '补洞课', drill_backup: '例题课' }
const sourceNames = { subtitle: '字幕', videoshot_ocr: '雪碧图 OCR', desc_comment: '课代表目录', manual: '手动', ai: 'AI' }
type VideoLibrary = ReturnType<typeof useVideoLibrary>

/** 按视频真实秒数生成易于比对的时长，同时用于笔记时间戳。 */
function duration(seconds: number) {
  const total = Math.max(0, Math.floor(seconds))
  const hours = Math.floor(total / 3600)
  const minutes = Math.floor(total / 60) % 60
  const tail = String(total % 60).padStart(2, '0')
  return hours ? `${hours}:${String(minutes).padStart(2, '0')}:${tail}` : `${minutes}:${tail}`
}

/** 为异步操作提供可阅读的错误信息。 */
function errorMessage(error: unknown) {
  return error instanceof Error ? error.message : '请求失败，请重试。'
}

/** 仅生成指向该视频指定分集的站外链接。 */
function watchUrl(bvid: string, page = 1, time?: number) {
  const query = new URLSearchParams({ p: String(page) })
  if (time !== undefined) query.set('t', String(time))
  return `https://www.bilibili.com/video/${encodeURIComponent(bvid)}?${query}`
}

/** 允许切片和分 P 通过空选项解除章节关联。 */
function ChapterOptions({ chapters }: { chapters: ChapterNode[] }) {
  return <><option value="">未绑定</option>{chapters.map(chapter =>
    <option key={chapter.id} value={chapter.id}>{chapter.chapter_code} {chapter.title}</option>)}</>
}

/** 分 P 和切片共用三种观看判定。 */
function VerdictOptions() {
  return <>{Object.entries(verdictNames).map(([value, label]) => <option key={value} value={value}>{label}</option>)}</>
}

/** 单集打卡和笔记以接口确认后的内容为准，保存期间锁住当前编辑行。 */
function PartRow({ bvid, part, chapters, saving, update }: {
  bvid: string; part: BiliPartMapping; chapters: ChapterNode[]; saving: boolean
  update: (page: number, change: BiliPartProgressRequest) => Promise<boolean | undefined>
}) {
  const [editing, setEditing] = useState(false)
  const [time, setTime] = useState('')
  const [note, setNote] = useState('')
  const [error, setError] = useState('')
  /** 应用单集微调并在对应行显示错误。 */
  async function persist(change: BiliPartProgressRequest) {
    if (saving) return false
    setError('')
    try { return await update(part.page, change) }
    catch (cause) { setError(errorMessage(cause)); return false }
  }
  /** 将用户输入的时间戳换算为站外直达的秒数。 */
  async function addNote(event: FormEvent) {
    event.preventDefault()
    const value = time.trim()
    if (!/^(?:\d+:)?\d+:[0-5]\d$/.test(value) || (value.split(':').length === 3 && Number(value.split(':')[1]) >= 60)) {
      setError('请按 分:秒 或 时:分:秒 填写时间，例如 12:30。')
      return
    }
    const seconds = value.split(':').reduce((sum, token) => sum * 60 + Number(token), 0)
    if (!Number.isSafeInteger(seconds) || (part.duration > 0 && seconds > part.duration)) {
      setError('时间戳超出了本集时长。')
      return
    }
    if (!note.trim()) { setError('请填写笔记内容。'); return }
    if (await persist({ timestamp_notes: [...part.timestamp_notes, { time_sec: seconds, time_label: duration(seconds), text: note.trim() }] })) {
      setNote(''); setTime('')
    }
  }
  return <li className="bili-part">
    <div className="bili-part-line">
      <label className="bili-watch"><input type="checkbox" checked={part.watched} disabled={saving}
        aria-label={`P${part.page} ${part.title} 已看`} onChange={e => void persist({ watched: e.target.checked })} />P{part.page}</label>
      <div className="bili-part-body">
        <a className="bili-part-title" href={watchUrl(bvid, part.page)} target="_blank" rel="noreferrer">{part.title}<ExternalLink size={14} /></a>
        <div className="bili-part-detail"><span className={`bili-verdict ${part.part_verdict}`}>{labels[part.part_verdict]}</span>{part.matched_chapter_title && <span>{part.matched_chapter_title}</span>}</div>
        {part.reason && <p className="muted">{part.reason}</p>}
      </div>
      <span className="bili-time">{duration(part.duration)}</span>
      <button type="button" className="btn bili-notes-toggle" aria-expanded={editing} onClick={() => setEditing(!editing)}><NotebookPen size={15} />笔记 {part.timestamp_notes.length}</button>
    </div>
    <div className="bili-part-adjust">
      <label className="field">观看判定<select value={part.part_verdict} disabled={saving}
        onChange={event => void persist({ part_verdict: event.target.value as Verdict })}><VerdictOptions /></select></label>
      <label className="field">所属章节<select value={part.chapter_id ?? ''} disabled={saving}
        onChange={event => void persist({ chapter_id: Number(event.target.value) || null })}><ChapterOptions chapters={chapters} /></select></label>
      {part.manual_override && <span className="bili-tag">已手动锁定</span>}
    </div>
    {editing && <div className="bili-note-editor">
      {part.timestamp_notes.map((entry, i) => <div className="bili-note" key={`${entry.time_sec}-${i}`}>
        <a href={watchUrl(bvid, part.page, entry.time_sec)} target="_blank" rel="noreferrer">{entry.time_label}</a>
        <span>{entry.text}</span><button type="button" className="btn" aria-label={`删除笔记：${entry.text}`} disabled={saving}
          onClick={() => void persist({ timestamp_notes: part.timestamp_notes.filter((_, index) => index !== i) })}><Trash2 size={15} /></button>
      </div>)}
      <form className="bili-note-form" onSubmit={addNote}>
        <label className="field">时间戳<input placeholder="12:30" required disabled={saving} value={time} onChange={e => setTime(e.target.value)} /></label>
        <label className="field">笔记内容<input placeholder="记录本集要点" required disabled={saving} value={note} onChange={e => setNote(e.target.value)} /></label>
        <button className="btn" type="submit" disabled={saving}><Plus size={15} />添加</button>
      </form>
    </div>}
    {error && <p role="alert" className="error">{error}</p>}
  </li>
}

/** 展开映射结果后，可按考纲判定过滤分集并逐集回看。 */
function MappedVideo({ video, library, chapters }: {
  video: BiliVideoMapping; library: VideoLibrary; chapters: ChapterNode[]
}) {
  const [open, setOpen] = useState(false)
  const [filter, setFilter] = useState<Filter>('all')
  const shown = video.parts.filter(part => filter === 'all' || part.part_verdict === filter)
  const percent = video.duration > 0 ? Math.round(video.saved_duration * 100 / video.duration) : 0
  return <article className="bili-video">
    <button className="bili-video-heading" type="button" aria-expanded={open} onClick={() => setOpen(!open)}>
      <span className="bili-icon-tile"><ListVideo size={20} /></span>
      <span><strong>{video.title}</strong><small>{[video.author, video.mode_tag === 'deep' ? '深入伴学' : '速通冲刺', video.bvid].filter(Boolean).join(' · ')}</small></span>
      <ChevronDown size={18} className={open ? 'bili-rotate' : ''} />
    </button>
    <VideoSummary video={video} library={library} />
    <div className="bili-video-summary">
      <span>原片 <b>{duration(video.duration)}</b></span><ArrowRight size={14} />
      <span>必看 <b>{duration(video.effective_duration)}</b></span>
      <span>节省 <b>{duration(video.saved_duration)}（{percent}%）</b></span>
    </div>
    <div className="bili-counts"><span className="bili-verdict must_watch">必看 {video.must_watch_count} P</span><span>补弱 {video.optional_count} P</span><span>跳过 {video.skip_count} P</span><span><Check size={14} />已看 {video.watched_count} P</span></div>
    <div className="bili-parts" hidden={!open}>
      {video.recommendation_reason && <p className="muted">{video.recommendation_reason}</p>}
      <DeepVerification video={video} library={library} />
      <SegmentManager video={video} library={library} chapters={chapters} />
      <h3>分 P 人工微调</h3>
      <div className="segmented" role="group" aria-label="分集筛选">{filters.map(item => <button type="button" key={item.key} aria-pressed={filter === item.key} onClick={() => setFilter(item.key)}>{item.label}</button>)}</div>
      {shown.length ? <ul className="bili-part-list">{shown.map(part => <PartRow key={part.page} bvid={video.bvid} part={part} chapters={chapters}
        saving={library.busy} update={(page, change) => library.updatePart(video.bvid, page, change)} />)}</ul>
        : <p className="muted">当前筛选下没有分集。</p>}
    </div>
  </article>
}

/** 视频与分集笔记属于课程，切换检索模式或折叠视频都继续接收对应的服务端回包。 */
function useVideoLibrary(base: string) {
  const [videos, setVideos] = useState<BiliVideoMapping[] | null>(null)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const [revision, setRevision] = useState(0)
  const [operation, setOperation] = useState('')
  const { run: lock } = usePendingKeys<'library'>()
  const busy = loading || !!operation
  useEffect(() => {
    let live = true
    setError(''); setLoading(true)
    api<BiliVideoMapping[]>(base + '/videos').then(data => { if (live) setVideos(data) })
      .catch(cause => { if (live) setError(errorMessage(cause)) })
      .finally(() => { if (live) setLoading(false) })
    return () => { live = false }
  }, [base, revision])

  /** 以完整视频回包更新该条目，保留现有排序。 */
  function replaceVideo(updated: BiliVideoMapping) {
    setVideos(current => current?.some(video => video.bvid === updated.bvid)
      ? current.map(video => video.bvid === updated.bvid ? updated : video)
      : [updated, ...(current ?? [])])
  }
  /** 多种编辑会修改同一视频，串行提交并使用服务端最新状态。 */
  async function run<T>(key: string, action: () => Promise<T>) {
    return lock('library', async () => {
      setOperation(key)
      try { return await action() }
      finally { setOperation('') }
    })
  }
  /** 读取后端重算的时长、分集统计和核心章覆盖。 */
  function reload() {
    setLoading(true)
    setRevision(value => value + 1)
  }
  /** 映射接口同时保存五维评估与可定位的目录切片。 */
  async function mapVideo(bvid: string, mode: StudyMode) {
    return run('map:' + bvid, async () => {
      const mapped = await api<BiliVideoMapping>(base + '/map', 'POST', { bvid, mode } satisfies BiliMapRequest)
      replaceVideo(mapped)
      return mapped
    })
  }
  /** 即时对齐打卡和笔记，人工改判后再读取服务端汇总。 */
  async function updatePart(bvid: string, page: number, change: BiliPartProgressRequest) {
    return run(`part:${bvid}:${page}`, async () => {
      const part = await api<BiliPartMapping>(`${base}/videos/${encodeURIComponent(bvid)}/parts/${page}`, 'PATCH', change)
      setVideos(current => current?.map(video => {
        if (video.bvid !== bvid) return video
        const parts = video.parts.map(old => old.page === part.page ? part : old)
        return { ...video, parts, watched_count: parts.filter(item => item.watched).length }
      }) ?? null)
      if (change.part_verdict !== undefined || change.chapter_id !== undefined) reload()
      return true
    })
  }
  /** 保留从本地推荐清单批量导入的入口。 */
  async function importRecommended() {
    return run('import', async () => {
      const data = await api<BiliImportResult>(base + '/import-recommended', 'POST', {} satisfies BiliImportRequest)
      setVideos(current => [...data.videos, ...(current ?? []).filter(video => !data.videos.some(item => item.bvid === video.bvid))])
      return data
    })
  }
  return { base, videos, loading, error, reload, busy, operation, run, replaceVideo, importRecommended, mapVideo, updatePart }
}

/** 检索词、候选和操作提示只属于发起操作的学习模式。 */
function MapperControls({ base, mode, library, searchField, manualField }: {
  base: string; mode: StudyMode; library: ReturnType<typeof useVideoLibrary>
  searchField: React.RefObject<HTMLInputElement>; manualField: React.RefObject<HTMLInputElement>
}) {
  const [queries, setQueries] = useState<string[]>([])
  const [query, setQuery] = useState('')
  const [preferred, setPreferred] = useState(true)
  const [bvid, setBvid] = useState('')
  const [results, setResults] = useState<BiliSearchCandidate[] | null>(null)
  const [queryError, setQueryError] = useState('')
  const [searching, setSearching] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [revision, setRevision] = useState(0)
  const [biliCap, setBiliCap] = useState<CapabilityItem | null>(null)
  useEffect(() => {
    let live = true
    setQueryError('')
    void api<BiliQueriesResponse>(`${base}/queries?mode=${mode}`).then(data => { if (live) setQueries(data.queries) })
      .catch(cause => { if (live) setQueryError(errorMessage(cause)) })
    return () => { live = false }
  }, [base, mode, revision])
  useEffect(() => {
    let live = true
    void api<CapabilitiesResponse>('/api/system/capabilities')
      .then(res => {
        if (!live) return
        setBiliCap(res.items.find(item => item.id === 'bili') ?? null)
      })
      .catch(() => { /* 体检接口异常时不阻断本页手动映射 */ })
    return () => { live = false }
  }, [])

  /** 按本模式检索并叠加五维口碑信息。 */
  async function search(value: string) {
    if (searching) return
    setSearching(true); setError(''); setNotice('')
    setQuery(value); setResults(null)
    try {
      const data = await api<BiliSearchResponse>(`${base}/search`, 'POST', {
        mode, query: value.trim(), max_results: 10, include_preferred_ups: preferred, enrich_l1: true,
      } satisfies BiliSearchRequest)
      setResults(data.candidates)
    } catch (cause) { setError(errorMessage(cause)) }
    finally { setSearching(false) }
  }
  /** 候选映射和手动 BV/链接共用服务端映射流程，支持从完整 B 站网址提取 BV 号。 */
  async function mapVideo(value: string) {
    const raw = value.trim()
    const bvMatch = /BV[a-zA-Z0-9]{10}/.exec(raw)
    const id = bvMatch ? bvMatch[0] : raw
    setError(''); setNotice('')
    if (!/^BV[a-zA-Z0-9]{10}$/.test(id)) { setError('请输入完整 B 站视频链接或 BV 号（BV 开头、共 12 位）。'); return }
    try {
      const mapped = await library.mapVideo(id, mode)
      if (mapped) setNotice(`已映射《${mapped.title}》，共 ${mapped.parts.length} 个分集。`)
    } catch (cause) { setError(errorMessage(cause)) }
  }
  /** 在检索区回显推荐清单导入结果。 */
  async function importRecommended() {
    setError(''); setNotice('')
    try {
      const data = await library.importRecommended()
      if (data) setNotice(`已导入 ${data.imported_count} 个推荐视频。`)
    } catch (cause) { setError(errorMessage(cause)) }
  }
  const showFallbackGuide = (biliCap && biliCap.status !== 'green') || (results !== null && results.length === 0)
  return <section className="panel bili-controls"><div className="bili-section-head"><h2><Search size={19} />检索课程视频 · 五维初筛</h2></div>
      {showFallbackGuide && (
        <div className="bili-guide-banner" role="note">
          <strong>无需装 <code>bili</code> 也可直接粘贴 B 站视频链接 / BV 号一键免登录导入分集大纲</strong>
          <p>
            {biliCap?.status === 'red'
              ? <>当前环境未安装 <code>bili</code> CLI（全网自动关键词搜课已跳过）；</>
              : biliCap?.status === 'yellow'
                ? <>当前 <code>bili</code> CLI 尚未登录（自动搜课可能受限）；</>
                : '暂未搜到匹配结果；'}
            直接把 B 站课程网址或 BV 号粘贴到下方「手动映射」框即可通过公开分集接口免费导入全部 P 级目录与考纲筛课！
          </p>
          <div className="demo-cta-row">
            <button type="button" className="btn compact primary" onClick={() => manualField.current?.focus()}>
              <Link2 size={14} /> 去粘贴 B 站链接 / BV 号
            </button>
            <details>
              <summary className="muted" style={{ cursor: 'pointer', fontSize: '0.82rem' }}>可选：2 分钟配置 <code>bili</code> 自动搜课</summary>
              <p className="muted" style={{ marginTop: 4 }}>终端执行 <code>pip install bilibili-cli</code> 并运行 <code>bili login</code> 扫码登录后，刷新本页即可启用全网关键词自动搜课。</p>
            </details>
          </div>
        </div>
      )}
      <form className="bili-inline-form" onSubmit={e => { e.preventDefault(); search(query) }}>
        <label className="field">检索词<input ref={searchField} required value={query} onChange={e => setQuery(e.target.value)} placeholder="输入课程、考点或老师姓名" /></label>
        <button className="btn primary" disabled={!query.trim() || searching}><Search size={16} />{searching ? '检索中…' : '搜索视频'}</button>
      </form>
      <label className="bili-watch bili-preferred-toggle"><input type="checkbox" checked={preferred} disabled={searching}
        onChange={event => setPreferred(event.target.checked)} />叠加偏好 UP 主与投稿检索</label>
      {queries.length > 0 && <div className="bili-suggestions"><span>推荐检索词</span>{queries.map(term => <button key={term} className="bili-query" disabled={searching} onClick={() => search(term)}>{term}</button>)}</div>}
      {queryError && <p className="error" role="alert">推荐词加载失败。{queryError} <button className="btn" onClick={() => setRevision(x => x + 1)}>重试</button></p>}
      {results && <div className="bili-results"><h3>搜索结果 · {results.length}</h3>
        {results.length ? results.map(item => <CandidateCard key={item.bvid} item={item} busy={library.busy}
          mapping={library.operation === 'map:' + item.bvid} onMap={() => void mapVideo(item.bvid)} />)
          : <p className="muted">没有找到视频。可直接将 B 站视频链接或 BV 号粘贴至下方免登录导入分集大纲。</p>}
      </div>}
      <div className="bili-manual">
        <form className="bili-inline-form" onSubmit={e => { e.preventDefault(); mapVideo(bvid) }}>
          <label className="field">粘贴 B 站链接或 BV 号<input ref={manualField} required value={bvid} onChange={e => setBvid(e.target.value)} placeholder="如 BV1xx411c7mD 或完整 bilibili.com 链接" /></label>
          <button className="btn" disabled={!bvid.trim() || library.busy}><Link2 size={15} />{library.operation.startsWith('map:') ? '映射中…' : '免登录导入分 P'}</button>
        </form>
        <button className="btn" disabled={library.busy} onClick={() => void importRecommended()}><ArrowDownToLine size={16} />{library.operation === 'import' ? '正在导入…' : '导入 B站网课推荐.md'}</button>
      </div>
      {error && <p className="error" role="alert">{error}</p>}{notice && <p role="status" className="bili-notice"><Check size={15} />{notice}</p>}
    </section>
}

/** 保留课程的视频库，在全局模式改变时单独重建搜索表单。 */
function MapperSession({ course, mode, onRefresh }: WorkspaceProps) {
  const base = coursePath(course.slug, '/bili')
  const library = useVideoLibrary(base)
  const { videos } = library
  const searchField = useRef<HTMLInputElement>(null)
  const manualField = useRef<HTMLInputElement>(null)
  const [rulesOpen, setRulesOpen] = useState(false)
  const rulesSummary = course.bili_match_rules
  const ruleCount = (rulesSummary?.topic_groups.length ?? 0) + (rulesSummary?.exclusion_boundaries.length ?? 0)
  return <div className="bili-view">
    <header className="view-header">
      <div>
        <h1>B 站五维精筛与切片</h1>
        <p>按考纲筛选课程，核对实际讲解内容，直达必看分集和切片。</p>
      </div>
      <button type="button" className="btn" onClick={() => setRulesOpen(true)}>
        <SlidersHorizontal size={15} />
        匹配词典与排雷规则{ruleCount > 0 ? `（${ruleCount}）` : ''}
      </button>
    </header>
    {rulesOpen && (
      <MatchRulesModal
        course={course}
        onClose={() => setRulesOpen(false)}
        onSaved={() => {
          library.reload()
          void onRefresh()
        }}
      />
    )}
    <UpPreferences slug={course.slug} />
    <MapperControls key={mode} base={base} mode={mode} library={library} searchField={searchField} manualField={manualField} />
    <section className="panel bili-library"><div className="bili-section-head"><h2><Film size={19} />已映射视频</h2>{videos && <span className="muted">{videos.length} 个视频</span>}</div>
      <RefineTools key={mode} mode={mode} library={library} />
      {library.error && <p className="error" role="alert">{library.error} <button className="btn" disabled={library.busy} onClick={library.reload}>重新加载</button></p>}
      {videos?.map(video => <MappedVideo key={video.bvid} video={video} library={library} chapters={course.chapters} />)}
      {videos?.length === 0 && <div className="empty bili-empty"><Video size={27} /><h3>还没有映射视频</h3><p>搜索课程视频或输入 BV 号，即可查看每一 P 对应的考点。</p><div><button className="btn" onClick={() => searchField.current?.focus()}><Search size={15} />检索视频</button><button className="btn" onClick={() => manualField.current?.focus()}><BookOpen size={15} />输入 BV 号</button></div></div>}
      {library.loading && <p className="muted" role="status">正在读取映射记录…</p>}
    </section>
  </div>
}

/** 切换课程时重置筛课、偏好和精筛表单。 */
export default function BiliMapperView(props: WorkspaceProps) {
  return <MapperSession key={props.course.slug} {...props} />
}

/** 在紧凑栏内维护全局、课程与屏蔽名单。 */
function UpPreferences({ slug }: { slug: string }) {
  const path = '/api/bili/up-preferences'
  const [items, setItems] = useState<BiliUpPreferenceItem[] | null>(null)
  const [error, setError] = useState('')
  const [revision, setRevision] = useState(0)
  const requests = usePendingKeys<'preferences'>()
  const busy = items === null || requests.pending.has('preferences')
  useEffect(() => {
    let live = true
    setError('')
    void api<BiliUpPreferenceItem[]>(path + '?' + new URLSearchParams({ course_slug: slug }))
      .then(data => { if (live) setItems(data) })
      .catch(cause => { if (live) setError(errorMessage(cause)) })
    return () => { live = false }
  }, [slug, revision])
  const groups = [
    { name: '全局常看 UP 主', entries: items?.filter(item => item.kind === 'preferred' && item.scope === 'global') },
    { name: '本课专属偏好 UP 主', entries: items?.filter(item => item.kind === 'preferred' && item.scope === slug) },
    { name: '拉黑过滤 UP 主', entries: items?.filter(item => item.kind === 'blocked') },
  ]

  /** 保存名单变动，保留失败时的表单与名单。 */
  async function change(action: () => Promise<void>) {
    await requests.run('preferences', async () => {
      setError('')
      try { await action() }
      catch (cause) { setError(errorMessage(cause)) }
    })
  }

  /** 仅本课规则使用当前课程的 slug 作为作用域。 */
  function add(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = event.currentTarget
    const fields = new FormData(form)
    const name = String(fields.get('up_name')).trim()
    if (!name) { setError('请输入 UP 主名。'); return }
    void change(async () => {
      const item = await api<BiliUpPreferenceItem>(path, 'POST', {
        up_name: name, uid: String(fields.get('uid')).trim(), scope: fields.get('scope') === 'global' ? 'global' : slug,
        kind: fields.get('kind') as BiliUpPreferenceKind,
      } satisfies BiliUpPreferenceCreateRequest)
      setItems(current => [...(current ?? []), item].sort((a, b) => b.priority - a.priority || a.id - b.id))
      form.reset()
    })
  }

  return <section className="panel bili-controls bili-preferences">
    <div className="bili-section-head"><h2>UP 主偏好与黑名单</h2></div>
    <div className="bili-preference-groups">{groups.map(group => <div key={group.name}>
      <h3>{group.name}</h3>
      <div className="bili-tags">{group.entries?.length ? group.entries.map(item => <span className="bili-tag" key={item.id}>
        <span>{item.up_name}{item.kind === 'blocked' && (item.scope === 'global' ? ' · 全局' : ' · 本课')}</span>
        <button type="button" disabled={busy} aria-label={`移除${group.name}中的 ${item.up_name}`}
          onClick={() => void change(async () => {
            await api(`${path}/${item.id}`, 'DELETE')
            setItems(current => current?.filter(entry => entry.id !== item.id) ?? null)
          })}>×</button>
      </span>) : <small className="muted">{items ? '暂无' : '—'}</small>}</div>
    </div>)}</div>
    <form onSubmit={add}>
      <fieldset className="bili-preference-form" disabled={busy}>
        <label className="field">UP 主名<input name="up_name" required /></label>
        <label className="field">UID（可选）<input name="uid" inputMode="numeric" pattern="[0-9]*" /></label>
        <label className="field">作用范围<select name="scope"><option value="global">全局</option><option value="course">仅本课</option></select></label>
        <label className="field">类型<select name="kind"><option value="preferred">偏好优先</option><option value="blocked">拉黑过滤</option></select></label>
        <button className="btn"><Plus size={15} />添加</button>
      </fieldset>
    </form>
    {error && <p className="error" role="alert">{error} {items === null && <button className="btn compact" onClick={() => setRevision(value => value + 1)}>重试</button>}</p>}
  </section>
}

/** 标记口碑排雷项，同时保留对应摘录。 */
function Warnings({ warnings }: { warnings: BiliWarningItem[] }) {
  if (!warnings.length) return null
  return <ul className="bili-warning-list">{warnings.map((warning, index) => <li key={index}>
    <strong className="bili-tag bili-warning" data-severity={warning.severity}>{warning.tag}</strong>
    {warning.snippet && <span>{warning.snippet}</span>}
  </li>)}</ul>
}

/** 将后端比例转换为百分比，便于对照不同播放量的视频。 */
function percent(rate: number) {
  return (rate * 100).toLocaleString('zh-CN', { maximumFractionDigits: 2 }) + '%'
}

/** 展示检索到的口碑、风格、角色、教材与排雷证据。 */
function CandidateCard({ item, busy, mapping, onMap }: {
  item: BiliSearchCandidate; busy: boolean; mapping: boolean; onMap: () => void
}) {
  return <article className="bili-result bili-candidate">
    <div className="bili-candidate-body">
      <a className="bili-part-title" href={watchUrl(item.bvid)} target="_blank" rel="noreferrer">{item.title}<ExternalLink size={13} /></a>
      <small>{[item.author, item.source_channel === 'up_videos' ? '定向投稿' : '检索', duration(item.duration_seconds),
        `${item.play_count.toLocaleString()} 次播放`].filter(Boolean).join(' · ')}</small>
      <div className="bili-tags">
        {item.is_preferred_up && <span className="bili-tag bili-feature">偏好 UP 主</span>}
        <span className="bili-tag bili-feature">干货口碑 {item.quality_score.toFixed(1)}</span>
        <span className="bili-tag">{roleNames[item.role_hint]}</span>
        {item.style_tags.map(tag => <span className="bili-tag" key={tag}>{tag}</span>)}
        {item.has_timestamp_toc && <span className="bili-tag">含课代表目录 {item.toc_count} 段</span>}
      </div>
      <small>收 {percent(item.favorite_rate)} · 币 {percent(item.coin_rate)} · 赞 {percent(item.like_rate)}</small>
      {item.textbook_match_note && <p className="bili-textbook">{item.textbook_match_note}</p>}
      <Warnings warnings={item.warnings} />
    </div>
    <button className="btn" disabled={busy} onClick={onMap}>{mapping ? '映射中…' : '映射并精筛'}</button>
  </article>
}

/** 将后端章节缺口转换成可读的标题和子考点。 */
function missingChapter(chapter: Record<string, unknown>) {
  const title = String(chapter.chapter_title ?? chapter.chapter_id ?? '未命名章节')
  const points = chapter.missing_points
  return Array.isArray(points) && points.length ? title + '（' + points.join('、') + '）' : title
}

/** 使用拼课和验真共用的 BV、分 P、起始秒生成空降链接。 */
function JumpItem({ item }: { item: Record<string, unknown> }) {
  const bvid = item.bvid
  if (typeof bvid !== 'string' || !bvid) return null
  const page = Number(item.page) || 1
  const start = Number(item.start_sec) || 0
  return <a href={watchUrl(bvid, page, start)} target="_blank" rel="noreferrer">
    P{page} {duration(start)} · {String(item.topic_label || bvid)}
  </a>
}

/** 展示本轮拼课覆盖、选课和实际播放顺序。 */
function ComposePlan({ plan }: { plan: BiliAutoComposePlan }) {
  const selected = [
    ...(plan.primary_video ? [{ video: plan.primary_video, role: roleNames.primary }] : []),
    ...plan.gap_fillers.map(video => ({ video, role: roleNames.gap_filler })),
  ]
  return <section className="bili-plan bili-detail-section">
    <h3>拼课方案</h3>
    <div className="bili-tags">
      <span className="bili-tag bili-feature">覆盖核心章 {plan.covered_core}/{plan.total_core}</span>
      <span className="bili-tag">总有效耗时 {duration(plan.total_effective_seconds)}</span>
    </div>
    {selected.length ? <div className="bili-plan-courses">{selected.map(({ video, role }) => <article key={video.bvid}>
      <span className="bili-tag">{role}</span> <a href={watchUrl(video.bvid)} target="_blank" rel="noreferrer">{video.title}</a>
      <ul>{plan.selected_items.filter(item => item.bvid === video.bvid).map((item, index) => <li key={index}><JumpItem item={item} /></li>)}</ul>
    </article>)}</div> : <p className="muted">当前映射库没有可用于拼课的主课或补洞课。</p>}
    {plan.missing_chapters.length > 0 && <div className="bili-tags">
      {plan.missing_chapters.map((chapter, index) => <span key={index} className="bili-tag bili-warning">待补 · {missingChapter(chapter)}</span>)}
    </div>}
  </section>
}

/** 生成离线提示词、调用 BYOM 或校验用户回填的精筛结果。 */
function RefineTools({ mode, library }: { mode: StudyMode; library: VideoLibrary }) {
  const [plan, setPlan] = useState<BiliAutoComposePlan | null>(null)
  const [prompt, setPrompt] = useState('')
  const [json, setJson] = useState('')
  const [notice, setNotice] = useState('')
  const [error, setError] = useState('')

  /** 方案操作共享视频库锁，提示保留在对应工具区。 */
  async function run(key: string, action: () => Promise<void>) {
    setError('')
    setNotice('')
    try { await library.run(key, action) }
    catch (cause) { setError(errorMessage(cause)) }
  }

  /** 处理在线结果和离线回退共用的响应。 */
  function show(result: BiliAiRefinePromptResponse) {
    if (result.prompt) setPrompt(result.prompt)
    setNotice(result.applied
      ? `${result.message} 更新 ${result.updated_videos} 部视频、${result.updated_segments} 条切片。`
      : result.message)
    if (result.applied) library.reload()
  }

  /** 离线与在线精筛使用同一课程和模式。 */
  function refine(online: boolean) {
    void run(online ? 'online' : 'prompt', async () => {
      show(await api<BiliAiRefinePromptResponse>(library.base + '/ai-refine-prompt', 'POST', { mode, run_online: online } satisfies BiliAiRefinePromptRequest))
    })
  }

  /** JSON 应用失败时保留输入，便于修订后重试。 */
  function apply(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    void run('apply', async () => {
      let body: unknown
      try { body = JSON.parse(json.trim().replace(/^\s*```(?:json)?\s*|\s*```\s*$/gi, '')) }
      catch { throw new Error('请粘贴完整的精筛 JSON。') }
      if (typeof body !== 'object' || body === null || Array.isArray(body)) throw new Error('精筛 JSON 必须是一个对象。')
      const result = await api<BiliAiRefinePromptResponse>(library.base + '/ai-refine-apply', 'POST', body)
      show(result)
      if (result.applied) setJson('')
    })
  }

  return <div className="bili-refine-tools">
    <div className="bili-v2-actions">
      <button className="btn primary" disabled={library.busy} onClick={() => void run('compose', async () => {
        setPlan(await api<BiliAutoComposePlan>(library.base + '/auto-compose', 'POST', { mode, prefer_up: true } satisfies BiliAutoComposeRequest))
        library.reload()
      })}>{library.operation === 'compose' ? '正在拼课…' : '一键拼课'}</button>
    </div>
    {plan && <ComposePlan plan={plan} />}
    <details className="bili-detail-section bili-refine-panel">
      <summary>AI 深度精筛</summary>
      <div className="bili-v2-actions">
        <button className="btn" disabled={library.busy} onClick={() => refine(false)}>
          {library.operation === 'prompt' ? '正在生成…' : '生成 0 Key 离线精筛 Prompt'}
        </button>
        <button className="btn" disabled={library.busy} onClick={() => refine(true)}>
          {library.operation === 'online' ? '正在在线精筛…' : '使用已配 BYOM 在线精筛'}
        </button>
      </div>
      {prompt && <>
        <label className="field">离线精筛 Prompt<textarea readOnly rows={5} value={prompt} /></label>
        <div><button type="button" className="btn" onClick={async () => {
          setError('')
          try { await copyText(prompt); setNotice('精筛 Prompt 已复制。') }
          catch (cause) { setError(errorMessage(cause)) }
        }}>复制 Prompt</button></div>
      </>}
      <form className="bili-detail-section" onSubmit={apply}>
        <label className="field">离线精筛 JSON<textarea required rows={4} value={json} disabled={library.busy}
          onChange={event => setJson(event.target.value)} /></label>
        <div><button className="btn" disabled={library.busy || !json.trim()}>{library.operation === 'apply' ? '正在校验…' : '校验并应用精筛 JSON'}</button></div>
      </form>
    </details>
    {error && <p className="error" role="alert">{error}</p>}
    {notice && <p className="bili-notice" role="status">{notice}</p>}
  </div>
}

/** 显示映射视频的角色、口碑与考纲覆盖，支持即时调整角色。 */
function VideoSummary({ video, library }: { video: BiliVideoMapping; library: VideoLibrary }) {
  const [error, setError] = useState('')
  return <div className="bili-video-meta">
    <div className="bili-tags">
      {video.is_preferred_up && <span className="bili-tag bili-feature">偏好 UP 主</span>}
      <span className="bili-tag">干货口碑 {video.quality_score.toFixed(1)}</span>
      <span className="bili-tag bili-feature">覆盖核心章 {video.coverage.covered_core}/{video.coverage.total_core}</span>
      {video.deep_verified && <span className="bili-tag bili-feature">已验真</span>}
      {video.coverage.missing_chapters.map((chapter, index) => <span key={index} className="bili-tag bili-warning">待补 · {missingChapter(chapter)}</span>)}
    </div>
    <label className="field bili-role">视频角色<select value={video.role} disabled={library.busy} onChange={async event => {
      const role = event.target.value as BiliVideoRole
      setError('')
      try {
        await library.run('role:' + video.bvid, async () => {
          library.replaceVideo(await api<BiliVideoMapping>(
            `${library.base}/videos/${encodeURIComponent(video.bvid)}`, 'PATCH', { role } satisfies BiliVideoUpdateRequest,
          ))
        })
      } catch (cause) { setError(errorMessage(cause)) }
    }}>
      {Object.entries(roleNames).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
    </select></label>
    {video.textbook_match_note && <p className="bili-textbook">{video.textbook_match_note}</p>}
    <Warnings warnings={video.warnings} />
    {error && <p className="error" role="alert">{error}</p>}
  </div>
}

/** 请求指定分 P 的字幕与关键帧，呈现考点缺口和 OCR 证据。 */
function DeepVerification({ video, library }: { video: BiliVideoMapping; library: VideoLibrary }) {
  const [pages, setPages] = useState('')
  const [result, setResult] = useState<BiliDeepVerifyResult | null>(null)
  const [error, setError] = useState('')
  const key = 'verify:' + video.bvid

  /** 空输入仅验真必看分 P，可用逗号或空格指定其他分集。 */
  async function verify(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    setError('')
    setResult(null)
    const requested = pages.trim() ? [...new Set(pages.trim().split(/[\s,，、]+/).map(Number))]
      : video.parts.filter(part => part.part_verdict === 'must_watch').map(part => part.page)
    if (!requested.length || requested.some(page => !video.parts.some(part => part.page === page))) {
      setError('请填写本视频中存在的分 P 编号，例如 1, 3。')
      return
    }
    try {
      await library.run(key, async () => {
        const checked = await api<BiliDeepVerifyResult>(`${library.base}/videos/${encodeURIComponent(video.bvid)}/deep-verify`, 'POST', {
          pages: requested, use_subtitle: true, use_videoshot: true,
        } satisfies BiliDeepVerifyRequest)
        library.replaceVideo(checked.video)
        setResult(checked)
      })
    } catch (cause) { setError(errorMessage(cause)) }
  }

  return <section className="bili-detail-section bili-verification">
    <h3>深度验真</h3>
    <form className="bili-inline-form" onSubmit={verify}>
      <label className="field">分 P（留空验真必看分集）<input value={pages} disabled={library.busy} placeholder="例如 1, 3"
        onChange={event => setPages(event.target.value)} /></label>
      <button type="submit" className="btn" disabled={library.busy}>
        {library.operation === key ? '正在验真…' : '深度验真（字幕 + 雪碧图 OCR）'}
      </button>
    </form>
    {error && <p className="error" role="alert">{error}</p>}
    {result && <p className="bili-notice" role="status">获得 {result.subtitle_segments + result.ocr_segments + result.desc_segments} 条切片 · 保存 {result.keyframes_saved} 张关键帧</p>}
    {!!result?.warnings.length && <ul className="bili-warning-list">{result.warnings.map((warning, index) => <li className="error" key={index}>{warning}</li>)}</ul>}
    {video.subtopic_gaps.some(gap => gap.missing_points.length) && <div className="bili-gaps">
      <h4>子考点缺口</h4>
      {video.subtopic_gaps.filter(gap => gap.missing_points.length).map((gap, index) => <article className="bili-gap" key={index}>
        <p>{gap.chapter_title} / P{gap.page}：漏讲 {gap.missing_points.join('、')}</p>
        {gap.suggested_fillers.length > 0 && <ul>{gap.suggested_fillers.map((item, i) => <li key={i}><JumpItem item={item} /></li>)}</ul>}
      </article>)}
    </div>}
    {video.keyframes.length > 0 && <div className="bili-detail-section">
      <h4>关键帧板书抽查</h4>
      <div className="bili-keyframes">{video.keyframes.map(frame => {
        // 剥离课程推广水印并压成单行，避免长段 OCR 撑高移动端卡片。
        const cleaned = frame.ocr_text
          .split(/\r?\n/)
          .map(line => line.trim())
          .filter(line => line && !/讲义|公众号|关注|支持|研发上线|扫码|二维码|加群|微信|私信|免费领|三连|团队研发/.test(line))
          .join(' ')
          .replace(/\s+/g, ' ')
        const snippet = cleaned ? cleaned.slice(0, 48) + (cleaned.length > 48 ? '…' : '') : '暂无有效板书文字'
        return <figure key={frame.image_url}>
          <figcaption>P{frame.page} · {frame.time_label}</figcaption>
          <ImagePreviewButton url={frame.image_url} title={`P${frame.page} ${frame.time_label} 板书关键帧`}>
            <img src={frame.image_url} alt={`P${frame.page} ${frame.time_label} 板书关键帧`} loading="lazy" />
          </ImagePreviewButton>
          <p className="bili-keyframe-snippet muted" title={cleaned || snippet}>{snippet}</p>
          {cleaned.length > 48 && <details className="bili-keyframe-more">
            <summary>完整 OCR</summary>
            <p className="muted">{cleaned}</p>
          </details>}
        </figure>
      })}</div>
    </div>}
  </section>
}

/** 新增和行内编辑共用秒级区间、归章与判定表单。 */
function SegmentEditor({ segment, parts, chapters, busy, save, cancel }: {
  segment?: BiliSegmentItem; parts: BiliPartMapping[]; chapters: ChapterNode[]; busy: boolean
  save: (data: BiliSegmentCreateRequest) => Promise<boolean>; cancel: () => void
}) {
  const [error, setError] = useState('')
  /** 检查时间区间，再提交后端保存。 */
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    setError('')
    const data = new FormData(event.currentTarget)
    const start = Number(data.get('start_sec'))
    const end = Number(data.get('end_sec'))
    if (end < start) { setError('结束秒数须大于或等于起始秒数。'); return }
    const request: BiliSegmentCreateRequest = {
      start_sec: start, end_sec: end, chapter_id: Number(data.get('chapter_id')) || null,
      topic_label: String(data.get('topic_label')).trim(), part_verdict: data.get('part_verdict') as Verdict,
    }
    if (!segment) request.page = Number(data.get('page'))
    if (await save(request)) cancel()
  }

  return <form onSubmit={submit} className="bili-edit-section">
    <fieldset className="bili-segment-fields" disabled={busy}>
      {!segment && <label className="field">分 P<select name="page" required>{parts.map(part =>
        <option key={part.page} value={part.page}>P{part.page} {part.title}</option>)}</select></label>}
      <label className="field">起始秒<input name="start_sec" type="number" min={0} step={1} required defaultValue={segment?.start_sec ?? 0} /></label>
      <label className="field">结束秒<input name="end_sec" type="number" min={0} step={1} required defaultValue={segment?.end_sec ?? 0} /></label>
      <label className="field">所属章节<select name="chapter_id" defaultValue={segment?.chapter_id ?? ''}><ChapterOptions chapters={chapters} /></select></label>
      <label className="field">判定<select name="part_verdict" defaultValue={segment?.part_verdict ?? 'optional'}><VerdictOptions /></select></label>
      <label className="field">主题<input name="topic_label" defaultValue={segment?.topic_label} /></label>
      <div className="bili-v2-actions"><button className="btn primary" disabled={busy || !parts.length}>保存切片</button>
        <button type="button" className="btn" onClick={cancel}>取消</button></div>
    </fieldset>
    {error && <p className="error" role="alert">{error}</p>}
  </form>
}

/** 切片打卡和增删改在服务端确认后同步到当前列表。 */
function SegmentManager({ video, library, chapters }: {
  video: BiliVideoMapping; library: VideoLibrary; chapters: ChapterNode[]
}) {
  const [editor, setEditor] = useState<number | 'new' | null>(null)
  const [error, setError] = useState('')
  const videoPath = `${library.base}/videos/${encodeURIComponent(video.bvid)}`

  /** 先采用变更回包，再按需读取覆盖等派生状态。 */
  async function mutate(path: string, method: 'POST' | 'PATCH' | 'DELETE', body?: BiliSegmentCreateRequest | BiliSegmentUpdateRequest, removed?: number) {
    setError('')
    try {
      return (await library.run('segment:' + video.bvid, async () => {
        const segments = video.segments.filter(segment => segment.id !== removed)
        if (method === 'DELETE') await api(path, method)
        else {
          const updated = await api<BiliSegmentItem>(path, method, body)
          segments.push(updated)
          segments.sort((a, b) => a.page - b.page || a.start_sec - b.start_sec || a.id - b.id)
        }
        library.replaceVideo({ ...video, segments })
        if (method !== 'PATCH' || !body || !('watched' in body)) library.reload()
        return true
      })) ?? false
    } catch (cause) { setError(errorMessage(cause)); return false }
  }

  return <section className="bili-detail-section">
    <h3>集内精确切片 · {video.segments.length}</h3>
    {error && <p className="error" role="alert">{error}</p>}
    {!video.segments.length && <p className="muted">暂无切片。可以深度验真或手动添加。</p>}
    {video.segments.map(segment => <article className="bili-segment" key={segment.id}>
      <div className="bili-v2-actions bili-segment-top">
        <label className="bili-watch"><input type="checkbox" checked={segment.watched} disabled={library.busy}
          onChange={event => void mutate(`${library.base}/segments/${segment.id}`, 'PATCH', { watched: event.target.checked }, segment.id)} />已看</label>
        <a href={watchUrl(video.bvid, segment.page, segment.start_sec)} target="_blank" rel="noreferrer">
          P{segment.page} {duration(segment.start_sec)}–{duration(segment.end_sec)} · {segment.topic_label || '切片'}
        </a>
      </div>
      <div className="bili-tags">
        <span className={`bili-verdict ${segment.part_verdict}`}>{verdictNames[segment.part_verdict]}</span>
        <span className="bili-tag">{segment.matched_chapter_title || '未绑定章节'}</span>
        <span className="bili-tag">{sourceNames[segment.source]}</span>
      </div>
      {segment.evidence_text && <details className="bili-keyframe-more">
        <summary>查看依据原文</summary>
        <p className="muted bili-evidence">{segment.evidence_text}</p>
      </details>}
      <div className="bili-v2-actions">
        <button type="button" className="btn compact" aria-expanded={editor === segment.id} disabled={library.busy}
          onClick={() => setEditor(editor === segment.id ? null : segment.id)}>编辑切片</button>
        <button type="button" className="btn compact bili-danger" disabled={library.busy}
          onClick={() => {
            if (window.confirm(`删除 P${segment.page} ${duration(segment.start_sec)} 的切片？`)) {
              void mutate(`${library.base}/segments/${segment.id}`, 'DELETE', undefined, segment.id)
            }
          }}>删除切片</button>
      </div>
      {editor === segment.id && <SegmentEditor segment={segment} parts={video.parts} chapters={chapters} busy={library.busy}
        save={data => mutate(`${library.base}/segments/${segment.id}`, 'PATCH', data, segment.id)} cancel={() => setEditor(null)} />}
    </article>)}
    <div><button type="button" className="btn" aria-expanded={editor === 'new'} disabled={library.busy || !video.parts.length}
      onClick={() => setEditor(editor === 'new' ? null : 'new')}><Plus size={16} />手动新增切片</button></div>
    {editor === 'new' && <SegmentEditor parts={video.parts} chapters={chapters} busy={library.busy}
      save={data => mutate(videoPath + '/segments', 'POST', data)} cancel={() => setEditor(null)} />}
  </section>
}

type RulesTab = 'topics' | 'exclusions' | 'advanced'

const presetNames: Record<string, string> = {
  probability: '概率论预设',
  physics: '大学物理预设',
  marxism: '马原预设',
  discrete_math: '离散数学预设',
  numerical_methods: '数值计算预设',
}

/** 按常见中英文分隔符拆分用户输入的词条并去重。 */
function splitRuleTerms(raw: string): string[] {
  const seen = new Set<string>()
  const result: string[] = []
  for (const token of raw.split(/[、,，;；\n]+/)) {
    const cleaned = token.trim()
    const key = cleaned.toLowerCase()
    if (!cleaned || seen.has(key)) continue
    seen.add(key)
    result.push(cleaned)
  }
  return result
}

/** 将候选主题词组幂等合并到当前列表，同名主题合并同义词。 */
function mergeTopicGroups(current: BiliTopicGroupRule[], incoming: BiliTopicGroupRule[]): BiliTopicGroupRule[] {
  const next = current.map(group => ({ ...group, synonyms: [...group.synonyms] }))
  for (const item of incoming) {
    const topic = item.topic.trim()
    if (!topic) continue
    const topicKey = topic.toLowerCase()
    const existing = next.find(group => group.topic.trim().toLowerCase() === topicKey)
    if (existing) {
      const seen = new Set([topicKey, ...existing.synonyms.map(s => s.trim().toLowerCase())])
      for (const syn of item.synonyms) {
        const cleaned = syn.trim()
        if (cleaned && !seen.has(cleaned.toLowerCase())) {
          seen.add(cleaned.toLowerCase())
          existing.synonyms.push(cleaned)
        }
      }
      if (!existing.chapter_hint && item.chapter_hint) existing.chapter_hint = item.chapter_hint
    } else {
      const seen = new Set([topicKey])
      const synonyms = item.synonyms.map(s => s.trim()).filter(s => {
        const key = s.toLowerCase()
        if (!s || seen.has(key)) return false
        seen.add(key)
        return true
      })
      next.push({ topic, synonyms, chapter_hint: item.chapter_hint || '' })
    }
  }
  return next
}

/** 将候选排雷边界幂等合并到当前列表，相同锚点合并排除短语。 */
function mergeExclusions(current: BiliExclusionBoundaryRule[], incoming: BiliExclusionBoundaryRule[]): BiliExclusionBoundaryRule[] {
  const next = current.map(item => ({ ...item, anchors: [...item.anchors], variants: [...item.variants] }))
  for (const item of incoming) {
    const variants = item.variants.map(v => v.trim()).filter(Boolean)
    if (!variants.length) continue
    const anchors = item.anchors.map(a => a.trim()).filter(Boolean)
    const anchorSig = anchors.map(a => a.toLowerCase()).sort().join('|')
    const existing = anchorSig
      ? next.find(rule => rule.anchors.map(a => a.toLowerCase()).sort().join('|') === anchorSig)
      : next.find(rule => rule.anchors.length === 0 && (rule.reason || '') === (item.reason || ''))
    if (existing) {
      const seen = new Set(existing.variants.map(v => v.toLowerCase()))
      for (const variant of variants) {
        if (!seen.has(variant.toLowerCase())) {
          seen.add(variant.toLowerCase())
          existing.variants.push(variant)
        }
      }
    } else {
      next.push({ anchors, variants: [...new Set(variants)], reason: item.reason || '' })
    }
  }
  return next
}

/** 课程级匹配词典、同义词、超纲排雷边界与一键离线扩词弹窗。 */
function MatchRulesModal({ course, onClose, onSaved }: {
  course: CourseProfile; onClose: () => void; onSaved: () => void
}) {
  const [tab, setTab] = useState<RulesTab>('topics')
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [suggesting, setSuggesting] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [meta, setMeta] = useState<Pick<BiliMatchRules, 'is_customized' | 'preset_id' | 'updated_at'>>({
    is_customized: false, preset_id: '', updated_at: '',
  })
  const [topicGroups, setTopicGroups] = useState<BiliTopicGroupRule[]>([])
  const [exclusions, setExclusions] = useState<BiliExclusionBoundaryRule[]>([])
  const [boosts, setBoosts] = useState<BiliChapterBoostRule[]>([])
  const [noiseTerms, setNoiseTerms] = useState<string[]>([])
  const [useBuiltinDefaults, setUseBuiltinDefaults] = useState(true)
  const [rescoreVideos, setRescoreVideos] = useState(true)
  const [suggestion, setSuggestion] = useState<BiliMatchRulesSuggestResponse | null>(null)

  const [newTopic, setNewTopic] = useState('')
  const [newSynonyms, setNewSynonyms] = useState('')
  const [newTopicHint, setNewTopicHint] = useState('')
  const [synDrafts, setSynDrafts] = useState<Record<number, string>>({})

  const [newExclVariants, setNewExclVariants] = useState('')
  const [newExclAnchors, setNewExclAnchors] = useState('')
  const [newExclReason, setNewExclReason] = useState('')
  const [exclDrafts, setExclDrafts] = useState<Record<number, string>>({})

  const [newBoostInclude, setNewBoostInclude] = useState('')
  const [newBoostExclude, setNewBoostExclude] = useState('')
  const [newBoostTitleAny, setNewBoostTitleAny] = useState('')
  const [newBoostTitleExcl, setNewBoostTitleExcl] = useState('')
  const [newBoostBonus, setNewBoostBonus] = useState('4')
  const [newNoise, setNewNoise] = useState('')

  const readOnly = course.is_archived
  const busy = loading || saving || suggesting
  const excludedChapters = course.chapters.filter(chapter => chapter.syllabus_status === 'excluded')

  function applyLoadedRules(data: BiliMatchRules) {
    setMeta({ is_customized: data.is_customized, preset_id: data.preset_id, updated_at: data.updated_at })
    setTopicGroups(data.topic_groups.map(group => ({ ...group, synonyms: [...group.synonyms] })))
    setExclusions(data.exclusion_boundaries.map(item => ({ ...item, anchors: [...item.anchors], variants: [...item.variants] })))
    setBoosts(data.chapter_boosts.map(item => ({
      ...item,
      chapter_include: [...item.chapter_include],
      chapter_exclude: [...item.chapter_exclude],
      title_any: [...item.title_any],
      title_exclude: [...item.title_exclude],
    })))
    setNoiseTerms([...data.noise_terms])
    // 已有学科预设已完整展开到编辑列表中，未自定义时默认关闭全局兜底，确保删掉内置词后即时生效。
    setUseBuiltinDefaults(data.is_customized ? data.use_builtin_defaults : !data.preset_id && data.use_builtin_defaults)
  }

  useEffect(() => {
    let live = true
    setLoading(true); setError('')
    void getBiliMatchRules(course.slug)
      .then(data => { if (live) applyLoadedRules(data) })
      .catch(cause => { if (live) setError(errorMessage(cause)) })
      .finally(() => { if (live) setLoading(false) })
    return () => { live = false }
  }, [course.slug])

  /** 调用纯本地离线接口从教材目录、考纲章节和知识库提取候选词条。 */
  async function runSuggest() {
    if (busy || readOnly) return
    setSuggesting(true); setError(''); setNotice('')
    try {
      const data = await suggestBiliMatchRules(course.slug)
      setSuggestion(data)
      setNotice(data.summary)
    } catch (cause) {
      setError(errorMessage(cause))
    } finally {
      setSuggesting(false)
    }
  }

  /** 将离线建议全部并入当前草稿，不直接落盘以便用户复核。 */
  function adoptAllSuggestions() {
    if (!suggestion) return
    setTopicGroups(current => mergeTopicGroups(current, suggestion.topic_groups))
    setExclusions(current => mergeExclusions(current, suggestion.exclusion_boundaries))
    if (suggestion.noise_terms.length) {
      setNoiseTerms(current => [...new Set([...current, ...suggestion.noise_terms])])
    }
    setNotice(`已合并 ${suggestion.topic_groups.length} 组主题词与 ${suggestion.exclusion_boundaries.length} 条排雷词到编辑区，点击「保存并生效」后应用。`)
  }

  /** 持久化课程级匹配规则并触发分 P 重算。 */
  async function handleSave() {
    if (busy || readOnly) return
    setSaving(true); setError(''); setNotice('')
    try {
      const saved = await saveBiliMatchRules(course.slug, {
        topic_groups: topicGroups,
        exclusion_boundaries: exclusions,
        chapter_boosts: boosts,
        noise_terms: noiseTerms,
        use_builtin_defaults: useBuiltinDefaults,
        rescore_videos: rescoreVideos,
      })
      applyLoadedRules(saved.rules)
      const detail = rescoreVideos
        ? `已保存规则；重算 ${saved.rescored_videos} 部视频、${saved.rescored_parts} 个分 P${saved.preserved_manual_parts ? `（保留 ${saved.preserved_manual_parts} 个人工锁定）` : ''}。`
        : '已保存课程匹配规则。'
      setNotice(detail)
      onSaved()
    } catch (cause) {
      setError(errorMessage(cause))
    } finally {
      setSaving(false)
    }
  }

  /** 恢复当前课程的学科默认预设并同步刷新分 P。 */
  async function handleReset() {
    if (busy || readOnly) return
    if (!window.confirm('确定恢复本课程的默认匹配词典与排雷规则？当前自定义词条将被清除。')) return
    setSaving(true); setError(''); setNotice('')
    try {
      const saved = await saveBiliMatchRules(course.slug, {
        reset_to_default: true,
        rescore_videos: rescoreVideos,
      })
      applyLoadedRules(saved.rules)
      setSuggestion(null)
      setNotice(`已恢复默认规则${rescoreVideos ? `，并重算 ${saved.rescored_videos} 部视频的分 P` : ''}。`)
      onSaved()
    } catch (cause) {
      setError(errorMessage(cause))
    } finally {
      setSaving(false)
    }
  }

  function addTopicGroup(event: FormEvent) {
    event.preventDefault()
    const topic = newTopic.trim()
    if (!topic) { setError('请输入主主题词。'); return }
    setError('')
    setTopicGroups(current => mergeTopicGroups(current, [{
      topic,
      synonyms: splitRuleTerms(newSynonyms),
      chapter_hint: newTopicHint.trim(),
    }]))
    setNewTopic(''); setNewSynonyms(''); setNewTopicHint('')
  }

  function appendSynonyms(index: number) {
    const terms = splitRuleTerms(synDrafts[index] ?? '')
    if (!terms.length) return
    setTopicGroups(current => current.map((group, idx) => {
      if (idx !== index) return group
      const seen = new Set([group.topic.toLowerCase(), ...group.synonyms.map(s => s.toLowerCase())])
      const extras = terms.filter(term => !seen.has(term.toLowerCase()))
      return { ...group, synonyms: [...group.synonyms, ...extras] }
    }))
    setSynDrafts(current => ({ ...current, [index]: '' }))
  }

  function addExclusionRule(event: FormEvent) {
    event.preventDefault()
    const variants = splitRuleTerms(newExclVariants)
    if (!variants.length) { setError('请填写至少一个超纲排除短语。'); return }
    setError('')
    setExclusions(current => mergeExclusions(current, [{
      anchors: splitRuleTerms(newExclAnchors),
      variants,
      reason: newExclReason.trim(),
    }]))
    setNewExclVariants(''); setNewExclAnchors(''); setNewExclReason('')
  }

  function appendExclusionVariants(index: number) {
    const terms = splitRuleTerms(exclDrafts[index] ?? '')
    if (!terms.length) return
    setExclusions(current => current.map((rule, idx) => {
      if (idx !== index) return rule
      const seen = new Set(rule.variants.map(v => v.toLowerCase()))
      const extras = terms.filter(term => !seen.has(term.toLowerCase()))
      return { ...rule, variants: [...rule.variants, ...extras] }
    }))
    setExclDrafts(current => ({ ...current, [index]: '' }))
  }

  function addBoostRule(event: FormEvent) {
    event.preventDefault()
    const chapterInclude = splitRuleTerms(newBoostInclude)
    const titleAny = splitRuleTerms(newBoostTitleAny)
    const bonus = Number(newBoostBonus)
    if (!chapterInclude.length || !titleAny.length || !Number.isFinite(bonus) || bonus < -20 || bonus > 30) {
      setError('跨章加权须填写章节关键词、标题命中词，且加权分值须在 -20 至 30 之间。')
      return
    }
    setError('')
    setBoosts(current => [...current, {
      chapter_include: chapterInclude,
      chapter_exclude: splitRuleTerms(newBoostExclude),
      title_any: titleAny,
      title_exclude: splitRuleTerms(newBoostTitleExcl),
      bonus,
    }])
    setNewBoostInclude(''); setNewBoostExclude(''); setNewBoostTitleAny(''); setNewBoostTitleExcl(''); setNewBoostBonus('4')
  }

  function addNoiseTerms(event: FormEvent) {
    event.preventDefault()
    const terms = splitRuleTerms(newNoise)
    if (!terms.length) return
    setNoiseTerms(current => [...new Set([...current, ...terms])])
    setNewNoise('')
  }

  const statusLabel = meta.is_customized
    ? '已自定义本课词典'
    : meta.preset_id
      ? `默认 · ${presetNames[meta.preset_id] ?? meta.preset_id}`
      : '通用默认（尚未自定义）'

  return <Modal title={`匹配词典与排雷规则 · ${course.short_name || course.name}`} onClose={onClose} className="bili-rules-modal">
    <div className="bili-rules-body">
      <div className="bili-rules-toolbar">
        <div className="bili-tags" style={{ margin: 0 }}>
          <span className="bili-tag bili-feature">{statusLabel}</span>
          <span className="bili-tag">主题词组 {topicGroups.length}</span>
          <span className="bili-tag">超纲排雷 {exclusions.length}</span>
          <span className="bili-tag">跨章加权 {boosts.length}</span>
        </div>
        <div className="bili-v2-actions">
          <button type="button" className="btn compact primary" disabled={busy || readOnly} onClick={() => void runSuggest()}>
            <Sparkles size={14} />{suggesting ? '正在提取…' : '从课程资料一键建议词条'}
          </button>
          {meta.is_customized && !readOnly && (
            <button type="button" className="btn compact" disabled={busy} onClick={() => void handleReset()}>
              <RotateCcw size={14} />恢复默认
            </button>
          )}
        </div>
      </div>

      {readOnly && <p className="muted">当前课程已归档，仅支持查看匹配规则；取消归档后可提取建议或保存修改。</p>}
      {loading && <p className="muted" role="status">正在加载课程匹配规则…</p>}
      {error && <p className="error" role="alert">{error}</p>}
      {notice && <p className="bili-notice" role="status"><Check size={15} />{notice}</p>}

      {suggestion && (
        <section className="bili-rules-suggest-box">
          <div className="bili-rules-card-head">
            <strong>离线资料词条建议（纯本地提取 · 零 API Key）</strong>
            <div className="bili-v2-actions">
              <button type="button" className="btn compact primary" disabled={readOnly} onClick={adoptAllSuggestions}>
                <Plus size={14} />全部采纳到编辑区
              </button>
              <button type="button" className="btn compact" onClick={() => setSuggestion(null)}>收起建议</button>
            </div>
          </div>
          <small className="muted">{suggestion.summary}</small>
          <div className="bili-rules-suggest-list">
            {suggestion.topic_groups.map((item, idx) => (
              <div className="bili-rules-suggest-row" key={`st-${idx}-${item.topic}`}>
                <div>
                  <strong>{item.topic}</strong>
                  {item.chapter_hint && <span className="muted"> · {item.chapter_hint}</span>}
                  {item.synonyms.length > 0 && <div className="bili-tags">{item.synonyms.map(s => <span className="bili-tag" key={s}>{s}</span>)}</div>}
                </div>
                <button type="button" className="btn compact" disabled={readOnly}
                  onClick={() => setTopicGroups(current => mergeTopicGroups(current, [item]))}>+ 采纳</button>
              </div>
            ))}
            {suggestion.exclusion_boundaries.map((item, idx) => (
              <div className="bili-rules-suggest-row" key={`se-${idx}`}>
                <div>
                  <strong className="bili-verdict skip">超纲排除</strong>
                  {item.reason && <span className="muted"> · {item.reason}</span>}
                  <div className="bili-tags">{item.variants.map(v => <span className="bili-tag bili-warning" key={v}>{v}</span>)}</div>
                </div>
                <button type="button" className="btn compact" disabled={readOnly}
                  onClick={() => setExclusions(current => mergeExclusions(current, [item]))}>+ 采纳</button>
              </div>
            ))}
            {!suggestion.topic_groups.length && !suggestion.exclusion_boundaries.length && (
              <p className="muted">当前课程暂未提取到新词条，可先导入教材目录或知识库文档后再试。</p>
            )}
          </div>
        </section>
      )}

      <div className="segmented" role="tablist" aria-label="匹配规则分类">
        <button type="button" role="tab" aria-selected={tab === 'topics'} aria-pressed={tab === 'topics'} onClick={() => setTab('topics')}>
          主题词与同义词（{topicGroups.length}）
        </button>
        <button type="button" role="tab" aria-selected={tab === 'exclusions'} aria-pressed={tab === 'exclusions'} onClick={() => setTab('exclusions')}>
          超纲排雷词（{exclusions.length}）
        </button>
        <button type="button" role="tab" aria-selected={tab === 'advanced'} aria-pressed={tab === 'advanced'} onClick={() => setTab('advanced')}>
          跨章加权与噪声词（{boosts.length + noiseTerms.length}）
        </button>
      </div>

      {tab === 'topics' && (
        <div className="bili-rules-list">
          {!readOnly && (
            <form className="bili-rules-form" onSubmit={addTopicGroup}>
              <div className="bili-rules-form-grid">
                <label className="field">主主题词
                  <input value={newTopic} onChange={e => setNewTopic(e.target.value)} placeholder="如：傅里叶变换" disabled={busy} />
                </label>
                <label className="field">同义词 / 讲课别名（顿号或逗号分隔）
                  <input value={newSynonyms} onChange={e => setNewSynonyms(e.target.value)} placeholder="如：频谱分析、FFT" disabled={busy} />
                </label>
                <label className="field">备注章节（可选）
                  <input value={newTopicHint} onChange={e => setNewTopicHint(e.target.value)} placeholder="如：Ch2 频域分析" disabled={busy} />
                </label>
                <button type="submit" className="btn" disabled={busy || !newTopic.trim()}><Plus size={14} />添加词组</button>
              </div>
            </form>
          )}
          {!topicGroups.length && <p className="muted">当前尚无课程主题词组，可手动添加或点击上方「从课程资料一键建议词条」。</p>}
          {topicGroups.map((group, idx) => (
            <article className="bili-rules-card" key={`${group.topic}-${idx}`}>
              <div className="bili-rules-card-head">
                <div>
                  <strong>{group.topic}</strong>
                  {group.chapter_hint && <span className="muted"> · {group.chapter_hint}</span>}
                </div>
                {!readOnly && (
                  <button type="button" className="btn compact bili-danger" disabled={busy}
                    onClick={() => setTopicGroups(current => current.filter((_, i) => i !== idx))}>
                    <Trash2 size={13} />删除词组
                  </button>
                )}
              </div>
              <div className="bili-tags">
                {group.synonyms.length ? group.synonyms.map((syn, sIdx) => (
                  <span className="bili-tag" key={`${syn}-${sIdx}`}>
                    <span>{syn}</span>
                    {!readOnly && (
                      <button type="button" disabled={busy} aria-label={`移除同义词 ${syn}`}
                        onClick={() => setTopicGroups(current => current.map((item, i) =>
                          i === idx ? { ...item, synonyms: item.synonyms.filter((_, j) => j !== sIdx) } : item
                        ))}>×</button>
                    )}
                  </span>
                )) : <small className="muted">暂无同义词</small>}
              </div>
              {!readOnly && (
                <div className="bili-rules-inline-add">
                  <input
                    value={synDrafts[idx] ?? ''}
                    disabled={busy}
                    placeholder="追加同义词（顿号或逗号分隔），回车确认"
                    onChange={e => setSynDrafts(current => ({ ...current, [idx]: e.target.value }))}
                    onKeyDown={e => { if (e.key === 'Enter') { e.preventDefault(); appendSynonyms(idx) } }}
                  />
                  <button type="button" className="btn compact" disabled={busy || !(synDrafts[idx] ?? '').trim()}
                    onClick={() => appendSynonyms(idx)}><Plus size={13} />追加</button>
                </div>
              )}
            </article>
          ))}
        </div>
      )}

      {tab === 'exclusions' && (
        <div className="bili-rules-list">
          {!readOnly && (
            <form className="bili-rules-form" onSubmit={addExclusionRule}>
              <div className="bili-rules-form-grid">
                <label className="field">超纲排除词（顿号或逗号分隔）
                  <input value={newExclVariants} onChange={e => setNewExclVariants(e.target.value)} placeholder="如：拉普拉斯变换、小波变换" disabled={busy} />
                </label>
                <label className="field">锚定排除章词（留空则全课通用跳过）
                  <input value={newExclAnchors} onChange={e => setNewExclAnchors(e.target.value)} placeholder="留空表示命中即跳" disabled={busy} />
                </label>
                <label className="field">排除依据说明（可选）
                  <input value={newExclReason} onChange={e => setNewExclReason(e.target.value)} placeholder="如：期末通知明确不考" disabled={busy} />
                </label>
                <button type="submit" className="btn" disabled={busy || !newExclVariants.trim()}><Plus size={14} />添加排雷词</button>
              </div>
              {excludedChapters.length > 0 && (
                <div className="bili-tags">
                  <small className="muted">本课已标不考章节（点选填入锚点）：</small>
                  {excludedChapters.map(ch => (
                    <button type="button" key={ch.id} className="bili-tag" style={{ cursor: 'pointer' }}
                      onClick={() => {
                        setNewExclAnchors(ch.title)
                        if (!newExclReason && ch.exclusion_reason) setNewExclReason(ch.exclusion_reason)
                      }}>
                      {ch.chapter_code} {ch.title}
                    </button>
                  ))}
                </div>
              )}
            </form>
          )}
          {!exclusions.length && <p className="muted">当前尚无自定义超纲排雷规则。添加后，命中该词的分 P 将自动判为「跳过」。</p>}
          {exclusions.map((rule, idx) => (
            <article className="bili-rules-card" key={`ex-${idx}`}>
              <div className="bili-rules-card-head">
                <div className="bili-tags" style={{ margin: 0 }}>
                  <span className="bili-tag bili-warning">
                    {rule.anchors.length ? `锚定排除章：${rule.anchors.join(' / ')}` : '全课通用超纲跳过'}
                  </span>
                  {rule.reason && <small className="muted">{rule.reason}</small>}
                </div>
                {!readOnly && (
                  <button type="button" className="btn compact bili-danger" disabled={busy}
                    onClick={() => setExclusions(current => current.filter((_, i) => i !== idx))}>
                    <Trash2 size={13} />删除规则
                  </button>
                )}
              </div>
              <div className="bili-tags">
                {rule.variants.map((variant, vIdx) => (
                  <span className="bili-tag bili-warning" key={`${variant}-${vIdx}`}>
                    <span>{variant}</span>
                    {!readOnly && (
                      <button type="button" disabled={busy} aria-label={`移除排除词 ${variant}`}
                        onClick={() => setExclusions(current => current
                          .map((item, i) => i === idx ? { ...item, variants: item.variants.filter((_, j) => j !== vIdx) } : item)
                          .filter(item => item.variants.length > 0)
                        )}>×</button>
                    )}
                  </span>
                ))}
              </div>
              {!readOnly && (
                <div className="bili-rules-inline-add">
                  <input
                    value={exclDrafts[idx] ?? ''}
                    disabled={busy}
                    placeholder="追加超纲排除短语，回车确认"
                    onChange={e => setExclDrafts(current => ({ ...current, [idx]: e.target.value }))}
                    onKeyDown={e => { if (e.key === 'Enter') { e.preventDefault(); appendExclusionVariants(idx) } }}
                  />
                  <button type="button" className="btn compact" disabled={busy || !(exclDrafts[idx] ?? '').trim()}
                    onClick={() => appendExclusionVariants(idx)}><Plus size={13} />追加</button>
                </div>
              )}
            </article>
          ))}
        </div>
      )}

      {tab === 'advanced' && (
        <div className="bili-rules-list">
          <section className="bili-rules-card">
            <strong>跨章消歧加权规则（{boosts.length}）</strong>
            <small className="muted">当同一标题同时沾边多个章节（如“二维随机变量函数的期望”）时，按条件向目标章节追加权重分。</small>
            {boosts.map((rule, idx) => (
              <div className="bili-rules-suggest-row" key={`boost-${idx}`}>
                <div>
                  <span>章节含 <b>{rule.chapter_include.join(' + ')}</b></span>
                  {rule.chapter_exclude.length > 0 && <span>（不含 {rule.chapter_exclude.join(' / ')}）</span>}
                  <span> · 标题含 <b>{rule.title_any.join('、')}</b></span>
                  {rule.title_exclude.length > 0 && <span>（不含 {rule.title_exclude.join('、')}）</span>}
                  <span className="bili-tag bili-feature" style={{ marginInlineStart: 8 }}>{rule.bonus >= 0 ? `+${rule.bonus}` : rule.bonus} 分</span>
                </div>
                {!readOnly && (
                  <button type="button" className="btn compact bili-danger" disabled={busy}
                    onClick={() => setBoosts(current => current.filter((_, i) => i !== idx))}><Trash2 size={13} /></button>
                )}
              </div>
            ))}
            {!readOnly && (
              <form className="bili-rules-form" onSubmit={addBoostRule}>
                <div className="bili-rules-form-grid">
                  <label className="field">章名必须含<input value={newBoostInclude} onChange={e => setNewBoostInclude(e.target.value)} placeholder="如：数字特征" disabled={busy} /></label>
                  <label className="field">章名不得含（可选）<input value={newBoostExclude} onChange={e => setNewBoostExclude(e.target.value)} placeholder="如：多维" disabled={busy} /></label>
                  <label className="field">标题命中任一词<input value={newBoostTitleAny} onChange={e => setNewBoostTitleAny(e.target.value)} placeholder="如：函数的期望、数学期望" disabled={busy} /></label>
                  <label className="field">标题不得含（可选）<input value={newBoostTitleExcl} onChange={e => setNewBoostTitleExcl(e.target.value)} placeholder="如：联合分布" disabled={busy} /></label>
                  <label className="field">加权分值<input type="number" step="0.5" min={-20} max={30} value={newBoostBonus} onChange={e => setNewBoostBonus(e.target.value)} disabled={busy} /></label>
                  <button type="submit" className="btn" disabled={busy || !newBoostInclude.trim() || !newBoostTitleAny.trim()}><Plus size={14} />添加加权</button>
                </div>
              </form>
            )}
          </section>

          <section className="bili-rules-card">
            <strong>忽略噪声词（{noiseTerms.length}）</strong>
            <small className="muted">从作业题干和资料动态索引中排除本课常见噪声词（如时间单位、课程简称变体），避免跨章误归。</small>
            <div className="bili-tags">
              {noiseTerms.length ? noiseTerms.map((term, idx) => (
                <span className="bili-tag" key={`${term}-${idx}`}>
                  <span>{term}</span>
                  {!readOnly && (
                    <button type="button" disabled={busy} aria-label={`移除噪声词 ${term}`}
                      onClick={() => setNoiseTerms(current => current.filter((_, i) => i !== idx))}>×</button>
                  )}
                </span>
              )) : <small className="muted">暂无自定义噪声词</small>}
            </div>
            {!readOnly && (
              <form className="bili-rules-inline-add" onSubmit={addNoiseTerms}>
                <input value={newNoise} onChange={e => setNewNoise(e.target.value)} placeholder="输入噪声词（顿号或逗号分隔）" disabled={busy} />
                <button type="submit" className="btn compact" disabled={busy || !newNoise.trim()}><Plus size={13} />添加</button>
              </form>
            )}
          </section>

          <div className="bili-rules-checks">
            <label className="bili-watch">
              <input type="checkbox" checked={useBuiltinDefaults} disabled={busy || readOnly}
                onChange={e => setUseBuiltinDefaults(e.target.checked)} />
              同时叠加内置通用学科词库兜底（关闭则仅按当前课程自定义词典匹配）
            </label>
            <label className="bili-watch">
              <input type="checkbox" checked={rescoreVideos} disabled={busy || readOnly}
                onChange={e => setRescoreVideos(e.target.checked)} />
              保存后立即重新评分本课已映射视频的分 P（保留已手动锁定的分 P 与观看打卡）
            </label>
          </div>
        </div>
      )}

      <div className="bili-rules-footer">
        <small className="muted">规则持久化至 SQLite 与课程 profile.json 镜像，完全离线生效。</small>
        <div className="bili-v2-actions">
          <button type="button" className="btn" onClick={onClose}>关闭</button>
          {!readOnly && (
            <button type="button" className="btn primary" disabled={busy} onClick={() => void handleSave()}>
              <Check size={15} />{saving ? '保存中…' : rescoreVideos ? '保存并重算分 P' : '保存规则'}
            </button>
          )}
        </div>
      </div>
    </div>
  </Modal>
}
