import { useCallback, useEffect, useState } from 'react'
import { Check, ChevronDown, ChevronUp, Copy, FileText, HelpCircle, RefreshCw, Trash2 } from 'lucide-react'
import { approveDraftProposal, copyText, listDraftProposals, rejectDraftProposal } from '../api'
import type { DraftProposalItem, DraftProposalStatus, QuizAnswer } from '../types'
import Modal from './Modal'
import '../styles/bridge-drafts.css'

interface Props {
  courseSlug: string
  courseName: string
  isArchived?: boolean
  onClose: () => void
  onPendingCountChange: (count: number) => void
  onApproved?: () => void
}

type FilterStatus = DraftProposalStatus | 'all'

const statusLabels: Record<DraftProposalStatus, string> = {
  pending_review: '待审核',
  approved: '已采纳',
  rejected: '已丢弃',
}

const questionTypeLabels: Record<string, string> = {
  single: '单选',
  multi: '多选',
  judge: '判断',
  blank: '填空',
  short: '简答',
  calculation: '计算',
  calc: '计算',
}

function formatAnswer(answer: QuizAnswer): string {
  if (typeof answer === 'boolean') return answer ? '正确' : '错误'
  if (Array.isArray(answer)) return answer.join('、')
  return String(answer)
}

/** 外部 Agent（MCP）安全草稿审核弹窗：未审核草稿严格隔离，人工点击采纳后才入正式库。 */
export default function DraftProposalsModal({
  courseSlug,
  courseName,
  isArchived = false,
  onClose,
  onPendingCountChange,
  onApproved,
}: Props) {
  const [filter, setFilter] = useState<FilterStatus>('pending_review')
  const [drafts, setDrafts] = useState<DraftProposalItem[]>([])
  const [pendingCount, setPendingCount] = useState(0)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [feedback, setFeedback] = useState('')
  const [busyId, setBusyId] = useState<number | null>(null)
  const [expanded, setExpanded] = useState<Record<number, boolean>>({})
  const [notes, setNotes] = useState<Record<number, string>>({})

  const load = useCallback(async (targetFilter: FilterStatus) => {
    setLoading(true)
    setError('')
    try {
      const res = await listDraftProposals(courseSlug, targetFilter, 100)
      setDrafts(res.drafts)
      setPendingCount(res.pending_count)
      onPendingCountChange(res.pending_count)
      setExpanded(prev => {
        const next = { ...prev }
        // 待审核列表默认展开首条，便于快速核对。
        if (targetFilter === 'pending_review' && res.drafts.length > 0 && next[res.drafts[0].id] === undefined) {
          next[res.drafts[0].id] = true
        }
        return next
      })
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载 AI 草稿提案失败')
    } finally {
      setLoading(false)
    }
  }, [courseSlug, onPendingCountChange])

  useEffect(() => {
    void load(filter)
  }, [filter, load])

  async function handleReview(draft: DraftProposalItem, action: 'approve' | 'reject') {
    if (busyId !== null) return
    setBusyId(draft.id)
    setError('')
    setFeedback('')
    const reviewNote = (notes[draft.id] ?? '').trim()
    try {
      if (action === 'approve') {
        const res = await approveDraftProposal(courseSlug, draft.id, reviewNote)
        const insertedCount = Number(res.applied?.inserted_count ?? 0)
        setFeedback(
          draft.proposal_type === 'quiz_cards'
            ? `已采纳草稿 #${draft.id}，正式写入 ${insertedCount || (draft.payload.cards?.length ?? 0)} 道题卡及 FSRS 排期。`
            : `已采纳笔记草稿 #${draft.id}，已写入课程知识库并建立全文检索。`,
        )
        onApproved?.()
      } else {
        await rejectDraftProposal(courseSlug, draft.id, reviewNote)
        setFeedback(`已丢弃草稿 #${draft.id}，正式题库与课程档案未受任何改动。`)
      }
      await load(filter)
    } catch (err) {
      setError(err instanceof Error ? err.message : '审核操作失败')
    } finally {
      setBusyId(null)
    }
  }

  async function handleCopyNote(content: string) {
    try {
      await copyText(content)
      setFeedback('已复制笔记正文到剪贴板。')
    } catch (err) {
      setError(err instanceof Error ? err.message : '复制失败')
    }
  }

  const tabs: Array<{ id: FilterStatus; label: string }> = [
    { id: 'pending_review', label: `待审核 (${pendingCount})` },
    { id: 'approved', label: '已采纳' },
    { id: 'rejected', label: '已丢弃' },
    { id: 'all', label: '全部' },
  ]

  return (
    <Modal title={`AI 草稿审核 · ${courseName}`} onClose={onClose} className="drafts-modal">
      <div className="drafts-shell">
        <p className="inkdraft-hint">
          外部 Agent 通过 MCP 提交的题卡与学习笔记均存放在隔离待审核池，未人工采纳前绝不写入正式题库、FSRS 或课程章节。
        </p>

        {isArchived && (
          <p className="error" role="status">当前课程已归档，处于只读保护态；如需采纳或丢弃草稿，请先取消归档。</p>
        )}

        <div className="drafts-toolbar">
          <div className="drafts-tabs" role="tablist" aria-label="草稿状态筛选">
            {tabs.map(tab => (
              <button
                key={tab.id}
                type="button"
                role="tab"
                aria-selected={filter === tab.id}
                className={filter === tab.id ? 'btn primary compact' : 'btn compact'}
                onClick={() => setFilter(tab.id)}
              >
                {tab.label}
              </button>
            ))}
          </div>
          <button type="button" className="btn compact" disabled={loading} onClick={() => void load(filter)}>
            <RefreshCw size={13} /> 刷新
          </button>
        </div>

        {error && <p className="error" role="alert">{error}</p>}
        {feedback && <p className="bili-notice" role="status">{feedback}</p>}

        {loading ? (
          <p className="loading-state" role="status">正在读取待审核 AI 草稿…</p>
        ) : drafts.length === 0 ? (
          <p className="inkdraft-hint">
            {filter === 'pending_review'
              ? '当前课程暂无待审核 AI 草稿。当外部 Agent 调用 MCP propose_quiz_cards / propose_study_note 后会显示在此处。'
              : '当前筛选条件下暂无草稿记录。'}
          </p>
        ) : (
          <ul className="drafts-list">
            {drafts.map(draft => {
              const isOpen = Boolean(expanded[draft.id])
              const cards = draft.payload.cards ?? []
              const noteContent = draft.payload.content_markdown ?? ''
              const noteTags = draft.payload.tags ?? []
              const isPending = draft.status === 'pending_review'
              const isBusy = busyId === draft.id

              return (
                <li key={draft.id} className="draft-card">
                  <div className="draft-card-head">
                    <div className="draft-card-title">
                      <span className={`draft-pill kind-${draft.proposal_type}`}>
                        {draft.proposal_type === 'quiz_cards'
                          ? <><HelpCircle size={12} /> 题卡草稿 · {cards.length} 题</>
                          : <><FileText size={12} /> 学习笔记</>}
                      </span>
                      <span className={`draft-pill status-${draft.status}`}>{statusLabels[draft.status]}</span>
                      <strong>{draft.title || `草稿 #${draft.id}`}</strong>
                    </div>
                    <button
                      type="button"
                      className="btn compact"
                      aria-expanded={isOpen}
                      onClick={() => setExpanded(prev => ({ ...prev, [draft.id]: !isOpen }))}
                    >
                      {isOpen ? <><ChevronUp size={13} /> 收起预览</> : <><ChevronDown size={13} /> 展开预览</>}
                    </button>
                  </div>

                  <div className="draft-meta">
                    <span>编号：#{draft.id}</span>
                    <span>来源：{draft.source_agent}</span>
                    <span>提交时间：{draft.created_at}</span>
                    {draft.reviewed_at && <span>审核时间：{draft.reviewed_at}</span>}
                  </div>

                  {draft.summary && <p className="draft-summary">{draft.summary}</p>}

                  {isOpen && (
                    <div className="draft-preview">
                      {draft.proposal_type === 'quiz_cards' ? (
                        <ul className="draft-quiz-list">
                          {cards.map((card, idx) => (
                            <li key={idx} className="draft-quiz-item">
                              <p>
                                <strong>
                                  第 {idx + 1} 题（{questionTypeLabels[card.question_type] ?? card.question_type}
                                  {card.is_teacher_priority ? ' · 老师重点' : ''}）
                                </strong>
                                {card.section_label ? ` · ${card.section_label}` : ''}
                              </p>
                              <p>{card.stem}</p>
                              {card.options && card.options.length > 0 && (
                                <ul className="draft-quiz-options">
                                  {card.options.map((opt, optIdx) => (
                                    <li key={optIdx}>{opt.key}. {opt.text}</li>
                                  ))}
                                </ul>
                              )}
                              <p><strong>参考答案：</strong>{formatAnswer(card.answer)}</p>
                              {card.explanation && <p><strong>解析：</strong>{card.explanation}</p>}
                            </li>
                          ))}
                        </ul>
                      ) : (
                        <>
                          {noteTags.length > 0 && (
                            <div className="draft-meta">
                              <span>标签：{noteTags.join(' / ')}</span>
                              {draft.payload.chapter_id && <span>关联章节 ID：{draft.payload.chapter_id}</span>}
                            </div>
                          )}
                          <pre className="draft-note-preview">{noteContent}</pre>
                          <div>
                            <button type="button" className="btn compact" onClick={() => void handleCopyNote(noteContent)}>
                              <Copy size={13} /> 复制笔记原文
                            </button>
                          </div>
                        </>
                      )}
                    </div>
                  )}

                  {isPending ? (
                    <div className="draft-actions">
                      <input
                        type="text"
                        className="draft-note-input"
                        value={notes[draft.id] ?? ''}
                        onChange={e => setNotes(prev => ({ ...prev, [draft.id]: e.target.value }))}
                        placeholder="审核备注（可选）"
                        maxLength={500}
                        disabled={isBusy || isArchived}
                      />
                      <button
                        type="button"
                        className="btn primary compact"
                        disabled={isBusy || isArchived}
                        onClick={() => void handleReview(draft, 'approve')}
                      >
                        <Check size={14} /> {isBusy ? '处理中…' : '一键采纳入库'}
                      </button>
                      <button
                        type="button"
                        className="btn compact"
                        disabled={isBusy || isArchived}
                        onClick={() => void handleReview(draft, 'reject')}
                      >
                        <Trash2 size={14} /> 丢弃
                      </button>
                    </div>
                  ) : (
                    draft.review_note && <p className="inkdraft-hint">审核备注：{draft.review_note}</p>
                  )}
                </li>
              )
            })}
          </ul>
        )}
      </div>
    </Modal>
  )
}
