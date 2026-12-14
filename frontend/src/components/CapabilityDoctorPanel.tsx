import { useEffect, useState } from 'react'
import { AlertTriangle, Check, CheckCircle2, Copy, RefreshCw, XCircle } from 'lucide-react'
import { api, copyText } from '../api'
import type { CapabilitiesResponse, CapabilityItem } from '../types'

const STATUS_META: Record<CapabilityItem['status'], { label: string; cls: string }> = {
  green: { label: '就绪', cls: 'cap-green' },
  yellow: { label: '部分可用', cls: 'cap-yellow' },
  red: { label: '未安装（已降级）', cls: 'cap-red' },
}

/** 应用内环境体检与能力面板：明确告知零安装基础能力完全可用，以及每项工具的纯本地降级策略。 */
export default function CapabilityDoctorPanel() {
  const [data, setData] = useState<CapabilitiesResponse | null>(null)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const [copiedId, setCopiedId] = useState('')
  const [copyError, setCopyError] = useState<{ id: string; message: string } | null>(null)

  async function load() {
    setLoading(true)
    setError('')
    setCopyError(null)
    try {
      setData(await api<CapabilitiesResponse>('/api/system/capabilities'))
    } catch (err) {
      setError(err instanceof Error ? err.message : '能力体检读取失败')
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    void load()
  }, [])

  async function copyCmd(item: CapabilityItem) {
    if (!item.command_hint) return
    setCopyError(null)
    setCopiedId('')
    try {
      await copyText(item.command_hint)
      setCopiedId(item.id)
      window.setTimeout(() => setCopiedId(curr => (curr === item.id ? '' : curr)), 2000)
    } catch (cause) {
      setCopyError({ id: item.id, message: cause instanceof Error ? cause.message : '复制失败，请重试。' })
    }
  }

  if (loading && !data) return <p className="muted" role="status">正在检测本地运行环境…</p>
  if (error) {
    return (
      <div className="error feedback-bar" role="alert">
        <span>{error}</span>
        <button type="button" className="btn compact" onClick={() => void load()}>重试</button>
      </div>
    )
  }
  if (!data) return null

  return (
    <section className="cap-panel">
      <div className="cap-summary">
        <div>
          <strong>本地核心功能已完全就绪（零配置离线可用）</strong>
          <p className="muted">
            已就绪 {data.summary.green}/{data.summary.total} 项可选增强工具；缺失外部工具时，系统会自动切换为纯本地降级方案。
          </p>
        </div>
        <button type="button" className="btn compact" onClick={() => void load()} disabled={loading}>
          <RefreshCw size={14} /> 重新检测
        </button>
      </div>

      <ul className="cap-list">
        {data.items.map(item => {
          const meta = STATUS_META[item.status]
          const Icon = item.status === 'green' ? CheckCircle2 : item.status === 'yellow' ? AlertTriangle : XCircle
          return (
            <li key={item.id} className={`cap-card ${meta.cls}`}>
              <div className="cap-card-head">
                <span className="cap-title">
                  <Icon size={16} />
                  <strong>{item.name}</strong>
                </span>
                <span className={`cap-badge ${meta.cls}`}>
                  {meta.label}{item.version ? ` · ${item.version}` : ''}
                </span>
              </div>
              <p className="cap-fallback"><strong>本地降级方案：</strong>{item.fallback_strategy}</p>
              {item.affected_features.length > 0 && (
                <p className="muted cap-affected">受影响高级能力：{item.affected_features.join('、')}</p>
              )}
              {item.status !== 'green' && (
                <div className="cap-install-row">
                  <small className="muted">{item.install_guide}</small>
                  {item.command_hint && (
                    <button type="button" className="btn compact" onClick={() => void copyCmd(item)}>
                      {copiedId === item.id ? <><Check size={13} /> 已复制</> : <><Copy size={13} /> 复制命令</>}
                    </button>
                  )}
                </div>
              )}
              {copyError?.id === item.id && <p className="error" role="alert">{copyError.message}</p>}
            </li>
          )
        })}
      </ul>
    </section>
  )
}
