import type { CourseSummary } from './types'

/** 以本地日历日期计算距考天数，忽略时区偏移与夏令时时长。 */
export function daysUntil(date: string) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(date)) return null
  const today = new Date()
  const difference = Date.parse(date) - Date.UTC(today.getFullYear(), today.getMonth(), today.getDate())
  return Number.isFinite(difference) ? Math.round(difference / 86400000) : null
}

/** 先按考后标记分组，同组按距考日期排序，日期待定的课程排在组尾。 */
export function pastCourse(course: CourseSummary) {
  const days = daysUntil(course.exam_date)
  return course.status === 'completed' || (days !== null && days < 0)
}
export function orderCourses(courses: CourseSummary[]) {
  return [...courses].sort((a, b) => Number(pastCourse(a)) - Number(pastCourse(b)) ||
    (a.exam_date || '9999').localeCompare(b.exam_date || '9999') || a.name.localeCompare(b.name, 'zh-CN'))
}

/** 仅展示真实日期，空值用待定说明占位。 */
export function shortDate(date: string) {
  if (!/^\d{4}-\d{2}-\d{2}/.test(date)) return '日期待定'
  return `${Number(date.slice(5, 7))}月${Number(date.slice(8, 10))}日`
}
