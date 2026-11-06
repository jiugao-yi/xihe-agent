import { useEffect, useRef } from 'react'
import { File as FileIcon, Folder } from 'lucide-react'
import { cn } from '../lib/cn'

export interface MentionCandidate {
  /** Entry name without any path (display bold); dirs drop the trailing '/'. */
  name: string
  /** Workspace-relative path — files as-is, dirs WITH a trailing '/' (also
   *  the identity key: a dir never collides with a same-named file). */
  relPath: string
  /** dir rows drill the picker into the directory; file rows insert @ref. */
  kind: 'file' | 'dir'
}

/** @-mention picker above the composer: filtered file+dir list with
 *  directory drill-in — selecting a dir row rewrites the @query to that
 *  directory and re-scopes the list to its children (ChatPanel does the
 *  rewriting; this row only reports the pick). Keyboard nav (↑↓ move,
 *  Enter/Tab select, Esc close — ChatPanel intercepts the keys while open).
 *  Pure presentational; filtering lives in the caller. */
export function FileMention({ items, index, onHover, onSelect }: {
  items: MentionCandidate[]
  index: number
  onHover: (i: number) => void
  onSelect: (item: MentionCandidate) => void
}) {
  const listRef = useRef<HTMLDivElement>(null)
  useEffect(() => {
    const el = listRef.current?.children[index] as HTMLElement | undefined
    el?.scrollIntoView({ block: 'nearest' })
  }, [index])
  if (items.length === 0) return null
  return (
    <div
      ref={listRef}
      className="absolute bottom-full left-0 z-30 mb-1 max-h-64 w-max max-w-[26rem] min-w-80 overflow-auto rounded-lg border border-line bg-elevated p-1 shadow-lg"
    >
      {items.map((it, i) => (
        <button
          key={it.relPath}
          onMouseEnter={() => onHover(i)}
          onClick={() => onSelect(it)}
          title={it.kind === 'dir' ? `进入目录 ${it.relPath}` : it.relPath}
          className={cn(
            'flex w-full items-center gap-2 rounded-md px-2 py-1 text-left',
            i === index ? 'bg-contrast/80' : 'hover:bg-app/60'
          )}
        >
          {it.kind === 'dir' ? (
            <Folder className="h-3 w-3 shrink-0 text-brand" />
          ) : (
            <FileIcon className="h-3 w-3 shrink-0 text-ink-4" />
          )}
          <span className="flex min-w-0 flex-1 flex-col">
            <span className={cn('truncate text-xs', it.kind === 'dir' ? 'text-ink-1' : 'text-ink-2')}>
              {it.name}
            </span>
            {it.relPath !== it.name && (
              <span className="truncate text-[10px] text-ink-5">{it.relPath}</span>
            )}
          </span>
        </button>
      ))}
    </div>
  )
}
