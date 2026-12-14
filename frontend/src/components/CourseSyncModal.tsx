import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import { api, coursePath } from '../api'
import type { BackgroundJobItem, CourseBindingItem, ExternalSyncConfig, ManifestImportResult } from '../types'
import { notifyJobEnqueued } from './BackgroundJobsDock'
import Modal from './Modal'

const configPath = '/api/inbox/sync-config'
const providerPattern = '[a-zA-Z0-9_\\x2d]{1,32}'
const validProvider = new RegExp(`^${providerPattern}$`)
const defaultProvider = 'chaoxing'

/** 同步设置与本地导入使用相同的解压依赖选项。 */
function Require7zCheckbox({ checked, onChange }: { checked: boolean; onChange: (checked: boolean) => void }) {
  return <label className="sync-modal-check"><input type="checkbox" checked={checked}
    onChange={e => onChange(e.target.checked)} /> 严格检查 7-Zip 解压依赖</label>
}

/** 全局设置和课程弹窗共用同步命令编辑及保存反馈。 */
export function ExternalSyncSettingsForm({ onLoaded, onSaved }: {
  onLoaded?: (cfg: ExternalSyncConfig) => void
  onSaved?: (cfg: ExternalSyncConfig) => void
} = {}) {
  const [config, setConfig] = useState<ExternalSyncConfig | null>(null)
  const [error, setError] = useState('')
  const [saved, setSaved] = useState(false)
  const [saving, setSaving] = useState(false)
  const [revision, setRevision] = useState(0)

  useEffect(() => {
    let active = true
    void api<ExternalSyncConfig>(configPath).then(cfg => {
      if (!active) return
      setConfig(cfg)
      onLoaded?.(cfg)
    }).catch((err: Error) => { if (active) setError(err.message) })
    return () => { active = false }
  }, [onLoaded, revision])

  /** 仅在能安全提交完整配置时保存，避免覆盖环境变量隐藏的本地模板。 */
  async function save(event: FormEvent) {
    event.preventDefault()
    if (!config || config.env_overridden || saving) return
    const command = config.command_template.trim()
    setSaved(false)
    setError('')
    if (command && !command.includes('{out_dir}')) {
      setError('同步命令模板必须包含 {out_dir}。')
      return
    }
    setSaving(true)
    try {
      const { provider, timeout_seconds, require_7z } = config
      const cfg = await api<ExternalSyncConfig>(configPath, 'PUT', {
        provider, timeout_seconds, require_7z,
        command_template: command,
      })
      setConfig(cfg)
      setSaved(true)
      onSaved?.(cfg)
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setSaving(false)
    }
  }

  if (!config) return error ? <div className="sync-modal-stack">
    <p className="error" role="alert">{error}</p>
    <button type="button" className="btn compact" onClick={() => { setError(''); setRevision(v => v + 1) }}>重新读取同步设置</button>
  </div> : <p role="status">正在读取同步设置…</p>

  return <form className="sync-modal-stack" onSubmit={save}>
    <fieldset className="sync-modal-stack" disabled={saving || config.env_overridden}>
      {config.env_overridden ? <p role="status">当前同步命令由环境变量 <code>COURSEHUB_SYNC_COMMAND</code> 接管</p> :
        <label className="field">外部同步命令模板
          <input value={config.command_template} maxLength={512} autoComplete="off"
            placeholder="例如：sync-cli export --course {course_id} --out {out_dir}"
            onChange={e => setConfig({ ...config, command_template: e.target.value })} />
          <small className="muted">支持 {'{out_dir} {course_id} {class_id} {course_slug} {semester} {provider}'}。模板必须包含 {'{out_dir}'}。</small>
        </label>}
      {config.credential_notice && <p className="sync-modal-warning" role="alert">{config.credential_notice}</p>}
      <div className="sync-modal-fields">
        <label className="field">平台标识
          <input required pattern={providerPattern} value={config.provider} onChange={e => setConfig({ ...config, provider: e.target.value })} />
        </label>
        <label className="field">超时时间（秒）
          <input type="number" required min={10} max={900} value={Number.isNaN(config.timeout_seconds) ? '' : config.timeout_seconds}
            onChange={e => setConfig({ ...config, timeout_seconds: e.target.valueAsNumber })} />
        </label>
      </div>
      <Require7zCheckbox checked={config.require_7z} onChange={checked => setConfig({ ...config, require_7z: checked })} />
      <div className="sync-modal-actions"><button type="submit" className="btn compact">{saving ? '正在保存…' : '保存同步设置'}</button></div>
    </fieldset>
    {error && <p className="error" role="alert">{error}</p>}
    {saved && <p className="sync-modal-success" role="status">同步设置已保存。</p>}
  </form>
}

const activeStatuses = new Set(['PENDING', 'RUNNING'])
const statusLabels = { PENDING: '排队中', RUNNING: '处理中', FAILED: '任务失败', CANCELLED: '任务已取消', INTERRUPTED: '任务已中断' }

/** 两类入队任务使用相同反馈，完成后给出资料变更明细。 */
function SyncJobResult({ job }: { job: BackgroundJobItem }) {
  if (job.status === 'COMPLETED') {
    const result = job.result as Partial<ManifestImportResult> | undefined
    const stats = [
      ['新增', result?.created], ['更新', result?.updated], ['跳过', result?.skipped],
      ['移除', result?.tombstoned], ['已解压归档', result?.archives_extracted],
    ] as const
    return <section className="sync-modal-result sync-modal-stack" aria-label="导入结果">
      <strong className="sync-modal-success" role="status">{result?.partial_from_sync ? '已导入部分同步结果' : '资料导入完成'}</strong>
      <dl className="sync-modal-stats">{stats.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value ?? 0}</dd></div>)}</dl>
      {!!result?.warnings?.length && <div><strong>警告</strong><ul>{result.warnings.map((warning, i) => <li key={i}>{warning}</li>)}</ul></div>}
      {!!result?.errors?.length && <div><strong>导入异常</strong><ul>{result.errors.map(({ item_id, reason }, i) =>
        <li key={i}>{item_id && `${item_id} · `}{reason || '未提供错误详情'}</li>)}</ul></div>}
    </section>
  }

  const errorType = job.result?.error_type
  const requiresAttention = job.status === 'FAILED' && (errorType === 'AUTH_CHALLENGE' || errorType === 'ANTI_SPIDER')
  return <section className={requiresAttention ? 'sync-modal-warning sync-modal-stack' : 'sync-modal-result sync-modal-stack'}
    role={job.status === 'FAILED' ? 'alert' : 'status'}>
    <strong>{statusLabels[job.status]}</strong>
    <p>{job.error_text || job.message}</p>
    {requiresAttention && <p>需人工登录续期或稍后再试，系统不会自动重连。</p>}
    {job.status === 'RUNNING' && job.progress_total > 0 &&
      <progress aria-label="任务进度" max={job.progress_total} value={job.progress_current} />}
  </section>
}

/** 在任务终态关闭流，连接中断时改用单任务查询。 */
function useSyncJobTracking(jobId: string | undefined, onSnapshot: (job: BackgroundJobItem) => void) {
  const snapshotRef = useRef(onSnapshot)
  useEffect(() => { snapshotRef.current = onSnapshot }, [onSnapshot])

  useEffect(() => {
    if (!jobId) return
    const path = `/api/jobs/${encodeURIComponent(jobId)}`
    let active = true
    let source: EventSource | undefined
    let timer: number | undefined
    let polling = false

    /** 防止终态与最后一帧触发重复刷新。 */
    function accept(snapshot: BackgroundJobItem) {
      if (!active || snapshot.id !== jobId) return
      if (!activeStatuses.has(snapshot.status)) {
        active = false
        source?.close()
        window.clearTimeout(timer)
      }
      snapshotRef.current(snapshot)
    }

    /** 串行轮询，避免慢请求叠加。 */
    async function poll() {
      if (!active) return
      try { accept(await api<BackgroundJobItem>(path)) } catch { /* 本地服务恢复后继续读取。 */ }
      if (active) timer = window.setTimeout(poll, 1500)
    }

    /** 把流连接释放后再切换到查询接口。 */
    function fallback() {
      source?.close()
      if (!active || polling) return
      polling = true
      void poll()
    }

    if (typeof EventSource === 'function') {
      source = new EventSource(`${path}/stream`)
      const onFrame = (event: MessageEvent<string>) => {
        try { accept(JSON.parse(event.data) as BackgroundJobItem) } catch { fallback() }
      }
      source.addEventListener('progress', onFrame)
      source.addEventListener('done', (event: MessageEvent<string>) => {
        onFrame(event)
        // 流到达服务端时限时，也可能以进行中状态结束。
        fallback()
      })
      source.onerror = fallback
    } else {
      fallback()
    }
    return () => {
      active = false
      source?.close()
      window.clearTimeout(timer)
    }
  }, [jobId])
}

type BindingDraft = Pick<CourseBindingItem, 'provider' | 'external_course_id' | 'external_class_id' | 'semester'>

/** 在同一弹窗配置课程绑定、提交后台任务并查看导入结果。 */
export default function CourseSyncModal({ courseSlug, courseName, onClose, onSynced }: {
  courseSlug: string
  courseName: string
  onClose: () => void
  onSynced: () => Promise<void> | void
}) {
  const [tab, setTab] = useState<'sync' | 'manifest'>('sync')
  const [bindings, setBindings] = useState<CourseBindingItem[]>([])
  const [bindingsRevision, setBindingsRevision] = useState(0)
  const [bindingError, setBindingError] = useState('')
  const [draft, setDraft] = useState<BindingDraft | null>(null)
  const [config, setConfig] = useState<ExternalSyncConfig | null>(null)
  const [bundleDir, setBundleDir] = useState('')
  const [require7z, setRequire7z] = useState(false)
  const [savingBinding, setSavingBinding] = useState(false)
  const [bindingSaved, setBindingSaved] = useState(false)
  const [queueing, setQueueing] = useState(false)
  const [job, setJob] = useState<BackgroundJobItem | null>(null)
  const [error, setError] = useState('')
  const settingsDetails = useRef<HTMLDetailsElement>(null)

  const bindingsPath = coursePath(courseSlug, 'bindings')
  const provider = config?.provider || defaultProvider
  const preferred = bindings.find(item => item.provider === provider) ?? bindings[0]
  const binding = draft ?? preferred ?? { provider, external_course_id: '', external_class_id: '', semester: '' }
  const configured = !!(config?.env_overridden || config?.command_template.trim())
  const working = queueing || !!(job && activeStatuses.has(job.status))

  /** 初次读取后确定默认展开状态，保存时保留用户的展开选择。 */
  const loadConfig = useCallback((cfg: ExternalSyncConfig) => {
    setConfig(cfg)
    if (settingsDetails.current) settingsDetails.current.open = !cfg.env_overridden && !cfg.command_template.trim()
  }, [])

  useEffect(() => {
    let active = true
    void api<{ bindings: CourseBindingItem[] }>(bindingsPath).then(res => {
      if (active) {
        setBindings(res.bindings)
        setBindingError('')
      }
    })
      .catch((err: Error) => { if (active) setBindingError(err.message) })
    return () => { active = false }
  }, [bindingsPath, bindingsRevision])

  /** 保存和同步共用去除首尾空格后的绑定字段。 */
  function bindingPayload(): BindingDraft {
    return {
      provider: binding.provider.trim(), external_course_id: binding.external_course_id.trim(),
      external_class_id: binding.external_class_id.trim(), semester: binding.semester.trim(),
    }
  }

  /** 修改字段后清除上一次保存提示。 */
  function editBinding(patch: Partial<BindingDraft>) {
    setDraft({ ...binding, ...patch })
    setBindingSaved(false)
  }

  /** 绑定可独立保存，无需预先配置同步命令。 */
  async function saveBinding(event: FormEvent) {
    event.preventDefault()
    const payload = bindingPayload()
    if (!payload.external_course_id || savingBinding || working) return
    setBindingError('')
    setBindingSaved(false)
    setSavingBinding(true)
    try {
      const saved = await api<CourseBindingItem>(bindingsPath, 'PUT', payload)
      setDraft(saved)
      setBindingSaved(true)
      setBindingsRevision(v => v + 1)
    } catch (err) {
      setBindingError((err as Error).message)
    } finally {
      setSavingBinding(false)
    }
  }

  /** 只在收到后台任务后通知全局浮层并启动弹窗跟踪。 */
  async function enqueue(path: string, body: unknown) {
    if (working || savingBinding) return
    setError('')
    setJob(null)
    setQueueing(true)
    try {
      const queued = await api<BackgroundJobItem>(path, 'POST', body)
      notifyJobEnqueued(queued)
      setJob(queued)
      if (tab === 'sync') setBindingsRevision(v => v + 1)
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setQueueing(false)
    }
  }

  useSyncJobTracking(job?.id, snapshot => {
    setJob(snapshot)
    if (snapshot.status === 'COMPLETED') {
      void (async () => { await onSynced() })().catch((err: Error) => setError(`资料已导入，刷新失败。${err.message}`))
    }
  })

  return <Modal title={`同步与导入课程资料 · ${courseName}`} onClose={onClose} className="sync-modal">
    <div className="sync-modal-stack">
      <div className="segmented sync-modal-tabs" role="group" aria-label="资料来源">
        <button type="button" aria-pressed={tab === 'sync'} onClick={() => setTab('sync')}>一键增量同步</button>
        <button type="button" aria-pressed={tab === 'manifest'} onClick={() => setTab('manifest')}>导入本地资料包 (Manifest)</button>
      </div>
      <div hidden={tab !== 'sync'}>
        <div className="sync-modal-stack">
          <form className="sync-modal-stack" onSubmit={saveBinding}>
            <fieldset className="sync-modal-stack" disabled={working || savingBinding}>
              <legend>课程绑定</legend>
              {bindings.length > 0 ? <div className="sync-modal-actions" aria-label="已保存绑定">
                {bindings.map(item => <button type="button" key={item.id} className="btn compact"
                  onClick={() => { setDraft(item); setBindingSaved(false) }}>
                  {item.provider} · {item.external_course_id}{item.external_class_id && ` / ${item.external_class_id}`}
                </button>)}
              </div> : <p className="muted">可填写外部课程 ID 建立绑定。</p>}
              <div className="sync-modal-fields">
                <label className="field">外部课程 ID<input required value={binding.external_course_id} onChange={e => editBinding({ external_course_id: e.target.value })} /></label>
                <label className="field">外部班级 ID（选填）<input value={binding.external_class_id} onChange={e => editBinding({ external_class_id: e.target.value })} /></label>
                <label className="field">平台标识<input required pattern={providerPattern} value={binding.provider} onChange={e => editBinding({ provider: e.target.value })} /></label>
                <label className="field">学期（选填）<input value={binding.semester} onChange={e => editBinding({ semester: e.target.value })} /></label>
              </div>
              <div className="sync-modal-actions"><button type="submit" className="btn compact" disabled={!binding.external_course_id.trim()}>
                {savingBinding ? '正在保存…' : '保存课程绑定'}
              </button></div>
            </fieldset>
            {bindingSaved && <p className="sync-modal-success" role="status">课程绑定已保存。</p>}
            {bindingError && <p className="error" role="alert">{bindingError}</p>}
          </form>
          <details className="sync-modal-details" ref={settingsDetails}>
            <summary>外部同步设置</summary>
            <ExternalSyncSettingsForm onLoaded={loadConfig} onSaved={setConfig} />
          </details>
          <div className="sync-modal-actions">
            <button type="button" className="btn primary" disabled={working || savingBinding || !configured ||
              !validProvider.test(binding.provider.trim())}
              onClick={() => {
                const payload = bindingPayload()
                void enqueue(coursePath(courseSlug, 'inbox/sync?async_mode=true'),
                  payload.external_course_id ? payload : { provider: payload.provider })
              }}>
              {queueing ? '正在提交…' : '一键增量同步并导入'}
            </button>
          </div>
        </div>
      </div>
      <form hidden={tab !== 'manifest'} onSubmit={e => {
        e.preventDefault()
        if (bundleDir.trim()) void enqueue('/api/courses/import-manifest?async_mode=true', {
          bundle_dir: bundleDir.trim(), course_slug: courseSlug, require_7z: require7z,
        })
      }}>
        <fieldset className="sync-modal-stack" disabled={working || savingBinding}>
          <label className="field">资料包目录
            <input required value={bundleDir} onChange={e => setBundleDir(e.target.value)} />
            <small className="muted">填写包含 <code>manifest.json</code> 和 <code>blobs/</code> 的本地目录路径。</small>
          </label>
          <Require7zCheckbox checked={require7z} onChange={setRequire7z} />
          <div className="sync-modal-actions"><button type="submit" className="btn primary" disabled={!bundleDir.trim()}>
            {queueing ? '正在提交…' : '开始导入'}
          </button></div>
        </fieldset>
      </form>
      {job && <SyncJobResult job={job} />}
      {error && <p className="error" role="alert">{error}</p>}
    </div>
  </Modal>
}
