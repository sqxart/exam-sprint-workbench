import { useEffect, useState, type ClipboardEvent, type FormEvent } from 'react'
import { ArrowRight, ChevronDown, ClipboardList, FileText, ImagePlus, NotebookPen, ScanLine, X } from 'lucide-react'
import { api, apiForm, coursePath } from '../api'
import AssignmentPacketBox from '../components/AssignmentPacketBox'
import { ImagePreviewButton } from '../components/PdfPreviewModal'
import { usePendingKeys } from '../usePendingKeys'
import type {
  ChapterHomeworkWeight, ChapterNode, HomeworkCommitRequest, HomeworkDraftQuestion, HomeworkOcrImageResponse,
  HomeworkPreviewResponse, HomeworkQuestionUpdateRequest, HomeworkQuickCaptureRequest, HomeworkSetDetail,
  HomeworkSetSummary, HomeworkSourceMode, HomeworkTextParseRequest, QuestionType, QuizAnswer, QuizQuestionItem,
  ViewId, WorkspaceProps,
} from '../types'

type Props = WorkspaceProps & { onNavigate: (view: ViewId) => void }
type ImportTab = Exclude<HomeworkSourceMode, 'chaoxing'>
type Task = (action: () => Promise<void>) => Promise<void>
type QuestionFields = Pick<HomeworkDraftQuestion, 'question_type' | 'chapter_id' | 'stem' | 'options' | 'answer' | 'explanation' | 'is_teacher_priority'>

const sourceLabels: Record<HomeworkSourceMode, string> = {
  photo_scan: '拍照 / 扫描', doc_upload: '电子文档', text_paste: '文本粘贴', quick_capture: '老师例题速录', chaoxing: '学习通',
}
const tabs = [
  { id: 'photo_scan', icon: ScanLine }, { id: 'doc_upload', icon: FileText },
  { id: 'text_paste', icon: ClipboardList }, { id: 'quick_capture', icon: NotebookPen },
] as const
const questionTypes: Record<QuestionType, string> = {
  single: '单选题', multi: '多选题', judge: '判断题', blank: '填空题', short: '简答题', calculation: '计算题', calc: '计算题',
}
const emptyQuestion: QuestionFields = {
  question_type: 'short', chapter_id: null, stem: '', options: [], answer: '', explanation: '', is_teacher_priority: true,
}

/** 将文本框中的答案转换为题库支持的结构，保留判断题和多选题的语义。 */
function parseAnswer(text: string, type: QuestionType): QuizAnswer {
  const value = text.trim()
  if (type === 'multi') {
    if (/^[a-z]{2,}$/i.test(value)) return value.toUpperCase().split('')
    return value.split(/[\s,，、]+/).filter(Boolean)
  }
  if (type === 'judge') {
    if (['对', '正确', '√', 'true'].includes(value.toLowerCase())) return true
    if (['错', '错误', '×', 'false'].includes(value.toLowerCase())) return false
  }
  return value
}

/** 将保存的结构化答案转成可编辑、可阅读的文本。 */
function answerText(answer: QuizAnswer) {
  return Array.isArray(answer) ? answer.join('、') : typeof answer === 'boolean' ? (answer ? '正确' : '错误') : answer
}

/** 展示题面或清洗页缩略图，点击可在应用内查看原图。 */
function Figures({ urls, label }: { urls: string[]; label: string }) {
  if (!urls.length) return null
  return <div className="homework-images">{urls.map((url, index) => <ImagePreviewButton url={url} key={url + ':' + index} title={`${label} ${index + 1}`}>
    <img src={url} alt={label + ' ' + (index + 1)} loading="lazy" />
  </ImagePreviewButton>)}</div>
}

/** 统一展示可归属的课程章节，空值表示未归章。 */
function ChapterOptions({ chapters }: { chapters: ChapterNode[] }) {
  return <><option value="">未归章</option>{chapters.map(chapter =>
    <option key={chapter.id} value={chapter.id}>{chapter.chapter_code} {chapter.title}</option>)}</>
}

/** 速录与审稿共享题面表单，提交时再规范化参考答案。 */
function QuestionEditor({ question, chapters, change, quick = false }: {
  question: QuestionFields; chapters: ChapterNode[]; change: (fields: Partial<QuestionFields>) => void; quick?: boolean
}) {
  const choice = question.question_type === 'single' || question.question_type === 'multi'
  return <div className="homework-form-grid">
    <label className="field">题型<select value={question.question_type} onChange={event => {
      const type = event.target.value as QuestionType
      const options = quick && !question.options.length && (type === 'single' || type === 'multi')
        ? ['A', 'B', 'C', 'D'].map(key => ({ key, text: '' })) : question.options
      change({ question_type: type, options })
    }}>
      {Object.entries(questionTypes).filter(([type]) => type !== 'calc' || question.question_type === 'calc')
        .map(([type, label]) => <option key={type} value={type}>{label}</option>)}
    </select></label>
    <label className="field">所属章节<select value={question.chapter_id ?? ''} onChange={event => change({ chapter_id: Number(event.target.value) || null })}>
      <ChapterOptions chapters={chapters} />
    </select></label>
    <label className="homework-check homework-priority homework-wide"><input type="checkbox" checked={question.is_teacher_priority}
      onChange={event => change({ is_teacher_priority: event.target.checked })} />{quick ? '★ 老师强调 / 原题高频' : '★ 老师重点'}</label>
    <label className="field homework-wide">题干<textarea rows={3} value={question.stem} onChange={event => change({ stem: event.target.value })} /></label>
    {choice && (quick || question.options.length > 0) && <div className="homework-options homework-wide">
      {question.options.map((option, index) => <label className="field" key={index}>选项 {option.key}
        <input value={option.text} onChange={event => change({ options: question.options.map((item, i) =>
          i === index ? { ...item, text: event.target.value } : item) })} />
      </label>)}
      {quick && <button type="button" className="btn compact" disabled={question.options.length >= 26}
        onClick={() => change({ options: [...question.options, { key: String.fromCharCode(65 + question.options.length), text: '' }] })}>添加选项</button>}
    </div>}
    <label className="field">参考答案<textarea rows={2} value={answerText(question.answer)}
      onChange={event => change({ answer: event.target.value })} /></label>
    <label className="field">解析<textarea rows={2} value={question.explanation}
      onChange={event => change({ explanation: event.target.value })} /></label>
  </div>
}

/** 收集题面和可选答案，先返回可校订的预览。 */
function ImportForm({ tab, busy, onPreview, onNavigate }: {
  tab: Exclude<ImportTab, 'quick_capture'>; busy: boolean
  onPreview: (action: (base: string) => Promise<HomeworkPreviewResponse>) => void; onNavigate: Props['onNavigate']
}) {
  const photo = tab === 'photo_scan'
  const paste = tab === 'text_paste'
  const accept = photo ? 'image/*,.pdf' : '.pdf,.docx,.md,.txt'
  /** 按渠道填入后端对应的文本或 multipart 字段。 */
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = new FormData(event.currentTarget)
    if (paste) {
      const request: HomeworkTextParseRequest = {
        title: String(form.get('title')).trim(), raw_text: String(form.get('raw_text')).trim(),
        answer_text: String(form.get('answer_text')).trim(), default_teacher_priority: form.has('teacher_priority'),
      }
      onPreview(base => api(base + '/import/text-parse', 'POST', request))
      return
    }
    const answerKey = photo ? 'answer_files' : 'answer_file'
    if (!(form.get(answerKey) as File | null)?.name) form.delete(answerKey)
    form.set('auto_commit', 'false')
    if (photo) {
      form.set('remove_red', String(form.has('remove_red')))
      form.set('remove_blue', String(form.has('remove_blue')))
    }
    onPreview(base => apiForm(base + (photo ? '/import/photo' : '/import/doc'), form))
  }
  return <form onSubmit={submit}>
    <fieldset className="homework-form-grid" disabled={busy}>
      <label className="field">批次名称<input name="title" placeholder="例如 第三章课后作业" maxLength={200} /></label>
      {paste ? <>
        <button type="button" className="btn homework-link" onClick={() => onNavigate('quiz')}>已有学习通题库？去题库自测导入 bank.json <ArrowRight size={16} /></button>
        <label className="field homework-wide">作业文本<textarea name="raw_text" rows={5} required /></label>
        <label className="field homework-wide">参考答案文本（可选）<textarea name="answer_text" rows={3} /></label>
        <label className="homework-check homework-wide"><input name="teacher_priority" type="checkbox" />默认标为老师重点</label>
      </> : <>
        <label className="field">{photo ? '作业页照片 / 扫描 PDF' : '作业文档'}
          <input type="file" required name={photo ? 'files' : 'file'} accept={accept} multiple={photo} /></label>
        <label className="field">{photo ? '参考答案页照片 / PDF（可选）' : '配对参考答案文档（可选）'}
          <input type="file" name={photo ? 'answer_files' : 'answer_file'} accept={accept} multiple={photo} /></label>
        {photo && <div className="homework-actions">
          <label className="homework-check"><input name="remove_red" type="checkbox" defaultChecked />去红笔迹</label>
          <label className="homework-check"><input name="remove_blue" type="checkbox" />去蓝笔迹</label>
        </div>}
      </>}
      <div className="homework-actions homework-wide"><button className="btn primary">
        {busy ? '正在处理…' : photo ? '清洗净化并自动切题' : paste ? '智能切题预览' : '解析文档与提取插图'}
      </button></div>
    </fieldset>
  </form>
}

/** 在表单内接收剪贴板图片，逐图识别并允许保留纯图题面。 */
function QuickCapture({ chapters, sets, base, busy, run, onSaved }: {
  chapters: ChapterNode[]; sets: HomeworkSetSummary[]; base: string; busy: boolean
  run: Task; onSaved: (id: number) => void
}) {
  const [question, setQuestion] = useState<QuestionFields>(emptyQuestion)
  const [pictures, setPictures] = useState<HomeworkOcrImageResponse[]>([])
  const [setId, setSetId] = useState('')
  const [title, setTitle] = useState('')
  /** 按剪贴板或选取顺序追加图片，等待识别期间保留已有内容。 */
  function upload(files: File[]) {
    if (!files.length || busy) return
    void run(async () => {
      for (const file of files) {
        const form = new FormData()
        form.append('file', file)
        const image = await apiForm<HomeworkOcrImageResponse>(base + '/ocr-image', form)
        setPictures(current => [...current, image])
      }
    })
  }
  /** 图片粘贴交给 OCR，普通文字照常进入有焦点的输入框。 */
  function paste(event: ClipboardEvent<HTMLFormElement>) {
    const files = Array.from(event.clipboardData.items).filter(item => item.kind === 'file' && item.type.startsWith('image/'))
      .map(item => item.getAsFile()).filter((file): file is File => file !== null)
    if (!files.length) return
    event.preventDefault()
    upload(files)
  }
  /** 所选批次可为空，此时服务端按输入名称查找或创建速录批次。 */
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    void run(async () => {
      const request: HomeworkQuickCaptureRequest = {
        ...question, homework_set_id: Number(setId) || null, set_title: title.trim(), stem: question.stem.trim(),
        options: question.question_type === 'single' || question.question_type === 'multi'
          ? question.options.filter(option => option.text.trim()) : [],
        answer: answerText(question.answer).trim() ? parseAnswer(answerText(question.answer), question.question_type) : '待补充参考答案',
        figure_urls: pictures.map(image => image.image_url),
      }
      const result = await api<QuizQuestionItem>(base + '/quick-capture', 'POST', request)
      setQuestion(emptyQuestion)
      setPictures([])
      if (result.homework_set_id !== null) onSaved(result.homework_set_id)
    })
  }
  return <form className="homework-stack" onSubmit={submit} onPaste={paste}>
    <fieldset className="homework-stack" disabled={busy}>
      <div className="homework-screenshot" tabIndex={0} aria-label="粘贴截图区域">
        <label className="field"><span><ImagePlus size={16} /> 上传 / 选择截图</span>
          <input type="file" accept="image/png,image/jpeg,image/webp" multiple onChange={event => {
            upload(Array.from(event.target.files ?? []))
            event.target.value = ''
          }} />
        </label>
        <p className="muted">也可在表单内按 Ctrl+V 粘贴截图。可连续添加多张，支持纯图片题干。</p>
      </div>
      {pictures.length > 0 && <div className="homework-images">{pictures.map((image, index) => <article className="homework-image-card" key={index}>
        <Figures urls={[image.image_url]} label={`题面截图 ${index + 1}`} />
        {image.ocr_text ? <>
          <p className="homework-ocr-text">{image.ocr_text}</p>
          <button type="button" className="btn compact" onClick={() => setQuestion(current => ({
            ...current, stem: [current.stem.trim(), image.ocr_text].filter(Boolean).join('\n'),
          }))}>一键填入题干</button>
        </> : <p className="muted">没有识别到文字，可直接使用截图。</p>}
        <button type="button" className="btn compact" aria-label={`移除截图 ${index + 1}`}
          onClick={() => setPictures(items => items.filter((_, i) => i !== index))}><X size={14} />移除</button>
      </article>)}</div>}
      <div className="homework-form-grid">
        <label className="field">目标作业批次<select value={setId} onChange={event => setSetId(event.target.value)}>
          <option value="">使用新批次名称</option>{sets.map(set => <option key={set.id} value={set.id}>{set.title}</option>)}
        </select></label>
        {!setId && <label className="field">批次名称<input value={title} onChange={event => setTitle(event.target.value)}
          placeholder="老师自编题与板书例题" maxLength={200} /></label>}
      </div>
      <QuestionEditor question={question} chapters={chapters} change={change => setQuestion(current => ({ ...current, ...change }))} quick />
      <div><button className="btn primary" disabled={!question.stem.trim() && !pictures.length}>{busy ? '正在处理…' : '秒级入库'}</button></div>
    </fieldset>
  </form>
}

/** 确认切题结果前校订题面、归章和重点标记。 */
function DraftReview({ preview, chapters, busy, onCommit, onClose }: {
  preview: HomeworkPreviewResponse; chapters: ChapterNode[]; busy: boolean
  onCommit: (request: HomeworkCommitRequest) => void; onClose: () => void
}) {
  const [title, setTitle] = useState(preview.suggested_title)
  const [questions, setQuestions] = useState(() => preview.questions.map((question, key) => ({ ...question, key })))
  return <form className="panel homework-panel" onSubmit={event => {
    event.preventDefault()
    if (!title.trim() || !questions.length) return
    onCommit({ title: title.trim(), source_mode: preview.source_mode, questions: questions.map(({ key, ...question }) => ({
      ...question, stem: question.stem.trim() || '请查看题目配图',
      answer: question.answer === preview.questions[key].answer && question.question_type === preview.questions[key].question_type
        ? question.answer : parseAnswer(answerText(question.answer), question.question_type),
    })) })
  }}>
    <fieldset className="homework-stack" disabled={busy}>
      <div className="homework-section-head"><h2>切题草稿审核 · {questions.length} 题</h2>
        <button type="button" className="btn" onClick={onClose}>关闭预览</button></div>
      {preview.warnings.length > 0 && <ul className="error homework-warnings">{preview.warnings.map((warning, index) => <li key={index}>{warning}</li>)}</ul>}
      <div className="homework-images">{preview.page_previews.map((page, index) => {
        const url = page.cleaned_image_url
        return typeof url === 'string' && url ? <figure className="homework-image-card" key={index}>
          <Figures urls={[url]} label={`清洗后第 ${page.page_num ?? index + 1} 页`} />
          <figcaption>清洗后第 {String(page.page_num ?? index + 1)} 页</figcaption>
        </figure> : null
      })}</div>
      <label className="field">批次名称<input required value={title} onChange={event => setTitle(event.target.value)} maxLength={200} /></label>
      {questions.map(question => <article className="homework-question homework-stack" key={question.key}>
        <div className="homework-section-head"><h3>第 {question.question_no || question.key + 1} 题</h3>
          <button type="button" className="btn compact" onClick={() => setQuestions(items => items.filter(item => item.key !== question.key))}>删除草稿题</button>
        </div>
        <QuestionEditor question={question} chapters={chapters} change={change => setQuestions(items => items.map(item =>
          item.key === question.key ? {
            ...item, ...change,
            chapter_label: change.chapter_id === undefined ? item.chapter_label : chapters.find(chapter => chapter.id === change.chapter_id)?.title ?? '',
          } : item))} />
        <Figures urls={question.figure_urls} label="题目配图" />
      </article>)}
      <div><button className="btn primary" disabled={!questions.length || !title.trim() || questions.some(question => !question.stem.trim() && !question.figure_urls.length)}>
        {busy ? '正在入库…' : `确认入库（共 ${questions.length} 题）`}
      </button></div>
    </fieldset>
  </form>
}

/** 展开批次后在题卡上直接调整章节与重点标记。 */
function BatchQuestions({ detail, chapters, busy, update }: {
  detail: HomeworkSetDetail; chapters: ChapterNode[]; busy: boolean
  update: (id: number, change: HomeworkQuestionUpdateRequest) => void
}) {
  return <div className="homework-stack">
    {detail.questions.map((question, index) => <article className="homework-question homework-stack" key={question.id}>
      <h3>{index + 1}. {questionTypes[question.question_type]}</h3>
      <p className="homework-preserve">{question.stem}</p>
      {question.options.length > 0 && <ul className="homework-choice-list">{question.options.map((option, i) =>
        <li key={i}>{option.key}. {option.text}</li>)}</ul>}
      <Figures urls={question.figure_urls} label="题目配图" />
      <p className="homework-preserve"><strong>参考答案</strong> {answerText(question.answer) || '暂无'}</p>
      <div className="homework-actions">
        <label className="field">所属章节<select disabled={busy} value={question.chapter_id ?? ''}
          onChange={event => update(question.id, { chapter_id: Number(event.target.value) || null })}><ChapterOptions chapters={chapters} /></select></label>
        <label className="homework-check homework-priority"><input type="checkbox" disabled={busy} checked={question.is_teacher_priority}
          onChange={event => update(question.id, { is_teacher_priority: event.target.checked })} />★ 老师重点</label>
      </div>
    </article>)}
  </div>
}

/** 展示由作业与真题频次共同计算的章节热度。 */
function HomeworkStats({ sets, weights, onQuiz }: {
  sets: HomeworkSetSummary[] | null; weights: ChapterHomeworkWeight[] | null; onQuiz: () => void
}) {
  const metrics = [
    { label: '作业批次总数', value: sets?.length },
    { label: '作业总题数', value: sets?.reduce((sum, set) => sum + set.question_count, 0) },
    { label: '老师重点题数', value: sets?.reduce((sum, set) => sum + set.teacher_priority_count, 0) },
  ]
  return <section className="panel homework-panel homework-stack">
    <div className="homework-section-head"><h2>章节高频热度</h2>
      <button className="btn" onClick={onQuiz}>去题库刷日常作业 <ArrowRight size={16} /></button></div>
    <dl className="homework-metrics">{metrics.map(metric => <div key={metric.label}>
      <dt>{metric.label}</dt><dd>{metric.value ?? '—'}</dd>
    </div>)}</dl>
    {weights?.length ? <div className="homework-heat-grid">{weights.map(weight => <div className="homework-heat" key={weight.chapter_id}>
      <strong>{weight.chapter_code} {weight.chapter_title}</strong>
      <span>{weight.heat_label} · {weight.homework_heat}%</span>
      <progress aria-label={weight.chapter_title + '热度'} value={weight.homework_heat} max={100} />
    </div>)}</div> : weights && <p className="muted">课程暂无章节热度数据。</p>}
  </section>
}

/** 维护本课的作业草稿、归章热度和批次详情。 */
export default function HomeworkBankView({ course, onRefresh, onNavigate }: Props) {
  const base = coursePath(course.slug, '/homework')
  const [tab, setTab] = useState<ImportTab>('photo_scan')
  const [sets, setSets] = useState<HomeworkSetSummary[] | null>(null)
  const [weights, setWeights] = useState<ChapterHomeworkWeight[] | null>(null)
  const [detail, setDetail] = useState<HomeworkSetDetail | null>(null)
  const [openId, setOpenId] = useState<number | null>(null)
  const [preview, setPreview] = useState<HomeworkPreviewResponse | null>(null)
  const [previewVersion, setPreviewVersion] = useState(0)
  const [revision, setRevision] = useState(0)
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState('')
  const [detailError, setDetailError] = useState('')
  const [errors, setErrors] = useState({ import: '', batch: '' })
  const [notices, setNotices] = useState({ import: '', batch: '' })
  const tasks = usePendingKeys<'import' | 'batch'>()
  const importing = tasks.pending.has('import')
  const editing = tasks.pending.has('batch')

  useEffect(() => {
    let live = true
    setLoading(true)
    setLoadError('')
    void Promise.allSettled([
      api<HomeworkSetSummary[]>(base + '/sets').then(data => { if (live) setSets(data) }),
      api<ChapterHomeworkWeight[]>(base + '/weights').then(data => { if (live) setWeights(data) }),
    ]).then(results => {
      if (!live) return
      setLoading(false)
      const failed = results.find(result => result.status === 'rejected')
      if (failed) setLoadError(failed.reason instanceof Error ? failed.reason.message : '读取作业库失败。')
    })
    return () => { live = false }
  }, [base, revision])

  useEffect(() => {
    let live = true
    setDetailError('')
    if (openId !== null) {
      void api<HomeworkSetDetail>(`${base}/sets/${openId}`).then(data => { if (live) setDetail(data) })
        .catch(cause => { if (live) setDetailError(cause instanceof Error ? cause.message : '读取批次失败。') })
    }
    return () => { live = false }
  }, [base, openId, revision])

  /** 同一操作区避免重复提交，失败后保留当前表单。 */
  async function run(area: 'import' | 'batch', action: () => Promise<void>) {
    await tasks.run(area, async () => {
      setErrors(current => ({ ...current, [area]: '' }))
      setNotices(current => ({ ...current, [area]: '' }))
      try { await action() }
      catch (cause) { setErrors(current => ({ ...current, [area]: cause instanceof Error ? cause.message : '操作失败，请重试。' })) }
    })
  }

  /** 确认保存后展开目标批次，并同步作业热度和课程档案。 */
  function saved(id: number, message: string) {
    setOpenId(id)
    setRevision(current => current + 1)
    setNotices(current => ({ ...current, import: message }))
    void onRefresh().catch(() => { /* 课程档案的错误由外层工作区展示。 */ })
  }

  return <div className="homework-view">
    <header className="view-header"><div><h1>日常作业库</h1><p>收录平时纸质/电子/群消息作业与老师板书例题，自动归章并反哺速通与 B 站筛课</p></div></header>
    <HomeworkStats sets={sets} weights={weights} onQuiz={() => onNavigate('quiz')} />
    {loadError && <div className="error feedback-bar" role="alert"><span>{loadError}</span>
      <button className="btn compact" onClick={() => setRevision(current => current + 1)}>重试</button></div>}

    <section className="panel homework-panel homework-stack">
      <h2>导入作业与例题</h2>
      <div className="segmented homework-tabs" role="group" aria-label="建库方式">{tabs.map(({ id, icon: Icon }) =>
        <button key={id} type="button" aria-pressed={tab === id} disabled={importing} onClick={() => setTab(id)}>
          <Icon size={16} />{sourceLabels[id]}
        </button>)}</div>
      {tabs.map(({ id }) => <div key={id} hidden={tab !== id}>
        {id === 'quick_capture' ? <QuickCapture base={base} chapters={course.chapters} sets={sets ?? []} busy={importing || editing}
          run={action => run('import', action)} onSaved={id => saved(id, '例题已入库。')} /> :
          <ImportForm tab={id} busy={importing} onNavigate={onNavigate} onPreview={action => void run('import', async () => {
            setPreview(await action(base))
            setPreviewVersion(current => current + 1)
          })} />}
      </div>)}
      {errors.import && <p className="error" role="alert">{errors.import}</p>}
      {notices.import && <p className="homework-notice" role="status">{notices.import}</p>}
    </section>

    {preview && <DraftReview key={previewVersion} preview={preview} chapters={course.chapters} busy={importing}
      onClose={() => setPreview(null)} onCommit={request => void run('import', async () => {
        const result = await api<HomeworkSetDetail>(base + '/commit', 'POST', request)
        setDetail(result)
        setPreview(null)
        saved(result.id, `已将 ${result.question_count} 道题加入「${result.title}」。`)
      })} />}

    <section className="panel homework-panel homework-stack">
      <h2>已入库作业批次</h2>
      {errors.batch && <p className="error" role="alert">{errors.batch}</p>}
      {notices.batch && <p className="homework-notice" role="status">{notices.batch}</p>}
      {loading && <p className="muted" role="status">正在读取作业批次与热度…</p>}
      {sets?.length === 0 && <p className="muted">暂无作业批次。可通过上方任一方式建库。</p>}
      {sets?.map(set => <article className="homework-batch" key={set.id}>
        <div className="homework-section-head">
          <button type="button" className="homework-batch-toggle" aria-expanded={openId === set.id}
            onClick={() => { setDetail(null); setOpenId(openId === set.id ? null : set.id) }}>
            <ChevronDown size={17} /><strong>{set.title}</strong>
          </button>
          <button type="button" className="btn compact homework-delete" disabled={editing || importing}
            aria-label={`删除批次 ${set.title}`} onClick={() => {
              if (!window.confirm(`删除「${set.title}」及其中的题目和作答记录？`)) return
              void run('batch', async () => {
                await api(`${base}/sets/${set.id}`, 'DELETE')
                setSets(current => current?.filter(item => item.id !== set.id) ?? null)
                setOpenId(current => current === set.id ? null : current)
                setRevision(current => current + 1)
                setNotices(current => ({ ...current, batch: `已删除「${set.title}」。` }))
              })
            }}>删除批次</button>
        </div>
        <div className="homework-batch-meta"><span>{sourceLabels[set.source_mode]}</span><span>{set.question_count} 题</span>
          <span>老师重点 {set.teacher_priority_count} 题</span><time>{set.created_at.slice(0, 10)}</time></div>
        <AssignmentPacketBox courseSlug={course.slug} source="homework_set" itemId={set.id} />
        {openId === set.id && <>
          {detailError && <div className="error feedback-bar" role="alert"><span>{detailError}</span>
            <button className="btn compact" onClick={() => setRevision(current => current + 1)}>重试</button></div>}
          {detail?.id === set.id ? <BatchQuestions detail={detail} chapters={course.chapters} busy={editing}
            update={(id, change) => void run('batch', async () => {
              const updated = await api<QuizQuestionItem>(`${base}/questions/${id}`, 'PATCH', change)
              setDetail(current => current?.id === set.id ? { ...current, questions: current.questions.map(question => question.id === id ? updated : question) } : current)
              setRevision(current => current + 1)
              setNotices(current => ({ ...current, batch: '题目已更新。' }))
            })} /> : !detailError && <p className="muted" role="status">正在读取批次题目…</p>}
        </>}
      </article>)}
    </section>
  </div>
}
