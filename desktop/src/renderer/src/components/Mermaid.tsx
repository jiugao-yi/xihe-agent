import { useEffect, useRef, useState } from 'react'
import { Maximize2 } from 'lucide-react'
import mermaid from 'mermaid'
import { useStore } from '../appStore'

let seq = 0

function isLight(theme: string) {
  return (
    theme === 'light' ||
    (theme === 'system' && document.documentElement.dataset.theme === 'light')
  )
}

export default function Mermaid({ code }: { code: string }) {
  const theme = useStore((s) => s.theme)
  const openLightbox = useStore((s) => s.openLightbox)
  const [svg, setSvg] = useState('')
  const [error, setError] = useState('')
  const bodyRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    let cancelled = false
    ;(async () => {
      try {
        mermaid.initialize({
          startOnLoad: false,
          securityLevel: 'strict',
          theme: isLight(theme) ? 'default' : 'dark',
        })
        const { svg } = await mermaid.render(`mmd-${seq++}`, code)
        if (!cancelled) {
          setSvg(svg)
          setError('')
        }
      } catch (e) {
        // LLM-generated mermaid is often slightly off — surface the source
        // instead of a blank hole.
        if (!cancelled) setError(String((e as Error)?.message ?? e))
      }
    })()
    return () => {
      cancelled = true
    }
  }, [code, theme])

  if (error) {
    return (
      <div className="mb-2.5">
        <div className="mb-1 text-[10px] text-warning/80">mermaid 渲染失败，显示源码</div>
        <pre className="overflow-x-auto rounded-lg bg-elevated p-3 text-[13px] leading-relaxed text-ink-2">
          {code}
        </pre>
      </div>
    )
  }
  // Hooks must all run before any return — the error branch below returns
  // early, so bodyRef lives above it and is conditionally used.
  const openFullscreen = () => {
    const el = bodyRef.current?.querySelector('svg')
    if (!el) return
    // <img> 里的 svg 按 XML 严格解析,而 mermaid 直出的字符串里带 <br> 这类
    // HTML void 标签(标签内 <br/> 换行时),内联没事、进 img 必挂 ——
    // 必须经 XMLSerializer 重序列化成自闭合标签,不能拿原始字符串。
    // 再剥 max-width 并按 viewBox 钉死宽高,得到图的真实尺寸(矢量,缩放不糊)。
    let out = new XMLSerializer().serializeToString(el)
    out = out.replace(/max-width:\s*[^;"}]+;?/g, '')
    const vb = /viewBox="([-\d.]+) ([-\d.]+) ([\d.]+) ([\d.]+)"/.exec(out)
    if (vb) {
      out = out.replace(/(<svg[^>]*?)\swidth="[^"]*"/, `$1 width="${vb[3]}"`)
      out = out.replace(/(<svg[^>]*?)\sheight="[^"]*"/, `$1 height="${vb[4]}"`)
    }
    openLightbox('data:image/svg+xml;charset=utf-8,' + encodeURIComponent(out), 'mermaid 图')
  }

  return (
    <div className="group/mmd relative my-2.5">
      <div
        ref={bodyRef}
        className="cursor-zoom-in overflow-x-auto [&_svg]:mx-auto"
        onClick={openFullscreen}
        dangerouslySetInnerHTML={{ __html: svg }}
      />
      <button
        onClick={openFullscreen}
        title="全屏查看"
        className="absolute right-2 top-9 rounded-md bg-elevated/70 p-1 text-ink-4 opacity-0 transition hover:bg-elevated hover:text-ink-2 group-hover/mmd:opacity-100"
      >
        <Maximize2 className="h-3.5 w-3.5" />
      </button>
    </div>
  )
}
