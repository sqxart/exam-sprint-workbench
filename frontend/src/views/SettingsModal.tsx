import { useEffect, useState, type FormEvent } from 'react'
import { Check, Database, FolderOpen, KeyRound, Save } from 'lucide-react'
import CapabilityDoctorPanel from '../components/CapabilityDoctorPanel'
import { ExternalSyncSettingsForm } from '../components/CourseSyncModal'
import Modal from '../components/Modal'
import { api } from '../api'
import type { ByomSettingsPublic as Settings, ByomSettingsUpdateRequest, CaptureGuide as Guide } from '../types'
import '../styles/bili-settings.css'

export type SettingsTab = 'model' | 'sync' | 'capture' | 'doctor'

/** 模型配置只读取脱敏状态，新输入的密钥仅保存在弹窗状态中。 */
function ModelSettings({ onSaved }: { onSaved: () => void }) {
  const [settings, setSettings] = useState<Settings | null>(null)
  const [apiKey, setApiKey] = useState('')
  const [clearKey, setClearKey] = useState(false)
  const [error, setError] = useState('')
  const [saved, setSaved] = useState(false)
  const [saving, setSaving] = useState(false)
  const [revision, setRevision] = useState(0)
  useEffect(() => {
    let live = true
    setError('')
    void api<Settings>('/api/settings/byom').then(data => { if (live) setSettings(data) })
      .catch(() => { if (live) setError('模型设置读取失败，请确认本地服务已启动后重试。') })
    return () => { live = false }
  }, [revision])
  async function save(event: FormEvent) {
    event.preventDefault()
    if (!settings || saving) return
    setSaving(true); setSaved(false); setError('')
    const body: ByomSettingsUpdateRequest = {
      provider: settings.provider, base_url: settings.base_url.trim(), model: settings.model.trim(), timeout_seconds: settings.timeout_seconds,
      ...(clearKey ? { clear_api_key: true } : apiKey.trim() ? { api_key: apiKey.trim() } : {}),
    }
    try {
      const data = await api<Settings>('/api/settings/byom', 'PUT', body)
      setSettings(data); setApiKey(''); setClearKey(false); setSaved(true); onSaved()
    } catch (cause) {
      // API 客户端对模型设置错误使用本地提示，避免展示响应中的提交字段。
      setError(cause instanceof Error ? cause.message : '保存模型设置失败，请重试。')
    } finally { setSaving(false) }
  }
  if (!settings) return <div className="settings-loading">{error ? <><p className="error" role="alert">{error}</p><button className="btn" onClick={() => setRevision(n => n + 1)}>重新读取</button></> : <p role="status">正在读取模型设置…</p>}</div>
  return <form onSubmit={save} onChange={() => setSaved(false)} className="settings-form">
    <p className="settings-intro"><Database size={17} /><span>不填任何 Key 也能离线跑通全流程。需要调用自己的模型时，可在下方配置。</span></p>
    <fieldset disabled={saving}>
      <label className="field">模型服务<select value={settings.provider} onChange={e => {
        const nextProvider = e.target.value as Settings['provider']
        setSettings({ ...settings, provider: nextProvider, base_url: nextProvider === settings.provider ? settings.base_url : '' })
        if (nextProvider !== settings.provider) { setApiKey(''); setClearKey(false) }
      }}>
        <option value="none">离线模式</option><option value="openai_compatible">OpenAI 兼容服务</option><option value="gemini">Gemini</option><option value="ollama">Ollama 本地模型</option>
      </select></label>
      {settings.provider !== 'none' && <>
        <label className="field">服务地址<input type="url" value={settings.base_url} placeholder="留空使用该服务的默认地址" onChange={e => setSettings({ ...settings, base_url: e.target.value })} /></label>
        <div className="settings-pair"><label className="field">模型名称<input value={settings.model} onChange={e => setSettings({ ...settings, model: e.target.value })} placeholder="填写模型标识" /></label>
          <label className="field">超时（秒）<input type="number" min={1} max={600} required value={settings.timeout_seconds || ''} onChange={e => setSettings({ ...settings, timeout_seconds: Number(e.target.value) })} /></label></div>
        <label className="field">API Key<input type="password" autoComplete="new-password" spellCheck={false} disabled={clearKey} value={apiKey} placeholder={settings.has_api_key ? '留空保留已保存的密钥' : '可选'} onChange={e => setApiKey(e.target.value)} /></label>
      </>}
      <div className="settings-key-state"><KeyRound size={16} /><span>{settings.has_api_key ? `已保存密钥 · ${settings.api_key_hint || '已脱敏'}` : '未保存密钥'}</span></div>
      {settings.credential_notice && <p className="settings-hint" role="status">{settings.credential_notice}</p>}
      {settings.has_api_key && <label className="settings-check"><input type="checkbox" checked={clearKey} onChange={e => { setClearKey(e.target.checked); if (e.target.checked) setApiKey('') }} />保存时清除已有密钥</label>}
    </fieldset>
    {error && <p className="error" role="alert">{error}</p>}
    <div className="settings-actions">{saved && <span className="bili-notice" role="status"><Check size={15} />设置已保存</span>}<button className="btn primary" disabled={saving}><Save size={16} />{saving ? '保存中…' : '保存设置'}</button></div>
  </form>
}

/** 从本地服务加载当前版本的课堂回放采集步骤与只读路径。 */
function CaptureGuide() {
  const [guide, setGuide] = useState<Guide | null>(null)
  const [error, setError] = useState('')
  const [revision, setRevision] = useState(0)
  useEffect(() => {
    let live = true
    setError('')
    void api<Guide>('/api/settings/capture-guide').then(data => { if (live) setGuide(data) })
      .catch(() => { if (live) setError('采集向导读取失败，请检查本地服务后重试。') })
    return () => { live = false }
  }, [revision])
  if (!guide) return <div className="settings-loading">{error ? <><p className="error" role="alert">{error}</p><button className="btn" onClick={() => setRevision(n => n + 1)}>重新读取</button></> : <p role="status">正在读取采集步骤…</p>}</div>
  return <section className="settings-guide">
    <h3>{guide.title}</h3>
    <div className="settings-guide-path"><FolderOpen size={17} /><div><strong>课堂回放只读目录</strong><code>{guide.readonly_replay_root}</code></div></div>
    <p className="muted">工作台只读扫描原始资料。采集完成后，进入考纲矩阵同步课堂回放。</p>
    <ol>{guide.steps.map(step => <li key={step.step} value={step.step}><strong>{step.title}</strong><p>{step.detail}</p>{step.command_or_hint && <p className="settings-hint">{step.command_or_hint}</p>}</li>)}</ol>
    {guide.sync_tip && <p className="settings-intro">{guide.sync_tip}</p>}
  </section>
}

/** 模型设置、采集向导与环境体检在同一弹窗切换，保留已输入的连接参数。 */
export default function SettingsModal({
  onClose, onSaved, initialTab = 'model',
}: { onClose: () => void; onSaved: () => void; initialTab?: SettingsTab }) {
  const [tab, setTab] = useState<SettingsTab>(initialTab)
  const [syncVisited, setSyncVisited] = useState(initialTab === 'sync')
  const [guideVisited, setGuideVisited] = useState(initialTab === 'capture')
  const [doctorVisited, setDoctorVisited] = useState(initialTab === 'doctor')
  return <Modal title="工作台设置与环境体检" onClose={onClose}>
    <div className="settings-body"><div className="segmented settings-tabs" role="group" aria-label="设置分类">
      <button type="button" aria-pressed={tab === 'model'} onClick={() => setTab('model')}>BYOM 模型配置</button>
      <button type="button" aria-pressed={tab === 'sync'} onClick={() => { setSyncVisited(true); setTab('sync') }}>资料同步</button>
      <button type="button" aria-pressed={tab === 'capture'} onClick={() => { setGuideVisited(true); setTab('capture') }}>回放采集向导</button>
      <button type="button" aria-pressed={tab === 'doctor'} onClick={() => { setDoctorVisited(true); setTab('doctor') }}>环境体检</button>
    </div>
    <div hidden={tab !== 'model'}><ModelSettings onSaved={onSaved} /></div>
    {syncVisited && <div hidden={tab !== 'sync'}><ExternalSyncSettingsForm /></div>}
    {guideVisited && <div hidden={tab !== 'capture'}><CaptureGuide /></div>}
    {doctorVisited && <div hidden={tab !== 'doctor'}><CapabilityDoctorPanel /></div>}</div>
  </Modal>
}
