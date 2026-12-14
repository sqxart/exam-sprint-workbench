import { useCallback, useEffect, useState } from 'react'
import { CalendarClock, CalendarPlus, CheckCircle2, Circle, Download, RefreshCw } from 'lucide-react'
import { api, coursePath } from '../api'
import { formatDeadlineLabel } from '../components/CourseRadarPanel'
import type { TimelineItem, WorkspaceProps } from '../types'

const kindNames: Record<string, string> = {
  exam: '考试',
  assignment: '作业',
  report: '报告/论文',
  notice: '通知 DDL',
}

/** 聚合全部未归档课程的考试、作业与报告时间轴，并提供唯一 RFC 5545 (.ics) 日历导出。 */
export default function TimelineView({ course }: WorkspaceProps) {
  const [items, setItems] = useState<TimelineItem[]>([])
  const [includeCompleted, setIncludeCompleted] = useState(false)
  const [onlyCurrentCourse, setOnlyCurrentCourse] = useState(false)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')

  const load = useCallback(async () => {
    setLoading(true); setError('')
    try {
      const qs = new URLSearchParams()
      if (includeCompleted) qs.set('include_completed', 'true')
      if (onlyCurrentCourse) qs.set('course_slug', course.slug)
      const res = await api<{ items: TimelineItem[]; total: number }>(`/api/timeline?${qs.toString()}`)
      setItems(res.items)
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载全局时间轴失败')
    } finally {
      setLoading(false)
    }
  }, [includeCompleted, onlyCurrentCourse, course.slug])

  useEffect(() => { void load() }, [load])

  async function toggleDone(item: TimelineItem) {
    setError('')
    try {
      await api(coursePath(item.course_slug, `deadlines/${item.id}`), 'PATCH', { is_completed: !item.is_completed })
      await load()
    } catch (err) {
      setError(err instanceof Error ? err.message : '更新状态失败')
    }
  }

  const icsParams = new URLSearchParams()
  if (includeCompleted) icsParams.set('include_completed', 'true')
  if (onlyCurrentCourse) icsParams.set('course_slug', course.slug)
  const icsHref = `/api/timeline/export.ics${icsParams.toString() ? `?${icsParams.toString()}` : ''}`

  return <div className="timeline-view">
    <header className="view-header">
      <div>
        <h1>多课全局时间轴</h1>
        <p>聚合全部未归档课程的考试、作业与报告截止节点；无年份日期仅保留近似标注，绝不乱猜。</p>
      </div>
      <div className="timeline-header-actions">
        <button type="button" className="btn" onClick={() => void load()}>
          <RefreshCw size={15} /> 刷新
        </button>
        <a className="btn primary" href={icsHref} download="coursehub-timeline.ics">
          <Download size={15} /> 导出日历 (.ics)
        </a>
      </div>
    </header>

    <section className="panel timeline-toolbar">
      <label className="timeline-check">
        <input type="checkbox" checked={onlyCurrentCourse} onChange={e => setOnlyCurrentCourse(e.target.checked)} />
        仅看当前课程（{course.name}）
      </label>
      <label className="timeline-check">
        <input type="checkbox" checked={includeCompleted} onChange={e => setIncludeCompleted(e.target.checked)} />
        包含已完成节点
      </label>
      <span className="muted">共 {items.length} 条记录（已归档课程自动排除）</span>
    </section>

    {error && <p className="error" role="alert">{error}</p>}

    {loading && items.length === 0 ? (
      <p className="loading-state" role="status">正在加载时间轴…</p>
    ) : items.length === 0 ? (
      <div className="panel blank-state">
        <CalendarPlus size={28} />
        <h2>当前范围暂无待办 DDL</h2>
        <p>可在课程工作台的「隐性考核红线 &amp; DDL 雷达」中抽取通知或手动补录节点。</p>
      </div>
    ) : (
      <ol className="timeline-list">
        {items.map(item => (
          <li key={`${item.course_slug}:${item.id}`} className={item.is_completed ? 'panel timeline-card done' : 'panel timeline-card'}>
            <button type="button" className="icon-check" aria-label={item.is_completed ? '取消完成' : '标为已完成'}
              onClick={() => void toggleDone(item)}>
              {item.is_completed ? <CheckCircle2 size={18} /> : <Circle size={18} />}
            </button>
            <div className="timeline-card-body">
              <div className="timeline-card-top">
                <span className="radar-tag">{item.course_name}</span>
                <span className="radar-tag kind">{kindNames[item.kind] ?? item.kind}</span>
                {item.approx && <span className="radar-tag warn">近似/待确认</span>}
                <strong>{item.title}</strong>
              </div>
              <div className="timeline-card-meta">
                <span><CalendarClock size={13} /> {formatDeadlineLabel(item.deadline_at, item.approx_label, item.year_inferred)}</span>
                <code>UID: {item.item_id}@coursekit</code>
              </div>
              {item.notes && <p className="muted">{item.notes}</p>}
            </div>
          </li>
        ))}
      </ol>
    )}
  </div>
}
