import { useEffect, useRef, useState } from 'react'
import { Minus, Plus, RotateCcw } from 'lucide-react'
import { renderAsync } from 'docx-preview'
import { desktop } from '../lib/desktop'

/** .docx preview via docx-preview: renders the real Word document into a
 *  container DOM node — styles, table looks, page geometry, headers/footers
 *  all survive. The lib renders pages at Word's declared width (A4 ≈ 794px)
 *  with no fitting of its own, so this wrapper measures the rendered page
 *  and CSS-scales it to the host width on first render; the +/- controls
 *  then re-scale from that fit baseline (100% = Word's native size).
 *  Needs a live DOM, hence a component rather than a string transform. */
export function DocxView({ path }: { path: string }) {
  const ref = useRef<HTMLDivElement | null>(null)
  const hostRef = useRef<HTMLDivElement | null>(null)
  const [err, setErr] = useState(false)
  const [ready, setReady] = useState(false)
  const [scale, setScale] = useState(1)

  useEffect(() => {
    let cancelled = false
    setErr(false)
    setReady(false)
    setScale(1)
    void desktop.readAttachment(path).then(async (buf) => {
      if (cancelled || !buf || !ref.current) {
        if (!buf && !cancelled) setErr(true)
        return
      }
      try {
        await renderAsync(buf, ref.current, undefined, {
          className: 'docx',
          inWrapper: true,
          useBase64URL: true,
          ignoreLastRenderedPageBreak: false,
        })
        if (cancelled) return
        // Fit to host width: the first rendered page's declared width is the
        // document's native width (pages share geometry in practice).
        const page = ref.current.querySelector<HTMLElement>('section.docx')
        const host = hostRef.current
        if (page && host) {
          const fit = (host.clientWidth - 8) / page.offsetWidth
          if (fit > 0) setScale(Math.min(1, fit))
        }
        setReady(true)
      } catch {
        if (!cancelled) setErr(true)
      }
    })
    return () => { cancelled = true }
  }, [path])

  // Post-render geometry: (1) height compensation — transform leaves the
  // layout height at native scale, so a zoomed-out doc over-scrolls into
  // blank space at the bottom; pin the wrapper height to visual height.
  // (2) horizontal centering when the content is NARROWER than the host
  // (big overlay view) — via margin, never the lib's flex centering, which
  // pushes zoomed-in overflow equally both ways where a scroll container
  // can't reach the left part. Left-aligned once content fills/exceeds the
  // host width (small drawer, or zoomed in).
  useEffect(() => {
    const el = ref.current
    const host = hostRef.current
    if (!el || !host) return
    const wrapper = el.querySelector<HTMLElement>('.docx-wrapper')
    const apply = () => {
      if (!wrapper) return
      el.style.height = `${Math.round(wrapper.offsetHeight * scale)}px`
      // Horizontal centering, decided per width: the PAGE (section.docx),
      // not the wrapper — the wrapper is a block filling el's width, so a
      // wrapper margin never moves the pages (they sit at its flex start).
      // Narrower than host → lib's flex centering (safe: no overflow);
      // fills/exceeds host → pin items-start so left overflow stays
      // scroll-reachable.
      const page = wrapper.querySelector<HTMLElement>('section.docx')
      const visual = (page?.offsetWidth ?? wrapper.offsetWidth) * scale
      wrapper.style.alignItems = host.clientWidth > visual + 16 ? 'center' : 'flex-start'
    }
    apply()
    // Late-arriving content (fonts, base64 images) changes wrapper size.
    const ro = new ResizeObserver(apply)
    if (wrapper) ro.observe(wrapper)
    return () => ro.disconnect()
  }, [scale, ready])

  if (err) return <div className="p-4 text-xs text-ink-4">文档解析失败(旧版 .doc 或损坏文件)</div>

  const zoom = (d: number) =>
    setScale((s) => Math.min(2, Math.max(0.3, Math.round((s + d) * 20) / 20)))

  return (
    <div className="flex h-full flex-col">
      <div className="flex shrink-0 items-center gap-1 border-b border-line px-2 py-1">
        <button
          onClick={() => zoom(-0.1)}
          disabled={!ready || scale <= 0.3}
          className="rounded p-1 text-ink-4 transition hover:bg-elevated hover:text-ink disabled:opacity-30"
          title="缩小"
        >
          <Minus className="h-3.5 w-3.5" />
        </button>
        <span className="w-10 text-center text-[11px] tabular-nums text-ink-3">
          {Math.round(scale * 100)}%
        </span>
        <button
          onClick={() => zoom(0.1)}
          disabled={!ready || scale >= 2}
          className="rounded p-1 text-ink-4 transition hover:bg-elevated hover:text-ink disabled:opacity-30"
          title="放大"
        >
          <Plus className="h-3.5 w-3.5" />
        </button>
        <button
          onClick={() => {
            const host = hostRef.current
            const page = ref.current?.querySelector<HTMLElement>('section.docx')
            if (host && page) {
              const fit = (host.clientWidth - 8) / page.offsetWidth
              if (fit > 0) setScale(Math.min(1, fit))
            }
          }}
          disabled={!ready}
          className="rounded p-1 text-ink-4 transition hover:bg-elevated hover:text-ink disabled:opacity-30"
          title="适应宽度"
        >
          <RotateCcw className="h-3.5 w-3.5" />
        </button>
      </div>
      <div ref={hostRef} className="min-h-0 flex-1 overflow-auto bg-elevated">
        {/* transform scale (not width %): page geometry and inner text stay
            at Word's native metrics. transform doesn't affect layout size,
            so width compensates for correct horizontal scrolling.
            Height compensation is measured post-render: the lib's wrapper
            grows with content; without it, zoomed-out docs keep the
            full-height scroll range (blank over-scroll at the bottom).
            The lib also centers pages with flex align-items:center —
            centered overflow is unreachable from a scroll container (can't
            scroll left of origin), so we neutralize it and center via
            margin instead. */}
        <div
          ref={ref}
          style={{
            transform: `scale(${scale})`,
            transformOrigin: 'top left',
            width: `${100 / scale}%`,
          }}
        />
      </div>
    </div>
  )
}
