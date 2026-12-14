import { useEffect, useState } from 'react'
import { BookOpen, ChevronDown, Feather, Inbox, Leaf, Menu, Moon, Rocket, Search, Settings2, ShieldCheck, Sun } from 'lucide-react'
import { listDraftProposals } from '../api'
import type { CapabilitiesResponse, CourseSummary, Health, StudyMode, Theme } from '../types'
import DraftProposalsModal from './DraftProposalsModal'
import '../styles/bridge-drafts.css'

interface Props {
  course?: CourseSummary
  mode: StudyMode
  theme: Theme
  health: Health | null
  capabilities?: CapabilitiesResponse | null
  onMode: (mode: StudyMode) => void
  onTheme: (theme: Theme) => void
  onMenu: () => void
  onEdit?: () => void
  onSettings: () => void
  onGlobalSearch: () => void
  onOpenDoctor: () => void
  onDraftApproved?: () => void
}
const themes = [
  { id: 'light', name: '浅色', icon: Sun },
  { id: 'eyecare', name: '护眼', icon: Leaf },
  { id: 'dark', name: '深色', icon: Moon },
] as const

/** 48px 紧凑单行命令栏，承载课程切换、全局 Ctrl+K 检索、AI 草稿审核入口、学习模式、主题及环境状态。 */
export default function TopCommandBar({
  course, mode, theme, health, capabilities, onMode, onTheme, onMenu, onEdit, onSettings, onGlobalSearch, onOpenDoctor, onDraftApproved,
}: Props) {
  const capSummary = capabilities?.summary
  const [draftsOpen, setDraftsOpen] = useState(false)
  const [pendingDraftCount, setPendingDraftCount] = useState(0)

  useEffect(() => {
    const slug = course?.slug
    if (!slug) {
      setPendingDraftCount(0)
      setDraftsOpen(false)
      return
    }
    let active = true
    const refreshCount = () => {
      void listDraftProposals(slug, 'pending_review', 1)
        .then(res => { if (active) setPendingDraftCount(res.pending_count) })
        .catch(() => { /* 待审计数静默降级，避免干扰顶栏交互。 */ })
    }
    refreshCount()
    window.addEventListener('focus', refreshCount)
    return () => {
      active = false
      window.removeEventListener('focus', refreshCount)
    }
  }, [course?.slug])

  return <header className="command">
    <button className="icon-btn menu-trigger" aria-label="打开工作区导航" onClick={onMenu}><Menu size={19}/></button>
    <button className="command-course" disabled={!onEdit} onClick={onEdit} title={course ? '编辑课程与考试约束' : '新建课程'}>
      <BookOpen size={15}/>
      <span>
        <strong>{course?.name || '课程工作区'}</strong>
        {course && <small>{[course.calculator_policy, course.exam_format].filter(Boolean).join(' · ') || '考试约束待补充'}</small>}
      </span>
      <ChevronDown size={13}/>
    </button>
    <div className="command-tools">
      <button type="button" className="command-search-btn" onClick={onGlobalSearch} aria-label="全局跨课检索" title="跨课程知识库检索 (Ctrl+K)">
        <Search size={13}/><span>全库检索</span><kbd className="gsearch-kbd">Ctrl+K</kbd>
      </button>
      <div className="segmented mode-switch" role="group" aria-label="全局学习模式">
        <button aria-label="期末速通冲刺" aria-pressed={mode === 'sprint'} onClick={() => onMode('sprint')}><Rocket size={13}/>速通</button>
        <button aria-label="深入伴学" aria-pressed={mode === 'deep'} onClick={() => onMode('deep')}><Feather size={13}/>伴学</button>
      </div>
      <div className="segmented theme-switch" role="group" aria-label="外观主题">{themes.map(({ id, name, icon: Icon }) =>
        <button aria-label={name + '主题'} title={name} aria-pressed={theme === id} onClick={() => onTheme(id)} key={id}><Icon size={14}/><span>{name}</span></button>)}</div>
      <button
        type="button"
        className="settings-trigger drafts-trigger"
        disabled={!course}
        onClick={() => setDraftsOpen(true)}
        aria-label="审核 AI 草稿"
        title={course ? '审核外部 Agent（MCP）提交的待采纳题卡与笔记草稿' : '请先选择课程'}
      >
        <Inbox size={14}/>
        <span>AI 草稿</span>
        {pendingDraftCount > 0 && <span className="drafts-badge" aria-label={`待审核 ${pendingDraftCount} 条`}>{pendingDraftCount}</span>}
      </button>
      <button type="button" className="settings-trigger" onClick={onOpenDoctor} aria-label="环境体检" title="外部增强工具与降级策略体检">
        <ShieldCheck size={14}/>
        <span>{capSummary ? `环境 ${capSummary.green}/${capSummary.total}` : '体检'}</span>
      </button>
      <button className="settings-trigger" onClick={onSettings} aria-label="设置与采集向导" title="设置与采集向导">
        <Settings2 size={14}/><span>{health === null ? '设置' : health.byom_configured ? '模型已配置' : '离线模式'}</span>
      </button>
    </div>
    {draftsOpen && course && (
      <DraftProposalsModal
        courseSlug={course.slug}
        courseName={course.name}
        isArchived={course.is_archived}
        onClose={() => setDraftsOpen(false)}
        onPendingCountChange={setPendingDraftCount}
        onApproved={onDraftApproved}
      />
    )}
  </header>
}
