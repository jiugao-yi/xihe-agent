import { useEffect, useState } from 'react'
import { Minus, Plus, RotateCcw } from 'lucide-react'
import { desktop } from '../lib/desktop'
import { xlsxToSheets, type SheetTable } from '../lib/xlsxPreview'
import { cn } from '../lib/cn'

/** .xlsx preview: exceljs reads data + cell styling (fonts/fills/borders/
 *  merges/widths/number formats), rendered as read-only HTML grids with
 *  sheet tabs. Charts and pivot decorations don't survive — data and cell
 *  look do. Capped at 500 rows × 60 cols per sheet (truncation banner).
 *  Zoom uses transform scale on the grid (DocxView's pattern), so column
 *  px widths stay authoritative at 100%. */
export function XlsxView({ path }: { path: string }) {
  const [sheets, setSheets] = useState<SheetTable[] | null>(null)
  const [err, setErr] = useState(false)
  const [active, setActive] = useState(0)
  const [scale, setScale] = useState(1)

  useEffect(() => {
    let cancelled = false
    setSheets(null)
    setErr(false)
    setActive(0)
    setScale(1)
    void desktop.readAttachment(path).then(async (buf) => {
      if (cancelled) return
      if (!buf) {
        setErr(true)
        return
      }
      const { sheets: s } = await xlsxToSheets(buf)
      if (cancelled) return
      if (!s.length) setErr(true)
      else setSheets(s)
    })
    return () => { cancelled = true }
  }, [path])

  if (err) return <div className="p-4 text-xs text-ink-4">表格解析失败(旧版 .xls 或损坏文件)</div>

  if (!sheets) return <div className="p-4 text-xs text-ink-4">读取中…</div>

  const zoom = (d: number) =>
    setScale((s) => Math.min(3, Math.max(0.3, Math.round((s + d) * 20) / 20)))

  const cur = sheets[Math.min(active, sheets.length - 1)]
  return (
    <div className="flex h-full flex-col">
      <div className="flex shrink-0 items-center gap-2 border-b border-line px-2 py-1">
        {sheets.length > 1 && (
          <div className="flex min-w-0 flex-1 items-center gap-1 overflow-x-auto">
            {sheets.map((s, i) => (
              <button
                key={s.name}
                onClick={() => setActive(i)}
                className={cn(
                  'shrink-0 rounded px-2 py-0.5 text-[11px] transition',
                  i === active
                    ? 'bg-brand/15 text-brand'
                    : 'text-ink-4 hover:bg-elevated hover:text-ink-2'
                )}
              >
                {s.name}
              </button>
            ))}
          </div>
        )}
        <div className={cn('flex items-center gap-1', sheets.length === 1 && 'ml-auto')}>
          <button
            onClick={() => zoom(-0.1)}
            disabled={scale <= 0.3}
            className="rounded p-1 text-ink-4 transition hover:bg-elevated hover:text-ink disabled:opacity-30"
            title="缩小"
          >
            <Minus className="h-3.5 w-3.5" />
          </button>
          <button
            onClick={() => setScale(1)}
            className="w-10 text-center text-[11px] tabular-nums text-ink-3 hover:text-ink"
            title="恢复 100%"
          >
            {Math.round(scale * 100)}%
          </button>
          <button
            onClick={() => zoom(0.1)}
            disabled={scale >= 3}
            className="rounded p-1 text-ink-4 transition hover:bg-elevated hover:text-ink disabled:opacity-30"
            title="放大"
          >
            <Plus className="h-3.5 w-3.5" />
          </button>
          <button
            onClick={() => setScale(1)}
            className="rounded p-1 text-ink-4 transition hover:bg-elevated hover:text-ink disabled:opacity-30"
            title="重置缩放"
          >
            <RotateCcw className="h-3.5 w-3.5" />
          </button>
        </div>
      </div>
      {/* White sheet (Excel's own canvas): cell colors from the file resolve
          against white, same as in Excel — never against the app's dark bg. */}
      <div className="min-h-0 flex-1 overflow-auto bg-elevated p-3">
        <div className="inline-block rounded-lg bg-white p-2 shadow">
          <div
            style={{ transform: `scale(${scale})`, transformOrigin: 'top left' }}
            className="inline-block origin-top-left text-xs [&_td]:px-1.5 [&_td]:py-1 [&_td]:align-top [&_th]:px-1.5 [&_th]:py-1 [&_th]:align-top [&_table]:border-collapse [&_table]:text-left [&_td]:border [&_td]:border-line [&_th]:border [&_th]:border-line [&_td]:overflow-hidden [&_td]:text-ellipsis [&_td]:whitespace-nowrap"
            dangerouslySetInnerHTML={{ __html: cur.html }}
          />
        </div>
        {cur.truncated && (
          <div className="mt-2 border-t border-line bg-warning/5 px-3 py-1.5 text-[10px] text-warning/80">
            表格过大，仅显示前 500 行 × 60 列(数据完整，如需全部内容请用外部程序打开)。
          </div>
        )}
      </div>
    </div>
  )
}
