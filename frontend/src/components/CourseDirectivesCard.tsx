import { useEffect, useId, useState, type FormEvent } from 'react'
import { Plus, RefreshCw, Trash2 } from 'lucide-react'
import { api, coursePath } from '../api'
import type {
  CourseDirectiveCategory, CourseDirectiveCreateRequest, CourseDirectiveItem, CourseDirectivesResponse, CourseProfile,
} from '../types'
import { usePendingKeys } from '../usePendingKeys'

const categories: { id: CourseDirectiveCategory; label: string }[] = [
  { id: 'plagiarism_rule', label: '查重系统要求' },
  { id: 'two_step_submit', label: '两步提交流程' },
  { id: 'exam_shift', label: '临考题型突变' },
  { id: 'next_class_check', label: '下节课抽查项' },
]

/** 两个工作区读取同一份课程规程，课程切换时重新拉取原文与确认状态。 */
export default function CourseDirectivesCard({ course, compact = false }: { course: CourseProfile; compact?: boolean }) {
  return <DirectivesPanel key={course.slug} slug={course.slug} archived={course.is_archived} compact={compact} />
}

function DirectivesPanel({ slug, archived, compact }: { slug: string; archived: boolean; compact: boolean }) {
  const heading = useId()
  const path = coursePath(slug, 'directives')
  const [items, setItems] = useState<CourseDirectiveItem[]>()
  const [attempt, setAttempt] = useState(0)
  const [error, setError] = useState('')
  const [manualOpen, setManualOpen] = useState(false)
  const { pending, run } = usePendingKeys<'refresh' | 'create' | number>()
  const disabled = archived || pending.size > 0 || items === undefined

  useEffect(() => {
    let active = true
    api<CourseDirectivesResponse>(path).then(
      data => { if (active) setItems(data.directives) },
      cause => { if (active) setError(cause instanceof Error ? cause.message : '课程规程加载失败。') },
    )
    return () => { active = false }
  }, [attempt, path])

  /** 串行更新当前卡片，刷新回包不会覆盖同时提交的确认状态。 */
  function update(key: 'refresh' | 'create' | number, action: () => Promise<void>) {
    if (disabled) return
    return run(key, async () => {
      setError('')
      try { await action() } catch (cause) {
        setError(cause instanceof Error ? cause.message : '规程更新失败，请重试。')
      }
    })
  }

  function refresh() {
    return update('refresh', async () => {
      const response = await api<CourseDirectivesResponse>(`${path}/refresh`, 'POST')
      setItems(response.directives)
    })
  }

  function acknowledge(id: number, checked: boolean) {
    return update(id, async () => {
      const item = await api<CourseDirectiveItem>(`${path}/${id}`, 'PATCH', { is_acknowledged: checked })
      setItems(current => current?.map(row => row.id === id ? item : row))
    })
  }

  function addManual(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const fields = new FormData(event.currentTarget)
    const read = (name: string) => String(fields.get(name) ?? '').trim()
    const category = categories.find(item => item.id === read('category'))
    const title = read('title')
    if (!category || !title) { setError('请填写规程标题并选择类别。'); return }
    const payload: CourseDirectiveCreateRequest = {
      category: category.id, title, detail: read('detail'), source_file: read('source_file'),
      anchor: read('anchor'), quote: read('quote'),
    }
    return update('create', async () => {
      const item = await api<CourseDirectiveItem>(path, 'POST', payload)
      setItems(current => [...(current ?? []), item])
      setManualOpen(false)
    })
  }

  /** 删除成功返回空响应，按 HTTP 状态更新手工项列表。 */
  function removeManual(item: CourseDirectiveItem) {
    if (!item.is_manual) return
    return update(item.id, async () => {
      const response = await fetch(`${path}/${item.id}`, { method: 'DELETE' })
      if (!response.ok) throw new Error(`删除规程失败（HTTP ${response.status}），请重试。`)
      setItems(current => current?.filter(row => row.id !== item.id))
    })
  }

  return <section className={`course-directives${compact ? ' course-directives-compact' : ' panel'}`} aria-labelledby={heading}>
    <header className="course-directives-head">
      <h2 id={heading}>老师口头要求 &amp; 提交规程</h2>
      <div className="course-directives-actions">
        <button type="button" className="btn compact" disabled={disabled} onClick={() => void refresh()}>
          <RefreshCw size={14} />{pending.has('refresh') ? '正在抽取…' : '从转写/通知抽取刷新'}
        </button>
        <button type="button" className="btn compact" disabled={disabled} aria-expanded={manualOpen && !archived}
          onClick={() => { setError(''); setManualOpen(open => !open) }}>
          <Plus size={14} />手动补录
        </button>
      </div>
    </header>
    {archived && <p className="muted">课程已归档 · 只读</p>}
    {error && <div className="error" role="alert">{error}{items === undefined && <button type="button" className="btn compact"
      onClick={() => { setError(''); setAttempt(value => value + 1) }}>重新加载</button>}</div>}
    {items === undefined && !error && <p className="muted" role="status">正在读取课程规程…</p>}
    {manualOpen && !archived && <form className="course-directives-form" onSubmit={addManual}>
      <fieldset disabled={disabled}>
        <label className="field">类别<select name="category">{categories.map(category =>
          <option key={category.id} value={category.id}>{category.label}</option>)}</select></label>
        <label className="field">标题<input name="title" required maxLength={200} /></label>
        <label className="field">规程说明<textarea name="detail" rows={2} /></label>
        <label className="field">出处文件<input name="source_file" /></label>
        <label className="field">页码 / 时间戳 / 小节<input name="anchor" /></label>
        <label className="field">原文引用<textarea name="quote" rows={2} /></label>
        <button type="submit" className="btn primary compact">{pending.has('create') ? '保存中…' : '保存规程'}</button>
      </fieldset>
    </form>}
    {items?.length === 0 && <p className="muted">本课暂无规程。可从转写或通知抽取，也可手动补录。</p>}
    {categories.map(category => {
      const group = items?.filter(item => item.category === category.id) ?? []
      if (!group.length) return null
      return <section className="course-directives-group" data-category={category.id} key={category.id}>
        <h3 className="course-directives-badge">{category.label}</h3>
        {group.map(item => <article className="course-directives-item" key={item.id}>
          <h4>{item.title}</h4>
          {item.detail && item.detail !== item.quote && <p className="course-directives-text">{item.detail}</p>}
          <p className="muted"><span>出处 </span>{item.source_file || '未填写文件'} · {item.anchor || '未填写锚点'}</p>
          <details><summary>查看原文引用</summary>
            <blockquote className="course-directives-text">{item.quote || '暂无原文引用。'}</blockquote>
          </details>
          <div className="course-directives-actions">
            <label className="bili-watch"><input type="checkbox" checked={item.is_acknowledged} disabled={disabled}
              onChange={event => void acknowledge(item.id, event.target.checked)} />已确认</label>
            {item.is_manual && <button type="button" className="btn compact" disabled={disabled}
              onClick={() => void removeManual(item)}><Trash2 size={13} />删除手工项</button>}
          </div>
        </article>)}
      </section>
    })}
  </section>
}
