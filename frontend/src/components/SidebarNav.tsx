import { useState } from 'react'
import {
  Archive, ArrowUpRight, BookOpen, BookOpenCheck, CalendarClock, CalendarDays, CheckCheck,
  ClipboardList, FileStack, Files, FolderOpen, FolderSearch2, LayoutDashboard, LibraryBig,
  ListTree, Plus, Sparkles, TvMinimalPlay,
} from 'lucide-react'
import type { CourseSummary, CourseType, StudyMode, ViewId } from '../types'
import { daysUntil, pastCourse, shortDate } from '../format'

const navigationGroups = [
  {
    label: '工作台',
    items: [
      { id: 'overview', label: '考前速通', icon: LayoutDashboard },
      { id: 'timeline', label: '全局时间轴', icon: CalendarClock },
      { id: 'kb-reader', label: '知识库阅览室', icon: FolderSearch2 },
    ],
  },
  {
    label: '题源与资料',
    items: [
      { id: 'homework', label: '日常作业库', icon: ClipboardList },
      { id: 'past-exams', label: '往年卷整编', icon: Files },
      { id: 'textbook', label: '教材知识库', icon: LibraryBig },
      { id: 'quiz', label: '题库自测', icon: BookOpenCheck },
    ],
  },
  {
    label: '课程配置',
    items: [
      { id: 'bili', label: 'B 站筛课', icon: TvMinimalPlay },
      { id: 'syllabus', label: '考纲矩阵', icon: ListTree },
      { id: 'context', label: 'AI 上下文包', icon: FileStack },
    ],
  },
] as const

const courseTypeBadges: Record<CourseType, string> = {
  exam_sprint: '冲刺',
  report_non_exam: '水课',
  deep_study: '伴学',
}

type NavigationItem = (typeof navigationGroups)[number]['items'][number]

/** 扁平导航用于校验地址片段，分组顺序与侧栏一致。 */
export const navigation = navigationGroups.flatMap<NavigationItem>(group => group.items)

interface Props {
  courses: CourseSummary[]
  slug: string
  view: ViewId
  mode: StudyMode
  onNavigate: (view: ViewId) => void
  onSelect: (slug: string) => void
  onCreate?: () => void
  onDemo?: () => void
  demoBusy?: boolean
  onSettings: () => void
  connected: boolean | null
}

/** 将已结束考试和当前备考课程分开，保留考期、课型徽标与归档标识。 */
function CourseGroup({ name, courses, slug, onSelect }: Pick<Props, 'courses' | 'slug' | 'onSelect'> & {name: string}) {
  return <section className="course-group">
    <h3>{name}<span>{courses.length}</span></h3>
    {courses.length === 0 && <p className="group-empty">暂无课程</p>}
    {courses.map(course => {
      const days = daysUntil(course.exam_date)
      const current = course.slug === slug
      const past = pastCourse(course)
      const Icon = course.is_archived ? Archive : past ? CheckCheck : BookOpen
      return <button type="button" className={'course-link' + (current ? ' selected' : '')}
        aria-current={current ? 'true' : undefined} key={course.slug} onClick={() => onSelect(course.slug)}>
        <Icon size={15}/>
        <span className="course-lines">
          <strong>{course.name}</strong>
          <small>
            <span className="course-type-chip">{courseTypeBadges[course.course_type] ?? '冲刺'}</span>
            {course.semester ? ` · ${course.semester}` : ''}
            {' · '}
            {shortDate(course.exam_date)}
            {days !== null && (days < 0
              ? ` · 已过 ${-days} 天`
              : days === 0
                ? <span className="course-days-hot"> · 今天考试</span>
                : <span className={days <= 21 ? 'course-days-hot' : undefined}> · 剩 {days} 天</span>)}
          </small>
        </span>
      </button>
    })}
  </section>
}

/** 桌面侧栏和窄屏导航抽屉共享同一套精密分组入口。 */
export default function SidebarNav(props: Props) {
  const [showArchived, setShowArchived] = useState(false)
  const activeCourses = props.courses.filter(c => !c.is_archived)
  const archivedCourses = props.courses.filter(c => c.is_archived)

  return <div className="sidebar-inner">
    <div className="brand">
      <span className="brand-mark" aria-hidden="true">考</span>
      <div><strong>Exam Sprint</strong><small>考前速通工作台</small></div>
    </div>
    <div className="sidebar-scroll">
      <nav className="view-nav grouped-view-nav" aria-label="学习工作区">{navigationGroups.map(group =>
        <div className="view-nav-group" role="group" aria-label={group.label} key={group.label}>
          <div className="view-nav-label" aria-hidden="true">{group.label}</div>
          {group.items.map(({ id, label, icon: Icon }) =>
            <button type="button" className={id === props.view ? 'active' : ''} key={id}
              aria-current={id === props.view ? 'page' : undefined} onClick={() => props.onNavigate(id)}>
              <Icon size={16}/><span>{id === 'overview' && props.mode === 'deep' ? '深入伴学' : label}</span>
            </button>)}
        </div>)}</nav>
      <div className="sidebar-label courses-label">
        <span><FolderOpen size={14}/>我的课程</span>
        <div style={{ display: 'flex', gap: 4 }}>
          {archivedCourses.length > 0 && (
            <button type="button" className="icon-btn" onClick={() => setShowArchived(v => !v)}
              title={showArchived ? '隐藏已归档课程' : `显示已归档课程 (${archivedCourses.length})`}
              aria-pressed={showArchived}>
              <Archive size={14}/>
            </button>
          )}
          {props.onDemo && (
            <button type="button" className="icon-btn" disabled={props.demoBusy} onClick={props.onDemo}
              title="10 秒体验示范课（微积分开源样例）" aria-label="加载开源示范课">
              <Sparkles size={14}/>
            </button>
          )}
          <button className="icon-btn" disabled={!props.onCreate} onClick={props.onCreate} title="新建课程" aria-label="新建课程"><Plus size={15}/></button>
        </div>
      </div>
      <CourseGroup {...props} name="待考主力" courses={activeCourses.filter(c => !pastCourse(c))}/>
      <CourseGroup {...props} name="已考样本" courses={activeCourses.filter(c => pastCourse(c))}/>
      {showArchived && archivedCourses.length > 0 && (
        <CourseGroup {...props} name="已归档" courses={archivedCourses}/>
      )}
    </div>
    <button className="sidebar-foot" onClick={props.onSettings}>
      <span className="status-dot" aria-hidden="true" data-online={props.connected === null ? undefined : String(props.connected)} />
      <span><strong>本地服务</strong><small>{props.connected === null ? '正在连接…' : props.connected ? '运行正常 · 点击设置' : '服务未连接'}</small></span>
      <ArrowUpRight size={14}/>
    </button>
  </div>
}

/** 日历日期只使用客户端的当前日期。 */
export function TodayDate() {
  const now = new Date()
  return <div className="today-date"><CalendarDays size={14}/><time dateTime={`${now.getFullYear()}-${String(now.getMonth()+1).padStart(2,'0')}-${String(now.getDate()).padStart(2,'0')}`}>{new Intl.DateTimeFormat('zh-CN',{month:'long',day:'numeric',weekday:'long'}).format(now)}</time></div>
}
