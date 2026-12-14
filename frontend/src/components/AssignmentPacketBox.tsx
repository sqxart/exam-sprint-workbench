import { useCallback, useEffect, useState } from 'react'
import { Check, Copy, Download, ExternalLink, FileArchive, RefreshCw, Send } from 'lucide-react'
import { api, copyText, coursePath, getInkDraftStatus, handoffToInkDraft, isSafeHttpUrl, openSafeExternalUrl } from '../api'
import type { AssignmentPacketExportResponse, InkDraftHandoffResponse, InkDraftStatusResponse } from '../types'
import '../styles/bridge-drafts.css'

interface Props {
  courseSlug: string
  source: 'homework_set' | 'inbox_item'
  itemId: string | number
  label?: string
}

/** 跨项目交接组件：一键导出 AssignmentPacket，并在人工确认后直连推送至 InkDraft 预览。 */
export default function AssignmentPacketBox({ courseSlug, source, itemId, label = '导出作业包（供 InkDraft 手写）' }: Props) {
  const [humanConfirmed, setHumanConfirmed] = useState(false)
  const [solvedMarkdown, setSolvedMarkdown] = useState('')
  const [exporting, setExporting] = useState(false)
  const [error, setError] = useState('')
  const [result, setResult] = useState<AssignmentPacketExportResponse | null>(null)
  const [inkStatus, setInkStatus] = useState<InkDraftStatusResponse | null>(null)
  const [probing, setProbing] = useState(false)
  const [handingOff, setHandingOff] = useState(false)
  const [handoff, setHandoff] = useState<InkDraftHandoffResponse | null>(null)
  const [copiedNotice, setCopiedNotice] = useState('')

  const probeInkDraft = useCallback(async () => {
    setProbing(true)
    try {
      const status = await getInkDraftStatus()
      setInkStatus(status)
    } catch {
      setInkStatus(null)
    } finally {
      setProbing(false)
    }
  }, [])

  useEffect(() => {
    void probeInkDraft()
  }, [probeInkDraft])

  useEffect(() => {
    setResult(null)
    setHandoff(null)
    setError('')
    setCopiedNotice('')
  }, [courseSlug, source, itemId])

  const packetConfirmed = Boolean(humanConfirmed && result && result.stage === 'solved' && result.human_confirmed)

  async function runExport() {
    if (exporting) return
    setExporting(true)
    setError('')
    setHandoff(null)
    setCopiedNotice('')
    try {
      const res = await api<AssignmentPacketExportResponse>(
        coursePath(courseSlug, 'assignments/export-packet'),
        'POST',
        {
          source,
          item_id: itemId,
          human_confirmed: humanConfirmed,
          include_existing_answers: humanConfirmed,
          solved_markdown: humanConfirmed ? solvedMarkdown.trim() : '',
          paper: 'A4',
        },
      )
      setResult(res)
    } catch (err) {
      setError(err instanceof Error ? err.message : '导出作业包失败')
    } finally {
      setExporting(false)
    }
  }

  async function runInkDraftHandoff() {
    if (handingOff || !packetConfirmed || !result) return
    setHandingOff(true)
    setError('')
    setCopiedNotice('')
    try {
      const packetId = typeof result.packet?.packet_id === 'string' ? result.packet.packet_id : undefined
      const res = await handoffToInkDraft(courseSlug, {
        packet_dir: result.packet_dir,
        packet_id: packetId,
        paper: 'lined-paper',
        imaging: 'clean-scan',
      })
      setHandoff(res)
      if (res.ok && res.mode === 'http' && res.open_url && isSafeHttpUrl(res.open_url)) {
        openSafeExternalUrl(res.open_url)
      }
      void probeInkDraft()
    } catch (err) {
      setError(err instanceof Error ? err.message : '发送到 InkDraft 失败')
    } finally {
      setHandingOff(false)
    }
  }

  async function handleCopyPath(pathText: string) {
    try {
      await copyText(pathText)
      setCopiedNotice('已复制本地作业包路径')
    } catch (err) {
      setError(err instanceof Error ? err.message : '复制路径失败')
    }
  }

  const badgeLabel = inkStatus === null
    ? 'InkDraft 状态检测中…'
    : inkStatus.mode === 'http'
      ? `InkDraft 在线 (${inkStatus.base_url.replace(/^http:\/\//, '')})`
      : inkStatus.mode === 'cli'
        ? 'InkDraft CLI 就绪（离线回退）'
        : 'InkDraft 未启动'

  return (
    <div className="packet-export-box">
      <div className="inkdraft-status-row">
        <span className={`inkdraft-badge mode-${inkStatus?.mode ?? 'none'}`} title={inkStatus?.detail || ''}>
          {badgeLabel}
        </span>
        <button
          type="button"
          className="btn compact"
          disabled={probing}
          onClick={() => void probeInkDraft()}
          title="重新探测本机 InkDraft Studio HTTP 服务与 CLI"
        >
          <RefreshCw size={12} /> {probing ? '探测中…' : '刷新状态'}
        </button>
      </div>

      <div className="packet-export-actions">
        <button type="button" className="btn compact" disabled={exporting} onClick={() => void runExport()}>
          <FileArchive size={14} /> {exporting ? '正在打包…' : label}
        </button>
        <button
          type="button"
          className="btn primary compact"
          disabled={!packetConfirmed || handingOff}
          onClick={() => void runInkDraftHandoff()}
          title={
            packetConfirmed
              ? '将已人工确认的作业包一键推送至本机 InkDraft 预览或离线渲染'
              : '安全门禁：请先勾选「我已核对答案」并导出已确认作业包后启用'
          }
        >
          <Send size={14} /> {handingOff ? '正在发送…' : '一键发送到 InkDraft 预览'}
        </button>
        <label className="bili-watch">
          <input
            type="checkbox"
            checked={humanConfirmed}
            onChange={e => {
              const next = e.target.checked
              setHumanConfirmed(next)
              if (!next) {
                setSolvedMarkdown('')
                setHandoff(null)
              }
            }}
          />
          我已核对答案，标记可出稿
        </label>
      </div>

      {!packetConfirmed && (
        <p className="inkdraft-hint">
          安全门禁：须先勾选「我已核对答案，标记可出稿」并点击导出生成已确认作业包，才允许一键发送到 InkDraft。
        </p>
      )}

      {humanConfirmed && (
        <label className="field">
          补充已核对解答（可选；留空将使用题库内已录参考答案）
          <textarea
            rows={2}
            value={solvedMarkdown}
            onChange={e => setSolvedMarkdown(e.target.value)}
            placeholder="如需覆盖或补充整体解答 Markdown，可在此粘贴…"
          />
        </label>
      )}

      {error && <p className="error" role="alert">{error}</p>}

      {result && (
        <div className="packet-export-actions" role="status">
          <span className="bili-notice">
            <Check size={14} /> 已生成（{result.stage === 'solved' ? '已核对出稿 solved' : '仅题干 questions_only'} · {result.question_count} 题）
          </span>
          {result.download_url && (
            <a className="btn compact" href={result.download_url} download={result.zip_filename}>
              <Download size={14} /> 下载 AssignmentPacket.zip
            </a>
          )}
        </div>
      )}

      {handoff && (
        <div className={`inkdraft-handoff-card ${handoff.mode === 'none' ? 'is-offline' : ''}`} role="status">
          <p><strong>{handoff.detail}</strong></p>
          {handoff.guidance && <p>{handoff.guidance}</p>}
          {handoff.project_id && <span className="inkdraft-handoff-meta">工程编号：{handoff.project_id}</span>}
          {handoff.packet_dir && <span className="inkdraft-handoff-meta">本地包路径：{handoff.packet_dir}</span>}
          <div className="packet-export-actions">
            {handoff.open_url && isSafeHttpUrl(handoff.open_url) && (
              <a
                className="btn primary compact"
                href={handoff.open_url}
                target="_blank"
                rel="noopener noreferrer"
              >
                <ExternalLink size={14} /> 在 InkDraft Studio 打开
              </a>
            )}
            {handoff.download_url && (
              <a className="btn primary compact" href={handoff.download_url} download={handoff.output_pdf_filename || 'inkdraft.pdf'}>
                <Download size={14} /> 下载 CLI 渲染手写 PDF
              </a>
            )}
            {handoff.packet_dir && (
              <button type="button" className="btn compact" onClick={() => void handleCopyPath(handoff.packet_dir)}>
                <Copy size={13} /> 复制本地包路径
              </button>
            )}
            {copiedNotice && <span className="inkdraft-hint">{copiedNotice}</span>}
          </div>
        </div>
      )}
    </div>
  )
}
