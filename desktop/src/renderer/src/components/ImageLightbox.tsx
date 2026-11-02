import { useEffect, useRef, useState, type PointerEvent as ReactPointerEvent } from 'react'
import { X } from 'lucide-react'
import { useStore } from '../appStore'
import { cn } from '../lib/cn'

const MAX_SCALE = 8

/** 全屏看图 — 聊天气泡里的渲染图/内嵌图/mermaid 图太小看不清,点击放大。
 *  默认适配窗口;滚轮以图心缩放、按住拖拽平移、双击在 1×/2.5× 间切换;
 *  Esc / ✕ / 点击空白处关闭。 */
export function ImageLightbox() {
  const lightbox = useStore((s) => s.lightbox)
  const closeLightbox = useStore((s) => s.closeLightbox)
  const [scale, setScale] = useState(1)
  const [offset, setOffset] = useState({ x: 0, y: 0 })
  const [dragging, setDragging] = useState(false)
  const drag = useRef<{ px: number; py: number; ox: number; oy: number } | null>(null)
  const rootRef = useRef<HTMLDivElement>(null)

  const src = lightbox?.src

  useEffect(() => {
    setScale(1)
    setOffset({ x: 0, y: 0 })
  }, [src])

  // 缩回 1× 时清掉位移,否则适配模式下图片不在正中
  useEffect(() => {
    if (scale === 1) setOffset({ x: 0, y: 0 })
  }, [scale])

  useEffect(() => {
    if (!src) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') closeLightbox()
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [src, closeLightbox])

  // React 的 onWheel 是 passive 的,要拦滚轮滚聊天区必须用原生非 passive 监听
  useEffect(() => {
    const el = rootRef.current
    if (!el || !src) return
    const onWheel = (e: WheelEvent) => {
      e.preventDefault()
      setScale((s) => Math.min(MAX_SCALE, Math.max(1, s * (e.deltaY < 0 ? 1.2 : 1 / 1.2))))
    }
    el.addEventListener('wheel', onWheel, { passive: false })
    return () => el.removeEventListener('wheel', onWheel)
  }, [src])

  if (!lightbox) return null

  const onPointerDown = (e: ReactPointerEvent) => {
    if (scale === 1) return
    ;(e.target as HTMLElement).setPointerCapture(e.pointerId)
    drag.current = { px: e.clientX, py: e.clientY, ox: offset.x, oy: offset.y }
    setDragging(true)
  }
  const onPointerMove = (e: ReactPointerEvent) => {
    if (!drag.current) return
    setOffset({
      x: drag.current.ox + e.clientX - drag.current.px,
      y: drag.current.oy + e.clientY - drag.current.py,
    })
  }
  const endDrag = () => {
    drag.current = null
    setDragging(false)
  }

  return (
    <div ref={rootRef} className="fixed inset-0 z-[60] select-none">
      <div className="absolute inset-0 bg-black/80" onClick={closeLightbox} />
      {/* scale 围绕元素自身中心缩放,offset 保持屏幕像素 —— 缩放天然以图心为锚,
          无需按比例补偿位移 */}
      <img
        src={lightbox.src}
        alt={lightbox.name ?? ''}
        draggable={false}
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={endDrag}
        onPointerCancel={endDrag}
        onDoubleClick={() => setScale((s) => (s === 1 ? 2.5 : 1))}
        style={{
          transform: `translate(-50%, -50%) translate(${offset.x}px, ${offset.y}px) scale(${scale})`,
        }}
        className={cn(
          'absolute left-1/2 top-1/2 max-h-[92vh] max-w-[92vw] object-contain',
          scale > 1 ? 'cursor-grab' : 'cursor-zoom-in',
          dragging && 'cursor-grabbing'
        )}
      />
      <div className="absolute right-3 top-3 flex items-center gap-2">
        <span className="rounded-md bg-black/50 px-2 py-1 text-xs text-white/70">
          {Math.round(scale * 100)}%
        </span>
        <button
          onClick={closeLightbox}
          title="关闭 (Esc)"
          className="rounded-md bg-black/50 p-1.5 text-white/70 transition hover:bg-black/70 hover:text-white"
        >
          <X className="h-4 w-4" />
        </button>
      </div>
      <div className="absolute bottom-3 left-3 rounded-md bg-black/50 px-2 py-1 text-xs text-white/50">
        滚轮缩放 · 双击放大 · 拖拽移动 · Esc 关闭
      </div>
      {lightbox.name && (
        <div className="absolute bottom-3 left-1/2 max-w-[60vw] -translate-x-1/2 truncate rounded-md bg-black/50 px-2 py-1 text-xs text-white/70">
          {lightbox.name}
        </div>
      )}
    </div>
  )
}
