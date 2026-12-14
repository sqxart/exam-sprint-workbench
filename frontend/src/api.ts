import type {
  BiliMatchRules,
  BiliMatchRulesSaveResponse,
  BiliMatchRulesSuggestRequest,
  BiliMatchRulesSuggestResponse,
  BiliMatchRulesUpdateRequest,
  DraftProposalListResponse,
  DraftProposalReviewResponse,
  DraftProposalStatus,
  InkDraftHandoffRequest,
  InkDraftHandoffResponse,
  InkDraftStatusResponse,
  PastExamDetectRequest,
  PastExamDetectResponse,
  PastExamSplitToQuizRequest,
  PastExamSplitToQuizResult,
  QuizDraftGradeResult,
} from './types'

/** 所有请求均使用同源路径；设置接口失败时避免显示可能包含密钥的服务端详情。 */
export async function api<T>(path: string, method: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE' = 'GET', body?: unknown): Promise<T> {
  let response: Response
  const form = body instanceof FormData
  try {
    response = await fetch(path, {
      method,
      headers: body === undefined || form ? { Accept: 'application/json' } : { Accept: 'application/json', 'Content-Type': 'application/json' },
      body: form ? body : body === undefined ? undefined : JSON.stringify(body),
      cache: 'no-store',
    })
  } catch {
    throw new Error('无法连接本地服务，请确认工作台已启动，再重试。')
  }
  if (!response.ok) {
    if (path === '/api/settings/byom' && response.status === 503) {
      throw new Error('系统凭据库不可用，无法安全保存或清除密钥。')
    }
    const details = path.includes('/settings/byom') ? null : await response.json().catch(() => null)
    const detail = details?.detail
    const message = detail && typeof detail === 'object' && typeof detail.message === 'string' ? detail.message
      : typeof detail === 'string' ? detail : Array.isArray(detail)
      ? detail.map((item: { loc?: (string | number)[]; msg?: string }) => [item.loc?.slice(1).join('.'), item.msg].filter(Boolean).join(' ')).join('；')
      : undefined
    throw new Error(message || `本地服务请求失败（HTTP ${response.status}），请检查服务后重试。`)
  }
  try { return await response.json() as T } catch { throw new Error('接口未返回 JSON，请检查本地 FastAPI 服务是否已启动。') }
}

const legacyQuizStarsKey = 'exam-sprint.starred'
const quizStarsMigratedKey = `${legacyQuizStarsKey}.migrated`
type QuizStars = { starred_ids: number[] }
let quizStarsMigration: Promise<QuizStars> | undefined

/** 合并当前浏览器的历史收藏，同一页面共用迁移请求，成功后再清理旧记录。 */
export async function loadQuizStars(): Promise<QuizStars> {
  if (quizStarsMigration) return quizStarsMigration
  let ids: number[] = []
  try {
    if (!localStorage.getItem(quizStarsMigratedKey)) {
      const stored: unknown = JSON.parse(localStorage.getItem(legacyQuizStarsKey) || '[]')
      if (Array.isArray(stored)) ids = stored.filter(id => Number.isSafeInteger(id) && id > 0)
    }
  } catch { /* 存储受限或旧数据格式损坏时仍可读取服务端收藏。 */ }
  if (!ids.length) return api<QuizStars>('/api/quiz/stars')

  quizStarsMigration = api<QuizStars>('/api/quiz/stars/sync', 'POST', { question_ids: ids })
    .then(result => {
      try {
        localStorage.removeItem(legacyQuizStarsKey)
        localStorage.setItem(quizStarsMigratedKey, '1')
      } catch { /* 浏览器禁用持久化时，服务端的合并仍然有效。 */ }
      return result
    }).finally(() => { quizStarsMigration = undefined })
  return quizStarsMigration
}

/** 提交收藏的目标状态，使重试与重复请求保持幂等。 */
export function setQuizStar(questionId: number, starred: boolean) {
  return api<{ starred: boolean }>(`/api/quiz/questions/${questionId}/star`, 'PUT', { starred })
}

/** 由浏览器为上传流生成 multipart boundary，沿用 JSON 接口的响应与错误处理。 */
export function apiForm<T>(path: string, form: FormData) {
  return api<T>(path, 'POST', form)
}

/** 编码课程标识，让子路径在开发代理和生产服务中保持一致。 */
export function coursePath(slug: string, suffix = '') {
  return '/api/courses/' + encodeURIComponent(slug) + (suffix && !suffix.startsWith('/') ? '/' : '') + suffix
}

/** 检测往年卷逐题边界与归一化裁切框。 */
export function detectPastExamQuestions(slug: string, paperId: number, payload: PastExamDetectRequest = {}) {
  return api<PastExamDetectResponse>(coursePath(slug, `past-exams/${paperId}/detect-questions`), 'POST', payload)
}

/** 按确认后的题块切出单题高清 PNG 并幂等入库题库与 FSRS。 */
export function splitPastExamToQuiz(slug: string, paperId: number, payload: PastExamSplitToQuizRequest) {
  return api<PastExamSplitToQuizResult>(coursePath(slug, `past-exams/${paperId}/split-to-quiz`), 'POST', payload)
}

/** 上传或粘贴手写草稿图进行本地 OCR 估分（离线优雅降级）并按需回流错题本。 */
export function gradeQuizDraft(slug: string, questionId: number, form: FormData) {
  return apiForm<QuizDraftGradeResult>(coursePath(slug, `quiz/questions/${questionId}/grade-draft`), form)
}

/** 只在复制成功后返回，权限失败交由调用方展示。 */
export async function copyText(value: string) {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(value)
      return
    }
  } catch { /* 剪贴板 API 受限时，继续尝试选区复制。 */ }

  const previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null
  const textarea = document.createElement('textarea')
  textarea.value = value
  textarea.readOnly = true
  textarea.style.cssText = 'position: fixed; inset-block-start: 0; opacity: 0; pointer-events: none'
  try {
    // 原生对话框打开时，外部节点处于 inert 状态，选区须放在当前对话框内。
    const container = previousFocus?.closest('dialog[open]') ?? document.body
    container.append(textarea)
    textarea.focus({ preventScroll: true })
    textarea.select()
    if (document.execCommand('copy')) return
  } catch { /* 两种复制方式均失败时，由调用方显示同一条提示。 */ }
  finally {
    textarea.remove()
    previousFocus?.focus({ preventScroll: true })
  }
  throw new Error('浏览器未允许复制，请选中预览文字后手动复制。')
}

/** 仅允许通过 http(s) 协议打开外部链接，兼容桌面 WebView2 新窗口守卫。 */
export function isSafeHttpUrl(rawUrl: string): boolean {
  try {
    const parsed = new URL(rawUrl)
    return (parsed.protocol === 'http:' || parsed.protocol === 'https:') && Boolean(parsed.hostname)
  } catch {
    return false
  }
}

export function openSafeExternalUrl(rawUrl: string): boolean {
  if (!isSafeHttpUrl(rawUrl)) return false
  const opened = window.open(rawUrl, '_blank', 'noopener,noreferrer')
  return opened !== null
}

/** 探测本机 InkDraft Studio HTTP 服务与 CLI 可用性。 */
export function getInkDraftStatus() {
  return api<InkDraftStatusResponse>('/api/system/inkdraft-status')
}

/** 将已人工确认的 AssignmentPacket 交接至本机 InkDraft。 */
export function handoffToInkDraft(slug: string, req: InkDraftHandoffRequest) {
  return api<InkDraftHandoffResponse>(coursePath(slug, 'inkdraft/handoff'), 'POST', req)
}

/** 查询当前课程待审核或历史 AI 草稿提案列表。 */
export function listDraftProposals(slug: string, status: DraftProposalStatus | 'all' = 'pending_review', limit = 50) {
  const query = new URLSearchParams({ status, limit: String(limit) })
  return api<DraftProposalListResponse>(coursePath(slug, `drafts?${query.toString()}`))
}

/** 人工采纳 AI 草稿并正式写入题库或课程笔记。 */
export function approveDraftProposal(slug: string, draftId: number, reviewNote = '') {
  return api<DraftProposalReviewResponse>(coursePath(slug, `drafts/${draftId}/approve`), 'POST', {
    review_note: reviewNote,
  })
}

/** 人工丢弃 AI 草稿，不修改正式业务表。 */
export function rejectDraftProposal(slug: string, draftId: number, reviewNote = '') {
  return api<DraftProposalReviewResponse>(coursePath(slug, `drafts/${draftId}/reject`), 'POST', {
    review_note: reviewNote,
  })
}

/** 读取课程级 B 站分 P 匹配词典与排雷规则。 */
export function getBiliMatchRules(slug: string) {
  return api<BiliMatchRules>(coursePath(slug, '/bili/match-rules'))
}

/** 保存课程级 B 站匹配规则并按需触发已入库分 P 重算。 */
export function saveBiliMatchRules(slug: string, payload: BiliMatchRulesUpdateRequest) {
  return api<BiliMatchRulesSaveResponse>(coursePath(slug, '/bili/match-rules'), 'PUT', payload)
}

/** 离线从考纲、教材目录与知识库提取推荐主题词与超纲排雷词。 */
export function suggestBiliMatchRules(slug: string, payload: BiliMatchRulesSuggestRequest = {}) {
  return api<BiliMatchRulesSuggestResponse>(coursePath(slug, '/bili/match-rules/suggest'), 'POST', payload)
}
