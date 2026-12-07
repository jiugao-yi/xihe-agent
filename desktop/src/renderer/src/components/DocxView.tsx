import { useEffect, useRef, useState } from 'react'
import { renderAsync } from 'docx-preview'
import { desktop } from '../lib/desktop'

/** .docx preview via docx-preview: renders the real Word document into a
 *  container DOM node — styles, table looks, page width, headers/footers all
 *  survive (mammoth-level semantic-only HTML was the previous, flatter
 *  option). Needs a live DOM, hence a component rather than a string
 *  transform. Images as base64 URLs (no blob-URL leak on unmount). */
export function DocxView({ path }: { path: string }) {
  const ref = useRef<HTMLDivElement | null>(null)
  const [err, setErr] = useState(false)

  useEffect(() => {
    let cancelled = false
    setErr(false)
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
      } catch {
        if (!cancelled) setErr(true)
      }
    })
    return () => { cancelled = true }
  }, [path])

  if (err) return <div className="p-4 text-xs text-ink-4">文档解析失败(旧版 .doc 或损坏文件)</div>
  // docx-preview injects its own scoped styles (.docx wrapper = Word page
  // width, white background) — the page look is the point, so no restyling.
  return (
    <div className="h-full overflow-auto bg-elevated p-4">
      <div ref={ref} />
    </div>
  )
}
