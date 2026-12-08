import ExcelJS from 'exceljs'

/** exceljs numeric formats for common date codes → best-effort display.
 *  exceljs returns raw serials; the built-in date parsing is opt-in per cell. */
const DATE_FMT_HINT = /^(\[.*\])?(d{1,4}|m{1,4}|yy{1,4}|h{1,2}|s{1,2}|AM\/PM|yyyy)([-/ :.].*)*$/i

function fmtValue(cell: ExcelJS.Cell): { text: string; isDate: boolean } {
  const v = cell.value
  if (v == null || v === '') return { text: '', isDate: false }
  if (v instanceof Date) return { text: v.toISOString().slice(0, 10), isDate: true }
  if (typeof v === 'object') {
    // formula cell: { formula, result } / rich text: { richText }
    const r = (v as { result?: unknown }).result
    if (r != null) return { text: String(r), isDate: false }
    const rt = (v as { richText?: { text: string }[] }).richText
    if (rt) return { text: rt.map((t) => t.text).join(''), isDate: false }
    if ((v as { hyperlink?: string }).hyperlink)
      return { text: String((v as { text?: unknown }).text ?? (v as { hyperlink: string }).hyperlink), isDate: false }
    if ((v as { error?: string }).error) return { text: `#${(v as { error: string }).error}`, isDate: false }
    return { text: '', isDate: false }
  }
  // Date serial + date-styled number format → display as date
  if (typeof v === 'number' && cell.style.numFmt && DATE_FMT_HINT.test(cell.style.numFmt)) {
    const d = new Date(Date.UTC(1899, 11, 30) + v * 86400000)
    if (!Number.isNaN(d.getTime()))
      return { text: d.toISOString().slice(0, 10), isDate: true }
  }
  if (typeof v === 'number') {
    // Keep integers clean; floats keep up to 4 decimals
    return { text: Number.isInteger(v) ? String(v) : String(Math.round(v * 10000) / 10000), isDate: false }
  }
  return { text: String(v), isDate: false }
}

function colorOf(c?: { argb?: string }): string | undefined {
  if (!c) return undefined
  return c.argb ? '#' + c.argb.slice(2) : undefined // strip alpha
}

function cellStyle(cell: ExcelJS.Cell, headerRow: boolean): string {
  const f = cell.font ?? {}
  const fill = cell.fill
  // Default black-on-white (Excel's own look): the grid renders on a white
  // sheet in XlsxView, so unstyled cells stay readable; explicit colors win.
  const styles: string[] = ['color:#111', 'background:#fff']
  if (f.bold) styles.push('font-weight:600')
  if (f.italic) styles.push('font-style:italic')
  if (f.size) styles.push(`font-size:${Math.min(14, Math.max(9, f.size))}px`)
  const fontColor = colorOf(f.color)
  if (fontColor) styles.push(`color:${fontColor}`)
  const bgColor =
    fill && (fill as { type?: string }).type === 'pattern'
      ? colorOf((fill as ExcelJS.FillPattern).pattern === 'solid'
          ? (fill as { fgColor?: ExcelJS.Color }).fgColor
          : undefined)
      : undefined
  if (bgColor) styles.push(`background:${bgColor}`)
  else if (headerRow) styles.push('background:#e8e8e8')
  const b = cell.border
  const bd = (s?: { color?: { argb?: string } }) => colorOf(s?.color) ?? '#ccc'
  const bSides: [string, string | undefined][] = [
    ['top', b?.top?.style],
    ['right', b?.right?.style],
    ['bottom', b?.bottom?.style],
    ['left', b?.left?.style],
  ]
  // Only emit inline borders when the FILE declares some side; otherwise
  // fall through to the Tailwind grid lines (uniform 1px). An all-zero
  // inline declaration would kill the fallback grid on data cells while
  // empty cells keep theirs — cells would look inconsistent.
  if (bSides.some(([, st]) => st && st !== 'none')) {
    styles.push(
      `border-width:${bSides
        .map(([, st]) => (st && st !== 'none' && st !== 'hair' ? '1px' : '0'))
        .join(' ')}`
    )
    styles.push(`border-color:${bd(b?.top)}`)
  }
  const align = cell.alignment
  if (align?.horizontal) styles.push(`text-align:${align.horizontal}`)
  return styles.join(';')
}

export interface SheetTable {
  name: string
  tableRows: number
  truncated: boolean
  html: string
}

const MAX_ROWS = 500
const MAX_COLS = 60

/** One worksheet → an HTML table string. exceljs reads the styling info
 *  (fonts, fills, borders, merges, number formats); we rebuild it as a
 *  styled read-only grid. Content-faithful: charts/pivot decorations are
 *  gone, data + cell look survive. */
function sheetToHtml(ws: ExcelJS.Worksheet): { html: string; truncated: boolean } {
  const merges: { s: string; span: string }[] = []
  ;(ws.model?.merges ?? []).forEach((m: string) => {
    const [s, e] = m.split(':')
    const [sc, sr] = [s.replace(/\d+$/, ''), Number(s.replace(/^\D+/gm, ''))]
    const [ec, er] = [e.replace(/\d+$/, ''), Number(e.replace(/^\D+/gm, ''))]
    const colSpan = colToNum(ec) - colToNum(sc) + 1
    const rowSpan = er - sr + 1
    if (colSpan > 1 || rowSpan > 1)
      merges.push({ s, span: [colSpan > 1 ? `colspan="${colSpan}"` : '', rowSpan > 1 ? `rowspan="${rowSpan}"` : ''].filter(Boolean).join(' ') })
  })
  const mergeAt = new Map<string, string>()
  const covered = new Set<string>()
  ;(ws.model?.merges ?? []).forEach((m: string) => {
    const [s, e] = m.split(':')
    const sCol = colToNum(s.replace(/\d+$/, ''))
    const sRow = Number(s.replace(/^\D+/gm, ''))
    const eCol = colToNum(e.replace(/\d+$/, ''))
    const eRow = Number(e.replace(/^\D+/gm, ''))
    for (let r = sRow; r <= eRow; r++)
      for (let c = sCol; c <= eCol; c++) {
        if (r === sRow && c === sCol) continue
        covered.add(`${r}:${c}`)
      }
    mergeAt.set(`${sRow}:${sCol}`, m)
  })
  const mergeSpan = (row: number, col: number): string => {
    const m = mergeAt.get(`${row}:${col}`)
    if (!m) return ''
    const [s, e] = m.split(':')
    const colSpan = colToNum(e.replace(/\d+$/, '')) - colToNum(s.replace(/\d+$/, '')) + 1
    const rowSpan = Number(e.replace(/^\D+/gm, '')) - Number(s.replace(/^\D+/gm, '')) + 1
    return [colSpan > 1 ? `colspan="${colSpan}"` : '', rowSpan > 1 ? `rowspan="${rowSpan}"` : '']
      .filter(Boolean)
      .join(' ')
  }

  const truncated = ws.rowCount > MAX_ROWS || ws.columnCount > MAX_COLS
  const rowNum = Math.min(ws.rowCount, MAX_ROWS)
  const colNum = Math.min(ws.columnCount, MAX_COLS)
  // Column widths: px ≈ char width * 7.5, clamped
  const widths: number[] = []
  for (let c = 1; c <= colNum; c++) {
    const w = ws.getColumn(c).width
    widths.push(w ? Math.min(300, Math.max(40, Math.round(w * 7.5))) : 90)
  }
  let html = `<table style="border-collapse:collapse;table-layout:fixed"><colgroup>${widths
    .map((w) => `<col style="width:${w}px">`)
    .join('')}</colgroup>`
  for (let r = 1; r <= rowNum; r++) {
    const row = ws.getRow(r)
    const isHeader = r === 1
    const cells: string[] = []
    for (let c = 1; c <= colNum; c++) {
      if (covered.has(`${r}:${c}`)) continue
      const cell = row.getCell(c)
      const { text } = fmtValue(cell)
      const span = mergeSpan(r, c)
      const style = cellStyle(cell, isHeader)
      cells.push(
        `<${isHeader ? 'th' : 'td'} ${span} style="${style}" >${escapeHtml(text) || '&nbsp;'}</${isHeader ? 'th' : 'td'}>`
      )
    }
    if (cells.length)
      html += `<tr${isHeader ? '' : ''}>${cells.join('')}</tr>`
  }
  html += '</table>'
  return { html, truncated }
}

function colToNum(col: string): number {
  let n = 0
  for (const ch of col) n = n * 26 + (ch.charCodeAt(0) - 64)
  return n
}

function escapeHtml(s: string): string {
  return s
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
}

export async function xlsxToSheets(
  buf: ArrayBuffer
): Promise<{ sheets: SheetTable[]; error?: string }> {
  try {
    const wb = new ExcelJS.Workbook()
    await wb.xlsx.load(buf)
    const sheets: SheetTable[] = []
    wb.eachSheet((ws) => {
      const { html, truncated } = sheetToHtml(ws)
      sheets.push({ name: ws.name, tableRows: ws.rowCount, truncated, html })
    })
    return { sheets }
  } catch (e) {
    return { sheets: [], error: e instanceof Error ? e.message : String(e) }
  }
}
