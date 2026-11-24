import { useEffect, useMemo, useState, type MouseEvent } from 'react'
import { Brain, ChevronRight, Clock, Cpu, Loader2, Timer, Wrench } from 'lucide-react'
import { buildSpanTree, getConvTiming, type SpanTreeNode, type TimingSpan, type TurnTiming } from '../lib/serveClient'
import { cn } from '../lib/cn'

/** One turn's timing attribution (链路追踪设计方案): live turns grow the card
 *  span-by-span from the span_start/span_end frames (running rows tick
 *  locally against started_at); turn_trace settles the attribution bars.
 *  Two expanded views: tree (nesting + durations) and waterfall (bars
 *  positioned by started_at on the turn's time axis — parallel overlap is
 *  visible as horizontally overlapping bars). Percentages come from
 *  `attribution` (wall-clock owned_ms, sums ≤100%), never from summing
 *  durations. */

const BUCKETS: Array<{ key: string; label: string; tone: string }> = [
  { key: 'model', label: '模型推理', tone: 'text-sky-400/90' },
  { key: 'tool', label: '工具执行', tone: 'text-emerald-400/90' },
  { key: 'approval', label: '审批等待', tone: 'text-amber-400/90' },
  { key: 'clarify', label: '澄清等待', tone: 'text-amber-400/90' },
  { key: 'compress', label: '上下文压缩', tone: 'text-violet-400/90' },
  { key: 'gap', label: '其他(gap)', tone: 'text-ink-4' },
]

// Waterfall bar colors (hex — inline styles can't take tailwind classes).
const KIND_COLOR: Record<string, string> = {
  model: '#38bdf8',
  tool: '#34d399',
  dispatch: '#64748b',
  approval: '#fbbf24',
  clarify: '#fbbf24',
  compress: '#a78bfa',
  subturn: '#94a3b8',
}

function fmtS(ms?: number | null): string {
  if (ms == null || ms <= 0) return '0s'
  return ms >= 1000 ? `${(ms / 1000).toFixed(1)}s` : `${Math.round(ms)}ms`
}

function headerParts(timing: TurnTiming): string[] {
  const attr = timing.attribution ?? {}
  const total = timing.totalMs || 1
  return BUCKETS.filter((b) => (attr[b.key] ?? 0) > 250)
    .sort((a, b) => (attr[b.key] ?? 0) - (attr[a.key] ?? 0))
    .slice(0, 2)
    .map((b) => `${b.label} ${Math.round(((attr[b.key] ?? 0) / total) * 100)}%`)
}

export function TimingTrace({ convId, timing }: { convId: string; timing: TurnTiming }) {
  const live = !timing.totalMs
  const [open, setOpen] = useState(live)
  const [view, setView] = useState<'tree' | 'waterfall'>('tree')
  const [fetched, setFetched] = useState<TurnTiming | null>(null)
  const [loading, setLoading] = useState(false)
  // Fetched full record (lazy detail) merges over the incoming prop — compact
  // history cards carry only total/status until first expand.
  const eff = fetched ? { ...timing, ...fetched } : timing
  const total = eff.totalMs || 0
  const attr = eff.attribution ?? {}
  const counts = eff.counts
  const topParts = useMemo(() => headerParts(eff), [eff])
  const spans = useMemo(() => {
    const rows = eff.spans ?? null
    return rows ? buildSpanTree(rows) : null
  }, [eff.spans])
  const running = live && (eff.spans ?? []).some((s) => s.durationMs == null)

  if (total <= 0 && !(eff.spans ?? []).length) return null

  const onPanelClick = (e: MouseEvent) => {
    if ((e.target as HTMLElement).closest('button, a, input, textarea, pre')) return
    if (window.getSelection()?.toString()) return
    toggle()
  }
  const toggle = () => {
    setOpen((v) => !v)
    if (!open && fetched === null && eff.spans == null && eff.turnId) {
      // History turns fetch the full record on first expand.
      setLoading(true)
      void getConvTiming(convId, eff.turnId)
        .then((t) => t && setFetched(t))
        .finally(() => setLoading(false))
    }
  }

  return (
    <div
      onClick={onPanelClick}
      className="w-full min-w-[500px] cursor-pointer rounded-xl border border-line bg-panel/60 text-xs text-ink-3"
    >
      <button
        type="button"
        onClick={(e) => {
          e.stopPropagation()
          toggle()
        }}
        className="flex w-full items-center gap-2 px-2.5 py-1.5 text-left hover:text-ink"
      >
        <ChevronRight className={cn('h-3 w-3 shrink-0 transition-transform', open && 'rotate-90')} />
        <span className="inline-flex items-center gap-1">
          {running ? <Loader2 className="h-3 w-3 animate-spin" /> : <Timer className="h-3 w-3" />}
          {total > 0 ? fmtS(total) : '处理中…'}
        </span>
        {topParts.map((p) => (
          <span key={p} className="text-ink-4">{p}</span>
        ))}
        {eff.status && eff.status !== 'completed' && (
          <span className="rounded bg-warning/10 px-1 py-0.5 text-[10px] text-warning/90">
            {eff.status}
          </span>
        )}
      </button>
      {open && (
        <div className="space-y-2 border-t border-line/70 px-2.5 py-2">
          {total > 0 && (
            <div className="space-y-1">
              {BUCKETS.map((b) => {
                const ms = attr[b.key] ?? 0
                if (ms <= 0) return null
                const pct = (ms / total) * 100
                const width = Math.max(2, Math.round(pct))
                return (
                  <div key={b.key} className="flex items-center gap-2">
                    <span className={cn('w-16 shrink-0 text-[10px]', b.tone)}>{b.label}</span>
                    <span className="w-12 shrink-0 text-right font-mono text-[10px] text-ink-3">{fmtS(ms)}</span>
                    <span className="h-1.5 min-w-0 flex-1 overflow-hidden rounded-full bg-elevated">
                      <span
                        className="block h-full rounded-full bg-ink-3/50"
                        style={{ width: `${Math.min(100, width)}%` }}
                      />
                    </span>
                    <span className="w-10 shrink-0 text-right font-mono text-[10px] text-ink-4">
                      {pct.toFixed(0)}%
                    </span>
                  </div>
                )
              })}
            </div>
          )}
          {counts && total > 0 && (
            <div className="text-[10px] text-ink-4">
              {counts.model_calls ?? 0} 次模型调用 · {counts.tool_calls ?? 0} 次工具
              {(counts.approval_waits ?? 0) > 0 ? ` · ${counts.approval_waits} 次审批等待` : ''}
              {(counts.clarify_waits ?? 0) > 0 ? ` · ${counts.clarify_waits} 次澄清等待` : ''}
            </div>
          )}
          {spans && total > 0 && (
            <div className="flex items-center gap-1">
              <span className="text-[10px] text-ink-5">视图</span>
              {(['tree', 'waterfall'] as const).map((v) => (
                <button
                  key={v}
                  type="button"
                  onClick={(e) => {
                    e.stopPropagation()
                    setView(v)
                  }}
                  className={cn('rounded px-1.5 py-0.5 text-[10px]',
                    view === v ? 'bg-elevated text-ink-2' : 'text-ink-4 hover:text-ink-3')}
                >
                  {v === 'tree' ? '树形' : '瀑布'}
                </button>
              ))}
            </div>
          )}
          {spans ? (
            view === 'waterfall' && total > 0 ? (
              <WaterfallView spans={spans} totalMs={total} turnStartedAt={eff.turnStartedAt} />
            ) : (
              <div className="space-y-0.5">
                {spans.map((sp, i) => (
                  <SpanRow key={i} span={sp} depth={0} />
                ))}
              </div>
            )
          ) : loading ? (
            <div className="flex items-center gap-1.5 px-1 py-0.5 text-ink-4">
              <Loader2 className="h-3 w-3 animate-spin" /> 加载耗时明细…
            </div>
          ) : null}
        </div>
      )}
    </div>
  )
}

const KIND_ICON: Record<string, typeof Clock> = {
  model: Brain,
  tool: Wrench,
  dispatch: Cpu,
  approval: Loader2,
  clarify: Loader2,
  compress: Clock,
  subturn: Cpu,
}

// kind → 行标签（瀑布与树形共用同一逻辑）：dispatch 的 name 是内部标识
// （tool_dispatch），显示为「工具调用」；其余 kind 也统一中文描述，
// tool 行保留工具名（自解释）并以 tool_goal 补充意图。
const KIND_LABEL: Record<string, string> = {
  model: '模型推理',
  dispatch: '工具调用',
  approval: '审批等待',
  clarify: '澄清等待',
  compress: '上下文压缩',
  subturn: '子代理',
}

/** Self-ticking elapsed for one running row — isolated so the settled rows
 *  don't re-render on every tick. */
function RunningMs({ startedAt }: { startedAt?: number }) {
  const [, setTick] = useState(0)
  useEffect(() => {
    const t = setInterval(() => setTick((n) => n + 1), 500)
    return () => clearInterval(t)
  }, [])
  if (startedAt == null) return <span>…</span>
  return <>{fmtS(Math.max(0, Date.now() - startedAt))}</>
}

function SpanRow({ span, depth }: { span: SpanTreeNode; depth: number }) {
  const [open, setOpen] = useState(depth < 1)
  const kids = span.children ?? []
  const kind = span.kind in KIND_ICON ? span.kind : 'tool'
  const Icon = KIND_ICON[kind]
  const tone =
    kind === 'approval' || kind === 'clarify' ? 'text-amber-400/90'
      : kind === 'model' ? 'text-sky-400/90'
        : kind === 'compress' ? 'text-violet-400/90'
          : 'text-ink-3'
  const running = span.durationMs == null
  return (
    <div style={{ paddingLeft: depth * 12 }}>
      <button
        type="button"
        onClick={(e) => {
          e.stopPropagation()
          if (kids.length) setOpen((v) => !v)
        }}
        className="flex w-full items-center gap-1.5 rounded px-1 py-0.5 text-left hover:bg-elevated/40"
      >
        {kids.length ? (
          <ChevronRight className={cn('h-2.5 w-2.5 shrink-0 text-ink-5 transition-transform', open && 'rotate-90')} />
        ) : (
          <span className="inline-block h-2.5 w-2.5 shrink-0" />
        )}
        <Icon className={cn('h-2.5 w-2.5 shrink-0', tone)} />
        <span className={cn('min-w-0 flex-1 truncate font-mono text-[10px]', tone)}>
          {span.by && <span className="text-ink-5">{span.by}/</span>}
          {KIND_LABEL[span.kind] ?? span.name ?? span.kind}
          {typeof span.tool_goal === 'string' && (
            <span className="text-[11px] text-ink-3"> {span.tool_goal}</span>
          )}
        </span>
        {typeof span.attrs?.ttft_ms === 'number' && (
          <span className="shrink-0 text-[10px] text-ink-5">ttft {fmtS(span.attrs.ttft_ms as number)}</span>
        )}
        {typeof span.attrs?.approval_ms === 'number' && (
          <span className="shrink-0 text-[10px] text-amber-400/80">
            审批 {fmtS(span.attrs.approval_ms as number)}
          </span>
        )}
        {running ? (
          <span className="inline-flex shrink-0 items-center gap-1 font-mono text-[10px] text-ink-3">
            <Loader2 className="h-2.5 w-2.5 animate-spin" />
            <RunningMs startedAt={span.startedAt} />
          </span>
        ) : (
          <span className="shrink-0 font-mono text-[10px] text-ink-4">{fmtS(span.durationMs)}</span>
        )}
      </button>
      {open && kids.map((k, i) => <SpanRow key={i} span={k} depth={depth + 1} />)}
    </div>
  )
}

/** Waterfall: one lane per span (tree order kept — indentation shows
 *  nesting), each bar positioned by started_at on the turn's time axis, bar
 *  length = duration. Parallel overlap reads directly as horizontally
 *  overlapping bars; nested approval shows inside its tool's lane span.
 *  Settled turns only (turn row anchors the axis; live keeps the tree). */
function WaterfallView({ spans, totalMs, turnStartedAt }: {
  spans: SpanTreeNode[]
  totalMs: number
  turnStartedAt?: number
}) {
  const lanes = useMemo(() => {
    const out: Array<{ node: SpanTreeNode; depth: number }> = []
    const walk = (nodes: SpanTreeNode[], depth: number) => {
      for (const n of nodes) {
        out.push({ node: n, depth })
        walk(n.children ?? [], depth + 1)
      }
    }
    walk(spans, 0)
    return out
  }, [spans])
  // Axis anchor: the turn row's started_at; fallback = earliest span.
  const x0 = turnStartedAt
    ?? Math.min(...lanes.map((l) => l.node.startedAt ?? Infinity))
  const pct = (t: number) => Math.max(0, Math.min(100, ((t - x0) / totalMs) * 100))
  return (
    <div className="space-y-0.5">
      <div className="flex items-center gap-1.5 text-[10px] text-ink-5">
        <span className="w-32 shrink-0" />
        <div className="relative min-w-0 flex-1">
          <span className="absolute left-0">0s</span>
          <span className="absolute right-0">{fmtS(totalMs)}</span>
        </div>
        <span className="w-12 shrink-0" />
      </div>
      {lanes.map(({ node, depth }) => {
        const st = node.startedAt ?? x0
        const dur = node.durationMs ?? 0
        const left = pct(st)
        const width = Math.max(0.4, (dur / totalMs) * 100)
        const color = KIND_COLOR[node.kind] ?? KIND_COLOR.tool
        return (
          <div key={node.seq} className="flex items-center gap-1.5">
            <span
              style={{ paddingLeft: depth * 8 }}
              className="w-32 shrink-0 truncate text-[11px] text-ink-3"
              title={`${node.name ?? node.kind} · ${fmtS(dur)}`}
            >
              {node.by && <span className="text-ink-5">{node.by}/</span>}
              {KIND_LABEL[node.kind] ?? node.name ?? node.kind}
              {typeof node.tool_goal === 'string' && (
                <span className="text-ink-3"> {node.tool_goal}</span>
              )}
            </span>
            <div className="relative h-3 min-w-0 flex-1 rounded bg-elevated/40">
              <span
                className="absolute top-0.5 h-2 rounded"
                style={{ left: `${left}%`, width: `${width}%`, backgroundColor: color, opacity: 0.85 }}
                title={`${node.name ?? node.kind} · ${fmtS(dur)}`}
              />
            </div>
            <span className="w-12 shrink-0 text-right font-mono text-[10px] text-ink-4">
              {fmtS(dur)}
            </span>
          </div>
        )
      })}
    </div>
  )
}
