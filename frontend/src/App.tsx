import { lazy, Suspense, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { BookOpen, CircleAlert, Plus, Sparkles, X } from 'lucide-react'
import { api, coursePath } from './api'
import CourseModal from './components/CourseModal'
import BackgroundJobsDock from './components/BackgroundJobsDock'
import GlobalSearchModal from './components/GlobalSearchModal'
import { useCourseModal } from './components/Modal'
import SidebarNav, { navigation } from './components/SidebarNav'
import TopCommandBar from './components/TopCommandBar'
import { orderCourses } from './format'
import type {
  CapabilitiesResponse, CourseProfile, CourseSummary, DemoCourseResponse, Health, KbJumpTarget, StudyMode, Theme, ViewId,
} from './types'
import BiliMapperView from './views/BiliMapperView'
import ContextPackView from './views/ContextPackView'
import HomeworkBankView from './views/HomeworkBankView'
import OverviewSprintView from './views/OverviewSprintView'
import QuizWorkbenchView from './views/QuizWorkbenchView'
import SettingsModal, { type SettingsTab } from './views/SettingsModal'
import SyllabusMatrixView from './views/SyllabusMatrixView'
import TextbookKbView from './views/TextbookKbView'
import PastExamsView from './views/PastExamsView'
import TimelineView from './views/TimelineView'
import './styles/textbook-pastexams.css'
import './styles/v2-sprint-homework.css'
import './styles/jobs-dock.css'
import './styles/b2-workspace.css'
import './styles/b3-polish.css'

const KbReaderView = lazy(() => import('./views/KbReaderView'))

const views = {
  overview: OverviewSprintView, timeline: TimelineView, 'kb-reader': KbReaderView,
  homework: HomeworkBankView, syllabus: SyllabusMatrixView, bili: BiliMapperView,
  context: ContextPackView, quiz: QuizWorkbenchView, textbook: TextbookKbView, 'past-exams': PastExamsView,
}

/** 浏览器禁用本地存储时仍可在当前会话切换主题、模式和课程。 */
function readPreference(key: string) {
  try { return localStorage.getItem('exam-sprint.' + key) } catch { return null }
}

function savePreference(key: string, value: string) {
  try { localStorage.setItem('exam-sprint.' + key, value) } catch { /* 当前页面仍持有选择。 */ }
}

function initialTheme(): Theme {
  const stored = readPreference('theme')
  return stored === 'dark' || stored === 'eyecare' ? stored : 'light'
}

/** 从地址片段恢复工作区，支持刷新以及浏览器的前进、后退。 */
function currentView(): ViewId {
  return navigation.find(item => '#' + item.id === window.location.hash)?.id ?? 'overview'
}

/** 保留已读数据供失败后重试；忽略课程切换或较新请求之后到达的响应。 */
function useResource<T>(path: string) {
  const [value, setValue] = useState<T | null>(null)
  const [error, setError] = useState('')
  const generation = useRef(0)
  const load = useCallback(async () => {
    const request = ++generation.current
    setError('')
    try {
      const result = await api<T>(path)
      if (request !== generation.current) return
      setValue(result)
      return result
    } catch (err) {
      if (request !== generation.current) return
      setError(err instanceof Error ? err.message : '读取工作区失败，请重试。')
      throw err
    }
  }, [path])
  const retry = useCallback(() => { void load().catch(() => { /* 错误已在当前工作区展示。 */ }) }, [load])
  useEffect(() => {
    retry()
    return () => { generation.current++ }
  }, [retry])
  function update(apply: (previous: T | null) => T) {
    generation.current++
    setError('')
    setValue(apply)
  }
  return { value, error, load, retry, update }
}

/** 加载失败时保留导航，并在错误旁提供重试入口。 */
function ErrorBar({ message, retry }: { message: string; retry: () => void }) {
  return <div className="error feedback-bar" role="alert"><CircleAlert size={18} />
    <span>{message}</span><button className="btn compact" onClick={retry}>重试</button></div>
}

/** 一门课程的模块共享同一份档案，子视图更新后同步侧栏数量。 */
function CourseWorkspace({ slug, mode, view, onNavigate, onProfile, pendingKbTarget, onConsumeKbTarget }: {
  slug: string; mode: StudyMode; view: ViewId; onNavigate: (view: ViewId) => void; onProfile: (profile: CourseProfile) => void
  pendingKbTarget: KbJumpTarget | null; onConsumeKbTarget: () => void
}) {
  const profile = useResource<CourseProfile>(coursePath(slug))
  const View = views[view]
  async function refresh() {
    const updated = await profile.load()
    if (updated) onProfile(updated)
  }
  return <>
    {profile.error && <ErrorBar message={profile.error} retry={profile.retry} />}
    {profile.value ? <Suspense fallback={<p className="loading-state" role="status">正在按需加载工作区模块…</p>}>
      <View
        course={profile.value}
        mode={mode}
        onRefresh={refresh}
        onNavigate={onNavigate}
        pendingKbTarget={pendingKbTarget}
        onConsumeKbTarget={onConsumeKbTarget}
      />
    </Suspense> :
      !profile.error && <p className="loading-state" role="status">正在读取课程档案…</p>}
  </>
}

/** 原生模态抽屉负责焦点约束，返回桌面宽度时释放页面和菜单焦点。 */
function NavigationDrawer({ children, onClose }: { children: ReactNode; onClose: () => void }) {
  const ref = useRef<HTMLDialogElement>(null)
  useLayoutEffect(() => {
    const dialog = ref.current!
    const previous = document.activeElement
    const desktop = window.matchMedia('(min-width: 901px)')
    const resize = () => { if (desktop.matches) onClose() }
    dialog.showModal()
    desktop.addEventListener('change', resize)
    return () => {
      desktop.removeEventListener('change', resize)
      dialog.close()
      if (previous instanceof HTMLElement && previous.isConnected) previous.focus()
    }
  }, [onClose])
  return <dialog ref={ref} className="nav-drawer" aria-label="工作区导航"
    onCancel={event => { event.preventDefault(); onClose() }}
    onClick={event => { if (event.target === event.currentTarget) onClose() }}>
    <button type="button" className="icon-btn drawer-close" aria-label="关闭导航" onClick={onClose}><X size={18} /></button>
    {children}
  </dialog>
}

/** 管理本地课程选择、学习模式、外观与各工作区入口。 */
export default function App() {
  const catalog = useResource<CourseSummary[]>('/api/courses')
  const health = useResource<Health>('/api/health')
  const capabilities = useResource<CapabilitiesResponse>('/api/system/capabilities')
  const [slug, setSlug] = useState(() => readPreference('course') ?? '')
  const [theme, setTheme] = useState<Theme>(initialTheme)
  const [mode, setMode] = useState<StudyMode>(() => readPreference('mode') === 'deep' ? 'deep' : 'sprint')
  const [view, setView] = useState<ViewId>(currentView)
  const [drawer, setDrawer] = useState(false)
  const [revision, setRevision] = useState(0)
  const [searchOpen, setSearchOpen] = useState(false)
  const [settingsTab, setSettingsTab] = useState<SettingsTab>('model')
  const [pendingKbTarget, setPendingKbTarget] = useState<KbJumpTarget | null>(null)
  const [demoBusy, setDemoBusy] = useState(false)
  const [demoError, setDemoError] = useState('')
  const courses = useMemo(() => orderCourses(catalog.value ?? []), [catalog.value])
  const course = courses.find(item => item.slug === slug) ?? courses[0]
  const { modal, changeModal, isCurrentModal } = useCourseModal<'create' | 'edit' | 'settings'>(course?.slug)
  const closeDrawer = useCallback(() => setDrawer(false), [])
  const consumeKbTarget = useCallback(() => setPendingKbTarget(null), [])

  // 固定首次实际显示的课程，避免课表刷新后排序变化带走当前工作区。
  useLayoutEffect(() => {
    if (course && course.slug !== slug) setSlug(course.slug)
  }, [course, slug])
  useLayoutEffect(() => {
    document.documentElement.dataset.theme = theme
    const canvas = getComputedStyle(document.documentElement).getPropertyValue('--canvas').trim()
    document.querySelector('meta[name="theme-color"]')?.setAttribute('content', canvas)
    savePreference('theme', theme)
  }, [theme])
  useEffect(() => {
    const followLocation = () => { setView(currentView()); setDrawer(false); window.scrollTo(0, 0) }
    window.addEventListener('hashchange', followLocation)
    return () => window.removeEventListener('hashchange', followLocation)
  }, [])
  useEffect(() => {
    const onGlobalKey = (event: KeyboardEvent) => {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
        event.preventDefault()
        setSearchOpen(open => !open)
      }
    }
    window.addEventListener('keydown', onGlobalKey)
    return () => window.removeEventListener('keydown', onGlobalKey)
  }, [])

  function navigate(next: ViewId) {
    closeDrawer()
    if (window.location.hash !== '#' + next) {
      window.location.hash = next
    } else {
      setView(next)
    }
  }
  function select(next: string) {
    if (modal) changeModal(null)
    setSlug(next)
    savePreference('course', next)
    closeDrawer()
    window.scrollTo(0, 0)
  }
  function openModal(next: 'create' | 'edit' | 'settings', tab: SettingsTab = 'model') {
    setDrawer(false)
    if (next === 'settings') setSettingsTab(tab)
    changeModal(next)
  }
  function handleSearchJump(target: KbJumpTarget) {
    setSearchOpen(false)
    setPendingKbTarget(target)
    if (target.courseSlug !== slug) {
      setSlug(target.courseSlug)
      savePreference('course', target.courseSlug)
    }
    navigate('kb-reader')
  }
  async function handleDemoCourse() {
    if (demoBusy) return
    setDemoBusy(true)
    setDemoError('')
    try {
      const res = await api<DemoCourseResponse>('/api/courses/demo', 'POST')
      await catalog.load()
      select(res.course_slug)
      setRevision(v => v + 1)
    } catch (err) {
      setDemoError(err instanceof Error ? err.message : '加载示范课失败')
    } finally {
      setDemoBusy(false)
    }
  }
  function updateSummary(updated: CourseProfile) {
    catalog.update(list => [...(list ?? []).filter(item => item.slug !== updated.slug), updated])
  }
  function saved(updated: CourseProfile) {
    if (!isCurrentModal()) {
      catalog.retry()
      return
    }
    updateSummary(updated)
    select(updated.slug)
    setRevision(value => value + 1)
  }
  const onCreate = catalog.value === null ? undefined : () => openModal('create')
  const sidebar = <SidebarNav courses={courses} slug={course?.slug ?? ''} view={view} mode={mode} onNavigate={navigate}
    onSelect={select} onCreate={onCreate} onDemo={() => void handleDemoCourse()} demoBusy={demoBusy}
    onSettings={() => openModal('settings', 'model')}
    connected={health.error ? false : health.value ? health.value.status === 'ok' : null} />

  return <div className="app-shell">
    <a className="skip-link" href="#workspace" onClick={event => {
      event.preventDefault()
      document.getElementById('workspace')?.focus()
    }}>跳至学习内容</a>
    <aside className="desktop-sidebar" aria-label="工作区导航">{sidebar}</aside>
    <div className="app-main">
      <TopCommandBar course={course} mode={mode} theme={theme} health={health.value} capabilities={capabilities.value}
        onMode={next => { setMode(next); savePreference('mode', next) }} onTheme={setTheme}
        onMenu={() => setDrawer(true)} onEdit={course ? () => openModal('edit') : onCreate}
        onSettings={() => openModal('settings', 'model')}
        onOpenDoctor={() => openModal('settings', 'doctor')}
        onGlobalSearch={() => setSearchOpen(true)}
        onDraftApproved={() => setRevision(value => value + 1)} />
      <main className="workspace" id="workspace" tabIndex={-1}>
        {(catalog.error || health.error || demoError) && <ErrorBar message={demoError || catalog.error || health.error} retry={() => {
          setDemoError('')
          if (catalog.error) catalog.retry()
          if (health.error) health.retry()
        }} />}
        {course ? <CourseWorkspace key={course.slug + '/' + revision} slug={course.slug} mode={mode} view={view}
          onNavigate={navigate} onProfile={updateSummary}
          pendingKbTarget={pendingKbTarget} onConsumeKbTarget={consumeKbTarget} /> :
          catalog.value ? <div className="panel blank-state"><BookOpen size={32} /><h1>10 秒上手 CourseHub</h1>
            <p>你可以立即加载合成开源示范课体验全套功能，或从零创建自己的课程。</p>
            <div className="demo-cta-row">
              <button className="btn primary" disabled={demoBusy} onClick={() => void handleDemoCourse()}>
                <Sparkles size={16} />{demoBusy ? '正在生成示范课…' : '10 秒体验示范课'}
              </button>
              <button className="btn" onClick={() => openModal('create')}><Plus size={16} />新建我的课程</button>
            </div></div> :
            !catalog.error && <p className="loading-state" role="status">正在读取课程列表…</p>}
      </main>
    </div>
    {drawer && <NavigationDrawer onClose={closeDrawer}>{sidebar}</NavigationDrawer>}
    {(modal?.kind === 'create' || modal?.kind === 'edit') && <CourseModal key={modal.session} course={modal.kind === 'edit' ? course : undefined}
      isCurrent={isCurrentModal} onClose={() => changeModal(null)} onSaved={saved} />}
    {modal?.kind === 'settings' && <SettingsModal key={settingsTab + modal.session} initialTab={settingsTab}
      onClose={() => changeModal(null)} onSaved={() => { health.retry(); capabilities.retry() }} />}
    {searchOpen && <GlobalSearchModal onClose={() => setSearchOpen(false)} onSelectHit={handleSearchJump} />}
    <BackgroundJobsDock />
  </div>
}
