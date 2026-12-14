import { useCallback, useEffect, useState, type FormEvent } from 'react'
import { AlertTriangle, CalendarCheck2, CheckCircle2, Circle, Plus, RefreshCw, ShieldAlert, Trash2 } from 'lucide-react'
import { api, coursePath } from '../api'
import type { CourseProfile, CourseRadarData, DeadlineKind, RedlineCategory, ViewId } from '../types'

const categoryLabels: Record<RedlineCategory, string> = {
  attendance: '考勤点名',
  format_limit: '字数查重/模板',
  assessment: '平时分/考核权重',
  deadline_rule: '逾期扣分规则',
}

const deadlineKindLabels: Record<DeadlineKind, string> = {
  exam: '考试',
  assignment: '作业',
  report: '报告/论文',
  notice: '通知 DDL',
}

/** 格式化截止日期，无年份近似项保持原文标注不乱猜年份。 */
export function formatDeadlineLabel(deadlineAt: string, approxLabel: string, yearInferred: boolean): string {
  if (!deadlineAt) return approxLabel ? `${approxLabel}（近似）` : '未标明截止时间'
  const suffix = yearInferred ? '（年份推断）' : approxLabel ? `（${approxLabel}）` : ''
  return `${deadlineAt.replace('T', ' ').slice(0, 16)}${suffix}`
}

/** 课程考核红线与 DDL 雷达面板：支持自动刷新抽取、手动补录与勾选完成。 */
export default function CourseRadarPanel({ course, compact = false, onNavigate }: {
  course: CourseProfile
  compact?: boolean
  onNavigate?: (view: ViewId) => void
}) {
  const [data, setData] = useState<CourseRadarData | null>(null)
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [showAddRedline, setShowAddRedline] = useState(false)
  const [showAddDeadline, setShowAddDeadline] = useState(false)

  const [rlCategory, setRlCategory] = useState<RedlineCategory>('assessment')
  const [rlTitle, setRlTitle] = useState('')
  const [rlDetail, setRlDetail] = useState('')

  const [dlKind, setDlKind] = useState<DeadlineKind>('report')
  const [dlTitle, setDlTitle] = useState('')
  const [dlDate, setDlDate] = useState('')
  const [dlApprox, setDlApprox] = useState('')

  const load = useCallback(async () => {
    setLoading(true); setError('')
    try {
      const res = await api<CourseRadarData>(coursePath(course.slug, 'radar'))
      setData(res)
    } catch (err) {
      setError(err instanceof Error ? err.message : '读取雷达失败')
    } finally {
      setLoading(false)
    }
  }, [course.slug])

  useEffect(() => { void load() }, [load])

  async function refreshExtract() {
    if (busy) return
    setBusy(true); setError('')
    try {
      const res = await api<CourseRadarData>(coursePath(course.slug, 'radar/refresh'), 'POST')
      setData(res)
    } catch (err) {
      setError(err instanceof Error ? err.message : '刷新雷达抽取失败')
    } finally {
      setBusy(false)
    }
  }

  async function toggleRedline(id: number, current: boolean) {
    setError('')
    try {
      await api(coursePath(course.slug, `redlines/${id}`), 'PATCH', { is_resolved: !current })
      await load()
    } catch (err) { setError(err instanceof Error ? err.message : '更新红线失败') }
  }

  async function removeRedline(id: number) {
    setError('')
    try {
      await api(coursePath(course.slug, `redlines/${id}`), 'DELETE')
      await load()
    } catch (err) { setError(err instanceof Error ? err.message : '删除红线失败') }
  }

  async function addRedline(e: FormEvent) {
    e.preventDefault()
    if (!rlTitle.trim() || busy) return
    setBusy(true); setError('')
    try {
      await api(coursePath(course.slug, 'redlines'), 'POST', {
        category: rlCategory, title: rlTitle.trim(), detail: rlDetail.trim(),
      })
      setRlTitle(''); setRlDetail(''); setShowAddRedline(false)
      await load()
    } catch (err) { setError(err instanceof Error ? err.message : '新增红线失败') }
    finally { setBusy(false) }
  }

  async function toggleDeadline(id: number, current: boolean) {
    setError('')
    try {
      await api(coursePath(course.slug, `deadlines/${id}`), 'PATCH', { is_completed: !current })
      await load()
    } catch (err) { setError(err instanceof Error ? err.message : '更新 DDL 状态失败') }
  }

  async function removeDeadline(id: number) {
    setError('')
    try {
      await api(coursePath(course.slug, `deadlines/${id}`), 'DELETE')
      await load()
    } catch (err) { setError(err instanceof Error ? err.message : '删除 DDL 失败') }
  }

  async function addDeadline(e: FormEvent) {
    e.preventDefault()
    if (!dlTitle.trim() || busy) return
    setBusy(true); setError('')
    try {
      await api(coursePath(course.slug, 'deadlines'), 'POST', {
        kind: dlKind,
        title: dlTitle.trim(),
        deadline_at: dlDate.trim(),
        approx_label: dlApprox.trim(),
      })
      setDlTitle(''); setDlDate(''); setDlApprox(''); setShowAddDeadline(false)
      await load()
    } catch (err) { setError(err instanceof Error ? err.message : '新增 DDL 失败') }
    finally { setBusy(false) }
  }

  const archived = course.is_archived

  return <section className="panel radar-panel" aria-label="课程红线与 DDL 雷达">
    <div className="radar-head">
      <div className="radar-title">
        <ShieldAlert size={18} />
        <div>
          <h2>隐性考核红线 &amp; DDL 雷达</h2>
          <small>
            未确认红线 {data?.unresolved_redlines ?? 0} 条 · 待办 DDL {data?.pending_deadlines ?? 0} 项
          </small>
        </div>
      </div>
      <div className="radar-actions">
        {onNavigate && (
          <button type="button" className="btn compact" onClick={() => onNavigate('timeline')}>全局时间轴</button>
        )}
        <button type="button" className="btn compact" disabled={busy || archived} onClick={() => void refreshExtract()}>
          <RefreshCw size={14} className={busy ? 'spin' : undefined} /> 抽取刷新
        </button>
      </div>
    </div>

    {error && <p className="error" role="alert">{error}</p>}
    {loading && !data ? <p className="muted">正在读取红线与 DDL 雷达…</p> : data && (
      <div className={compact ? 'radar-grid compact' : 'radar-grid'}>
        <div className="radar-col">
          <div className="radar-col-head">
            <h3>考核红线与保底规则</h3>
            <button type="button" className="btn compact" disabled={archived} onClick={() => setShowAddRedline(v => !v)}>
              <Plus size={14} /> 补录
            </button>
          </div>
          {showAddRedline && (
            <form className="radar-inline-form" onSubmit={addRedline}>
              <select value={rlCategory} onChange={e => setRlCategory(e.target.value as RedlineCategory)}>
                {(Object.keys(categoryLabels) as RedlineCategory[]).map(k => (
                  <option key={k} value={k}>{categoryLabels[k]}</option>
                ))}
              </select>
              <input value={rlTitle} onChange={e => setRlTitle(e.target.value)} placeholder="如：论文不少于3000字 / 查重<=15%" required />
              <input value={rlDetail} onChange={e => setRlDetail(e.target.value)} placeholder="详细依据（可选）" />
              <button type="submit" className="btn primary compact" disabled={busy}>保存</button>
            </form>
          )}
          {data.redlines.length === 0 ? (
            <p className="muted">暂未抽取到红线规则，可点击右上角「抽取刷新」或手动补录。</p>
          ) : (
            <ul className="radar-list">
              {(compact ? data.redlines.slice(0, 5) : data.redlines).map(item => (
                <li key={item.id} className={item.is_resolved ? 'radar-item resolved' : 'radar-item'}>
                  <button type="button" className="icon-check" disabled={archived}
                    aria-label={item.is_resolved ? '标为未处理' : '标为已确认'}
                    onClick={() => void toggleRedline(item.id, item.is_resolved)}>
                    {item.is_resolved ? <CheckCircle2 size={16} /> : <AlertTriangle size={16} />}
                  </button>
                  <div className="radar-item-body">
                    <div className="radar-item-top">
                      <span className="radar-tag">{categoryLabels[item.category] ?? item.category}</span>
                      <strong>{item.title}</strong>
                    </div>
                    {item.detail && item.detail !== item.title && <p>{item.detail}</p>}
                  </div>
                  {item.is_manual && !archived && (
                    <button type="button" className="icon-btn" aria-label="删除红线" onClick={() => void removeRedline(item.id)}>
                      <Trash2 size={14} />
                    </button>
                  )}
                </li>
              ))}
            </ul>
          )}
        </div>

        <div className="radar-col">
          <div className="radar-col-head">
            <h3>DDL 雷达与提交节点</h3>
            <button type="button" className="btn compact" disabled={archived} onClick={() => setShowAddDeadline(v => !v)}>
              <Plus size={14} /> 补录
            </button>
          </div>
          {showAddDeadline && (
            <form className="radar-inline-form" onSubmit={addDeadline}>
              <select value={dlKind} onChange={e => setDlKind(e.target.value as DeadlineKind)}>
                {(Object.keys(deadlineKindLabels) as DeadlineKind[]).map(k => (
                  <option key={k} value={k}>{deadlineKindLabels[k]}</option>
                ))}
              </select>
              <input value={dlTitle} onChange={e => setDlTitle(e.target.value)} placeholder="节点名称，如：课程论文提交" required />
              <input type="datetime-local" value={dlDate} onChange={e => setDlDate(e.target.value)} aria-label="精确截止时间" />
              <input value={dlApprox} onChange={e => setDlApprox(e.target.value)} placeholder="或填写近似标注（如第16周前）" />
              <button type="submit" className="btn primary compact" disabled={busy}>保存</button>
            </form>
          )}
          {data.deadlines.length === 0 ? (
            <p className="muted">暂无 DDL 条目，可点击「抽取刷新」或手动补录。</p>
          ) : (
            <ul className="radar-list">
              {(compact ? data.deadlines.slice(0, 6) : data.deadlines).map(item => (
                <li key={item.id} className={item.is_completed ? 'radar-item resolved' : 'radar-item'}>
                  <button type="button" className="icon-check" disabled={archived}
                    aria-label={item.is_completed ? '标为未完成' : '标为已完成'}
                    onClick={() => void toggleDeadline(item.id, item.is_completed)}>
                    {item.is_completed ? <CalendarCheck2 size={16} /> : <Circle size={16} />}
                  </button>
                  <div className="radar-item-body">
                    <div className="radar-item-top">
                      <span className="radar-tag kind">{deadlineKindLabels[item.kind] ?? item.kind}</span>
                      <strong>{item.title}</strong>
                    </div>
                    <small className="radar-time">
                      {formatDeadlineLabel(item.deadline_at, item.approx_label, item.year_inferred)}
                    </small>
                  </div>
                  {item.is_manual && !archived && (
                    <button type="button" className="icon-btn" aria-label="删除 DDL" onClick={() => void removeDeadline(item.id)}>
                      <Trash2 size={14} />
                    </button>
                  )}
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>
    )}
  </section>
}
