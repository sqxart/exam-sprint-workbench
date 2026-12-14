import { useId, useRef, useState, type KeyboardEvent, type PointerEvent } from 'react'
import type { PastExamPageItem, PastExamPageProcessRequest } from '../types'

type Corners = NonNullable<PastExamPageProcessRequest['corners']>
const labels = ['左上', '右上', '右下', '左下']
const clamp = (coordinate: number) => Math.max(0, Math.min(1, coordinate))

/** 以原图的实际显示边界计算归一化坐标，使拖动、点选和键盘共用同一组角点。 */
export default function CornerEditorCanvas({ page, corners, disabled, onChange }: {
  page: PastExamPageItem; corners: Corners; disabled: boolean; onChange: (corners: Corners) => void
}) {
  const frame = useRef<HTMLDivElement>(null)
  const drag = useRef<{ activePointerId: number; index: number; offsetX: number; offsetY: number } | null>(null)
  const [selected, setSelected] = useState<number | null>(null)
  const [imageFailed, setImageFailed] = useState(false)
  const locked = disabled || imageFailed
  const hint = useId()

  function move(index: number, x: number, y: number) {
    const next: Corners = [...corners]
    next[index] = [clamp(x), clamp(y)]
    onChange(next)
  }

  function begin(event: PointerEvent<HTMLButtonElement>, index: number) {
    const bounds = frame.current?.getBoundingClientRect()
    if (locked || drag.current || event.button !== 0 || !bounds?.width || !bounds.height) return
    event.currentTarget.focus({ preventScroll: true })
    event.currentTarget.setPointerCapture(event.pointerId)
    setSelected(index)
    // 记住指尖相对控点中心的像素偏移，拖动时按当前图框的位置与尺寸换算。
    drag.current = { activePointerId: event.pointerId, index,
      offsetX: event.clientX - bounds.left - corners[index][0] * bounds.width,
      offsetY: event.clientY - bounds.top - corners[index][1] * bounds.height }
  }

  function follow(event: PointerEvent<HTMLButtonElement>) {
    const held = drag.current
    const bounds = frame.current?.getBoundingClientRect()
    if (locked || !held || held.activePointerId !== event.pointerId || !bounds?.width || !bounds.height) return
    move(held.index, (event.clientX - bounds.left - held.offsetX) / bounds.width,
      (event.clientY - bounds.top - held.offsetY) / bounds.height)
  }

  function release(event: PointerEvent<HTMLButtonElement>) {
    if (drag.current?.activePointerId !== event.pointerId) return
    drag.current = null
    if (event.currentTarget.hasPointerCapture(event.pointerId)) event.currentTarget.releasePointerCapture(event.pointerId)
  }

  function nudge(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    const directions: Record<string, [number, number]> = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }
    const direction = directions[event.key]
    if (!direction || locked) return
    event.preventDefault()
    const step = event.shiftKey ? 0.01 : 0.001
    move(index, corners[index][0] + direction[0] * step, corners[index][1] + direction[1] * step)
  }

  return <>
    {imageFailed && <p className="error" role="alert">第 {page.page_num} 页原图加载失败，暂时无法调整四角。请重新打开本页。</p>}
    <div className="exam-corner-frame" ref={frame}>
      <img src={page.original_image_url} width={page.width} height={page.height} draggable={false}
        alt={`第 ${page.page_num} 页原图`} onLoad={() => setImageFailed(false)}
        onError={() => { drag.current = null; setSelected(null); setImageFailed(true) }} onClick={event => {
          if (locked || drag.current || selected === null) return
          const bounds = event.currentTarget.getBoundingClientRect()
          move(selected, (event.clientX - bounds.left) / bounds.width, (event.clientY - bounds.top) / bounds.height)
        }} />
      <svg className="exam-corner-lines" viewBox="0 0 1 1" preserveAspectRatio="none" aria-hidden="true">
        <polygon points={corners.map(point => point.join(',')).join(' ')} fill="none" stroke="var(--panel)"
          strokeWidth="5" vectorEffect="non-scaling-stroke" />
        <polygon points={corners.map(point => point.join(',')).join(' ')} fill="none" stroke="var(--accent)"
          strokeWidth="2" vectorEffect="non-scaling-stroke" />
      </svg>
      {corners.map(([x, y], index) => <button key={index} type="button" disabled={locked}
        className="exam-corner-handle" data-index={index} style={{ left: `${x * 100}%`, top: `${y * 100}%` }}
        aria-pressed={index === selected} aria-describedby={hint}
        aria-label={`${labels[index]}角，横向 ${(x * 100).toFixed(1)}%，纵向 ${(y * 100).toFixed(1)}%`}
        onClick={() => { if (!drag.current) setSelected(index) }} onPointerDown={event => begin(event, index)} onPointerMove={follow}
        onPointerUp={release} onPointerCancel={release} onLostPointerCapture={release}
        onKeyDown={event => nudge(event, index)}><span>{labels[index]}</span></button>)}
    </div>
    <p id={hint} className="muted">拖动四角，或选中一个角后点图定位。方向键微调，按住 Shift 加大步幅。</p>
    {selected !== null && <p className="exam-meta">{labels[selected]}角　X {corners[selected][0].toFixed(3)}　Y {corners[selected][1].toFixed(3)}</p>}
  </>
}
