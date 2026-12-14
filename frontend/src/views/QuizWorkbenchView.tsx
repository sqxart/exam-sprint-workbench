import { useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import type { FormEvent, ReactNode } from 'react'
import {
  ArrowLeft, ArrowRight, BookOpen, BookOpenCheck, Camera, Check, CircleCheck, ClipboardCopy, Clock,
  Download, FilePlus2, FileText, Flame, FolderOpen, HelpCircle, Keyboard, ListChecks, Plus, Printer,
  RefreshCw, RotateCcw, Search, Sparkles, Target, Unlink2, Upload, XCircle,
} from 'lucide-react'
import { api, copyText, coursePath, gradeQuizDraft, loadQuizStars, setQuizStar } from '../api'
import Modal from '../components/Modal'
import { ImagePreviewButton } from '../components/PdfPreviewModal'
import { usePendingKeys } from '../usePendingKeys'
import type {
  ChaoxingBankInfo as Bank, ChaoxingImportRequest, ChaoxingImportResult, CheatsheetExportRequest,
  CheatsheetExportResponse as ExportedSheet, CheatsheetFormat, CourseProfile, MockExamSession,
  PromptEnvelopeResponse, QuestionType, QuizAnswer, QuizDraftGradeResult, QuizMode, QuizOption,
  QuizQuestionCreateRequest, QuizMethodTagsResponse, QuizQuestionItem as Question, QuizReverseFilterRequest,
  QuizReverseFilterResponse, QuizSourceFilter, QuizSubmitRequest, QuizSubmitResult, QuizSummary,
  ReviewRating, StudyMode, TripleHitCluster, WorkspaceProps,
} from '../types'
import '../styles/quiz.css'

// 题库工作区使用服务端返回的题目、作答结果、三源命中、定时模考与 A4 浓缩纸。
type QuizTab = QuizMode | 'method-filter' | 'triple-hit' | 'mock-exam' | 'import' | 'export'
type Kind = Exclude<QuestionType, 'calc'>

const tabs: { id: QuizTab; label: string }[] = [
  { id: 'all', label: '全部题库' }, { id: 'due', label: 'FSRS 待复习' },
  { id: 'wrongbook', label: '自动错题本' }, { id: 'method-filter', label: '按方法筛题' },
  { id: 'triple-hit', label: '三源命中' },
  { id: 'mock-exam', label: '定时模考' }, { id: 'import', label: '导入与新增' },
  { id: 'export', label: 'A4 浓缩纸' },
]
const kindLabels: Record<Kind, string> = {
  single: '单选题', multi: '多选题', judge: '判断题', blank: '填空题', short: '简答自评', calculation: '计算自评',
}
const ratings: { id: ReviewRating; label: string }[] = [
  { id: 1, label: '重来 Again' }, { id: 2, label: '困难 Hard' },
  { id: 3, label: '良好 Good' }, { id: 4, label: '简单 Easy' },
]
const booleanOptions: QuizOption[] = [{ key: 'true', text: '正确' }, { key: 'false', text: '错误' }]
const sourceFilters: Record<QuizSourceFilter, string> = {
  all: '全部来源', homework: '日常作业', past_exam: '往年真题', chaoxing: '网课题库', custom: '自定义',
}

/** 作业题同时标明批次，学习通题沿用原平台名称。 */
function questionSource(question: Question) {
  switch (question.source_origin) {
    case 'homework': return ['日常作业', question.homework_set_title].filter(Boolean).join(' · ')
    case 'past_exam': return '往年真题'
    case 'chaoxing': return '学习通'
    case 'custom': return '自定义'
    default: return ''
  }
}

/** 题干配图保留原始宽高比例，点击可在应用内查看原图。 */
function QuestionFigures({ urls }: { urls: string[] }) {
  return <div className="quiz-figures">{urls.map((url, index) =>
    <ImagePreviewButton key={url + ':' + index} url={url} title={`题干配图 ${index + 1}`}>
      <img src={url} alt={`题干配图 ${index + 1}`} loading="lazy" />
    </ImagePreviewButton>)}</div>
}

/** 弹窗打开、编辑文字或使用组合键时，由当前控件处理事件。 */
function ignoreQuizShortcut(event: KeyboardEvent) {
  if (event.defaultPrevented || event.isComposing || document.querySelector('dialog[open]')) return true
  const target = event.target
  return event.ctrlKey || event.metaKey || event.altKey ||
    (target instanceof Element && (target.closest('input, textarea, select') !== null ||
      (target instanceof HTMLElement && target.isContentEditable) ||
      (event.key === 'Enter' && target.closest('button, a[href], summary') !== null)))
}

/** 题库接受两种计算题标识，使用同一套自评控件。 */
function questionKind(question: Question): Kind {
  return question.question_type === 'calc' ? 'calculation' : question.question_type
}

/** 保留多选答案的顺序，显示后端判定所用的参考答案。 */
function formatAnswer(answer: QuizAnswer): string {
  if (Array.isArray(answer)) return answer.join('、')
  if (typeof answer === 'boolean') return answer ? '正确' : '错误'
  return answer
}

/** 将接口和浏览器异常转为可读提示。 */
function messageOf(error: unknown): string {
  return error instanceof Error ? error.message : '操作失败，请重试。'
}

/** 请求参数变化后，忽略过期回包，避免把上一课程的题目短暂显示在当前课程。 */
function useResource<T>(path: string, revision = 0) {
  const [attempt, setAttempt] = useState(0)
  const key = JSON.stringify([path, revision, attempt])
  const [state, setState] = useState<{ key: string; path: string; data?: T; error?: string }>({ key: '', path: '' })
  useEffect(() => {
    let active = true
    api<T>(path).then(
      data => { if (active) setState({ key, path, data }) },
      error => { if (active) setState({ key, path, error: messageOf(error) }) },
    )
    return () => { active = false }
  }, [key, path])
  return {
    data: state.path === path ? state.data : undefined,
    error: state.key === key ? state.error : undefined,
    loading: state.key !== key,
    retry: () => setAttempt(value => value + 1),
  }
}

/** 保持错误和重试入口相邻，读屏器会播报失败原因。 */
function RequestError({ message, retry }: { message: string; retry?: () => void }) {
  return <div className="error quiz-error" role="alert"><span>{message}</span>
    {retry && <button type="button" className="btn" onClick={retry}><RefreshCw size={15} />重试</button>}
  </div>
}

/** 用服务端汇总指标呈现本课程的练习和复习状态。 */
function QuizMetrics({ slug, revision }: { slug: string; revision: number }) {
  const { data, error, retry } = useResource<QuizSummary>(coursePath(slug, '/quiz/summary'), revision)
  const percent = data ? Number(data.accuracy_rate.toFixed(1)) : undefined
  const items = [
    { label: '总题量', value: data?.total_questions, icon: BookOpen },
    { label: '已刷题目', value: data?.attempted_questions, icon: BookOpenCheck },
    { label: '正确率', value: percent === undefined ? undefined : percent + '%', icon: Target },
    { label: '错题本', value: data?.wrongbook_count, icon: RotateCcw },
    { label: '今日待复习', value: data?.due_count, icon: ListChecks },
  ]
  return <><dl className="panel quiz-metrics" aria-label="本课程题库统计">{items.map(({ label, value, icon: Icon }) =>
    <div key={label}><dt><Icon size={16} aria-hidden="true" />{label}</dt><dd>{value ?? '—'}</dd></div>,
  )}</dl>{error && <RequestError message={error} retry={retry} />}</>
}

type Grade = { result?: QuizSubmitResult; error?: string }

/** 同一课程的各个练习列表共用提交锁，判分与错误始终回到对应的题目。 */
export function useQuizSubmissions(slug: string, onSubmitted?: () => void) {
  const { pending: submittingIds, run } = usePendingKeys<number>()
  const [grades, setGrades] = useState<Record<number, Grade>>({})
  const { pending: starringIds, run: runStar } = usePendingKeys<number>()
  const [starredIds, setStarredIds] = useState<Set<number>>()
  const [starLoadError, setStarLoadError] = useState('')
  const [starErrors, setStarErrors] = useState<Record<number, string>>({})
  const [starLoadRevision, setStarLoadRevision] = useState(0)

  useEffect(() => {
    let live = true
    void loadQuizStars().then(({ starred_ids }) => {
      if (live) setStarredIds(new Set(starred_ids))
    }).catch(cause => { if (live) setStarLoadError(`收藏加载失败。${messageOf(cause)}`) })
    return () => { live = false }
  }, [starLoadRevision])

  /** 更新共用收藏快照，翻题后仍能显示乐观状态，失败时只还原本题。 */
  function toggleStar(id: number) {
    if (!starredIds) return
    const previous = starredIds.has(id)
    function applyStar(starred: boolean) {
      setStarredIds(current => {
        const next = new Set(current)
        if (starred) next.add(id)
        else next.delete(id)
        return next
      })
    }
    return runStar(id, async () => {
      setStarErrors(errors => ({ ...errors, [id]: '' }))
      applyStar(!previous)
      try {
        applyStar((await setQuizStar(id, !previous)).starred)
      } catch (cause) {
        applyStar(previous)
        setStarErrors(errors => ({ ...errors, [id]: `收藏保存失败。${messageOf(cause)}` }))
      }
    })
  }

  /** 重新读取收藏，并重试尚未成功的历史迁移。 */
  function retryStars() {
    setStarLoadError('')
    setStarLoadRevision(revision => revision + 1)
  }

  function clearGrade(id: number) {
    setGrades(previous => {
      if (!previous[id]) return previous
      const next = { ...previous }
      delete next[id]
      return next
    })
  }
  function submit(id: number, payload: QuizSubmitRequest) {
    return run(id, async () => {
      clearGrade(id)
      try {
        const result = await api<QuizSubmitResult>(coursePath(slug, '/quiz/questions/' + id + '/submit'), 'POST', payload)
        setGrades(previous => ({ ...previous, [id]: { result } }))
        onSubmitted?.()
      } catch (cause) {
        setGrades(previous => ({ ...previous, [id]: { error: messageOf(cause) } }))
      }
    })
  }
  return { submittingIds, grades, clearGrade, submit, clearGrades: () => setGrades({}),
    starredIds, starringIds, starLoadError, starErrors, toggleStar, retryStars,
    notifyChanged: () => onSubmitted?.() }
}

/** 上传或 Ctrl+V 粘贴手写草稿图片执行本地 OCR 估分（离线降级支持）与错题本回流；原生 dialog 自动隔离刷题快捷键。 */
function DraftGradingModal({ question, onClose, onRecorded }: {
  question: Question; onClose: () => void; onRecorded: () => void
}) {
  const [file, setFile] = useState<File | null>(null)
  const [previewUrl, setPreviewUrl] = useState('')
  const [draftText, setDraftText] = useState('')
  const [maxScore, setMaxScore] = useState('10')
  const [autoWrongbook, setAutoWrongbook] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [copied, setCopied] = useState('')
  const [result, setResult] = useState<QuizDraftGradeResult | null>(null)
  const [selfScore, setSelfScore] = useState('')
  const [selfRating, setSelfRating] = useState<ReviewRating>(2)
  const [saveToWrongbook, setSaveToWrongbook] = useState(false)
  const [dragging, setDragging] = useState(false)

  useEffect(() => {
    if (!file) { setPreviewUrl(''); return }
    const objectUrl = URL.createObjectURL(file)
    setPreviewUrl(objectUrl)
    return () => URL.revokeObjectURL(objectUrl)
  }, [file])

  function acceptImageFile(candidate: File | null | undefined) {
    if (!candidate) return
    if (!/^image\/(png|jpe?g|webp)$/i.test(candidate.type) && !/\.(png|jpe?g|webp)$/i.test(candidate.name)) {
      setError('仅支持 PNG、JPEG 或 WebP 格式的手写草稿图片。')
      return
    }
    setError('')
    setFile(candidate)
  }

  useEffect(() => {
    function onPaste(event: ClipboardEvent) {
      const items = event.clipboardData?.items
      if (!items) return
      for (const item of Array.from(items)) {
        if (item.kind === 'file' && item.type.startsWith('image/')) {
          const blob = item.getAsFile()
          if (blob) {
            event.preventDefault()
            const ext = blob.type.includes('jpeg') ? 'jpg' : blob.type.includes('webp') ? 'webp' : 'png'
            acceptImageFile(new File([blob], `clipboard_draft.${ext}`, { type: blob.type || 'image/png' }))
            return
          }
        }
      }
    }
    window.addEventListener('paste', onPaste)
    return () => window.removeEventListener('paste', onPaste)
  }, [])

  async function runGrading(mode: 'evaluate' | 'record' | 'wrongbook') {
    if (busy) return
    const parsedMax = Number(maxScore)
    if (!Number.isFinite(parsedMax) || parsedMax < 1 || parsedMax > 100) {
      setError('满分分值须介于 1 至 100 之间。')
      return
    }
    const existingUrl = result?.draft_image_url ?? ''
    if (!file && !draftText.trim() && !existingUrl) {
      setError('请先上传或按 Ctrl+V 粘贴手写草稿图片，或直接输入作答步骤。')
      return
    }
    setBusy(true)
    setError('')
    setCopied('')
    try {
      const form = new FormData()
      if (mode === 'evaluate' && file) form.append('file', file, file.name)
      else if (existingUrl) form.set('existing_image_url', existingUrl)
      if (draftText.trim()) form.set('draft_text', draftText.trim())
      form.set('max_score', String(parsedMax))

      if (mode === 'evaluate') {
        form.set('add_to_wrongbook', String(autoWrongbook))
        form.set('record_attempt', String(autoWrongbook))
      } else {
        const wantWrongbook = mode === 'wrongbook' || saveToWrongbook
        form.set('add_to_wrongbook', String(wantWrongbook))
        form.set('record_attempt', 'true')
        form.set('skip_llm', 'true')
        if (selfScore.trim() !== '') {
          const scoreNum = Number(selfScore)
          if (!Number.isFinite(scoreNum) || scoreNum < 0 || scoreNum > parsedMax) {
            throw new Error(`人工自评得分须介于 0 与 ${parsedMax} 之间。`)
          }
          form.set('self_score', String(scoreNum))
        }
        form.set('self_rating', String(mode === 'wrongbook' ? 1 : selfRating))
      }

      const response = await gradeQuizDraft(question.course_slug, question.id, form)
      setResult(response)
      setDraftText(response.ocr_text)
      setSelfScore(String(response.self_score ?? response.suggested_score))
      setSelfRating(response.rating ?? response.recommended_rating)
      setSaveToWrongbook(response.added_to_wrongbook || response.recommended_rating === 1)
      if (mode === 'evaluate' && file) setFile(null)
      if (response.attempt_recorded) onRecorded()
    } catch (cause) {
      setError(messageOf(cause))
    } finally {
      setBusy(false)
    }
  }

  async function copyPrompt() {
    if (!result?.offline_grading_prompt) return
    setError('')
    try {
      await copyText(result.offline_grading_prompt)
      setCopied('已复制离线 AI 批改 Prompt')
    } catch (cause) {
      setError(messageOf(cause))
    }
  }

  const shownImageUrl = previewUrl || result?.draft_image_url || ''
  return <Modal title={`手写草稿 OCR 估分 · 第 #${question.id} 题`} onClose={onClose}>
    <div style={{ display: 'grid', gap: 14, minWidth: 'min(760px, 84vw)' }}>
      <div style={{ padding: 10, border: '1px solid var(--border)', borderRadius: 6, background: 'var(--surface)' }}>
        <strong style={{ fontSize: 13 }}>当前题干</strong>
        <p style={{ marginTop: 4, whiteSpace: 'pre-wrap' }}>{question.stem}</p>
      </div>

      <label className="field" data-dragging={dragging}
        onDragOver={e => { e.preventDefault(); setDragging(true) }}
        onDragLeave={() => setDragging(false)}
        onDrop={e => { e.preventDefault(); setDragging(false); acceptImageFile(e.dataTransfer.files?.[0]) }}
        style={{ padding: 14, border: `1px dashed ${dragging ? 'var(--accent)' : 'var(--control-line)'}`, borderRadius: 7, background: 'var(--surface)' }}>
        <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontWeight: 600 }}>
          <Upload size={15} /> 上传拍照草稿、拖放图片，或直接按 <code>Ctrl+V</code> 粘贴手写截图
        </span>
        <input type="file" accept=".png,.jpg,.jpeg,.webp" disabled={busy}
          onChange={e => { acceptImageFile(e.target.files?.[0]); e.target.value = '' }} />
        <small className="muted">图片仅落盘至本机隔离目录，由本地 RapidOCR 提取步骤文本；离线无 API Key 时自动降级为要点核对与可复制 Prompt。</small>
      </label>

      {shownImageUrl && <div style={{ display: 'grid', gap: 6 }}>
        <div className="quiz-actions">
          <strong style={{ fontSize: 13 }}>{file ? `待识别草稿：${file.name}` : '已保存的手写草稿图'}</strong>
          {file && <button type="button" className="btn compact" disabled={busy} onClick={() => setFile(null)}>清除待传图片</button>}
        </div>
        <img src={shownImageUrl} alt="手写草稿预览"
          style={{ maxHeight: 240, maxWidth: '100%', objectFit: 'contain', border: '1px solid var(--border)', borderRadius: 6, background: '#fff' }} />
      </div>}

      <label className="field">手写草稿步骤文本（OCR 识别后可手动修正，也可直接输入）
        <textarea rows={4} value={draftText} disabled={busy}
          onChange={e => setDraftText(e.target.value)}
          placeholder="上传或 Ctrl+V 粘贴手写图后自动填入 OCR 识别结果，也可以在此补充推导公式或结论…" />
      </label>

      <div className="quiz-actions">
        <label className="quiz-inline">满分
          <input type="number" min={1} max={100} step={1} value={maxScore} disabled={busy} style={{ width: 76 }}
            onChange={e => setMaxScore(e.target.value)} />
        </label>
        <label className="quiz-check">
          <input type="checkbox" checked={autoWrongbook} disabled={busy}
            onChange={e => setAutoWrongbook(e.target.checked)} /> 估分后直接回流错题本
        </label>
        <button type="button" className="btn primary" disabled={busy} onClick={() => void runGrading('evaluate')}>
          <Camera size={15} /> {busy ? '正在 OCR 识别与估分…' : '识别草稿并估分'}
        </button>
      </div>

      {error && <RequestError message={error} />}

      {result && <section style={{ display: 'grid', gap: 12, padding: 14, border: '1px solid var(--border)', borderRadius: 7, background: 'var(--surface)' }}>
        <div className="quiz-actions" style={{ justifyContent: 'space-between' }}>
          <div className="quiz-actions">
            <span className="study-badge" data-tone={result.used_llm ? 'accent' : 'priority'}>
              {result.used_llm ? 'BYOM AI 分步点评' : '离线 OCR 降级核对'}
            </span>
            <strong>建议得分：{result.suggested_score} / {result.max_score}</strong>
            <span className="muted">关键词覆盖率 {Math.round(result.keyword_coverage * 100)}%</span>
          </div>
          <button type="button" className="btn compact" onClick={() => void copyPrompt()}>
            <ClipboardCopy size={14} /> {copied || '复制离线 AI 批改 Prompt'}
          </button>
        </div>

        {result.fallback_reason && <p className="muted" style={{ fontSize: 13 }}>{result.fallback_reason}</p>}
        {result.summary_comment && <p><strong>总评：</strong>{result.summary_comment}</p>}

        {(result.matched_keywords.length > 0 || result.missing_keywords.length > 0) && (
          <div style={{ display: 'grid', gap: 6, fontSize: 13 }}>
            {result.matched_keywords.length > 0 && <div className="quiz-actions">
              <strong style={{ color: 'var(--success)' }}>已命中要点：</strong>
              {result.matched_keywords.map(kw => <span key={kw} className="study-badge">{kw}</span>)}
            </div>}
            {result.missing_keywords.length > 0 && <div className="quiz-actions">
              <strong style={{ color: 'var(--core)' }}>待核对/缺失关键词：</strong>
              {result.missing_keywords.map(kw => <span key={kw} className="study-badge" data-tone="priority">{kw}</span>)}
            </div>}
          </div>
        )}

        {result.step_feedback.length > 0 && (
          <div>
            <strong style={{ fontSize: 13 }}>分步核对与点评</strong>
            <ul style={{ margin: '6px 0 0', paddingInlineStart: 20, display: 'grid', gap: 4 }}>
              {result.step_feedback.map((line, i) => <li key={i}>{line}</li>)}
            </ul>
          </div>
        )}

        <details>
          <summary style={{ cursor: 'pointer', fontSize: 13 }}>查看参考答案与离线 AI 批改 Prompt</summary>
          <p style={{ marginTop: 6, whiteSpace: 'pre-wrap' }}><strong>参考答案：</strong>{result.reference_answer}</p>
          <pre style={{ marginTop: 8, padding: 10, borderRadius: 6, background: 'var(--panel)', border: '1px solid var(--border)', whiteSpace: 'pre-wrap', fontSize: 12 }}>
            {result.offline_grading_prompt}
          </pre>
        </details>

        <div style={{ display: 'grid', gap: 10, paddingTop: 10, borderTop: '1px solid var(--border)' }}>
          <strong style={{ fontSize: 14 }}>人工自评打分与 FSRS 错题回流</strong>
          <div className="quiz-actions">
            <label className="quiz-inline">人工自评得分
              <input type="number" min={0} max={result.max_score} step={0.5} value={selfScore} disabled={busy}
                style={{ width: 84 }} onChange={e => setSelfScore(e.target.value)} />
            </label>
            <div className="segmented" role="group" aria-label="草稿掌握度自评">
              {ratings.map(item => <button type="button" key={item.id} disabled={busy}
                aria-pressed={selfRating === item.id} onClick={() => setSelfRating(item.id)}>{item.label}</button>)}
            </div>
          </div>
          <div className="quiz-actions">
            <label className="quiz-check">
              <input type="checkbox" checked={saveToWrongbook} disabled={busy}
                onChange={e => setSaveToWrongbook(e.target.checked)} /> 回流错题本
            </label>
            <button type="button" className="btn primary compact" disabled={busy} onClick={() => void runGrading('record')}>
              <Check size={14} /> 保存自评并更新 FSRS 排期
            </button>
            <button type="button" className="btn compact" disabled={busy} onClick={() => void runGrading('wrongbook')}>
              <RotateCcw size={14} /> 一键回流错题本
            </button>
          </div>
        </div>

        {result.attempt_recorded && result.fsrs && (
          <div className="quiz-feedback" role="status" data-correct={!result.added_to_wrongbook}>
            <h4>{result.added_to_wrongbook ? '已记录本次草稿并回流错题本' : '已保存草稿自评并更新 FSRS 排期'}</h4>
            <div className="quiz-feedback-meta">
              {result.self_score !== null && <span>自评得分：{result.self_score} / {result.max_score}</span>}
              {result.added_to_wrongbook && <span>已收录至错题本</span>}
              {result.fsrs.due_at && <span>下次复习：{new Date(result.fsrs.due_at).toLocaleString('zh-CN', { dateStyle: 'short', timeStyle: 'short' })}</span>}
            </div>
          </div>
        )}
      </section>}
    </div>
  </Modal>
}

/** 选择答案和 FSRS 难度后一次提交，翻回在途的题卡时继续显示提交状态（可选全键盘控制）。 */
export function QuestionCard({ question, chapterTitle, submissions, recommended = false, compact = false, keyboardEnabled = false, readOnly = false }: {
  question: Question; chapterTitle?: string; submissions: ReturnType<typeof useQuizSubmissions>; recommended?: boolean; compact?: boolean; keyboardEnabled?: boolean; readOnly?: boolean
}) {
  const [selected, setSelected] = useState<string[]>([])
  const [answerText, setAnswerText] = useState('')
  const [rating, setRating] = useState<ReviewRating | ''>('')
  const [revealed, setRevealed] = useState(false)
  const [error, setError] = useState('')
  const [aiCopied, setAiCopied] = useState('')
  const [showDraftModal, setShowDraftModal] = useState(false)
  const starred = submissions.starredIds?.has(question.id) ?? question.is_starred
  const pending = submissions.submittingIds.has(question.id)
  const grade = submissions.grades[question.id]
  const result = grade?.result
  const failure = error || grade?.error
  const kind = questionKind(question)
  const blank = kind === 'blank'
  const selfRated = kind === 'short' || kind === 'calculation' || (blank && revealed)
  const multi = kind === 'multi'
  const options = kind === 'judge' ? booleanOptions : question.options
  const source = questionSource(question)
  const textInput = selfRated || blank || !options.length
  const hasAnswer = selfRated || (textInput ? Boolean(answerText.trim()) : selected.length > 0)
  const locked = pending || Boolean(result)

  /** 多选保留各项，单选和判断直接替换原答案。 */
  function select(key: string) {
    setSelected(previous => multi
      ? (previous.includes(key) ? previous.filter(item => item !== key) : [...previous, key])
      : [key])
  }

  /** 提交当前题卡（支持表单按钮和键盘 Enter 共用）。 */
  async function submitCard() {
    if (!hasAnswer || locked) return
    if (selfRated && !revealed) { setRevealed(true); return }
    if (selfRated && !rating) { setError('请对照参考答案选择本次掌握度。'); return }
    setError('')
    let answer: QuizAnswer = answerText.trim()
    if (blank) answer = answer.split(/\r?\n/).map(line => line.trim()).filter(Boolean)
    else if (kind === 'judge') answer = selected[0] === 'true'
    else if (multi) {
      answer = textInput ? answer.split(/[\s,，、]+/).filter(Boolean) : options.filter(option => selected.includes(option.key)).map(option => option.key)
      if (!answer.length) { setError('请填写至少一个选项。'); return }
    }
    else if (!textInput) answer = selected[0]
    await submissions.submit(question.id, { ...(!selfRated || answerText.trim() ? { answer } : {}), ...(rating && { rating }) })
  }

  async function submit(event: FormEvent) {
    event.preventDefault()
    await submitCard()
  }

  async function copyQuestionEnvelope() {
    setAiCopied('')
    try {
      const resp = await api<PromptEnvelopeResponse>(coursePath(question.course_slug, 'kb/prompt-envelope'), 'POST', {
        task_kind: 'explain',
        question_id: question.id,
      })
      await copyText(resp.formatted_prompt)
      setAiCopied('已复制 PromptEnvelope')
    } catch (cause) { setError(messageOf(cause)) }
  }

  const submitRef = useRef(submitCard)
  submitRef.current = submitCard

  useEffect(() => {
    if (!keyboardEnabled) return
    function onKeyDown(event: KeyboardEvent) {
      if (ignoreQuizShortcut(event)) return
      const key = event.key
      if (!locked && !textInput && options.length > 0) {
        if (/^[1-9]$/.test(key)) {
          const idx = Number(key) - 1
          if (options[idx]) { event.preventDefault(); select(options[idx].key); return }
        }
        if (/^[a-fA-F]$/.test(key)) {
          const upper = key.toUpperCase()
          const matched = kind === 'judge'
            ? (upper === 'A' || upper === 'T' ? options[0] : upper === 'B' || upper === 'F' ? options[1] : undefined)
            : options.find(o => o.key.toUpperCase() === upper)
          if (matched) { event.preventDefault(); select(matched.key); return }
        }
      }
      if (key === 'Enter' && !locked && hasAnswer) {
        event.preventDefault()
        void submitRef.current()
        return
      }
      if ((key === 'f' || key === 'F')) {
        event.preventDefault()
        void submissions.toggleStar(question.id)
        return
      }
      if ((key === 'w' || key === 'W') && !locked) {
        event.preventDefault()
        if (selfRated) {
          setRevealed(true)
          setRating(1)
          void submissions.submit(question.id, { ...(answerText.trim() ? { answer: answerText.trim() } : {}), rating: 1 })
        } else if (!textInput && options.length > 0) {
          void submissions.submit(question.id, { answer: kind === 'judge' ? false : (multi ? [options[0].key] : '__MARK_WRONG__'), rating: 1 })
        }
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [keyboardEnabled, locked, textInput, options, kind, multi, hasAnswer, selfRated, answerText, question.id, submissions])

  return <form className="quiz-card" onSubmit={submit}>
    <div className="quiz-question-meta quiz-question-badges"><span className="study-badge" data-tone="accent">{kindLabels[kind]}</span>
      {chapterTitle && <span className="study-badge">{chapterTitle}</span>}
      {source && <span className="study-badge">{source}</span>}
      {question.is_teacher_priority && <span className="study-badge" data-tone="priority">★ 老师重点</span>}
      {recommended && <span className="study-badge" data-tone="accent">本轮急救精选</span>}
      <button type="button" className="btn compact" aria-pressed={starred}
        disabled={!submissions.starredIds || submissions.starringIds.has(question.id)} onClick={() => void submissions.toggleStar(question.id)}>
        {starred ? '★ 已收藏' : '☆ 收藏'}
      </button>
      <button type="button" className="btn compact quiz-ai-copy-btn" onClick={() => void copyQuestionEnvelope()}>
        <Sparkles size={13} /> {aiCopied || '复制 PromptEnvelope'}
      </button>
      <button type="button" className="btn compact" disabled={readOnly}
        title={readOnly ? '课程已归档，请先取消归档后再使用手写草稿估分' : undefined}
        onClick={() => setShowDraftModal(true)}>
        <Camera size={13} /> 手写草稿估分
      </button>
    </div>
    {submissions.starLoadError && <RequestError message={submissions.starLoadError} retry={submissions.retryStars} />}
    {submissions.starErrors[question.id] && <RequestError message={submissions.starErrors[question.id]} />}
    <h3 className="quiz-stem">{question.stem}</h3>
    {Boolean(question.figure_urls?.length) && <QuestionFigures urls={question.figure_urls} />}
    {textInput ? <label className="field">{blank ? '我的填空答案（每空一行）' : multi ? '我的多选答案（选项间用空格分隔）' : '我的作答'}<textarea rows={compact ? 2 : 4} value={answerText} onChange={event => setAnswerText(event.target.value)} disabled={locked || revealed} placeholder={selfRated ? '可在这里写下解题步骤，或直接对照参考答案自评' : '填写答案'} required={!selfRated} /></label> :
      <fieldset className="quiz-options" disabled={locked}><legend className="quiz-sr">{multi ? '选择一个或多个选项' : '选择一个选项'}</legend>
        {options.map(option => <label key={option.key} data-selected={selected.includes(option.key)}>
          <input type={multi ? 'checkbox' : 'radio'} name={'answer-' + question.id} value={option.key} checked={selected.includes(option.key)} onChange={() => select(option.key)} />
          {kind !== 'judge' && <strong>{option.key}</strong>}<span>{option.text}</span>
        </label>)}
      </fieldset>}
    {selfRated && revealed && !result && <div className="quiz-reference"><strong>参考答案</strong><p>{formatAnswer(question.answer)}</p></div>}
    {!result && (!blank || revealed) && (!selfRated || revealed) && <fieldset className="quiz-rating" disabled={locked}>
      <legend>本次掌握度 <span className="muted">{selfRated ? '对照答案自评' : '可选'}</span></legend>
      <div className="segmented">{ratings.map(item =>
        <button type="button" key={item.id} aria-pressed={rating === item.id} onClick={() => { setRating(item.id); setError('') }}>{item.label}</button>,
      )}</div>
    </fieldset>}
    {failure && <RequestError message={failure} />}
    {!result && <button className="btn primary" type="submit" disabled={pending || !hasAnswer || (selfRated && revealed && !rating)}>
      <Check size={16} />{pending ? '提交中…' : selfRated && !revealed ? '对照参考答案' : '提交本题'}
    </button>}
    {blank && !revealed && !result && <button type="button" className="btn" disabled={pending} onClick={() => setRevealed(true)}>对照参考答案自评</button>}
    {result && <div className="quiz-feedback" role="status" data-correct={result.is_correct}>
      <h4>{result.is_correct ? <CircleCheck size={20} /> : <XCircle size={20} />}{result.is_correct ? '回答正确' : '回答有误'}</h4>
      <p><strong>参考答案</strong>　{formatAnswer(result.correct_answer)}</p>
      {result.explanation && <p><strong>解析</strong>　{result.explanation}</p>}
      <div className="quiz-feedback-meta">{result.fsrs.in_wrongbook && <span>已收录至错题本</span>}
        {result.fsrs.due_at && <span>下次复习　{new Date(result.fsrs.due_at).toLocaleString('zh-CN', { dateStyle: 'short', timeStyle: 'short' })}</span>}
      </div>
    </div>}
    {question.source_file && <details className="quiz-source"><summary>题目来源</summary><code>{question.source_file}</code></details>}
    {showDraftModal && !readOnly && <DraftGradingModal question={question} onClose={() => setShowDraftModal(false)}
      onRecorded={() => submissions.notifyChanged()} />}
  </form>
}

/** 按选定章节查询题目，支持全键盘切题/作答/标错与快捷键浮层提示。 */
function Practice({ course, tab, submissions, changeTab }: {
  course: CourseProfile; tab: QuizMode; submissions: ReturnType<typeof useQuizSubmissions>; changeTab: (tab: QuizTab) => void
}) {
  const [chapterId, setChapterId] = useState('')
  const [sourceOrigin, setSourceOrigin] = useState<QuizSourceFilter>('all')
  const [limit, setLimit] = useState(50)
  const [currentId, setCurrentId] = useState<number>()
  const [showKeyHelp, setShowKeyHelp] = useState(false)
  const params = new URLSearchParams({ mode: tab, limit: String(limit) })
  if (chapterId) params.set('chapter_id', chapterId)
  if (sourceOrigin !== 'all') params.set('source_origin', sourceOrigin)
  const { data, loading, error, retry } = useResource<Question[]>(coursePath(course.slug, '/quiz/questions?' + params.toString()))
  const list = data ?? []
  const index = Math.max(0, list.findIndex(item => item.id === currentId))
  const question = list[index]
  const names = { all: '题库练习', due: '今日待复习', wrongbook: '错题重练' }
  const empties = { all: '当前课程还没有题目', due: '当前没有到期的复习题', wrongbook: '当前错题本为空' }
  const answered = Boolean(question && submissions.grades[question.id]?.result)
  function move(id: number) {
    setCurrentId(id)
    if (answered && tab !== 'all') retry()
    if (question) submissions.clearGrade(question.id)
  }
  /** 更换筛选条件后从首题开始，并恢复默认加载数量。 */
  function resetSelection() {
    setCurrentId(undefined)
    setLimit(50)
    if (question) submissions.clearGrade(question.id)
  }

  function onNavKey(event: KeyboardEvent) {
    if (ignoreQuizShortcut(event)) return
    if (event.key === '?' || (event.key === '/' && event.shiftKey)) {
      event.preventDefault()
      setShowKeyHelp(v => !v)
      return
    }
    if (event.key === 'ArrowLeft' && index > 0 && list[index - 1]) {
      event.preventDefault()
      move(list[index - 1].id)
    } else if ((event.key === 'ArrowRight' || (event.key === 'Enter' && answered)) && list[index + 1]) {
      event.preventDefault()
      move(list[index + 1].id)
    }
  }
  const navKeyRef = useRef(onNavKey)
  useLayoutEffect(() => { navKeyRef.current = onNavKey }, [onNavKey])
  useEffect(() => {
    const handleKey = (event: KeyboardEvent) => navKeyRef.current(event)
    window.addEventListener('keydown', handleKey)
    return () => window.removeEventListener('keydown', handleKey)
  }, [])

  return <section className="panel quiz-panel">
    <div className="quiz-section-head">
      <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
        <h2>{names[tab]}</h2>
        <button type="button" className="btn compact" onClick={() => setShowKeyHelp(v => !v)} aria-expanded={showKeyHelp}>
          <Keyboard size={14} /> 快捷键
        </button>
      </div>
      <div className="quiz-practice-filters">
        <label className="quiz-inline">章节<select value={chapterId} onChange={event => { setChapterId(event.target.value); resetSelection() }}>
          <option value="">全部章节</option>{course.chapters.map(ch => <option key={ch.id} value={ch.id}>{ch.chapter_code} {ch.title}</option>)}
        </select></label>
        <label className="quiz-inline">来源筛选<select value={sourceOrigin} onChange={event => { setSourceOrigin(event.target.value as QuizSourceFilter); resetSelection() }}>
          {(Object.keys(sourceFilters) as QuizSourceFilter[]).map(source => <option key={source} value={source}>{sourceFilters[source]}</option>)}
        </select></label>
      </div>
    </div>
    {showKeyHelp && (
      <div className="quiz-hotkey-popover" role="note">
        <span><HelpCircle size={14} /> <strong>全键盘刷题提示</strong>：</span>
        <code>1-9</code> / <code>A-F</code> 选选项 · <code>Enter</code> 提交或下一题 · <code>← / →</code> 切题 · <code>W</code> 标错 · <code>F</code> 收藏 · <code>?</code> 隐藏
      </div>
    )}
    {error ? <RequestError message={error} retry={retry} /> : !data && loading ? <p role="status" className="quiz-loading">正在读取题目…</p> :
      !question ? <div className="quiz-empty"><BookOpen size={28} aria-hidden="true" /><h3>{chapterId || sourceOrigin !== 'all' ? '暂无符合筛选条件的题目' : empties[tab]}</h3>
        {chapterId || sourceOrigin !== 'all' ? <button className="btn" onClick={() => { setChapterId(''); setSourceOrigin('all'); resetSelection() }}>清除筛选</button> :
          <button className="btn" onClick={() => changeTab(tab === 'all' ? 'import' : 'all')}>{tab === 'all' ? '导入或新增题目' : '浏览全部题库'}<ArrowRight size={15} /></button>}
      </div> : <>
        <div className="quiz-navigation"><label className="quiz-inline">选择题目<select value={question.id} onChange={event => move(Number(event.target.value))}>
          {list.map((item, position) => <option key={item.id} value={item.id}>第 {position + 1} 题 · {kindLabels[questionKind(item)]}</option>)}
        </select></label><span className="muted">{index + 1} / {list.length}</span></div>
        <QuestionCard key={question.id} question={question} chapterTitle={course.chapters.find(ch => ch.id === question.chapter_id)?.title}
          submissions={submissions} keyboardEnabled readOnly={Boolean(course.is_archived)} />
        <div className="quiz-paging"><button className="btn" disabled={index === 0} onClick={() => move(list[index - 1].id)}><ArrowLeft size={15} />上一题</button>
          {index < list.length - 1 ? <button className="btn" onClick={() => move(list[index + 1].id)}>下一题<ArrowRight size={15} /></button> :
            list.length >= limit ? <button className="btn" disabled={loading} onClick={() => setLimit(value => value + 50)}>查看更多题目</button> :
            answered && tab !== 'all' ? <button className="btn" onClick={retry}>刷新复习列表</button> : <span className="muted">已到本组末题</span>}
        </div>
      </>}
  </section>
}

/** 列出本机真实题库，导入后播报新增和跳过的题量。 */
function BankBrowser({ course, onChanged }: { course: CourseProfile; onChanged: () => void }) {
  const { data, error, loading, retry } = useResource<Bank[]>('/api/quiz/chaoxing-banks')
  const [search, setSearch] = useState('')
  const [pending, setPending] = useState('')
  const [feedback, setFeedback] = useState('')
  const [failure, setFailure] = useState('')
  const banks = (data ?? []).filter(bank => (bank.course_title + ' ' + bank.bank_key).toLowerCase().includes(search.trim().toLowerCase()))
  async function importBank(bank: Bank) {
    if (pending) return
    setPending(bank.bank_key); setFeedback(''); setFailure('')
    try {
      const result = await api<ChaoxingImportResult>(coursePath(course.slug, '/quiz/import-chaoxing'), 'POST', { bank_key: bank.bank_key } satisfies ChaoxingImportRequest)
      setFeedback(bank.course_title + '：已导入 ' + result.imported + ' 题，跳过 ' + result.skipped + ' 题。')
      onChanged()
    } catch (cause) { setFailure(messageOf(cause)) }
    finally { setPending('') }
  }
  return <section className="panel quiz-panel"><div className="quiz-section-head"><h2>学习通题库</h2><span className="muted">{data ? data.length + ' 门课程' : ''}</span></div>
    <div className="quiz-panel-body"><p className="muted">从本机题库只读导入至「{course.name}」。</p>
      <label className="quiz-search"><Search size={17} /><input type="search" aria-label="搜索学习通题库" placeholder="搜索课程名称" value={search} onChange={event => setSearch(event.target.value)} /></label>
      {failure && <RequestError message={failure} />}{feedback && <p className="quiz-notice" role="status">{feedback}</p>}
      {error ? <RequestError message={error} retry={retry} /> : loading ? <p role="status">正在读取本机题库…</p> :
        banks.length ? <ul className="quiz-bank-list">{banks.map(bank => <li key={bank.bank_key}><div><strong>{bank.course_title}</strong>
          <small>{bank.section_count} 个章节 · {bank.question_count} 题</small></div>
          <button className="btn" disabled={Boolean(pending)} onClick={() => importBank(bank)} aria-label={'导入' + bank.course_title}><Download size={15} />{pending === bank.bank_key ? '导入中…' : '导入'}</button>
        </li>)}</ul> : <div className="quiz-empty"><FolderOpen size={24} /><p>{search ? '没有找到匹配的课程' : '当前只读目录中没有可导入的题库'}</p>
          <button className="btn" onClick={search ? () => setSearch('') : retry}>{search ? '清除搜索' : '重新读取'}</button></div>}
    </div></section>
}

/** 编辑可校验的自定义题卡，新增成功后同步题库统计。 */
function NewQuestion({ course, onChanged }: { course: CourseProfile; onChanged: () => void }) {
  const [kind, setKind] = useState<Kind>('single')
  const [chapter, setChapter] = useState('')
  const [stem, setStem] = useState('')
  const [optionsText, setOptionsText] = useState('')
  const [answer, setAnswer] = useState('')
  const [keys, setKeys] = useState<string[]>([])
  const [explanation, setExplanation] = useState('')
  const [failure, setFailure] = useState('')
  const [feedback, setFeedback] = useState('')
  const [pending, setPending] = useState(false)
  const choices = kind === 'single' || kind === 'multi'
  const textAnswer = !choices && kind !== 'judge'
  const options = choices ? optionsText.split(/\r?\n/).map(line => line.trim()).filter(Boolean).map((text, i) => ({ key: String.fromCharCode(65 + i), text })) : kind === 'judge' ? booleanOptions : []
  const correctKeys = options.filter(item => keys.includes(item.key)).map(item => item.key)

  async function create(event: FormEvent) {
    event.preventDefault()
    setFailure(''); setFeedback('')
    if (!stem.trim()) { setFailure('请填写题干。'); return }
    if (choices && (options.length < 2 || options.length > 26)) { setFailure('请填写 2 至 26 个选项，每行一个。'); return }
    if (textAnswer ? !answer.trim() : !correctKeys.length) { setFailure('请填写或选择参考答案。'); return }
    setPending(true)
    try {
      let reference: QuizAnswer = answer.trim()
      if (kind === 'blank') reference = reference.split(/\r?\n/).map(line => line.trim()).filter(Boolean)
      else if (kind === 'judge') reference = correctKeys[0] === 'true'
      else if (choices) reference = kind === 'multi' ? correctKeys : correctKeys[0]
      await api<Question>(coursePath(course.slug, '/quiz/questions'), 'POST', {
        chapter_id: chapter ? Number(chapter) : null, question_type: kind, stem: stem.trim(), options,
        answer: reference,
        explanation: explanation.trim(),
      } satisfies QuizQuestionCreateRequest)
      setFeedback('题卡已加入当前课程的全部题库。'); setStem(''); setOptionsText(''); setKeys([]); setAnswer(''); setExplanation('')
      onChanged()
    } catch (cause) { setFailure(messageOf(cause)) }
    finally { setPending(false) }
  }

  return <section className="panel quiz-panel"><div className="quiz-section-head"><h2>新增自定义题卡</h2><FilePlus2 size={19} /></div>
    <form className="quiz-form quiz-panel-body" onSubmit={create}><fieldset disabled={pending}>
      <div className="quiz-form-row"><label className="field">题型<select value={kind} onChange={event => { setKind(event.target.value as Kind); setKeys([]) }}>
        {(Object.keys(kindLabels) as Kind[]).map(key => <option key={key} value={key}>{kindLabels[key]}</option>)}</select></label>
        <label className="field">关联章节<select value={chapter} onChange={event => setChapter(event.target.value)}><option value="">未指定章节</option>
          {course.chapters.map(ch => <option key={ch.id} value={ch.id}>{ch.title}</option>)}</select></label></div>
      <label className="field">题干<textarea rows={3} required value={stem} onChange={event => setStem(event.target.value)} /></label>
      {choices && <label className="field">选项（每行一个）<textarea rows={3} required value={optionsText} onChange={event => setOptionsText(event.target.value)} /></label>}
      {textAnswer ? <label className="field">{kind === 'blank' ? '参考答案（每空一行）' : '参考答案'}<textarea rows={2} required value={answer} onChange={event => setAnswer(event.target.value)} /></label> :
        <fieldset className="quiz-answer-keys"><legend>正确答案</legend>{!options.length ? <span className="muted">填写选项后可选择答案</span> :
          options.map(option => <label key={option.key}><input type={kind === 'multi' ? 'checkbox' : 'radio'} name="new-question-correct" checked={keys.includes(option.key)} onChange={() =>
            setKeys(previous => kind === 'multi' ? previous.includes(option.key) ? previous.filter(key => key !== option.key) : [...previous, option.key] : [option.key])} />
            {kind === 'judge' ? option.text : option.key}</label>)}</fieldset>}
      <label className="field">解析（可选）<textarea rows={2} value={explanation} onChange={event => setExplanation(event.target.value)} /></label>
      {failure && <RequestError message={failure} />}{feedback && <p className="quiz-notice" role="status">{feedback}</p>}
      <button className="btn primary" type="submit" disabled={pending}><Plus size={16} />{pending ? '保存中…' : '保存题卡'}</button>
    </fieldset></form></section>
}

/** 解析导出中的标题、列表和正文，将文字交给 React 转义。 */
function MarkdownPreview({ content }: { content: string }) {
  const output: ReactNode[] = []
  const lines = content.split(/\r?\n/)
  let list: string[] = []
  function flush() {
    if (list.length) output.push(<ul key={'list-' + output.length}>{list.map((line, index) => <li key={index}>{line}</li>)}</ul>)
    list = []
  }
  lines.forEach((line, index) => {
    const item = /^\s*[-*]\s+(.*)/.exec(line)
    if (item) { list.push(item[1]); return }
    flush()
    const title = /^(#{1,6})\s+(.+)/.exec(line)
    if (title) output.push(title[1].length <= 2 ? <h3 key={index}>{title[2]}</h3> : <h4 key={index}>{title[2]}</h4>)
    else if (line.trim()) output.push(<p key={index}>{line}</p>)
  })
  flush()
  return <article className="quiz-md">{output}</article>
}

/** 预览最近生成的 A4 浓缩纸实际文件，支持单栏/双栏、三源命中与核心公式切换。 */
function SheetExporter({ course, mode }: { course: CourseProfile; mode: StudyMode }) {
  const [format, setFormat] = useState<CheatsheetFormat>('html')
  const [columns, setColumns] = useState<1 | 2>(2)
  const [includeWrong, setIncludeWrong] = useState(true)
  const [includeTripleHit, setIncludeTripleHit] = useState(true)
  const [includeFormulas, setIncludeFormulas] = useState(true)
  const [sheet, setSheet] = useState<ExportedSheet>()
  const [pending, setPending] = useState(false)
  const [feedback, setFeedback] = useState<{ kind: 'success' | 'error'; message: string } | null>(null)
  const iframeRef = useRef<HTMLIFrameElement>(null)
  async function generate() {
    setPending(true); setFeedback(null)
    try {
      const output = await api<ExportedSheet>(coursePath(course.slug, '/exports/cheatsheet'), 'POST', {
        mode,
        format,
        columns,
        include_wrongbook: includeWrong,
        include_triple_hit: includeTripleHit,
        include_formulas: includeFormulas,
      } satisfies CheatsheetExportRequest)
      setSheet(output); setFeedback({ kind: 'success', message: 'A4 考前浓缩纸已生成。' })
    } catch (cause) { setFeedback({ kind: 'error', message: messageOf(cause) }) }
    finally { setPending(false) }
  }
  async function copy() {
    if (!sheet) return
    setFeedback(null)
    try { await copyText(sheet.content); setFeedback({ kind: 'success', message: '已复制浓缩纸内容。' }) }
    catch (cause) { setFeedback({ kind: 'error', message: messageOf(cause) }) }
  }
  /** 直接打印当前 A4 预览，内嵌文档的脚本保持禁用。 */
  function printSheet() {
    try {
      const preview = iframeRef.current?.contentWindow
      preview?.focus()
      preview?.print()
    } catch {
      setFeedback({ kind: 'error', message: '无法打开打印面板，请重试。' })
    }
  }
  let download = ''
  if (sheet?.download_url) {
    try { const url = new URL(sheet.download_url, location.origin); if (url.origin === location.origin) download = url.href }
    catch { /* 无有效下载地址时仍可复制或打开打印版。 */ }
  }
  return <section className="panel quiz-panel"><div className="quiz-section-head"><h2>A4 考前浓缩纸</h2><span className="muted">{mode === 'sprint' ? '期末速通冲刺' : '深入伴学'}</span></div>
    <div className="quiz-panel-body quiz-export-body"><div className="quiz-export-config"><fieldset disabled={pending}><legend>导出格式</legend><div className="segmented">
      <button type="button" aria-pressed={format === 'html'} onClick={() => setFormat('html')}>A4 打印版 HTML</button>
      <button type="button" aria-pressed={format === 'markdown'} onClick={() => setFormat('markdown')}>合订版 Markdown</button>
    </div></fieldset>
    {format === 'html' && (
      <fieldset disabled={pending}><legend>版面栏数</legend><div className="segmented">
        <button type="button" aria-pressed={columns === 1} onClick={() => setColumns(1)}>紧凑单栏</button>
        <button type="button" aria-pressed={columns === 2} onClick={() => setColumns(2)}>双栏浓缩</button>
      </div></fieldset>
    )}
    <label className="quiz-check"><input type="checkbox" checked={includeTripleHit} disabled={pending} onChange={event => setIncludeTripleHit(event.target.checked)} />三源命中高频题</label>
    <label className="quiz-check"><input type="checkbox" checked={includeFormulas} disabled={pending} onChange={event => setIncludeFormulas(event.target.checked)} />核心公式与术语</label>
    <label className="quiz-check"><input type="checkbox" checked={includeWrong} disabled={pending} onChange={event => setIncludeWrong(event.target.checked)} />未掌握错题本</label>
      <button className="btn primary" onClick={generate} disabled={pending}><FileText size={16} />{pending ? '生成中…' : '生成 A4 浓缩纸'}</button></div>
      {feedback && (feedback.kind === 'error' ? <RequestError message={feedback.message} /> : <p role="status" className="quiz-notice">{feedback.message}</p>)}
      {sheet && <div className="quiz-export-result"><div className="quiz-section-head"><h3>{sheet.format === 'html' ? '打印版预览' : '合订版预览'}</h3><div className="quiz-actions">
        <button className="btn" onClick={copy}><ClipboardCopy size={15} />复制</button>{download && <a className="btn" href={download} download><Download size={15} />下载</a>}
        {sheet.format === 'html' && <button type="button" className="btn" onClick={printSheet}><Printer size={15} />打印 / 存 PDF</button>}</div></div>
        {sheet.format === 'html' ? <div className="quiz-print-preview">
          <iframe ref={iframeRef} title="A4 速记卡预览" sandbox="allow-modals allow-same-origin" srcDoc={sheet.content}
            onLoad={event => {
              // 导出 HTML 自带独立打印入口，内嵌时只保留应用工具栏的打印按钮。
              event.currentTarget.contentDocument?.querySelector('.print-action')?.remove()
            }} />
        </div> : <MarkdownPreview content={sheet.content} />}
        <div className="quiz-file"><strong>本地文件</strong><code>{sheet.file_path}</code></div>
      </div>}
    </div></section>
}

/** 展示跨越 >=2 类真实题源的 S 级三源命中簇及证据链，支持人工解除误合并。 */
function TripleHitPanel({ course }: { course: CourseProfile }) {
  const [clusters, setClusters] = useState<TripleHitCluster[]>([])
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  const load = async () => {
    setLoading(true); setError('')
    try {
      const res = await api<{ clusters: TripleHitCluster[] }>(coursePath(course.slug, 'triple-hit'))
      setClusters(res.clusters)
    } catch (cause) { setError(messageOf(cause)) }
    finally { setLoading(false) }
  }

  useEffect(() => { void load() }, [course.slug])

  async function rebuild() {
    if (busy) return
    setBusy(true); setError('')
    try {
      const res = await api<{ clusters: TripleHitCluster[] }>(coursePath(course.slug, 'triple-hit/rebuild'), 'POST')
      setClusters(res.clusters)
    } catch (cause) { setError(messageOf(cause)) }
    finally { setBusy(false) }
  }

  async function unmerge(clusterId: number, questionId: number) {
    setError('')
    try {
      await api(coursePath(course.slug, `triple-hit/clusters/${clusterId}/unmerge`), 'POST', { question_id: questionId })
      await load()
    } catch (cause) { setError(messageOf(cause)) }
  }

  return <section className="panel quiz-panel">
    <div className="quiz-section-head">
      <div>
        <h2>S 级「三源命中」高频题聚合</h2>
        <p className="muted">仅当同一考点跨越 ≥ 2 种不同真实来源（往年真题 / 老师重点 / 作业 / 课件 / 学习通）才标注 S 级；同类重复不算。</p>
      </div>
      <button type="button" className="btn primary compact" disabled={busy} onClick={() => void rebuild()}>
        <RefreshCw size={14} className={busy ? 'spin' : undefined} /> {busy ? '聚合中…' : '扫描跨源聚合'}
      </button>
    </div>
    <div className="quiz-panel-body">
      {error && <RequestError message={error} />}
      {loading ? <p className="muted">正在读取三源命中簇…</p> : clusters.length === 0 ? (
        <div className="quiz-empty">
          <Flame size={28} />
          <h3>暂无跨源重合命中</h3>
          <p className="muted">请先在各题源导入真实题目，然后点击右上角「扫描跨源聚合」。</p>
        </div>
      ) : (
        <div className="triple-hit-list">
          {clusters.map(cluster => (
            <article key={cluster.id} className="triple-hit-card">
              <header className="triple-hit-head">
                <span className="study-badge" data-tone="priority">{cluster.tier} 级三源命中 · {cluster.source_count} 类来源</span>
                <div className="triple-hit-sources">
                  {cluster.source_labels.map((label, idx) => <span key={idx} className="study-badge">{label}</span>)}
                </div>
              </header>
              <h3>{cluster.canonical_stem}</h3>
              <ul className="triple-hit-members">
                {cluster.members.map(m => (
                  <li key={m.question_id}>
                    <div className="triple-hit-member-info">
                      <span className="radar-tag">{m.source_label}</span>
                      <span className="muted">匹配度 {m.similarity_score.toFixed(0)}%</span>
                      <span>{m.stem}</span>
                    </div>
                    <button type="button" className="btn compact" onClick={() => void unmerge(cluster.id, m.question_id)}>
                      <Unlink2 size={13} /> 解除误合并
                    </button>
                  </li>
                ))}
              </ul>
            </article>
          ))}
        </div>
      )}
    </div>
  </section>
}

/** 仅消费真实题源的定时模考台：倒计时交卷、客观自动判分、主观自评与一键并入 FSRS。 */
function MockExamPanel({ course, onChanged }: { course: CourseProfile; onChanged: () => void }) {
  const [sessions, setSessions] = useState<MockExamSession[]>([])
  const [active, setActive] = useState<MockExamSession | null>(null)
  const [count, setCount] = useState(10)
  const [minutes, setMinutes] = useState(45)
  const [answers, setAnswers] = useState<Record<string, unknown>>({})
  const [selfScores, setSelfScores] = useState<Record<string, number>>({})
  const [enqueueFsrs, setEnqueueFsrs] = useState(true)
  const [secondsLeft, setSecondsLeft] = useState(0)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  const loadList = async () => {
    try {
      const res = await api<{ sessions: MockExamSession[] }>(coursePath(course.slug, 'mock-exams'))
      setSessions(res.sessions)
    } catch (cause) { setError(messageOf(cause)) }
  }

  useEffect(() => { void loadList() }, [course.slug])

  useEffect(() => {
    if (!active || active.status !== 'in_progress') return
    const timer = window.setInterval(() => {
      setSecondsLeft(prev => (prev > 0 ? prev - 1 : 0))
    }, 1000)
    return () => window.clearInterval(timer)
  }, [active?.id, active?.status])

  async function startExam(e: FormEvent) {
    e.preventDefault()
    if (busy) return
    setBusy(true); setError('')
    try {
      const res = await api<MockExamSession>(coursePath(course.slug, 'mock-exams'), 'POST', {
        question_count: count,
        duration_minutes: minutes,
      })
      setActive(res)
      setAnswers({})
      setSelfScores({})
      setSecondsLeft(res.duration_minutes * 60)
      await loadList()
    } catch (cause) { setError(messageOf(cause)) }
    finally { setBusy(false) }
  }

  async function openSession(id: number) {
    setError('')
    try {
      const res = await api<MockExamSession>(coursePath(course.slug, `mock-exams/${id}`))
      setActive(res)
      setAnswers(res.answers || {})
      setSelfScores(res.self_scores || {})
      setSecondsLeft(res.duration_minutes * 60)
    } catch (cause) { setError(messageOf(cause)) }
  }

  async function submitExam() {
    if (!active || busy) return
    setBusy(true); setError('')
    try {
      const res = await api<MockExamSession>(coursePath(course.slug, `mock-exams/${active.id}/submit`), 'POST', {
        answers,
        self_scores: selfScores,
        enqueue_wrong_to_fsrs: enqueueFsrs,
      })
      setActive(res)
      await loadList()
      onChanged()
    } catch (cause) { setError(messageOf(cause)) }
    finally { setBusy(false) }
  }

  const mm = String(Math.floor(secondsLeft / 60)).padStart(2, '0')
  const ss = String(secondsLeft % 60).padStart(2, '0')

  return <section className="panel quiz-panel">
    <div className="quiz-section-head">
      <div>
        <h2>真题定时模考</h2>
        <p className="muted">严格按权重仅从真实题源（往年卷 / 老师重点 / 作业 / 学习通）抽卷，绝不编造题目。</p>
      </div>
      {active && (
        <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
          <span className="study-badge" data-tone={secondsLeft <= 180 ? 'priority' : 'accent'}>
            <Clock size={13} /> {active.status === 'submitted' ? '已交卷' : `${mm}:${ss}`}
          </span>
          <button type="button" className="btn compact" onClick={() => setActive(null)}>返回列表</button>
        </div>
      )}
    </div>
    <div className="quiz-panel-body">
      {error && <RequestError message={error} />}
      {!active ? (
        <>
          <form className="mock-create-form" onSubmit={startExam}>
            <label className="quiz-inline">抽卷题数
              <input type="number" min={1} max={100} value={count} onChange={e => setCount(Number(e.target.value) || 10)} />
            </label>
            <label className="quiz-inline">限时（分钟）
              <input type="number" min={5} max={240} value={minutes} onChange={e => setMinutes(Number(e.target.value) || 45)} />
            </label>
            <button type="submit" className="btn primary" disabled={busy}>{busy ? '抽卷中…' : '开始真题模考'}</button>
          </form>
          {sessions.length > 0 && (
            <ul className="mock-history-list">
              {sessions.map(s => (
                <li key={s.id}>
                  <div>
                    <strong>{s.title}</strong>
                    <small className="muted">{s.question_count} 题 · {s.duration_minutes} 分钟 · {s.status === 'submitted' ? `总分 ${s.total_score}` : '进行中'}</small>
                  </div>
                  <button type="button" className="btn compact" onClick={() => void openSession(s.id)}>
                    {s.status === 'submitted' ? '查看成绩单' : '继续作答'}
                  </button>
                </li>
              ))}
            </ul>
          )}
        </>
      ) : (
        <div className="mock-session-body">
          {active.status === 'submitted' && (
            <div className="quiz-feedback" data-correct="true" role="status">
              <h4>模考成绩：总分 {active.total_score} 分（客观题 {active.objective_score} 分）</h4>
              <p>错题共 {active.wrong_question_ids?.length ?? 0} 题{active.synced_to_fsrs ? '，已自动并入 FSRS 复习池。' : '。'}</p>
            </div>
          )}
          <div className="mock-questions-list">
            {active.questions.map((q, idx) => {
              const qk = String(q.id)
              const qKind = questionKind(q)
              const isObj = qKind === 'single' || qKind === 'multi' || qKind === 'judge'
              const res = active.results?.find(r => r.question_id === q.id)
              return <article key={q.id} className="mock-q-item">
                <header>
                  <span className="study-badge" data-tone="accent">第 {idx + 1} 题 · {kindLabels[qKind]}</span>
                  <span className="study-badge">{q.source_kind}</span>
                </header>
                <p className="quiz-stem">{q.stem}</p>
                {isObj && (qKind === 'judge' ? booleanOptions : q.options).length > 0 ? (
                  <div className="mock-options">
                    {(qKind === 'judge' ? booleanOptions : q.options).map(opt => {
                      const val = answers[qk]
                      const checked = qKind === 'multi'
                        ? Array.isArray(val) && val.includes(opt.key)
                        : qKind === 'judge' ? String(val) === opt.key : val === opt.key
                      return <label key={opt.key} className="mock-opt-label">
                        <input type={qKind === 'multi' ? 'checkbox' : 'radio'} disabled={active.status === 'submitted'}
                          name={`mock-${q.id}`} checked={checked} onChange={() => {
                            if (qKind === 'multi') {
                              const prev = Array.isArray(val) ? val : []
                              setAnswers(a => ({ ...a, [qk]: prev.includes(opt.key) ? prev.filter(x => x !== opt.key) : [...prev, opt.key] }))
                            } else if (qKind === 'judge') {
                              setAnswers(a => ({ ...a, [qk]: opt.key === 'true' }))
                            } else {
                              setAnswers(a => ({ ...a, [qk]: opt.key }))
                            }
                          }} />
                        <span>{qKind === 'judge' ? opt.text : `${opt.key}. ${opt.text}`}</span>
                      </label>
                    })}
                  </div>
                ) : (
                  <div className="mock-subj-box">
                    <textarea rows={2} disabled={active.status === 'submitted'} value={String(answers[qk] ?? '')}
                      onChange={e => setAnswers(a => ({ ...a, [qk]: e.target.value }))} placeholder="输入解答或关键步骤…" />
                    {!isObj && active.status !== 'submitted' && (
                      <div className="mock-self-rate">
                        <span>主观题自评：</span>
                        {ratings.map(r => (
                          <button key={r.id} type="button" className={selfScores[qk] === r.id ? 'btn primary compact' : 'btn compact'}
                            onClick={() => setSelfScores(s => ({ ...s, [qk]: r.id }))}>{r.label}</button>
                        ))}
                      </div>
                    )}
                  </div>
                )}
                {res && (
                  <div className="quiz-feedback" data-correct={res.is_correct}>
                    <p><strong>{res.is_correct ? '正确 / 通过' : '错题（已标重点复习）'}</strong> · 参考答案：{formatAnswer(res.correct_answer)}</p>
                    {res.explanation && <p>{res.explanation}</p>}
                  </div>
                )}
              </article>
            })}
          </div>
          {active.status === 'in_progress' && (
            <div className="mock-submit-bar">
              <label className="quiz-check">
                <input type="checkbox" checked={enqueueFsrs} onChange={e => setEnqueueFsrs(e.target.checked)} />
                交卷后自动将错题并入 FSRS 复习池
              </label>
              <button type="button" className="btn primary" disabled={busy} onClick={() => void submitExam()}>
                {busy ? '判分中…' : '立即交卷并评分'}
              </button>
            </div>
          )}
        </div>
      )}
    </div>
  </section>
}

/** 题库和速通共用筛题界面，只把用户勾选的已学方法交给服务端匹配原题。 */
export function MethodFilterPanel({ course, submissions, initialMinutes }: {
  course: CourseProfile; submissions: ReturnType<typeof useQuizSubmissions>; initialMinutes?: number
}) {
  const prefix = useId()
  const { data, loading, error, retry } = useResource<QuizMethodTagsResponse>(coursePath(course.slug, 'quiz/method-tags'))
  const [selected, setSelected] = useState<string[]>([])
  const [minutes, setMinutes] = useState(initialMinutes?.toString() ?? '')
  const [result, setResult] = useState<QuizReverseFilterResponse>()
  const [searchError, setSearchError] = useState('')
  const { pending, run } = usePendingKeys<'filter'>()
  const busy = pending.has('filter')
  const rushCard = result?.rush_mode ? result.quick_drill_card : null

  /** 将空预算传为不限时，其余按接口约束提交整数分钟。 */
  function filter(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!selected.length) return
    const payload: QuizReverseFilterRequest = { mastered_tags: selected, remaining_minutes: minutes ? Number(minutes) : null }
    return run('filter', async () => {
      setSearchError('')
      setResult(undefined)
      try {
        setResult(await api<QuizReverseFilterResponse>(coursePath(course.slug, 'quiz/reverse-filter'), 'POST', payload))
      } catch (cause) { setSearchError(messageOf(cause)) }
    })
  }

  /** 题号跳转同时移动键盘焦点，保留工作台自身的路由锚点。 */
  function goToQuestion(id: number) {
    const target = document.getElementById(`${prefix}-question-${id}`)
    target?.focus({ preventScroll: true })
    target?.scrollIntoView({ block: 'start' })
  }

  return <section className="panel quiz-panel" aria-labelledby={`${prefix}-heading`}>
    <header className="quiz-section-head"><h2 id={`${prefix}-heading`}>按已学方法反向筛题</h2></header>
    <div className="quiz-panel-body">
      {loading && <p role="status" className="muted">正在读取本课方法…</p>}
      {error && <RequestError message={error} retry={retry} />}
      {data?.tags.length === 0 && <p className="muted">本课暂无可用方法标签。</p>}
      {!!data?.tags.length && <form className="quiz-method-form" onSubmit={filter}>
        <fieldset disabled={busy}>
          <legend>勾选已学方法（{selected.length}/50）</legend>
          <div className="quiz-method-chips">{data.tags.map(tag => {
            const checked = selected.includes(tag.tag)
            return <label key={tag.tag} data-checked={checked}>
              <input type="checkbox" checked={checked} disabled={!checked && selected.length >= 50}
                onChange={event => {
                  const next = event.target.checked
                  setSelected(current => next ? [...current, tag.tag] : current.filter(value => value !== tag.tag))
                }} />
              <span><strong>{tag.tag}</strong><small>{tag.chapter_title || '未关联章节'} · 命中 {tag.question_count} 题</small></span>
            </label>
          })}</div>
        </fieldset>
        <div className="quiz-actions">
          <label className="field">考前剩余分钟数
            <input type="number" min={1} max={1440} step={1} value={minutes} placeholder="不限时" disabled={busy}
              onChange={event => setMinutes(event.target.value)} />
          </label>
          <div className="quiz-actions" role="group" aria-label="剩余时间快捷选项">
            {([['20', '20 分钟（极速止损）'], ['45', '45 分钟'], ['', '不限时']] as const).map(([value, label]) =>
              <button type="button" key={label} className={`btn compact${minutes === value ? ' primary' : ''}`}
                aria-pressed={minutes === value} disabled={busy} onClick={() => setMinutes(value)}>{label}</button>)}
          </div>
        </div>
        <button type="submit" className="btn primary" disabled={busy || !selected.length}>
          <Search size={16} />{busy ? '正在筛题…' : '筛选真实巩固题'}
        </button>
      </form>}
      {searchError && <RequestError message={searchError} />}
      {rushCard && <section className="quiz-rush-card" aria-label="纯拿分做题口令卡">
        <h3>纯拿分做题口令卡</h3>
        <p>{rushCard.skip_video_notice}</p>
        {rushCard.cues.length ? <ul>{rushCard.cues.map(item => <li key={item.tag}>
          <strong>{item.tag}</strong><p>{item.cue}</p>
          <div className="quiz-actions">{item.question_ids.map(id =>
            <button type="button" className="btn compact" key={id} onClick={() => goToQuestion(id)}>第 #{id} 题</button>)}</div>
        </li>)}</ul> : <p className="muted">本次暂无匹配口令。</p>}
      </section>}
      {result && <>
        <div className="quiz-method-counts">
          <p role="status"><strong>命中 {result.matched_count} 道原题</strong> · 排除 {result.excluded_count} 道（含需其他方法的综合题）
            {result.matched_count > result.matched_questions.length && ` · 当前展示前 ${result.matched_questions.length} 道`}</p>
          {!!result.excluded_reasons.length && <p className="muted">排除原因 · {result.excluded_reasons.join('、')}</p>}
        </div>
        {result.matched_questions.length === 0 && <p className="muted">当前所选方法暂无匹配的真实巩固题。</p>}
        {result.matched_questions.map(({ question, matched_methods, source_badge, one_liner_cue }) =>
          <article className="quiz-method-result" key={question.id} id={`${prefix}-question-${question.id}`} tabIndex={-1}>
            <header className="quiz-method-result-head">
              <div className="quiz-actions"><strong>第 #{question.id} 题</strong><span className="study-badge" data-tone="accent">{source_badge}</span>
                {matched_methods.map(method => <span className="study-badge" key={method}>{method}</span>)}</div>
              <p><strong>解法口令</strong>　{one_liner_cue}</p>
            </header>
            <QuestionCard question={question} submissions={submissions} compact readOnly={Boolean(course.is_archived)}
              chapterTitle={course.chapters.find(chapter => chapter.id === question.chapter_id)?.title} />
          </article>)}
      </>}
    </div>
  </section>
}

/** 切换课程时清空作答草稿，切换全局模式时按当前模式重新配置导出。 */
function QuizWorkspace({ course, mode }: WorkspaceProps) {
  const [tab, setTab] = useState<QuizTab>('all')
  const [revision, setRevision] = useState(0)
  const refreshSummary = () => setRevision(value => value + 1)
  const submissions = useQuizSubmissions(course.slug, refreshSummary)
  function changeTab(next: QuizTab) {
    if (next === tab) return
    submissions.clearGrades()
    setTab(next)
  }
  return <div className="quiz-workspace"><header className="view-header"><div><h1>题库自测</h1><p>练习真实题目，追踪 S 级三源命中，定时模考并按 FSRS 排期复习。</p></div></header>
    <QuizMetrics slug={course.slug} revision={revision} />
    <div className="segmented quiz-main-tabs" role="group" aria-label="题库视图">{tabs.map(item =>
      <button key={item.id} aria-pressed={tab === item.id} onClick={() => changeTab(item.id)}>{item.label}</button>)}</div>
    {tab === 'method-filter' ? <MethodFilterPanel course={course} submissions={submissions} /> :
      tab === 'triple-hit' ? <TripleHitPanel course={course} /> :
      tab === 'mock-exam' ? <MockExamPanel course={course} onChanged={refreshSummary} /> :
      tab === 'import' ? <div className="quiz-import-grid"><BankBrowser course={course} onChanged={refreshSummary} /><NewQuestion course={course} onChanged={refreshSummary} /></div> :
      tab === 'export' ? <SheetExporter key={mode} course={course} mode={mode} /> :
      <Practice key={tab} course={course} tab={tab} submissions={submissions} changeTab={changeTab} />}
  </div>
}

/** 题库、错题、间隔复习和速记卡共享当前课程。 */
export default function QuizWorkbenchView(props: WorkspaceProps) {
  return <QuizWorkspace key={props.course.slug} {...props} />
}
