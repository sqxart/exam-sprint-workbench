import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { ChevronDown, ChevronUp, LoaderCircle, RotateCw, X } from 'lucide-react'
import { api } from '../api'
import type { BackgroundJobItem } from '../types'

const ACTIVE = new Set(['PENDING', 'RUNNING'])
const RECOVERABLE = new Set(['INTERRUPTED', 'FAILED'])

const STATUS_LABEL: Record<string, string> = {
  PENDING: '排队中',
  RUNNING: '处理中',
  COMPLETED: '已完成',
  FAILED: '失败',
  INTERRUPTED: '已中断',
  CANCELLED: '已取消',
}

/** 供子视图入队后主动通知右下角浮层立刻挂载并订阅 SSE。 */
export function notifyJobEnqueued(job?: BackgroundJobItem) {
  window.dispatchEvent(new CustomEvent('coursehub:job-enqueued', { detail: job }))
}

/** 右下角轻量任务进度浮层：自动订阅活跃任务的 SSE 进度流并支持一键续跑。 */
export default function BackgroundJobsDock() {
  const [jobs, setJobs] = useState<BackgroundJobItem[]>([])
  const [trackedIds, setTrackedIds] = useState<Record<string, boolean>>({})
  const [dismissedIds, setDismissedIds] = useState<Record<string, boolean>>({})
  const [collapsed, setCollapsed] = useState(false)
  const sourcesRef = useRef<Record<string, EventSource>>({})

  const upsertJob = useCallback((incoming: BackgroundJobItem) => {
    if (ACTIVE.has(incoming.status)) {
      setTrackedIds(prev => (prev[incoming.id] ? prev : { ...prev, [incoming.id]: true }))
    }
    setJobs(prev => {
      const rest = prev.filter(item => item.id !== incoming.id)
      return [incoming, ...rest].sort((a, b) => b.created_at.localeCompare(a.created_at)).slice(0, 8)
    })
  }, [])

  const loadJobs = useCallback(async () => {
    try {
      const list = await api<BackgroundJobItem[]>('/api/jobs?limit=8')
      setJobs(list)
      setTrackedIds(prev => {
        const next = { ...prev }
        for (const item of list) {
          if (ACTIVE.has(item.status) || RECOVERABLE.has(item.status)) next[item.id] = true
        }
        return next
      })
    } catch {
      /* 初次轮询失败时保持静默，避免打断主工作区浏览。 */
    }
  }, [])

  useEffect(() => {
    void loadJobs()
    const onEnqueued = (event: Event) => {
      const custom = event as CustomEvent<BackgroundJobItem | undefined>
      if (custom.detail?.id) {
        const id = custom.detail.id
        setDismissedIds(prev => ({ ...prev, [id]: false }))
        setTrackedIds(prev => ({ ...prev, [id]: true }))
        upsertJob(custom.detail)
      } else {
        void loadJobs()
      }
    }
    window.addEventListener('coursehub:job-enqueued', onEnqueued)
    return () => window.removeEventListener('coursehub:job-enqueued', onEnqueued)
  }, [loadJobs, upsertJob])

  useEffect(() => {
    const activeIds = new Set(jobs.filter(job => ACTIVE.has(job.status)).map(job => job.id))
    for (const [id, es] of Object.entries(sourcesRef.current)) {
      if (!activeIds.has(id)) {
        es.close()
        delete sourcesRef.current[id]
      }
    }
    for (const id of activeIds) {
      if (sourcesRef.current[id]) continue
      const es = new EventSource(`/api/jobs/${encodeURIComponent(id)}/stream`)
      const handleFrame = (evt: MessageEvent) => {
        try {
          const payload = JSON.parse(evt.data) as BackgroundJobItem
          upsertJob(payload)
          if (!ACTIVE.has(payload.status)) {
            es.close()
            delete sourcesRef.current[id]
          }
        } catch {
          /* 忽略单帧解析异常，等待下一帧或关闭。 */
        }
      }
      es.addEventListener('progress', handleFrame)
      es.addEventListener('done', handleFrame)
      es.onerror = () => {
        es.close()
        delete sourcesRef.current[id]
        window.setTimeout(() => { void loadJobs() }, 2000)
      }
      sourcesRef.current[id] = es
    }
  }, [jobs, upsertJob])

  useEffect(() => () => {
    for (const es of Object.values(sourcesRef.current)) es.close()
    sourcesRef.current = {}
  }, [])

  const visibleJobs = useMemo(
    () => jobs.filter(job => (ACTIVE.has(job.status) || RECOVERABLE.has(job.status) || trackedIds[job.id]) && !dismissedIds[job.id]),
    [dismissedIds, jobs, trackedIds],
  )

  if (visibleJobs.length === 0) return null
  const activeCount = visibleJobs.filter(job => ACTIVE.has(job.status)).length

  async function handleResume(jobId: string) {
    try {
      const updated = await api<BackgroundJobItem>(`/api/jobs/${encodeURIComponent(jobId)}/resume`, 'POST')
      upsertJob(updated)
    } catch {
      void loadJobs()
    }
  }

  return <aside className="jobs-dock" aria-label="后台任务队列">
    <div className="jobs-dock-head">
      <span className="jobs-dock-head-title">
        {activeCount > 0 && <LoaderCircle size={14} className="spin" />}
        <span>后台任务 ({activeCount > 0 ? `${activeCount} 进行中` : `${visibleJobs.length} 待处理`})</span>
      </span>
      <span className="jobs-dock-actions">
        <button type="button" className="icon-btn" aria-label={collapsed ? '展开任务浮层' : '收起任务浮层'}
          onClick={() => setCollapsed(v => !v)}>
          {collapsed ? <ChevronUp size={15} /> : <ChevronDown size={15} />}
        </button>
      </span>
    </div>
    {!collapsed && <div className="jobs-dock-list">
      {visibleJobs.map(job => {
        const total = Math.max(1, job.progress_total)
        const pct = job.status === 'COMPLETED' ? 100 : Math.min(100, Math.round((job.progress_current / total) * 100))
        const statusClass = ACTIVE.has(job.status) ? 'is-active' : job.status === 'COMPLETED' ? 'is-done' : 'is-warn'
        return <div className="jobs-dock-item" key={job.id}>
          <div className="jobs-dock-row">
            <span className="jobs-dock-title">{job.title}</span>
            <span className={`jobs-dock-status ${statusClass}`}>{STATUS_LABEL[job.status] ?? job.status}</span>
          </div>
          <div className="jobs-dock-bar" role="progressbar" aria-valuenow={pct} aria-valuemin={0} aria-valuemax={100}>
            <div className="jobs-dock-fill" style={{ width: `${pct}%` }} />
          </div>
          <div className="jobs-dock-row">
            <span className="jobs-dock-msg">{job.message || job.error_text || '等待处理'}</span>
            {RECOVERABLE.has(job.status) && <button type="button" className="btn compact" onClick={() => void handleResume(job.id)}>
              <RotateCw size={12} />续跑
            </button>}
            {!ACTIVE.has(job.status) && !RECOVERABLE.has(job.status) && <button type="button" className="icon-btn"
              aria-label="关闭任务提示" onClick={() => setDismissedIds(prev => ({ ...prev, [job.id]: true }))}>
              <X size={13} />
            </button>}
          </div>
        </div>
      })}
    </div>}
  </aside>
}
