import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import { ArchiveRestore, ArrowRight, BookOpen, Check, ChevronDown, Compass, FolderSearch2, GitBranch, Layers3, Play, Route, Scissors, SlidersHorizontal } from 'lucide-react'
import { api, coursePath } from '../api'
import CourseDirectivesCard from '../components/CourseDirectivesCard'
import CourseRadarPanel from '../components/CourseRadarPanel'
import { ImagePreviewButton } from '../components/PdfPreviewModal'
import { TodayDate } from '../components/SidebarNav'
import { usePendingKeys } from '../usePendingKeys'
import type {
  BiliPartMapping, BiliPartProgressRequest, BiliSegmentItem, BiliSegmentUpdateRequest, ChapterNode,
  CourseProfile, QuizQuestionItem, SprintPartCard, SprintPartProgressRequest, SprintSpeedUpdateRequest,
  SprintVideoItem, StudyModeView, ViewId, WorkspaceProps,
} from '../types'
import { MethodFilterPanel, QuestionCard, useQuizSubmissions } from './QuizWorkbenchView'

type Navigate = (view: ViewId) => void
type OverviewProps = WorkspaceProps & { onNavigate: Navigate }
const masteryNames = { not_started: '未开始', in_progress: '学习中', mastered: '已掌握' }
const scopeNames = { core: '必考核心', low_freq: '选考低频', excluded: '本校不考 · 体系拓展' }
const stages = [
  { field: 'deep_prerequisites', title: '前置概念补足', icon: Layers3 },
  { field: 'deep_derivations', title: '原理推导', icon: GitBranch },
  { field: 'deep_extensions', title: '深度拓展', icon: Compass },
] as const
const number = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2 })

/** 按教材章序展开三类伴学材料，保留不考章节的范围标记。 */
function DeepRoute({ data, onNavigate }: { data: StudyModeView; onNavigate: Navigate }) {
  const chapters = data.visible_chapters
  return <div className="deep-route">
    <section className="route-summary" aria-label="伴学路线概况">
      <div className="route-title"><Route size={19} /><h2>全链路章节路线图</h2></div>
      <p><b>{chapters.length}</b> 章<span> · </span>已掌握 {chapters.filter(chapter => chapter.mastery_status === 'mastered').length} 章</p>
      <div className="route-stages">{stages.map(({ field, title, icon: Icon }) =>
        <span key={field}><Icon size={15} />{title}<b>{chapters.reduce((count, chapter) => count + chapter[field].length, 0)}</b> 项</span>)}</div>
    </section>
    {chapters.length ? <ol className="route-list">{chapters.map(chapter => <li key={chapter.id}>
      <article className="panel route-chapter">
        <header><div><small>{chapter.chapter_code}</small><h3>{chapter.title}</h3></div>
          <div className="chapter-status"><span>{scopeNames[chapter.syllabus_status]}</span><span>{masteryNames[chapter.mastery_status]}</span></div></header>
        <div className="chapter-stages">{stages.map(({ field, title, icon: Icon }) =>
          <section key={field}><h4><Icon size={15} />{title}</h4>
            {chapter[field].length ? <ul>{chapter[field].map((entry, index) => <li key={index}>{entry}</li>)}</ul> : <p>暂无记录</p>}
          </section>)}</div>
      </article>
    </li>)}</ol> : <div className="panel blank-state"><BookOpen /><h2>还没有章节路线</h2>
      <button className="btn" onClick={() => onNavigate('syllabus')}>前往考纲矩阵</button></div>}
  </div>
}

const speeds = [1, 1.25, 1.5, 1.75, 2] as const
const speedWrites = new Map<string, Promise<unknown>>()
const roleLabels = { primary: '主课', gap_filler: '补洞', drill_backup: '例题' }
type BudgetUnit = 'minutes' | 'hours'
type PracticeGroup = 'homework' | 'past_exam'
type FocusRequest = { afterChapter?: number } | null
type StudyQuery = { speed?: number; budgetMinutes?: number }

/** 逐项向上取整，与服务端的秒级折算保持一致。 */
function videoSeconds(item: SprintVideoItem, speed: number) {
  return Math.ceil(item.raw_seconds / speed)
}

/** 两位序号格式化，强化队列扫描节奏。 */
function partCode(index: number) {
  return 'P' + String(index).padStart(2, '0')
}

/** 以小时、分钟和秒显示时长，保留倍速变化带来的秒级差异。 */
function duration(seconds: number) {
  const hours = Math.floor(seconds / 3600)
  const minutes = Math.floor(seconds / 60) % 60
  const rest = seconds % 60
  if (hours) return hours + '小时' + (minutes ? minutes + '分' : '') + (rest ? rest + '秒' : '')
  if (minutes) return minutes + (rest ? '分' + rest + '秒' : '分钟')
  return rest + '秒'
}

/** 空降时间用分秒时间码，即使切片位于长视频中仍然便于定位。 */
function timecode(seconds: number) {
  const hours = Math.floor(seconds / 3600)
  const minutes = String(Math.floor(seconds / 60) % 60).padStart(2, '0')
  const rest = String(seconds % 60).padStart(2, '0')
  return (hours ? hours + ':' : '') + minutes + ':' + rest
}

/** 已通关 Part 不计入剩余负荷，未通关的部分只计算尚未观看的必看项。 */
function remainingVideoSeconds(part: SprintPartCard, speed: number) {
  return part.passed ? 0 : part.must_watch_items.reduce((total, item) =>
    total + (item.watched ? 0 : videoSeconds(item, speed)), 0)
}

/** 与打卡接口共用同一标识，避免同一整集或切片被重复提交。 */
function videoProgressPath(item: SprintVideoItem) {
  return item.item_type === 'segment'
    ? 'bili/segments/' + item.item_id
    : 'bili/videos/' + encodeURIComponent(item.bvid) + '/parts/' + item.page
}

/** 初次展开优先选急救项，通关后按顺序推进并回查前面尚未完成的 Part。 */
function nextPart(parts: SprintPartCard[], emergency: boolean, afterChapter?: number) {
  const afterIndex = parts.findIndex(part => part.chapter_id === afterChapter) + 1
  const pending = [...parts.slice(afterIndex), ...parts.slice(0, afterIndex)].filter(part => !part.passed)
  return (emergency && afterChapter === undefined ? pending.find(part => part.budget_included) : undefined) ?? pending[0]
}

/** 顶部单卡态势聚焦带：突出剩余总耗时、必看/通关进度与考期，底缘贴合 3px 进度轨。 */
function SprintStatusBanner({ data, course, speed, budget, budgetOpen, onSpeed, onToggleBudget }: {
  data: StudyModeView; course: CourseProfile; speed: number; budget: number | undefined; budgetOpen: boolean
  onSpeed: (speed: number) => void; onToggleBudget: () => void
}) {
  const parts = data.sprint_parts
  const completed = parts.filter(part => part.passed).length
  const videos = parts.flatMap(part => part.must_watch_items)
  const watched = videos.filter(item => item.watched).length
  const video = parts.reduce((total, part) => total + remainingVideoSeconds(part, speed), 0)
  const practice = parts.reduce((total, part) => total + (part.passed ? 0 : part.estimated_practice_seconds), 0)
  const days = data.days_remaining
  const progress = videos.length ? Math.round((watched / videos.length) * 100) : (parts.length ? Math.round((completed / parts.length) * 100) : 0)
  const urgent = days !== null && days >= 0 && days <= 21
  const deadlineValue = data.is_past_exam
    ? '已考样本'
    : days === null
      ? '待定'
      : days === 0
        ? '今天'
        : `${days} 天`

  return <section className="sprint-banner" aria-label="冲刺进度与倍速控制">
    <div className="sprint-banner-head">
      <div className="sprint-banner-title">
        <h1>考前速通队列</h1>
        <p>{course.name} · 按考纲优先级与作业热度推进</p>
      </div>
      <div className="sprint-banner-controls">
        <div className="sprint-speed-rail" role="group" aria-label="全局播放倍速">
          {speeds.map(value => <button key={value} type="button" aria-pressed={speed === value} onClick={() => onSpeed(value)}>
            {Number.isInteger(value) ? value.toFixed(1) : value}x
          </button>)}
        </div>
        {!speeds.some(value => value === speed) && <small className="muted">{speed}x</small>}
        <button type="button" className={'btn compact' + (budget !== undefined ? ' primary' : '')}
          aria-expanded={budgetOpen} onClick={onToggleBudget}>
          <SlidersHorizontal size={13} />
          {budget !== undefined ? `急救中 · ${duration(budget * 60)}` : '极限急救压缩'}
        </button>
      </div>
    </div>

    <div className="sprint-banner-figures">
      <div className="sprint-figure sprint-figure-time">
        <span className="sprint-figure-label">{Number.isInteger(speed) ? speed.toFixed(1) : speed}x 预计总剩余</span>
        <strong className="sprint-figure-value">{duration(video + practice)}</strong>
        <small>视频 {duration(video)} · 动笔约 {duration(practice)}</small>
      </div>
      <div className="sprint-figure">
        <span className="sprint-figure-label">看课与通关进度</span>
        <strong className="sprint-figure-value">{watched} / {videos.length} 项</strong>
        <small>已完成 {completed} / {parts.length} Part</small>
      </div>
      <div className={'sprint-figure' + (urgent ? ' sprint-figure-urgent' : '')}>
        <span className="sprint-figure-label">距离考试</span>
        <strong className="sprint-figure-value">{deadlineValue}</strong>
        <small>{course.exam_date ? <time dateTime={course.exam_date}>{course.exam_date}</time> : '考期待补充'}</small>
      </div>
    </div>

    <div className="sprint-hairline" role="progressbar" aria-label="必看视频完成进度"
      aria-valuenow={progress} aria-valuemin={0} aria-valuemax={100}>
      <span style={{ width: progress + '%' }} />
    </div>
  </section>
}

/** 按需展开的紧凑急救预算面板，保留 20%~30% 动笔底线配额。 */
function SprintBudgetBar({ summary, budget, open, updating, onBudget }: {
  summary: StudyModeView['sprint_summary']; budget: number | undefined; open: boolean; updating: boolean
  onBudget: (minutes: number | undefined) => void
}) {
  const [value, setValue] = useState('90')
  const [unit, setUnit] = useState<BudgetUnit>('minutes')
  const [error, setError] = useState('')
  const active = budget !== undefined && summary.budget_active

  /** 切换单位时保持同一段可用时间。 */
  function changeUnit(next: BudgetUnit) {
    if (next === unit) return
    if (value) setValue(String(Number((Number(value) * (next === 'hours' ? 1 / 60 : 60)).toFixed(4))))
    setUnit(next)
    setError('')
  }

  /** 校验后提交预算，让服务端重新挑选完整视频项和代表题。 */
  function applyBudget(event: FormEvent) {
    event.preventDefault()
    const minutes = Math.round(Number(value) * (unit === 'hours' ? 60 : 1))
    if (!value.trim() || !Number.isFinite(minutes) || minutes < 10 || minutes > 1440) {
      setError('请输入 10 到 1440 分钟的预算。')
      return
    }
    setError('')
    onBudget(minutes)
  }

  if (!open && budget === undefined) return null
  return <div className="sprint-budget">
    {open && <form className="sprint-budget-form" onSubmit={applyBudget}>
      <div className="sprint-budget-input">
        <label>剩余可用时间 <input type="number" step="any" value={value} onChange={event => { setValue(event.target.value); setError('') }} /></label>
        <select aria-label="预算单位" value={unit} onChange={event => changeUnit(event.target.value as BudgetUnit)}>
          <option value="minutes">分钟</option><option value="hours">小时</option>
        </select>
      </div>
      <div className="sprint-budget-presets" aria-label="急救预算快捷选项" role="group">
        {([['20', 'minutes', '20分钟'], ['30', 'minutes', '30分钟'], ['90', 'minutes', '90分钟'], ['3', 'hours', '3小时']] as const)
          .map(([amount, presetUnit, label]) => <button key={label} type="button" className="btn compact"
            onClick={() => { setValue(amount); setUnit(presetUnit); setError('') }}>{label}</button>)}
      </div>
      <button className="btn primary compact" type="submit">一键急救压缩</button>
      {error && <p className="error" role="alert">{error}</p>}
    </form>}
    {budget !== undefined && <section className="sprint-budget-banner" aria-label="急救时间配额" aria-busy={updating}>
      <div className="sprint-budget-head">
        <strong>本轮急救配额</strong>
        <button type="button" className="text-link" onClick={() => onBudget(undefined)}>退出急救，恢复全量 Part</button>
      </div>
      {updating && <p role="status">正在按当前倍速重排急救计划…</p>}
      {active && <>
        <p>{summary.budget_note}</p>
        <div className="sprint-budget-meter" aria-hidden="true"
          style={{ gridTemplateColumns: (1 - summary.budget_practice_ratio) + 'fr ' + summary.budget_practice_ratio + 'fr' }}>
          <span /><span />
        </div>
        <div className="sprint-budget-legend">
          <span>核心视频切片上限 {duration(summary.budget_video_seconds)}</span>
          <span>硬性预留动笔 {duration(summary.budget_practice_seconds)}（{Math.round(summary.budget_practice_ratio * 100)}%）</span>
        </div>
      </>}
    </section>}
  </div>
}

type VideoActions = {
  pending: ReadonlySet<string>
  onToggle: (item: SprintVideoItem) => void
}

/** 独立勾选观看状态，首条未看视频高亮为「接着看」焦点引导。 */
function SprintVideoRow({ item, speed, pending, emergency, isNext, onToggle }: {
  item: SprintVideoItem; speed: number; pending: boolean; emergency: boolean; isNext: boolean; onToggle: (item: SprintVideoItem) => void
}) {
  const title = item.title || item.video_title
  const source = item.item_type === 'segment' ? '切片 ' + timecode(item.start_sec) + '–' + timecode(item.end_sec) : 'P' + item.page
  return <li className="sprint-video" data-watched={item.watched} data-next={isNext}>
    <label className="sprint-video-check">
      <input type="checkbox" aria-label={'已看完 ' + title} checked={item.watched} disabled={pending} onChange={() => onToggle(item)} />
    </label>
    <div className="sprint-video-info">
      <div className="sprint-video-heading">
        {isNext && <span className="sprint-next-pill"><Play size={10} fill="currentColor" />接着看</span>}
        <a className="sprint-video-title" href={item.jump_url} target="_blank" rel="noreferrer">{title}</a>
      </div>
      <div className="sprint-video-meta">
        <span>{roleLabels[item.role]}</span>
        <span>{source}</span>
        {item.author && <span>{item.author}</span>}
        {emergency && item.is_budget_selected && <strong className="sprint-flag">急救精选</strong>}
      </div>
    </div>
    <div className="sprint-video-aside">
      <span className="sprint-video-dur" title={'原速 ' + duration(item.raw_seconds)}>{duration(videoSeconds(item, speed))}</span>
      {item.keyframe_url && <ImagePreviewButton className="sprint-keyframe" url={item.keyframe_url} title={`${title} · 板书`}>
        <img src={item.keyframe_url} alt="" loading="lazy" />板书
      </ImagePreviewButton>}
    </div>
  </li>
}

/** 急救模式先展示入选项，其他必看项和辅助课收折在底部次级行内。 */
function SprintVideos({ part, speed, emergency, actions, onNavigate }: {
  part: SprintPartCard; speed: number; emergency: boolean; actions: VideoActions; onNavigate: Navigate
}) {
  const selected = emergency ? part.must_watch_items.filter(item => item.is_budget_selected) : part.must_watch_items
  const nextPath = (() => {
    const first = selected.find(item => !item.watched)
    return first ? videoProgressPath(first) : ''
  })()
  const extra = emergency ? part.must_watch_items.filter(item => !item.is_budget_selected) : []
  const groups = [
    { label: '本轮未入选的必看项', items: extra },
    { label: '选看补充', items: part.optional_items },
    { label: '卡题例题课', items: part.drill_backup_items },
  ]
  /** 分组共享同一套打卡控件和请求锁。 */
  function rows(items: SprintVideoItem[], markNext = false) {
    return <ul className="sprint-video-list">{items.map(item => {
      const path = videoProgressPath(item)
      return <SprintVideoRow key={path} item={item} speed={speed} emergency={emergency}
        isNext={markNext && path === nextPath} pending={actions.pending.has(path)} onToggle={actions.onToggle} />
    })}</ul>
  }
  return <section className="sprint-part-section">
    {!part.has_video_coverage && <div className="sprint-coverage-empty">
      <span>本 Part 暂无匹配视频。</span>
      <button type="button" className="btn compact" onClick={() => onNavigate('bili')}>去 B 站筛课 / 贴 BV 号 <ArrowRight size={14} /></button>
    </div>}
    {selected.length > 0 && rows(selected, !part.passed)}
    {groups.map(({ label, items }) => items.length > 0 && <details className="sprint-secondary" key={label}>
      <summary><span>{label}（{items.length}）</span><ChevronDown size={14} /></summary>{rows(items)}
    </details>)}
  </section>
}

type QuizSubmissions = ReturnType<typeof useQuizSubmissions>

/** 就地练习沿用题库选项、自评、错题本与复习排期的同一套交互。 */
function InlinePracticeCard({ question, recommended, submissions }: {
  question: QuizQuestionItem; recommended: boolean; submissions: QuizSubmissions
}) {
  return <div className={'quiz-workspace sprint-inline-card' + (question.is_teacher_priority ? ' is-priority' : '')}>
    <QuestionCard key={question.id} question={question} recommended={recommended} compact submissions={submissions} />
  </div>
}

/** 宽屏右侧常驻检查栏：独立浮卡分别呈现本 Part 配套练习与已剪枝不考禁区。 */
function SprintInspector({ part, data, emergency, submissions, onNavigate }: {
  part: SprintPartCard | undefined; data: StudyModeView; emergency: boolean
  submissions: QuizSubmissions; onNavigate: Navigate
}) {
  const [group, setGroup] = useState<PracticeGroup>()
  const [questionId, setQuestionId] = useState<number>()
  const recommended = new Set(emergency && part ? part.budget_question_ids : [])
  const hw = part?.homework_questions ?? []
  const past = part?.past_exam_questions ?? []
  const groups = { homework: hw, past_exam: past }
  const active = group ?? (hw.some(q => recommended.has(q.id)) ? 'homework'
    : past.some(q => recommended.has(q.id)) || !hw.length ? 'past_exam' : 'homework')
  const questions = [...groups[active]].sort((a, b) => Number(recommended.has(b.id)) - Number(recommended.has(a.id)))
  const question = questions.find(item => item.id === questionId) ?? questions[0]

  return <aside className="sprint-inspector" aria-label="配套刷题与考纲禁区">
    <section className="panel inspector-card inspector-practice">
      <div className="inspector-card-head">
        <h2>本 Part 配套练习</h2>
        {part && <small>{partCode(part.part_index)} · {part.title}</small>}
      </div>
      <div className="inspector-card-body">
        {part ? <>
          <div className="sprint-practice-controls">
            <div className="segmented" role="group" aria-label="Part 题目来源">
              <button type="button" aria-pressed={active === 'homework'} onClick={() => { setGroup('homework'); setQuestionId(undefined) }}>
                日常作业（{part.homework_count}）
              </button>
              <button type="button" aria-pressed={active === 'past_exam'} onClick={() => { setGroup('past_exam'); setQuestionId(undefined) }}>
                往年真题（{part.past_exam_count}）
              </button>
            </div>
            {question && questions.length > 1 && <label className="quiz-inline">选题
              <select value={question.id} onChange={event => setQuestionId(Number(event.target.value))}>
                {questions.map((item, index) => <option key={item.id} value={item.id}>
                  第 {index + 1} 题{recommended.has(item.id) ? ' · 急救精选' : ''}
                </option>)}
              </select>
            </label>}
          </div>
          {recommended.size > 0 && <p className="inspector-recommend">本轮急救推荐优先完成 {recommended.size} 道代表题</p>}
          {question ? <InlinePracticeCard question={question} recommended={recommended.has(question.id)} submissions={submissions} />
            : <div className="inspector-empty">
              <p className="muted">本 Part 暂无此类题目。</p>
              <button type="button" className="btn compact" onClick={() => onNavigate(active === 'homework' ? 'homework' : 'past-exams')}>
                {active === 'homework' ? '去日常作业库录入' : '去往年卷整编'}
              </button>
            </div>}
        </> : <p className="muted">展开左侧任意 Part 即可就地刷对应作业与真题。</p>}
      </div>
    </section>

    <section className="inspector-card inspector-pruned-card">
      <div className="inspector-card-head">
        <h2><Scissors size={14} />已剪枝不考禁区</h2>
        <small>省时 <b>{number.format(data.metrics.saved_hours)} 小时</b></small>
      </div>
      <div className="inspector-card-body">
        {data.pruned_chapters.length ? <ul className="inspector-pruned">
          {data.pruned_chapters.map(chapter => <li key={chapter.id}>
            <strong>× {chapter.title}</strong>
            {chapter.exclusion_reason && <p>{chapter.exclusion_reason}</p>}
          </li>)}
        </ul> : <p className="muted">本课程尚无明确不考章节。</p>}
      </div>
    </section>
  </aside>
}

/** 展开态升格为纯白浮起焦点舞台，未展开退隐为低对比队列行，拉出明确主次。 */
function SprintPartRow({ part, expanded, speed, emergency, saving, actions, onExpand, onPass, onNavigate }: {
  part: SprintPartCard; expanded: boolean; speed: number; emergency: boolean; saving: boolean
  actions: VideoActions; onExpand: () => void; onPass: () => void; onNavigate: Navigate
}) {
  const remaining = part.must_watch_items.filter(item => !item.watched).length
  const video = remainingVideoSeconds(part, speed)
  const practice = part.passed ? 0 : part.estimated_practice_seconds
  const scopeText = [...part.key_points.slice(0, 4), ...part.question_patterns.slice(0, 3)].join(' · ')

  return <article className="sprint-part" id={'sprint-part-' + part.chapter_id}
    data-expanded={expanded} data-passed={part.passed}
    data-deferred={emergency && !part.budget_included && !part.passed}>
    <h2>
      <button className="sprint-part-toggle" type="button" aria-expanded={expanded}
        aria-controls={'sprint-body-' + part.chapter_id} onClick={onExpand}>
        <span className="sprint-part-label">
          <span className="sprint-part-code">{part.passed ? <Check size={13} /> : partCode(part.part_index)}</span>
          <strong>{part.title}</strong>
        </span>
        <span className="sprint-part-summary">
          {part.teacher_priority_count > 0 && <strong className="sprint-flag">老师重点 {part.teacher_priority_count} 题</strong>}
          {part.syllabus_status === 'core' && !part.passed && <span>必考</span>}
          {part.passed && <span className="sprint-passed-text">已通关</span>}
          <span>剩 {remaining} 项</span>
          <span className="sprint-part-dur">{duration(video + practice)}</span>
        </span>
        <ChevronDown className="sprint-part-chevron" size={15} />
      </button>
    </h2>
    <div id={'sprint-body-' + part.chapter_id} hidden={!expanded}>
      {expanded && <div className="sprint-part-body">
        {scopeText && <p className="sprint-scope-line"><strong>考点边界</strong><span>{scopeText}</span></p>}
        <SprintVideos part={part} speed={speed} emergency={emergency} actions={actions} onNavigate={onNavigate} />
        <div className="sprint-part-footer">
          <span className="muted">视频 {duration(video)} · 动笔约 {duration(practice)}</span>
          <button type="button" className={'btn' + (part.passed ? '' : ' primary')} disabled={saving} onClick={onPass}>
            {part.passed ? '撤回通关状态' : <>标记 {partCode(part.part_index)} 通关 → 下一项</>}
          </button>
        </div>
      </div>}
    </div>
  </article>
}

/** 速通模式独立管理倍速、预算、Part 焦点及打卡后的服务端同步。 */
function SprintSession({ course, onRefresh, onNavigate }: OverviewProps) {
  const slug = course.slug
  const [data, setData] = useState<StudyModeView>()
  const [reading, setReading] = useState(true)
  const [readError, setReadError] = useState('')
  const [actionError, setActionError] = useState('')
  const [speedError, setSpeedError] = useState('')
  const [query, setQuery] = useState<StudyQuery>({})
  const [expanded, setExpanded] = useState<number>()
  const [budgetOpen, setBudgetOpen] = useState(false)
  const [rushOpen, setRushOpen] = useState(false)
  const [scrollTarget, setScrollTarget] = useState<number>()
  const queryRef = useRef<StudyQuery>({})
  const readVersion = useRef(0)
  const active = useRef(false)
  const focusRequest = useRef<FocusRequest>({})
  const videoActions = usePendingKeys<string>()
  const partActions = usePendingKeys<'part'>()
  const submissions = useQuizSubmissions(slug)

  /** 忽略旧倍速、旧预算和旧进度的回包，让最新请求决定视图。 */
  const readStudy = useCallback(async function readStudy() {
    if (!active.current) return
    const version = ++readVersion.current
    const { speed, budgetMinutes } = queryRef.current
    const params = new URLSearchParams({ mode: 'sprint' })
    if (speed !== undefined) params.set('speed', String(speed))
    if (budgetMinutes !== undefined) params.set('budget_minutes', String(budgetMinutes))
    setReading(true)
    setReadError('')
    try {
      const pendingSpeed = speed === undefined ? speedWrites.get(slug) : undefined
      if (pendingSpeed) await pendingSpeed.catch(() => undefined)
      if (version !== readVersion.current) return
      const result = await api<StudyModeView>(coursePath(slug, 'study-view?' + params.toString()))
      if (version !== readVersion.current) return
      setData(result)
      const focus = focusRequest.current
      if (focus) {
        const next = nextPart(result.sprint_parts, result.sprint_summary.budget_active, focus.afterChapter)
        setExpanded(next?.chapter_id)
        if (focus.afterChapter !== undefined) setScrollTarget(next?.chapter_id)
        focusRequest.current = null
      }
    } catch (error) {
      if (version === readVersion.current) setReadError((error as Error).message)
    } finally {
      if (version === readVersion.current) setReading(false)
    }
  }, [slug])

  useEffect(() => {
    active.current = true
    void readStudy()
    return () => { active.current = false; ++readVersion.current }
  }, [readStudy])

  useEffect(() => {
    if (scrollTarget === undefined) return
    const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches
    const part = document.getElementById('sprint-part-' + scrollTarget)
    part?.querySelector<HTMLButtonElement>('.sprint-part-toggle')?.focus({ preventScroll: true })
    part?.scrollIntoView({ behavior: reduced ? 'auto' : 'smooth', block: 'start' })
    setScrollTarget(undefined)
  }, [scrollTarget])

  const speed = query.speed ?? data?.playback_speed ?? 1
  const budget = query.budgetMinutes

  /** 先在本地折算，再串行保存同一课程的倍速，避免快速点击覆盖最终选择。 */
  function chooseSpeed(value: number) {
    const next = { ...queryRef.current, speed: value }
    queryRef.current = next
    setQuery(next)
    setSpeedError('')
    const previous = speedWrites.get(slug) ?? Promise.resolve()
    const save = previous.catch(() => undefined).then(() =>
      api(coursePath(slug, 'sprint-speed'), 'PUT', { speed: value } satisfies SprintSpeedUpdateRequest))
    speedWrites.set(slug, save)
    void save.catch((error: Error) => {
      if (active.current && speedWrites.get(slug) === save) setSpeedError(error.message)
    }).finally(() => {
      if (speedWrites.get(slug) === save) speedWrites.delete(slug)
    })
    if (next.budgetMinutes !== undefined) void readStudy()
  }

  /** 进入或退出急救模式时重新定位到当前最适合继续的 Part。 */
  function chooseBudget(budgetMinutes: number | undefined) {
    setRushOpen(false)
    const next = { ...queryRef.current, budgetMinutes }
    queryRef.current = next
    setQuery(next)
    if (budgetMinutes !== undefined) setBudgetOpen(false)
    focusRequest.current = {}
    void readStudy()
  }

  /** 对每个视频项单独加锁，写入成功就更新勾选，再读取最新计划。 */
  function toggleVideo(item: SprintVideoItem) {
    const path = videoProgressPath(item)
    void videoActions.run(path, async () => {
      setActionError('')
      const progress = { watched: !item.watched }
      try {
        const url = coursePath(slug, path)
        const { watched } = item.item_type === 'segment'
          ? await api<BiliSegmentItem>(url, 'PATCH', progress satisfies BiliSegmentUpdateRequest)
          : await api<BiliPartMapping>(url, 'PATCH', progress satisfies BiliPartProgressRequest)
        /** 同步当前视图中的同一视频项，重新读取失败时保留已确认的状态。 */
        function updateItems(items: SprintVideoItem[]) {
          return items.map(entry => videoProgressPath(entry) === path ? { ...entry, watched } : entry)
        }
        setData(previous => previous && {
          ...previous,
          sprint_parts: previous.sprint_parts.map(part => ({
            ...part,
            must_watch_items: updateItems(part.must_watch_items),
            optional_items: updateItems(part.optional_items),
            drill_backup_items: updateItems(part.drill_backup_items),
          })),
        })
        await readStudy()
      } catch (error) { setActionError((error as Error).message) }
    })
  }

  /** 写入通关状态后，同步课程档案和闯关列表，并定位到下一个未通关 Part。 */
  function togglePart(part: SprintPartCard) {
    void partActions.run('part', async () => {
      setActionError('')
      const passed = !part.passed
      try {
        const chapter = await api<ChapterNode>(coursePath(slug, 'sprint-parts/' + part.chapter_id), 'PATCH', { passed } satisfies SprintPartProgressRequest)
        setData(previous => previous && {
          ...previous,
          sprint_parts: previous.sprint_parts.map(entry => entry.chapter_id === part.chapter_id
            ? { ...entry, passed, mastery_status: chapter.mastery_status } : entry),
        })
        if (passed) {
          setExpanded(undefined)
          focusRequest.current = { afterChapter: part.chapter_id }
        }
        await Promise.all([readStudy(), onRefresh()])
      } catch (error) { setActionError((error as Error).message) }
    })
  }

  const emergency = budget !== undefined && Boolean(data?.sprint_summary.budget_active)
  const replanning = reading && budget !== undefined &&
    (data?.sprint_summary.budget_minutes !== budget || data.playback_speed !== speed)
  const focusedPart = data?.sprint_parts.find(p => p.chapter_id === expanded)
    ?? data?.sprint_parts.find(p => !p.passed)
    ?? data?.sprint_parts[0]

  return <div className="overview sprint-workspace">
    {readError && <div className="error feedback-bar" role="alert"><span>{readError}</span>
      <button className="btn compact" onClick={() => void readStudy()}>重新读取</button></div>}
    {speedError && <div className="error feedback-bar" role="alert"><span>倍速保存失败。{speedError}</span>
      <button className="btn compact" onClick={() => chooseSpeed(speed)}>重试保存</button></div>}
    {actionError && <div className="error" role="alert">{actionError}</div>}
    {reading && !data && <p className="loading-state" role="status">正在读取速通队列…</p>}
    {data && <>
      <SprintStatusBanner course={course} data={data} speed={speed} budget={budget} budgetOpen={budgetOpen}
        onSpeed={chooseSpeed} onToggleBudget={() => setBudgetOpen(open => !open)} />
      <SprintBudgetBar summary={data.sprint_summary} budget={budget} open={budgetOpen} updating={replanning} onBudget={chooseBudget} />
      {budget !== undefined && budget < 30 && <div className="sprint-rush-entry quiz-workspace">
        <button type="button" className="btn primary" aria-expanded={rushOpen} onClick={() => setRushOpen(open => !open)}>
          <span>考前不足 30 分钟 · 跳过视频直出纯拿分口令卡</span><ChevronDown size={16} />
        </button>
        {rushOpen && <MethodFilterPanel key={budget} course={course} submissions={submissions} initialMinutes={budget} />}
      </div>}
      {!rushOpen && (data.sprint_parts.length ? <div className="sprint-grid">
        <div className="sprint-queue" aria-label="Part 闯关队列">
          {data.sprint_parts.map(part => <SprintPartRow key={part.chapter_id} part={part}
            expanded={expanded === part.chapter_id} speed={speed} emergency={emergency} saving={partActions.pending.has('part')}
            actions={{ pending: videoActions.pending, onToggle: toggleVideo }}
            onExpand={() => { focusRequest.current = null; setExpanded(current => current === part.chapter_id ? undefined : part.chapter_id) }}
            onPass={() => togglePart(part)} onNavigate={onNavigate} />)}
        </div>
        <SprintInspector key={focusedPart?.chapter_id ?? 'none'} part={focusedPart} data={data}
          emergency={emergency} submissions={submissions} onNavigate={onNavigate} />
      </div> : <div className="panel blank-state"><BookOpen /><h2>还没有应考 Part</h2>
        <button className="btn" onClick={() => onNavigate('syllabus')}>前往考纲矩阵</button></div>)}
    </>}
  </div>
}

/** 按原接口读取深入伴学路线，保留课内章节资料与重试入口。 */
function DeepSession({ course, onNavigate }: OverviewProps) {
  const path = coursePath(course.slug, 'study-view?mode=deep')
  const [data, setData] = useState<StudyModeView>()
  const [error, setError] = useState('')
  const [attempt, setAttempt] = useState(0)
  useEffect(() => {
    let active = true
    setError('')
    api<StudyModeView>(path).then(result => {
      if (active) setData(result)
    }).catch((error: Error) => {
      if (active) setError(error.message)
    })
    return () => { active = false }
  }, [path, attempt])

  return <div className="overview">
    <header className="view-header"><div><h1>深入伴学</h1>
      <p>{course.name} · 按教材章序梳理概念、推导与拓展</p></div><TodayDate /></header>
    {error && <div className="error feedback-bar" role="alert"><span>{error}</span>
      <button className="btn compact" onClick={() => setAttempt(value => value + 1)}>重新读取</button></div>}
    {!data && !error && <p className="loading-state" role="status">正在读取学习计划…</p>}
    {data && <DeepRoute data={data} onNavigate={onNavigate} />}
  </div>
}

/** 按课程和模式隔离请求状态，依据课型（考试冲刺 / 水课考查 / 深度学习）切换首屏聚焦。 */
export default function OverviewSprintView(props: OverviewProps) {
  const { course, onRefresh, onNavigate } = props
  const [unarchiving, setUnarchiving] = useState(false)
  const [unarchiveError, setUnarchiveError] = useState<{ slug: string; message: string } | null>(null)

  async function unarchiveCourse() {
    setUnarchiving(true)
    setUnarchiveError(null)
    try {
      await api(coursePath(course.slug), 'PATCH', { is_archived: false })
      await onRefresh()
    } catch (cause) {
      setUnarchiveError({ slug: course.slug, message: cause instanceof Error ? cause.message : '请重试。' })
    } finally {
      setUnarchiving(false)
    }
  }

  const archivedBanner = <>{course.is_archived && (
    <div className="panel archived-guard-banner" role="status">
      <span><strong>已结课归档</strong> · 本课程处于只读防误改状态，不参与全局 DDL 时间轴统计。</span>
      <button type="button" className="btn compact" disabled={unarchiving} onClick={() => void unarchiveCourse()}>
        <ArchiveRestore size={14} /> {unarchiving ? '解除中…' : '取消归档'}
      </button>
    </div>
  )}{unarchiveError?.slug === course.slug && <p className="error feedback-bar" role="alert">
    取消归档失败。{unarchiveError.message}
  </p>}</>

  if (course.course_type === 'report_non_exam') {
    return <div className="overview report-overview">
      {archivedBanner}
      <header className="view-header">
        <div>
          <h1>{course.name} · 水课/报告考查台</h1>
          <p>聚焦考核红线、字数查重模板要求、平时分权重与报告提交 DDL，点击直达知识库查阅原件。</p>
        </div>
        <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
          <button type="button" className="btn primary" onClick={() => onNavigate('kb-reader')}>
            <FolderSearch2 size={15} /> 打开知识库阅览室
          </button>
          <TodayDate />
        </div>
      </header>
      <CourseRadarPanel course={course} onNavigate={onNavigate} />
      <CourseDirectivesCard course={course} />
      <details className="panel report-sprint-fold">
        <summary>展开辅助任务队列与考纲节点（如有）</summary>
        <SprintSession key={course.slug} {...props} />
      </details>
    </div>
  }

  if (course.course_type === 'deep_study') {
    return <div className="overview deep-study-overview">
      {archivedBanner}
      <DeepSession key={course.slug} {...props} />
      <CourseRadarPanel course={course} compact onNavigate={onNavigate} />
      <CourseDirectivesCard course={course} />
    </div>
  }

  const Session = props.mode === 'sprint' ? SprintSession : DeepSession
  return <div className="overview-shell">
    {archivedBanner}
    <Session key={course.slug} {...props} />
    <div className="overview-course-evidence">
      <CourseRadarPanel course={course} compact onNavigate={onNavigate} />
      <CourseDirectivesCard course={course} />
    </div>
  </div>
}
