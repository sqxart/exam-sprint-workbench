import { useState, type ReactNode } from 'react'
import { createPortal } from 'react-dom'
import { Download } from 'lucide-react'
import Modal from './Modal'

/** 使用同一个原生对话框预览 PDF 或原图。 */
export default function PdfPreviewModal({ url, title, downloadUrl, onClose, kind = 'pdf' }: {
  url: string; title: string; downloadUrl?: string; onClose: () => void; kind?: 'pdf' | 'image'
}) {
  const [imageFailed, setImageFailed] = useState(false)
  return <Modal title={title} onClose={onClose} className="document-preview-modal">
    {downloadUrl && <div className="document-preview-actions">
      <a className="btn compact" href={downloadUrl} download>
        <Download size={15} />{kind === 'pdf' ? '下载 PDF' : '下载原图'}
      </a>
    </div>}
    {kind === 'pdf' ? <iframe className="kb-pdf-iframe" title={title} src={url} />
      : imageFailed ? <p className="error" role="alert">无法读取原图。</p>
      : <img className="document-preview-image" src={url} alt={title} onError={() => setImageFailed(true)} />}
  </Modal>
}

/** 点击缩略图时在应用内打开原图，关闭后回到触发按钮。 */
export function ImagePreviewButton({ url, title, className, children }: {
  url: string; title: string; className?: string; children: ReactNode
}) {
  const [open, setOpen] = useState(false)
  return <>
    <button type="button" className={['image-preview-button', className].filter(Boolean).join(' ')}
      aria-label={`查看原图 · ${title}`} onClick={() => setOpen(true)}>{children}</button>
    {open && createPortal(
      <PdfPreviewModal kind="image" url={url} title={title} downloadUrl={url} onClose={() => setOpen(false)} />,
      document.body,
    )}
  </>
}
