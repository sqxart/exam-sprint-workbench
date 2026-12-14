import { useEffect, useId, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { X } from 'lucide-react'

/** 让回调只操作发起请求时的弹窗与课程，包括关闭后再次打开同类弹窗的情况。 */
export function useCourseModal<Kind extends string>(courseSlug: string | undefined) {
  const modalSessionRef = useRef(0)
  const activeCourse = useRef<string | undefined | null>(courseSlug)
  const [modal, setModal] = useState<{ kind: Kind; session: number; courseSlug?: string } | null>(null)
  useLayoutEffect(() => {
    activeCourse.current = courseSlug
    return () => { activeCourse.current = null }
  }, [courseSlug])

  function changeModal(kind: Kind | null) {
    const session = ++modalSessionRef.current
    setModal(kind === null ? null : { kind, session, courseSlug })
  }
  function isCurrentModal() {
    // 空课表也能新建首门课程；主动切课会同时使会话序号失效。
    return modal !== null && modal.session === modalSessionRef.current && activeCourse.current !== null &&
      (modal.courseSlug === undefined || modal.courseSlug === activeCourse.current)
  }
  return { modal, changeModal, isCurrentModal }
}

/** 原生对话框限制焦点范围，支持 Esc、关闭按钮及关闭后恢复焦点。 */
export default function Modal({ title, onClose, children, className }: {
  title: string; onClose: () => void; children: ReactNode; className?: string
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const id = useId()
  useEffect(() => {
    const node = dialog.current
    const previousFocus = document.activeElement
    node?.showModal()
    return () => { node?.close(); if (previousFocus instanceof HTMLElement) previousFocus.focus() }
  }, [])
  return <dialog className={className ? `modal ${className}` : 'modal'} ref={dialog} aria-labelledby={id}
    onCancel={event => { event.preventDefault(); onClose() }}>
    <div className="modal-top"><h2 id={id}>{title}</h2><button type="button" className="icon-btn" onClick={onClose} aria-label="关闭弹窗"><X size={19}/></button></div>
    <div className="modal-body">{children}</div>
  </dialog>
}
