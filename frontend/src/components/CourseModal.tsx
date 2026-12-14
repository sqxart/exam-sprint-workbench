import { useState, type FormEvent } from 'react'
import { api, coursePath } from '../api'
import type { CourseProfile, CourseSummary, CourseType } from '../types'
import Modal from './Modal'

/** 创建与编辑共用字段，创建时才提交用于路由的课程标识。 */
export default function CourseModal({ course, isCurrent, onClose, onSaved }: {
  course?: CourseSummary; isCurrent: () => boolean; onClose: () => void; onSaved: (c: CourseProfile) => void
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [courseType, setCourseType] = useState<CourseType>(course?.course_type ?? 'exam_sprint')
  const [isArchived, setIsArchived] = useState<boolean>(Boolean(course?.is_archived))

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy || !isCurrent()) return
    const entries = [...new FormData(event.currentTarget)].map(([k, v]) => [k, String(v).trim()])
    const payload: Record<string, unknown> = Object.fromEntries(entries)
    payload.course_type = courseType
    payload.is_archived = isArchived
    setBusy(true); setError('')
    try {
      const updated = await api<CourseProfile>(course ? coursePath(course.slug) : '/api/courses', course ? 'PATCH' : 'POST', payload)
      onSaved(updated)
    } catch (e) { if (isCurrent()) setError((e as Error).message) }
    finally { if (isCurrent()) setBusy(false) }
  }
  return <Modal title={course ? '课程与考试设置' : '新建课程'} onClose={onClose}><form className="course-form" onSubmit={save}>
    <label className="field">课程名称<input name="name" defaultValue={course?.name} required autoFocus placeholder="输入课程全称"/></label>
    {!course && <label className="field">课程标识<input name="slug" required pattern="[a-z0-9]+(-[a-z0-9]+)*" placeholder="如 linear-algebra"/><small>使用小写英文字母、数字和连字符，作为课程目录名。</small></label>}
    <div className="form-grid">
      <label className="field">课程类型<select name="course_type" value={courseType} onChange={e => setCourseType(e.target.value as CourseType)}>
        <option value="exam_sprint">考试冲刺 (exam_sprint)</option>
        <option value="report_non_exam">水课 / 报告考查 (report_non_exam)</option>
        <option value="deep_study">深度学习 (deep_study)</option>
      </select></label>
      <label className="field">学年学期<input name="semester" defaultValue={course?.semester} placeholder="如 2026-2027-1"/></label>
    </div>
    <div className="form-grid"><label className="field">课程简称<input name="short_name" defaultValue={course?.short_name}/></label>
      <label className="field">考试日期<input type="date" name="exam_date" defaultValue={course?.exam_date}/></label>
      <label className="field">授课教师<input name="teacher" defaultValue={course?.teacher}/></label>
      <label className="field">课程状态<select name="status" defaultValue={course?.status || 'active'}><option value="active">备考中</option><option value="completed">已考</option>{course?.status && !['active','completed'].includes(course.status) && <option>{course.status}</option>}</select></label></div>
    <label className="field">使用教材<input name="textbook" defaultValue={course?.textbook}/></label>
    <label className="field">考试形式与携带物品<input name="exam_format" defaultValue={course?.exam_format}/></label>
    <div className="form-grid"><label className="field">计算器要求<input name="calculator_policy" defaultValue={course?.calculator_policy}/></label>
      <label className="field">成绩构成<input name="grading" defaultValue={course?.grading}/></label></div>
    <label className="field-inline" style={{ display: 'flex', alignItems: 'center', gap: 8, marginTop: 6 }}>
      <input type="checkbox" checked={isArchived} onChange={e => setIsArchived(e.target.checked)} />
      <span>结课归档（归档后课程内容只读防误改，不出现在全局 DDL 时间轴）</span>
    </label>
    {error && <p className="error" role="alert">{error}</p>}
    <div className="form-actions"><button type="button" className="btn" onClick={onClose}>取消</button>
      <button className="btn primary" disabled={busy}>{busy ? '正在保存…' : course ? '保存更改' : '创建课程'}</button></div>
  </form></Modal>
}
