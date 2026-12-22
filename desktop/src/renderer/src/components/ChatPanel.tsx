import { Suspense, lazy, memo, useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import {
  Check,
  Copy,
  Eye,
  FileText,
  FolderTree,
  Navigation,
  Paperclip,
  Pencil,
  Play,
  Plus,
  RefreshCw,
  Map as MapIcon,
  RotateCcw,
  Send,
  Settings,
  ShieldAlert,
  Square,
  Trash2,
  X,
} from 'lucide-react'
import { useStore, type ApprovalMember, type Message, type PendingApproval, type PendingClarify } from '../appStore'
import { cn } from '../lib/cn'
import { desktop } from '../lib/desktop'
import { detectLanguage } from '../lib/lang'
import { copyText } from '../lib/clipboard'
import { localImgUrl } from '../lib/localImage'
import { TurnTrace } from './TurnTrace'
import { TimingTrace } from './TimingTrace'
import { Markdown } from './Markdown'
import { FileOverlay } from './FileOverlay'
import { FileMention, type MentionCandidate } from './FileMention'
import logoUrl from '../assets/logo.png'

/** 空态品牌图（assets/logo.png 由 docs/_make_icons.py 从 docs/banner.jpg 生成）。 */
function BrandMark({ className }: { className?: string }) {
  return (
    <img
      src={logoUrl}
      alt="xihe"
      draggable={false}
      className={cn('rounded-xl object-cover', className)}
    />
  )
}

// Monaco diff is heavy — pulled only when a preview is actually opened.
const MonacoDiffPane = lazy(() =>
  import('./monaco/MonacoDiffPane').then((m) => ({ default: m.MonacoDiffPane }))
)

/** 1234 → "1.2k"; under 1000 stays plain digits. */
function fmtTokens(n: number): string {
  return n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n)
}

/** Picker candidates for the current @query. No '/' in the query → flat match
 *  over files AND dirs (dir rows are the entry points for level-by-level
 *  narrowing). A trailing '<dir>/' scope lists that directory's DIRECT
 *  children derived from the flat file list; the name part after the last '/'
 *  filters the child segment. Dir relPaths end with '/'. */
function filterMentions(files: string[], dirs: string[], query: string): MentionCandidate[] {
  const slash = query.lastIndexOf('/')
  const namePart = (slash >= 0 ? query.slice(slash + 1) : query).toLowerCase()
  if (slash >= 0) {
    const scope = query.slice(0, slash + 1)
    const seen = new Map<string, 'file' | 'dir'>()
    for (const f of files) {
      if (!f.startsWith(scope)) continue
      const rest = f.slice(scope.length)
      if (!rest) continue
      const cut = rest.indexOf('/')
      if (cut < 0) {
        if (!namePart || rest.toLowerCase().includes(namePart)) seen.set(scope + rest, 'file')
      } else {
        const seg = rest.slice(0, cut)
        if (!namePart || seg.toLowerCase().includes(namePart)) seen.set(scope + seg + '/', 'dir')
      }
    }
    const out: MentionCandidate[] = []
    for (const [rel, kind] of seen) {
      out.push({
        name: rel.slice(scope.length, kind === 'dir' ? -1 : undefined),
        relPath: rel,
        kind,
      })
    }
    out.sort((a, b) =>
      a.kind === b.kind ? a.name.localeCompare(b.name) : a.kind === 'dir' ? -1 : 1
    )
    return out.slice(0, 12)
  }
  const scored: { c: MentionCandidate; s: number }[] = []
  const push = (rel: string, kind: 'file' | 'dir') => {
    const name = (kind === 'dir' ? rel.slice(0, -1) : rel).split('/').pop() ?? rel
    const nl = name.toLowerCase()
    if (namePart && !nl.includes(namePart)) return
    const s = nl.startsWith(namePart) ? -3 : nl.includes(namePart) ? -2 : 0
    scored.push({ c: { name, relPath: rel, kind }, s })
  }
  for (const d of dirs) push(d, 'dir')
  for (const f of files) push(f, 'file')
  scored.sort((a, b) => a.s - b.s || a.c.relPath.localeCompare(b.c.relPath))
  return scored.slice(0, 12).map((x) => x.c)
}

/** Icon button revealed on row hover (user-bubble actions). */
function HoverIconBtn({ title, disabled, onClick, children }: {
  title: string
  disabled?: boolean
  onClick: () => void
  children: ReactNode
}) {
  return (
    <button
      onClick={onClick}
      disabled={disabled}
      title={title}
      className="mb-1 flex h-6 w-6 items-center justify-center rounded-md text-ink-4 opacity-0 hover:bg-elevated hover:text-ink-2 disabled:opacity-0 group-hover:opacity-100 disabled:group-hover:opacity-30"
    >
      {children}
    </button>
  )
}

function UsageBadge({ usage }: { usage: Message['usage'] }) {
  if (!usage) return null
  const title = `输入 ${usage.prompt} / 输出 ${usage.completion} tokens（${usage.calls ?? '?'} 次调用）`
  return (
    <div
      title={title}
      className="w-fit select-none rounded-md bg-elevated/60 px-1.5 py-0.5 text-[10px] text-ink-4"
    >
      ↑ {fmtTokens(usage.prompt)} ↓ {fmtTokens(usage.completion)}
    </div>
  )
}

/** First-run card — replaces the chat empty state while the model connection
 *  is unconfigured (api_key unset). Strict `=== false` so the pre-hydration
 *  flash (xiheConfig={}) keeps the ordinary empty state. */
function WelcomeCard({ onGoSettings }: { onGoSettings: () => void }) {
  return (
    <div className="max-w-md rounded-2xl border border-line bg-elevated px-6 py-5 text-center">
      <BrandMark className="mx-auto h-14 w-14" />
      <div className="mt-3 text-base font-semibold text-ink">欢迎使用xihe</div>
      <div className="mt-2 text-sm leading-relaxed text-ink-3">
        还差一步：配置模型连接后就能开始对话。在设置页填写 API Key
        并保存即可（会自动重启xihe生效）。
      </div>
      <button
        onClick={onGoSettings}
        className="mt-4 inline-flex items-center gap-1.5 rounded-lg bg-brand px-4 py-2 text-sm font-medium text-white hover:opacity-90"
      >
        <Settings className="h-4 w-4" />
        去配置模型连接
      </button>
    </div>
  )
}

/** Terminal install-state card — replaces the chat empty state when the serve
 *  child couldn't even spawn (no `xihe` on PATH). serve parks in not_found
 *  (retrying can't help), so recovery is user action + the retry button. */
function XiheMissingCard({ message }: { message?: string }) {
  const [copied, setCopied] = useState(false)
  const copy = async () => {
    if (!(await copyText('pip install -e .'))) return
    setCopied(true)
    setTimeout(() => setCopied(false), 1500)
  }
  return (
    <div className="max-w-md rounded-2xl border border-danger/50 bg-elevated px-6 py-5 text-center">
      <div className="text-base font-semibold text-ink">未找到 xihe 命令</div>
      <div className="mt-2 text-sm leading-relaxed text-ink-3">
        桌面版依赖 xihe CLI。在仓库根目录安装后再回来重试：
      </div>
      <div className="mt-3 flex items-center justify-center gap-1.5">
        <code className="rounded-md bg-panel px-2.5 py-1 text-xs text-ink-2">pip install -e .</code>
        <button
          onClick={() => void copy()}
          title="复制安装命令"
          className="rounded-md p-1.5 text-ink-4 transition hover:bg-elevated hover:text-ink-2"
        >
          {copied ? <Check className="h-3.5 w-3.5 text-success" /> : <Copy className="h-3.5 w-3.5" />}
        </button>
      </div>
      <div className="mt-2 text-xs text-ink-4">
        安装在别处？设 XIHE_BIN 环境变量指向 xihe 可执行文件后重启桌面版
      </div>
      <div className="mt-4 flex items-center justify-center gap-2">
        <button
          onClick={() => void desktop.serveRestart()}
          className="inline-flex items-center gap-1.5 rounded-lg bg-brand px-4 py-2 text-sm font-medium text-white hover:opacity-90"
        >
          <RefreshCw className="h-4 w-4" />
          已安装，重试
        </button>
        <button
          onClick={() => void desktop.openServeLog()}
          className="inline-flex items-center gap-1.5 rounded-lg border border-line-strong px-4 py-2 text-sm text-ink-2 transition hover:bg-elevated"
        >
          <FileText className="h-4 w-4" />
          查看日志
        </button>
      </div>
      {message && <div className="mt-3 break-all text-[11px] text-danger/70">{message}</div>}
    </div>
  )
}

/** Approval-time path resolution. The approval gate fires BEFORE dispatch's
 *  path rewriting, so args.path is the raw model-supplied value — often
 *  relative to the workspace the conversation is bound to (resolve at click
 *  time via the store snapshot; the card is only visible in the active conv).
 *  Returns null when no binding can anchor a relative path. */
function resolveApprovalPath(rawPath: string): string | null {
  if (typeof rawPath !== 'string' || !rawPath) return null
  if (/^[a-zA-Z]:[\\/]/.test(rawPath) || rawPath.startsWith('/') || rawPath.startsWith('\\\\')) {
    return rawPath
  }
  const s = useStore.getState()
  const convId = s.activeConvId
  const wsId = convId ? s.convWorkspace[convId] : undefined
  const workdir = wsId ? s.workspaces.find((w) => w.id === wsId)?.workdir : undefined
  if (!workdir) return null
  const sep = workdir.includes('\\') ? '\\' : '/'
  return workdir.endsWith(sep) ? workdir + rawPath : workdir + sep + rawPath
}

const RESET_REASON_LABEL: Record<string, string> = {
  manual: '手动',
  idle: '闲置超时',
  daily: '每日重置',
}

/** Reset divider shown before the first message of a post-reset round (or as
 *  a trailing marker when the new round has no messages yet). Takes the place
 *  of the time divider — stacking both reads as noise. */
function resetDividerLabel(reason?: string): string {
  const label = RESET_REASON_LABEL[reason ?? ''] ?? (reason ? reason : '')
  return label ? `⟲ 上下文已重置（${label}）` : '⟲ 上下文已重置'
}

const PREVIEW_MAX_CHARS = 256 * 1024

type PreviewState =
  | { kind: 'idle' }
  | { kind: 'loading' }
  | {
      kind: 'diff'
      oldText: string
      newText: string
      oldHeader: string
      newHeader: string
      language?: string
    }
  | { kind: 'unavailable'; reason: string }

/** 「查看变更」 body of the approval card. While the approval is PENDING the
 *  write hasn't landed, so desktop readFile sees the true pre-change content —
 *  that's the old side of the write_file diff. patch compares its own
 *  old/new snippets (hunk-level, more focused than the whole file). */
function ApprovalChangePreview({ name, args }: { name: string; args?: string }) {
  const [open, setOpen] = useState(false)
  const [state, setState] = useState<PreviewState>({ kind: 'idle' })

  async function load(): Promise<void> {
    let parsed: Record<string, unknown>
    try {
      parsed = JSON.parse(args ?? '')
    } catch {
      setState({ kind: 'unavailable', reason: '参数不可解析（旧版 serve 或参数过大被截断）' })
      return
    }
    if (name === 'patch') {
      const oldText = typeof parsed.old === 'string' ? parsed.old : ''
      const newText = typeof parsed.new === 'string' ? parsed.new : ''
      if (Math.max(oldText.length, newText.length) > PREVIEW_MAX_CHARS) {
        setState({ kind: 'unavailable', reason: '变更内容过大，请批准后从 diff 卡查看' })
        return
      }
      setState({
        kind: 'diff',
        oldText,
        newText,
        oldHeader: '替换前（片段）',
        newHeader: '替换后（片段）',
        language: detectLanguage(String(parsed.path ?? '')),
      })
      return
    }
    // write_file
    const newText = typeof parsed.content === 'string' ? parsed.content : ''
    const absPath = resolveApprovalPath(String(parsed.path ?? ''))
    if (!absPath) {
      setState({ kind: 'unavailable', reason: '相对路径且会话未绑定工作空间，无法定位文件' })
      return
    }
    if (newText.length > PREVIEW_MAX_CHARS) {
      setState({ kind: 'unavailable', reason: '写入内容过大，请批准后从 diff 卡查看' })
      return
    }
    const r = await desktop.readFile(absPath)
    if (r.ok && r.truncated) {
      setState({ kind: 'unavailable', reason: '原文件超过 1 MB，无法完整对比' })
      return
    }
    const oldText = r.ok ? r.content : ''
    setState({
      kind: 'diff',
      oldText,
      newText,
      oldHeader: r.ok ? '磁盘当前内容' : '（新文件，磁盘无此文件）',
      newHeader: '将写入的内容',
      language: detectLanguage(absPath),
    })
  }

  function toggle(): void {
    const next = !open
    setOpen(next)
    if (next && state.kind === 'idle') {
      setState({ kind: 'loading' })
      void load()
    }
  }

  return (
    <div className="mt-2">
      <button
        type="button"
        onClick={toggle}
        className="inline-flex items-center gap-1 text-xs text-warning/90 hover:text-warning"
      >
        <Eye className="h-3 w-3" />
        {open ? '收起变更' : '查看变更'}
      </button>
      {open && (
        <div className="mt-1.5 w-[36rem] max-w-full overflow-hidden rounded-lg border border-line bg-app">
          {state.kind === 'loading' && (
            <div className="px-3 py-2 text-xs text-ink-4">读取变更内容…</div>
          )}
          {state.kind === 'unavailable' && (
            <div className="px-3 py-2 text-xs text-ink-4">{state.reason}</div>
          )}
          {state.kind === 'diff' && (
            <div className="h-64">
              <Suspense fallback={<div className="px-3 py-2 text-xs text-ink-4">对比视图加载中…</div>}>
                <MonacoDiffPane
                  oldText={state.oldText}
                  newText={state.newText}
                  oldHeader={state.oldHeader}
                  newHeader={state.newHeader}
                  language={state.language}
                />
              </Suspense>
            </div>
          )}
        </div>
      )}
    </div>
  )
}

/** Approval card — surfaces dangerous operations blocked mid-turn for the
 *  user's verdict. 并发同规则聚组卡：multi 时逐成员列行，行按钮单独裁决
 *  （成员 id），组按钮整组裁决（组 id）。Buttons only while the turn (and
 *  the request) is live; settled/expired cards stay as a record with badges. */
function ApprovalCard({ ap, running, onApprove }: {
  ap: PendingApproval
  running: boolean
  onApprove: (id: string, approved: boolean, always?: boolean) => void
}) {
  const expired = ap.status === 'expired'
  const members: ApprovalMember[] = ap.members?.length
    ? ap.members
    : [{
        id: ap.id, name: ap.name, summary: ap.summary, args: ap.args,
        status: ap.status === 'approved' ? 'approved'
          : ap.status === 'denied' ? 'denied' : 'pending',
      }]
  const multi = members.length > 1
  const anyPending = members.some((mem) => mem.status === 'pending')
  // Expired card: rows still pending read as expired (they can never be
  // answered — the turn is gone).
  const effStatus = (mem: ApprovalMember): ApprovalMember['status'] | 'expired' =>
    expired && mem.status === 'pending' ? 'expired' : mem.status
  // Preview is pending-only: after settle the write has landed (or the turn
  // moved on), so a disk read would no longer show the pre-change content.
  const previewable = (mem: ApprovalMember) =>
    effStatus(mem) === 'pending' && mem.args != null &&
    (mem.name === 'write_file' || mem.name === 'patch')
  const badge = (st: ApprovalMember['status'] | 'expired') => (
    <span
      className={
        'rounded-md px-1.5 py-0.5 text-[10px] ' +
        (st === 'approved' ? 'bg-success/10 text-success'
          : st === 'denied' ? 'bg-danger/10 text-danger'
          : 'bg-ink/10 text-ink-3')
      }
    >
      {st === 'approved' ? '已批准' : st === 'denied' ? '已拒绝' : '已失效'}
    </span>
  )
  const groupButtons = (target: string, labels: { ok: string; deny: string }) =>
    running ? (
      <div className="mt-2 flex gap-2">
        <button
          onClick={() => onApprove(target, true)}
          className="rounded-lg bg-emerald-600 px-3 py-1 text-xs font-medium text-white hover:bg-emerald-500"
        >
          {labels.ok}
        </button>
        <button
          onClick={() => onApprove(target, true, true)}
          title="批准这一次，且本会话内相同操作不再询问"
          className="rounded-lg border border-success/50 px-3 py-1 text-xs font-medium text-success hover:bg-success/10"
        >
          批准，不再询问
        </button>
        <button
          onClick={() => onApprove(target, false)}
          className="rounded-lg bg-rose-600 px-3 py-1 text-xs font-medium text-white hover:bg-rose-500"
        >
          {labels.deny}
        </button>
      </div>
    ) : (
      // Request outlived the running flag locally (socket dropped before
      // complete) — same treatment as expired, without rewriting status.
      <div className="mt-2 text-xs text-ink-4">等待答复（回合已结束，无法批复）</div>
    )

  // Solo — the original single-operation card (buttons target the group id,
  // which for one member is the same verdict path).
  if (!multi) {
    const mem = members[0]
    const st = effStatus(mem)
    return (
      <div className="w-fit rounded-xl border border-warning/40 bg-warning/10 px-3 py-2.5 text-sm">
        <div className="flex items-center gap-1.5 font-medium text-warning">
          <ShieldAlert className="h-4 w-4" />
          危险操作待确认
          <span className="text-[10px] font-normal text-ink-4">{mem.name}</span>
        </div>
        <div className="mt-1 max-w-md whitespace-pre-wrap break-all text-ink-2">{mem.summary}</div>
        {previewable(mem) && <ApprovalChangePreview name={mem.name} args={mem.args} />}
        {st === 'pending' ? (
          groupButtons(ap.id, { ok: '批准', deny: '拒绝' })
        ) : (
          <div className="mt-2">{badge(st)}</div>
        )}
      </div>
    )
  }

  // Multi — one row per member: its own summary + badge + 批/拒 override; the
  // footer's group buttons settle every still-pending member at once.
  return (
    <div className="w-fit rounded-xl border border-warning/40 bg-warning/10 px-3 py-2.5 text-sm">
      <div className="flex items-center gap-1.5 font-medium text-warning">
        <ShieldAlert className="h-4 w-4" />
        危险操作待确认
        <span className="text-[10px] font-normal text-ink-4">{ap.name}</span>
        <span className="text-[10px] font-normal text-ink-4">共 {members.length} 项</span>
      </div>
      {members.map((mem) => (
        <div key={mem.id} className="mt-2 border-t border-warning/20 pt-2">
          <div className="flex items-start justify-between gap-2">
            <div className="max-w-md whitespace-pre-wrap break-all text-ink-2">{mem.summary}</div>
            {effStatus(mem) !== 'pending' && badge(effStatus(mem))}
          </div>
          {previewable(mem) && <ApprovalChangePreview name={mem.name} args={mem.args} />}
          {effStatus(mem) === 'pending' && running && (
            <div className="mt-1.5 flex gap-2">
              <button
                onClick={() => onApprove(mem.id, true)}
                className="rounded-lg border border-success/50 px-2.5 py-0.5 text-xs font-medium text-success hover:bg-success/10"
              >
                批准此项
              </button>
              <button
                onClick={() => onApprove(mem.id, false)}
                className="rounded-lg border border-danger/50 px-2.5 py-0.5 text-xs font-medium text-danger hover:bg-danger/10"
              >
                拒绝此项
              </button>
            </div>
          )}
        </div>
      ))}
      {anyPending && !expired && running && groupButtons(ap.id, { ok: '批准全部', deny: '拒绝全部' })}
    </div>
  )
}

/** Clarify card — the agent asks the user a question mid-turn and WAITS:
 *  the answer (option click or free text) resolves the pending question
 *  server-side and the turn continues with it. Settled/expired cards stay as
 *  a record with the delivered answer. */
function ClarifyCard({ cl, running, onAnswer }: {
  cl: PendingClarify
  running: boolean
  onAnswer: (id: string, answer: string) => void
}) {
  const [draft, setDraft] = useState('')
  const live = cl.status === 'pending' && running
  return (
    <div className="w-fit max-w-md rounded-xl border border-sky-400/40 bg-sky-400/10 px-3 py-2.5 text-sm">
      <div className="flex items-center gap-1.5 font-medium text-sky-300">
        <Navigation className="h-4 w-4 rotate-0" />
        需要澄清
      </div>
      <div className="mt-1 whitespace-pre-wrap break-all text-ink-2">{cl.question}</div>
      {live ? (
        <>
          {cl.options.length > 0 && (
            <div className="mt-2 flex flex-wrap gap-1.5">
              {cl.options.map((opt) => (
                <button
                  key={opt}
                  onClick={() => onAnswer(cl.id, opt)}
                  className="rounded-lg border border-sky-400/50 px-2.5 py-1 text-xs text-sky-200 transition hover:bg-sky-400/20"
                >
                  {opt}
                </button>
              ))}
            </div>
          )}
          <div className="mt-2 flex gap-1.5">
            <input
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter' && draft.trim()) {
                  e.preventDefault()
                  onAnswer(cl.id, draft)
                  setDraft('')
                }
              }}
              placeholder="或输入自定义回答…"
              className="w-56 rounded-lg border border-line bg-panel px-2 py-1 text-xs text-ink outline-none focus:border-sky-400/60"
            />
            <button
              onClick={() => {
                if (!draft.trim()) return
                onAnswer(cl.id, draft)
                setDraft('')
              }}
              disabled={!draft.trim()}
              className="rounded-lg bg-sky-500 px-3 py-1 text-xs font-medium text-white hover:opacity-90 disabled:opacity-30"
            >
              回答
            </button>
          </div>
        </>
      ) : (
        <div className="mt-2">
          {cl.status === 'answered' ? (
            <span className="rounded-md bg-sky-400/10 px-1.5 py-0.5 text-[10px] text-sky-300">
              已回答：{cl.answer ?? '（另一个客户端）'}
            </span>
          ) : cl.status === 'pending' ? (
            <span className="text-xs text-ink-4">等待回答（回合已结束，无法答复）</span>
          ) : (
            <span className="rounded-md bg-elevated/60 px-1.5 py-0.5 text-[10px] text-ink-4">
              未收到回答
            </span>
          )}
        </div>
      )}
    </div>
  )
}

/** Stable-callback bundle shared by the memoized rows — the object identity is
 *  preserved across renders (useMemo in ChatPanel), so unchanged rows skip
 *  re-render entirely during a streaming turn. */
interface UserRowCbs {
  onStartEdit: (m: Message) => void
  onEditText: (t: string) => void
  onConfirmEdit: (index: number, text: string) => void
  onCancelEdit: () => void
  onCopy: (m: Message) => void
  onResend: (index: number) => void
  onDeleteTurn: (index: number) => void
  onPreviewFile: (path: string) => void
}

interface AssistantRowCbs {
  onApprove: (id: string, approved: boolean, always?: boolean) => void
  onAnswerClarify: (id: string, answer: string) => void
  onLoadTrace: (anchor: string) => void
  onToggleRaw: (id: string) => void
  onCopy: (m: Message) => void
  onRegenerate: (index: number) => void
  onGoSettings: () => void
  onContinue: () => void
}

const UserRow = memo(function UserRow({ m, i, editing, editText, copied, disabled, deletable, cbs }: {
  m: Message
  i: number
  editing: boolean
  editText: string
  copied: boolean
  disabled: boolean
  /** The turn has a serve row id (persisted) — the delete button works only
   *  against a real DB row; an optimistic bubble or a stale-history row has
   *  none and stays unclickable instead of failing silently on click. */
  deletable: boolean
  cbs: UserRowCbs
}) {
  const editTaRef = useRef<HTMLTextAreaElement>(null)
  const openLightbox = useStore((s) => s.openLightbox)
  // Auto-grow the edit textarea with its content (capped by max-h-64).
  useEffect(() => {
    if (!editing) return
    const ta = editTaRef.current
    if (!ta) return
    ta.style.height = 'auto'
    ta.style.height = `${ta.scrollHeight}px`
  }, [editText, editing])
  return (
    <div className="flex justify-end">
      {editing ? (
        <div className="flex w-[75%] flex-col items-end gap-1.5">
          <textarea
            ref={editTaRef}
            autoFocus
            value={editText}
            onChange={(e) => cbs.onEditText(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.shiftKey && !e.ctrlKey && !e.metaKey) {
                e.preventDefault()
                cbs.onConfirmEdit(i, editText)
              } else if (e.key === 'Escape') {
                e.preventDefault()
                cbs.onCancelEdit()
              }
            }}
            className="max-h-64 w-full resize-none overflow-y-auto rounded-2xl rounded-br-sm border border-line bg-panel px-3.5 py-2 text-sm text-ink outline-none focus:border-brand"
          />
          <div className="flex gap-2">
            <button
              onClick={cbs.onCancelEdit}
              className="rounded-lg border border-line px-3 py-1 text-xs text-ink-3 hover:bg-elevated"
            >
              取消
            </button>
            <button
              onClick={() => cbs.onConfirmEdit(i, editText)}
              disabled={!editText.trim()}
              className="rounded-lg bg-brand px-3 py-1 text-xs font-medium text-white hover:opacity-90 disabled:opacity-30"
            >
              发送
            </button>
          </div>
        </div>
      ) : (
        <div className="group flex max-w-[75%] items-end gap-1.5">
          {m.ts && <HoverTimestamp iso={m.ts} side="left" />}
          <HoverIconBtn title="复制" onClick={() => cbs.onCopy(m)}>
            {copied ? <Check className="h-3.5 w-3.5 text-success" /> : <Copy className="h-3.5 w-3.5" />}
          </HoverIconBtn>
          <HoverIconBtn
            title="编辑：修改这条消息后重新发送（之后的回复会被撤回）"
            disabled={disabled}
            onClick={() => cbs.onStartEdit(m)}
          >
            <Pencil className="h-3.5 w-3.5" />
          </HoverIconBtn>
          <HoverIconBtn
            title="重新发送：撤回此消息及之后的回复，重新发送"
            disabled={disabled}
            onClick={() => cbs.onResend(i)}
          >
            <RotateCcw className="h-3.5 w-3.5" />
          </HoverIconBtn>
          <HoverIconBtn
            title={deletable
              ? '删除本轮：移除这条消息及其回复（之后的轮次保留）'
              : '本轮尚无服务端记录（未完成或历史未同步），暂不能删除'}
            disabled={!deletable}
            onClick={() => cbs.onDeleteTurn(i)}
          >
            <Trash2 className="h-3.5 w-3.5" />
          </HoverIconBtn>
          <div className="flex max-w-full flex-col items-end gap-1">
            {!!m.attachments?.length && (
              <div className="flex max-w-full flex-wrap justify-end gap-1">
                {m.attachments.map((a, idx) => {
                  const isImg = /\.(png|jpe?g|gif|webp|bmp)$/i.test(a.path)
                  const isPdf = /\.(pdf|docx|xlsx)$/i.test(a.path)
                  if (isPdf)
                    return (
                      <button
                        key={`${a.path}:${idx}`}
                        className="group inline-flex cursor-pointer items-center gap-1 rounded-lg border border-line bg-panel px-2 py-1 text-xs text-ink-3 transition hover:bg-elevated hover:text-ink"
                        title={`${a.path} — 点击预览`}
                        onClick={() => cbs.onPreviewFile(a.path)}
                      >
                        <FileText className="h-3.5 w-3.5 shrink-0" />
                        <span className="max-w-[180px] truncate">{a.name}</span>
                        <span className="shrink-0 rounded bg-brand/10 px-1 py-px text-[10px] text-brand">预览</span>
                        <Eye className="hidden h-3 w-3 shrink-0 text-ink-4 group-hover:block" />
                      </button>
                    )
                  return isImg ? (
                    <img
                      key={`${a.path}:${idx}`}
                      src={localImgUrl(a.path)}
                      alt={a.name}
                      title={a.desc || a.path}
                      onClick={() => openLightbox(localImgUrl(a.path), a.name)}
                      className="max-h-40 max-w-[240px] cursor-zoom-in rounded-lg border border-line object-cover"
                    />
                  ) : (
                    <span
                      key={`${a.path}:${idx}`}
                      className="inline-flex items-center gap-1 rounded-lg border border-line bg-panel px-2 py-1 text-xs text-ink-3"
                      title={a.path}
                    >
                      <FileText className="h-3.5 w-3.5 shrink-0" />
                      <span className="max-w-[180px] truncate">{a.name}</span>
                    </span>
                  )
                })}
              </div>
            )}
            {m.content && (
              <div className="whitespace-pre-wrap rounded-2xl rounded-br-sm bg-bubble px-3.5 py-2 text-sm text-bubble-ink">
                {m.content}
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  )
})

/** 重新生成 truncates this turn AND everything after it. Fires directly —
 *  the two-step confirm was dropped per user request (the title still tells
 *  what happens; truncation is rollback-able by re-sending). */
function RegenButton({ index, pending, onRegenerate }: {
  index: number
  pending: boolean
  onRegenerate: (index: number) => void
}) {
  return (
    <button
      onClick={() => onRegenerate(index)}
      disabled={pending}
      title="重新生成本轮回答；该轮之后的对话将被删除"
      className="flex select-none items-center gap-1 text-[10px] text-ink-4 transition hover:text-ink-2 disabled:opacity-30"
    >
      <RefreshCw className="h-3 w-3" />
      重新生成
    </button>
  )
}

const AssistantRow = memo(function AssistantRow({ m, i, convId, running, pending, isRaw, copied, cbs }: {
  m: Message
  i: number
  convId: string
  running: boolean
  pending: boolean
  isRaw: boolean
  copied: boolean
  cbs: AssistantRowCbs
}) {
  const liveTools = m.trace?.filter((t) => t.kind === 'tool').length ?? 0
  const openLightbox = useStore((s) => s.openLightbox)
  const total = liveTools || m.toolsCount || 0
  const hasThought = m.trace?.some((t) => t.kind === 'thought')
  const hasSteer = m.trace?.some((t) => t.kind === 'steer')
  const showTrace = !!total || !!hasThought || !!hasSteer || !!m.hasReasoning
  // Absolute image paths written in the reply TEXT render as an attachment
  // strip under the message — single source of truth: content is persisted,
  // so live turns and reloaded history behave identically (image_render's
  // result hint makes the model mention the path in plain text).
  return (
    <div className="group flex items-start justify-start">
      <div className="flex max-w-[80%] flex-col gap-1">
        {showTrace && (
          <TurnTrace
            trace={m.trace}
            pending={!!m.pending}
            toolsCount={total}
            hasReasoning={m.hasReasoning}
            anchor={m.msgId}
            onLoadTrace={cbs.onLoadTrace}
          />
        )}
        {m.timing && ((m.timing.totalMs ?? 0) > 0 ||
                      (pending && (m.timing.spans?.length ?? 0) > 0)) && (
          <TimingTrace convId={convId} timing={m.timing} />
        )}
        {(m.pendingApprovals ?? []).map((ap) => (
          <ApprovalCard
            key={ap.id}
            ap={ap}
            running={running}
            onApprove={cbs.onApprove}
          />
        ))}
        {m.pendingClarify && (
          <ClarifyCard
            cl={m.pendingClarify}
            running={running}
            onAnswer={cbs.onAnswerClarify}
          />
        )}
        <div
          className={cn(
            'rounded-2xl rounded-bl-sm px-3.5 py-2 text-sm',
            m.error
              ? 'border border-danger/40 bg-danger/10 text-danger'
              : 'bg-elevated text-ink'
          )}
        >
          {/* Pending turns render plain text: re-parsing the whole growing
              markdown (react-markdown + re-highlighting every code block) per
              delta was the long-turn freeze. Full markdown — including
              mermaid, whose render costs 100ms+ — mounts once the turn
              completes and this row's identity goes stable. */}
          {m.pending || isRaw ? (
            <div className="whitespace-pre-wrap break-words">{m.content}</div>
          ) : (
            <Markdown content={m.content} />
          )}
          {m.pending && !m.stopping && (() => {
            // The pending cue must stay visible for the WHOLE turn —
            // text already streamed + a long tool running otherwise
            // looks like a finished reply.
            const runningTool = m.trace?.some(
              (t) => t.kind === 'tool' && t.status === 'running'
            )
            if (runningTool)
              return <span className="text-ink-4">正在执行工具…</span>
            if (m.content === '')
              return <span className="text-ink-4">正在思考…</span>
            return (
              <span className="ml-0.5 inline-flex items-center gap-1 align-middle text-ink-4">
                <span className="inline-block h-3 w-1.5 animate-pulse bg-ink-3" />
                处理中…
              </span>
            )
          })()}
          {m.pending && m.stopping && (
            <span className="ml-1 text-warning">正在停止…</span>
          )}
        </div>
        {(!m.pending || (m.attachments?.length ?? 0) > 0) &&
          (m.attachments ?? [])
            .filter((a) => /\.(png|jpe?g|gif|webp|bmp)$/i.test(a.path))
            .map((a) => (
              <img
                key={`att:${a.path}`}
                src={localImgUrl(a.path)}
                alt={a.name}
                title={a.desc || `${a.name} — 点击全屏查看`}
                onClick={() => openLightbox(localImgUrl(a.path), a.name)}
                onError={(e) => {
                  e.currentTarget.style.display = 'none'
                }}
                className="max-h-96 max-w-full cursor-zoom-in self-start rounded-lg border border-line"
              />
            ))}
        {!m.pending && m.error && /api_key|配置/.test(m.content) && (
          <button
            onClick={cbs.onGoSettings}
            className="w-fit text-[10px] text-danger hover:text-danger/80"
          >
            打开设置
          </button>
        )}
        {!m.pending && m.content && (
          <div className="flex items-center gap-3">
            <button
              onClick={() => cbs.onToggleRaw(m.id)}
              className="select-none text-[10px] text-ink-4 hover:text-ink-2"
            >
              {isRaw ? '渲染显示' : '查看原文'}
            </button>
            <button
              onClick={() => cbs.onCopy(m)}
              className="flex select-none items-center gap-1 text-[10px] text-ink-4 hover:text-ink-2"
            >
              {copied ? <Check className="h-3 w-3 text-success" /> : <Copy className="h-3 w-3" />}
              {copied ? '已复制' : '复制'}
            </button>
            <RegenButton index={i} pending={pending} onRegenerate={cbs.onRegenerate} />
          </div>
        )}
        {m.interrupted && (
          <div className="inline-flex w-fit items-center gap-1 rounded-md bg-warning/10 px-1.5 py-0.5 text-[10px] text-warning/80">
            <Square className="h-2.5 w-2.5" />
            已停止
          </div>
        )}
        {m.incomplete && !m.interrupted && (
          <div className="inline-flex w-fit items-center gap-1.5 rounded-md bg-warning/10 px-1.5 py-0.5 text-[10px] text-warning/80">
            <span className="inline-flex items-center gap-1">
              <Square className="h-2.5 w-2.5" />
              未完成
            </span>
            <button
              onClick={cbs.onContinue}
              disabled={pending}
              title="已执行的工具调用结果已保留，继续从中断处处理"
              className="inline-flex items-center gap-1 rounded px-1 py-0.5 font-medium text-warning transition hover:bg-warning/20 disabled:opacity-30"
            >
              <Play className="h-2.5 w-2.5" />
              继续
            </button>
          </div>
        )}
        {!m.pending && !m.error && <UsageBadge usage={m.usage} />}
      </div>
      {m.ts && !m.pending && <HoverTimestamp iso={m.ts} side="right" />}
    </div>
  )
})

/** 企微式时间体系：
 *  分隔条 = 间隔超阈值时在消息间插入居中自适应时间（今天 HH:mm / 昨天 HH:mm /
 *  MM月DD日 HH:mm / YYYY年MM月DD日 HH:mm），连续快速对话不插入。
 *  单条消息 = hover 时在消息旁空白处显示完整时间（YYYY-MM-DD HH:mm:ss），
 *  用户消息左侧、agent 消息右侧，不常驻。 */
const TIME_DIVIDER_GAP_MS = 5 * 60 * 1000 // 5 分钟

/** 分隔条用的自适应格式——短、一眼读出"这是多久以前的事"。 */
function formatDividerTime(iso: string): string | null {
  const date = new Date(iso)
  if (isNaN(date.getTime())) return null
  const now = new Date()
  const time = date.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false })
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime()
  const startOfYesterday = startOfToday - 86400_0000
  const msgTime = date.getTime()
  if (msgTime >= startOfToday) return time
  if (msgTime >= startOfYesterday) return `昨天 ${time}`
  if (date.getFullYear() === now.getFullYear())
    return `${date.getMonth() + 1}月${date.getDate()}日 ${time}`
  return `${date.getFullYear()}年${date.getMonth() + 1}月${date.getDate()}日 ${time}`
}

/** hover 用的完整格式——精确到秒，排查"到底几点发的"用。 */
function formatFullTime(iso: string): string | null {
  const date = new Date(iso)
  if (isNaN(date.getTime())) return null
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ` +
         `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
}

/** Whether a time divider should appear before message index i. */
function needsDivider(messages: Message[], index: number): string | null {
  const current = messages[index]
  if (!current?.ts) return null
  const currentTime = new Date(current.ts).getTime()
  if (isNaN(currentTime)) return null
  const previous = index > 0 ? messages[index - 1] : null
  if (!previous?.ts) return formatDividerTime(current.ts)
  const previousTime = new Date(previous.ts).getTime()
  if (isNaN(previousTime)) return formatDividerTime(current.ts)
  if (currentTime - previousTime < TIME_DIVIDER_GAP_MS) return null
  return formatDividerTime(current.ts)
}

/** Hover-revealed per-message timestamp — hidden by default, fades in when
 *  the mouse enters the message row. Rendered in the blank margin beside
 *  the bubble (user: left, assistant: right). */
function HoverTimestamp({ iso, side }: { iso: string; side: 'left' | 'right' }) {
  const text = formatFullTime(iso)
  if (!text) return null
  return (
    <span
      className={cn(
        'shrink-0 self-center whitespace-nowrap text-[9px] text-ink-5 opacity-0 transition-opacity group-hover:opacity-100',
        side === 'left' ? 'pr-0.5' : 'pl-0.5'
      )}
    >
      {text}
    </span>
  )
}

export function ChatPanel() {
  const activeConvId = useStore((s) => s.activeConvId)
  const resetConversation = useStore((s) => s.resetConversation)
  const convCount = useStore((s) => s.conversations.length)
  const messages = useStore((s) =>
    s.activeConvId ? s.sessions[s.activeConvId] ?? [] : []
  )
  const sendMessage = useStore((s) => s.sendMessage)
  const newConversation = useStore((s) => s.newConversation)
  const interrupt = useStore((s) => s.interrupt)
  const steer = useStore((s) => s.steer)
  const resendMessage = useStore((s) => s.resendMessage)
  const deleteTurn = useStore((s) => s.deleteTurn)
  const regenerateMessage = useStore((s) => s.regenerateMessage)
  const editAndResendMessage = useStore((s) => s.editAndResendMessage)
  const approve = useStore((s) => s.approve)
  const answerClarify = useStore((s) => s.answerClarify)
  const loadTrace = useStore((s) => s.loadTrace)
  const serveConnected = useStore((s) => s.serveConnected)
  const xiheConfig = useStore((s) => s.xiheConfig)
  const xiheStatus = useStore((s) => s.xiheStatus)
  const setTab = useStore((s) => s.setTab)
  const [input, setInput] = useState('')
  // 已上传待发送的附件（serve 已落盘，带服务器端 path）。选文件即上传，
  // 发送时随 send 帧的 attachments 字段回传；chip 可单个移除。
  const [pendingFiles, setPendingFiles] = useState<{ name: string; path: string; size: number }[]>([])
  const [uploading, setUploading] = useState(false)
  // @-mention picker state (workspace-bound conversations). `ws` holds the
  // workspace whose index backs the open picker — null when closed/unbound.
  const [mention, setMention] = useState<{
    open: boolean
    items: MentionCandidate[]
    index: number
  }>({ open: false, items: [], index: 0 })
  const mentionWs = useStore((s) => {
    const cid = s.activeConvId
    const wid = cid ? s.convWorkspace[cid] : undefined
    return wid ? s.workspaces.find((w) => w.id === wid) : undefined
  })
  // Workspace chip in the input bar: bound name / "未绑定" — click opens the
  // rebind picker (bind, rebind, unbind; takes effect on the next send).
  const boundWsId = useStore((s) =>
    s.activeConvId ? s.convWorkspace[s.activeConvId] : undefined)
  const workspaces = useStore((s) => s.workspaces)
  const bindConversationWorkspace = useStore((s) => s.bindConversationWorkspace)
  const [wsPickerOpen, setWsPickerOpen] = useState(false)
  // Click-outside close: a single document listener while open.
  useEffect(() => {
    if (!wsPickerOpen) return
    const close = () => setWsPickerOpen(false)
    document.addEventListener('click', close)
    return () => document.removeEventListener('click', close)
  }, [wsPickerOpen])
  const [previewPath, setPreviewPath] = useState<string | null>(null)
  // Flat file+dir index per workspace (relPath lists; dirs carry a trailing
  // '/'), cached for the picker; rebuilt on open when fsVersion moved.
  const mentionIndexRef = useRef<{
    wsDir: string
    fsVersion: number
    files: string[]
    dirs: string[]
  } | null>(null)
  // Plan mode: sends run read-only planning + an approval card; approval
  // auto-starts the execution turn (serve-side). Sticky — stays armed until
  // toggled off, for consecutive planning tasks.
  const [planMode, setPlanMode] = useState(false)
  // User-message edit: the bubble in edit mode (editingId) swaps to a
  // textarea; confirm rolls the conversation back to before it and sends the
  // edited text as a fresh turn.
  const [editingId, setEditingId] = useState<string | null>(null)
  const [editText, setEditText] = useState('')
  // Message whose copy click just succeeded — swaps Copy→Check briefly.
  const [copiedId, setCopiedId] = useState<string | null>(null)
  // Assistant messages render markdown by default; per-message escape hatch
  // back to the raw text (查看原文).
  const [rawIds, setRawIds] = useState<Set<string>>(new Set())
  const toggleRaw = useCallback((id: string) =>
    setRawIds((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    }), [])
  const scrollRef = useRef<HTMLDivElement>(null)
  const inputRef = useRef<HTMLTextAreaElement>(null)
  const pending = messages.some((m) => m.role === 'assistant' && m.pending)

  // xihe (when serveConnected) supports steer while a turn runs. The stop
  // button shows while `running`.
  const running = pending && serveConnected

  // Don't yank the view when the user scrolls up (reading history, expanding a
  // 思考/工具 trace): auto-follow new content only while already near the
  // bottom. Opening/switching a conversation re-arms the follow.
  const stickRef = useRef(true)
  // The user has actively left the bottom (scrolled up to read) and the view
  // must stay put until they scroll back. Separating this from `stickRef` is
  // what makes follow-survive: during a stream the list keeps growing, so a
  // fresh distance<80 reading on every onScroll is *not* "user came back" —
  // it's the stream. Only an explicit user action (non-programmatic scroll to
  // near-bottom, or downward intent to the bottom) clears it. See onScroll.
  const userDetachedRef = useRef(false)

  // Bottom sentinel: jump/follow scroll THIS node into view instead of
  // scrollTo(scrollHeight) — scrollHeight at call time is stale when async
  // content (image attachments) loads afterwards and grows the list, leaving
  // the view stranded mid-way. Anchoring to the sentinel re-resolves on every
  // layout change, including late image loads.
  const bottomRef = useRef<HTMLDivElement>(null)
  // Set just before a programmatic follow-scroll; onScroll consumes it (one
  // shot) so the yank's own near-bottom reading can't re-arm stick mode
  // against a user who just scrolled up.
  const programmaticScroll = useRef(false)

  useEffect(() => {
    stickRef.current = true
    userDetachedRef.current = false
    setEditingId(null)
    // Jump after the new conv's DOM commits (double-rAF: commit → layout →
    // paint), so the sentinel exists at its final position.
    const raf = requestAnimationFrame(() => {
      requestAnimationFrame(() => {
        programmaticScroll.current = true
        bottomRef.current?.scrollIntoView({ block: 'end' })
      })
    })
    return () => cancelAnimationFrame(raf)
  }, [activeConvId])

  useEffect(() => {
    if (!stickRef.current) return
    // rAF-aligned: coalesced store flushes still fire this effect ~20×/s
    // during a stream; aligning the scroll to paint avoids stacking layout
    // reads between commits.
    const raf = requestAnimationFrame(() => {
      programmaticScroll.current = true
      bottomRef.current?.scrollIntoView({ block: 'end' })
    })
    return () => cancelAnimationFrame(raf)
  }, [messages])

  // Keystrokes die whenever focus falls on <body>: opening a conversation
  // leaves focus on the clicked row/button, and deleting one unmounts the row
  // that held focus (the "takes forever to accept input" reports). So every
  // conversation switch (post-mount runs) takes focus, and a list-length
  // change re-takes it when it dropped to <body>. The body guard keeps an
  // in-progress rename (sidebar input) or other deliberate focus from being
  // yanked; the mount runs keep the old no-grab behavior for a synced conv.
  const seenConvRef = useRef(false)
  const seenLenRef = useRef(false)
  useEffect(() => {
    // conversations read as a snapshot on purpose (not a dep): list syncs
    // must not re-fire this and yank focus from an in-progress sidebar rename.
    const c = useStore.getState().conversations.find((x) => x.id === activeConvId)
    const first = !seenConvRef.current
    seenConvRef.current = true
    if (c && (!c.synced || !first)) inputRef.current?.focus()
  }, [activeConvId]) // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    const first = !seenLenRef.current
    seenLenRef.current = true
    if (!first && document.activeElement === document.body)
      inputRef.current?.focus()
  }, [convCount]) // eslint-disable-line react-hooks/exhaustive-deps

  // Auto-grow the composer with its content (capped by max-h-32, then it
  // scrolls inside). Without this a multi-line paste shows only the last line.
  useEffect(() => {
    const ta = inputRef.current
    if (!ta) return
    ta.style.height = 'auto'
    ta.style.height = `${ta.scrollHeight}px`
  }, [input, activeConvId])

  // User scroll INTENT disengages bottom-follow immediately. onScroll's
  // distance heuristic alone loses the race against streaming: each ~50ms
  // delta flush calls scrollIntoView, whose programmatic scroll then re-reads
  // as "at bottom" and re-arms the follow — the user can never escape during
  // a fast stream. wheel/touch/key carry direction, so only upward intent
  // disengages; scrolling back down re-arms via onScroll's near-bottom check.
  const onUserScrollIntent = (e: React.WheelEvent | React.TouchEvent | React.KeyboardEvent) => {
    let up = false
    if ('deltaY' in e) up = e.deltaY < 0
    else if ('touches' in e) {
      const t = e.touches[0]
      if (t && lastTouchY.current !== null) up = t.clientY > lastTouchY.current
      if (t) lastTouchY.current = t.clientY
    } else {
      const k = e as React.KeyboardEvent
      up = k.key === 'PageUp' || k.key === 'ArrowUp' || k.key === 'Home'
    }
    if (up) {
      stickRef.current = false
      userDetachedRef.current = true
    }
  }
  const lastTouchY = useRef<number | null>(null)

  // Scrollbar drag: pointerdown near the container's right edge = the bar —
  // it fires NO wheel/touch/key events (the pointer never touches content),
  // so it bypassed the intent handlers entirely. Mark the drag; onScroll
  // while dragging disengages the follow the moment the bar leaves the
  // bottom zone.
  const scrollbarDrag = useRef(false)
  const onPointerDown = (e: React.PointerEvent) => {
    const el = scrollRef.current
    if (!el) return
    const rect = el.getBoundingClientRect()
    if (el.clientWidth > 0 && e.clientX > rect.right - 16) scrollbarDrag.current = true
  }
  const onPointerUpWindow = () => { scrollbarDrag.current = false }

  const onScroll = () => {
    const el = scrollRef.current
    if (!el) return
    // A rollback (重新生成/重新发送 truncates the list) makes scrollHeight
    // collapse below scrollTop for one frame — that programmatic jump must
    // not read as "user scrolled up to read". Content shrunk, so distance
    // would exceed the container height; a real upward scroll is a smaller,
    // bounded distance. Re-arm ONLY on the user's own return toward the
    // bottom: a programmatic yank (stream-follow scrollIntoView) also lands
    // at distance ≈ 0, and re-arming on it would launder the yank back into
    // stick mode after the user disengaged.
    const distance = el.scrollHeight - el.scrollTop - el.clientHeight
    // Scrollbar drag in progress: the user owns the scroll position — any
    // drag that isn't parked at the very bottom disengages the follow.
    if (scrollbarDrag.current && distance >= 80) {
      stickRef.current = false
      userDetachedRef.current = true
      return
    }
    if (userDetachedRef.current) {
      // The user left the bottom on purpose. Neither the stream's growth
      // (which arrives here as a programmatic onScroll) nor a mid-list reading
      // position may re-stick the view — otherwise every chunk the stream
      // adds yanks the reader back to the latest line (the regression this
      // flag exists for). Stick again ONLY when the user themselves scrolls
      // back near the bottom: that onScroll is real (not programmatic) and
      // lands at distance < 80.
      if (programmaticScroll.current) {
        programmaticScroll.current = false
      } else if (distance < 80) {
        userDetachedRef.current = false
        stickRef.current = true
      }
      return
    }
    // Bottom-following (not detached): the original behavior.
    if (distance > el.clientHeight) {
      stickRef.current = true   // rollback collapse (bounded by intent path)
    } else if (distance < 80) {
      if (programmaticScroll.current) {
        programmaticScroll.current = false
      } else {
        stickRef.current = true
      }
    }
  }

  // Hooks must ALL run before this point — the early return below would
  // otherwise change the hook count between renders (React crashes the tree).
  // 上传失败提示（chip 位置短暂显示）：3.5s 自动消失。
  const [uploadErrors, setUploadErrors] = useState<{ name: string }[]>([])
  const pushUploadError = useCallback((name: string) => {
    setUploadErrors((cur) => [...cur, { name }])
    setTimeout(() => setUploadErrors((cur) => cur.filter((e) => e.name !== name)), 3500)
  }, [])

  const copyMessage = useCallback(async (m: Message) => {
    if (!(await copyText(m.content))) return
    setCopiedId(m.id)
    setTimeout(() => setCopiedId((cur) => (cur === m.id ? null : cur)), 1500)
  }, [])

  // Stable callback bundles feeding the memoized rows (identity held by
  // useMemo, deps all stable store fns / convId).
  const userCbs = useMemo<UserRowCbs>(() => ({
    onStartEdit: (m) => {
      setEditingId(m.id)
      setEditText(m.content)
    },
    onEditText: setEditText,
    onConfirmEdit: (index, text) => {
      const t = text.trim()
      if (!t) return
      setEditingId(null)
      setEditText('')
      void editAndResendMessage(index, t)
    },
    onCancelEdit: () => {
      setEditingId(null)
      setEditText('')
    },
    onCopy: (m) => void copyMessage(m),
    onResend: (index) => void resendMessage(index),
    onDeleteTurn: (index) => void deleteTurn(index),
    onPreviewFile: setPreviewPath,
  }), [editAndResendMessage, resendMessage, copyMessage, deleteTurn])

  const assistantCbs = useMemo<AssistantRowCbs>(() => ({
    onApprove: (id, approved, always) => approve(id, approved, always),
    onAnswerClarify: (id, answer) => answerClarify(id, answer),
    onLoadTrace: (anchor) => {
      const c = activeConvId
      if (c) void loadTrace(c, anchor)
    },
    onToggleRaw: toggleRaw,
    onCopy: (m) => void copyMessage(m),
    onRegenerate: (index) => void regenerateMessage(index),
    onGoSettings: () => setTab('manage'),
    // 继续 = 往同一会话发一条续跑指令。serve 每轮加载持久化历史并修复
    // 悬空 tool_calls，所以已执行的工具记录随上下文复用，模型从中断处
    // 接着做而不重跑。
    onContinue: () => void sendMessage(
      '继续上一轮中断的任务（已执行的工具调用结果已保留，不要重复已完成的工作）'),
  }), [activeConvId, approve, answerClarify, loadTrace, toggleRaw, copyMessage, regenerateMessage, setTab, sendMessage])

  // Early return is after the last hook — hooks above must always run.
  if (!activeConvId) {
    if (xiheStatus?.state === 'not_found') {
      return (
        <div className="flex h-full flex-col items-center justify-center text-center">
          <XiheMissingCard message={xiheStatus.message} />
        </div>
      )
    }
    if (xiheConfig.api_key_set === false) {
      return (
        <div className="flex h-full flex-col items-center justify-center">
          <WelcomeCard onGoSettings={() => setTab('manage')} />
        </div>
      )
    }
    return (
      <div className="flex h-full flex-col items-center justify-center gap-3 text-center">
        <BrandMark className="h-14 w-14" />
        <div className="text-sm text-ink-4">还没有对话</div>
        {!serveConnected && (
          <div className="text-xs text-warning/70">xihe未连接，等待启动…</div>
        )}
        <button
          onClick={() => newConversation()}
          className="inline-flex items-center gap-1.5 rounded-lg bg-brand px-4 py-2 text-sm font-medium text-white hover:opacity-90"
        >
          <Plus className="h-4 w-4" />
          开始新对话
        </button>
      </div>
    )
  }

  /** Build (or reuse) the workspace's flat file+dir index: git ls-files first
   *  (tracked + untracked-not-ignored — gitignore keeps build noise out; dirs
   *  derive from path prefixes), recursive listDir walk as the not-a-repo /
   *  no-git fallback. Cached until fsVersion moves. */
  async function mentionIndex(): Promise<{ files: string[]; dirs: string[] }> {
    const ws = mentionWs
    if (!ws) return { files: [], dirs: [] }
    const fv = useStore.getState().fsVersion
    const cached = mentionIndexRef.current
    if (cached && cached.wsDir === ws.workdir && cached.fsVersion === fv) {
      return { files: cached.files, dirs: cached.dirs }
    }
    let files: string[] = []
    const dirs = new Set<string>()
    const git = await desktop.gitLsFiles(ws.workdir)
    if (git.ok) {
      files = git.files
      // Every tracked dir holds a tracked file, so path prefixes enumerate
      // the directory tree without another roundtrip.
      for (const f of files) {
        const parts = f.split('/')
        for (let i = 1; i < parts.length; i++) dirs.add(parts.slice(0, i).join('/') + '/')
      }
    } else {
      // Fallback walk (SKIP_DIRS equivalents live main-side in listDir).
      const walk = async (dir: string, depth: number): Promise<void> => {
        if (depth > 6 || files.length >= 2000) return
        const entries = await desktop.listDir(dir)
        for (const e of entries) {
          if (files.length >= 2000) return
          const rel = e.path.slice(ws.workdir.length + 1).replace(/\\/g, '/')
          if (e.dir) {
            dirs.add(rel + '/')
            await walk(e.path, depth + 1)
          } else files.push(rel)
        }
      }
      await walk(ws.workdir, 0)
    }
    mentionIndexRef.current = { wsDir: ws.workdir, fsVersion: fv, files, dirs: [...dirs] }
    return { files, dirs: [...dirs] }
  }

  /** Detect an open @-query at the caret: text from the LAST unclosed '@' to
   *  the caret, where "unclosed" means no whitespace since it. Re-filters the
   *  picker on every input change. */
  function updateMention(text: string, caret?: number) {
    const ws = mentionWs
    if (!ws) {
      if (mention.open) setMention((m) => ({ ...m, open: false }))
      return
    }
    const pos = caret ?? text.length
    const before = text.slice(0, pos)
    const at = before.lastIndexOf('@')
    if (at < 0) {
      if (mention.open) setMention((m) => ({ ...m, open: false }))
      return
    }
    const query = before.slice(at + 1)
    if (/[\s]/.test(query)) {
      if (mention.open) setMention((m) => ({ ...m, open: false }))
      return
    }
    void mentionIndex().then((idx) => {
      // Stale-result guard: the query may have moved on while the index was
      // building (fast typing) — only apply if still the live query.
      const live = inputRef.current
      const liveBefore = (live ? live.value : text).slice(0, live?.selectionStart ?? pos)
      const liveAt = liveBefore.lastIndexOf('@')
      if (liveAt !== at || liveBefore.slice(at + 1) !== query) return
      setMention({ open: true, items: filterMentions(idx.files, idx.dirs, query), index: 0 })
    })
  }

  /** Picker row action: dir rows drill the scope deeper, file rows insert
   *  the @ref. */
  function selectMention(item: MentionCandidate) {
    if (item.kind === 'dir') drillMention(item)
    else insertMention(item)
  }

  /** Enter a directory: rewrite the @query to the dir path (trailing '/') and
   *  re-filter in place — setInput doesn't fire onChange, so the picker
   *  recomputes here instead of via the input event. The index is necessarily
   *  built already (a row was visible to click/Enter on). */
  function drillMention(item: MentionCandidate) {
    const ta = inputRef.current
    const pos = ta?.selectionStart ?? input.length
    const before = input.slice(0, pos)
    const at = before.lastIndexOf('@')
    if (at < 0) return
    const caret = at + 1 + item.relPath.length
    setInput(input.slice(0, at) + '@' + item.relPath)
    const idx = mentionIndexRef.current
    if (idx) {
      setMention((m) => ({
        ...m,
        open: true,
        items: filterMentions(idx.files, idx.dirs, item.relPath),
        index: 0,
      }))
    }
    requestAnimationFrame(() => {
      if (inputRef.current) {
        inputRef.current.selectionStart = caret
        inputRef.current.selectionEnd = caret
        inputRef.current.focus()
      }
    })
  }

  /** Replace the open @query with the picked file's `@relPath` reference —
   *  a path REFERENCE (serve resolves it against the conversation's
   *  workspace and tells the model; the model reads/vision/OCR on demand),
   *  not an uploaded attachment. */
  function insertMention(item: MentionCandidate) {
    const ta = inputRef.current
    const pos = ta?.selectionStart ?? input.length
    const before = input.slice(0, pos)
    const at = before.lastIndexOf('@')
    if (at < 0) return
    const next =
      input.slice(0, at) + '@' + item.relPath + ' ' + input.slice(pos)
    setInput(next)
    setMention((m) => ({ ...m, open: false }))
    const caret = at + item.relPath.length + 2
    requestAnimationFrame(() => {
      if (inputRef.current) {
        inputRef.current.selectionStart = caret
        inputRef.current.selectionEnd = caret
        inputRef.current.focus()
      }
    })
  }

  const submit = () => {
    const text = input.trim()
    if (!text && !pendingFiles.length) return
    sendMessage(
      text,
      planMode || undefined,
      undefined,
      pendingFiles.length ? pendingFiles : undefined
    )
    setInput('')
    setPendingFiles([])
  }

  const steerSubmit = () => {
    const text = input.trim()
    if (!text) return
    steer(text)
    setInput('')
  }

  // 选文件 → 立即上传到 serve（拿到服务器端 path）→ 显示 chip。发送时
  // 附件已在服务器上，send 帧只带元数据。上传失败提示文件名（超限/网络）。
  const pickAndUpload = async () => {
    const convId = activeConvId
    if (!convId || uploading) return
    const paths = await desktop.openFiles()
    if (!paths.length) return
    setUploading(true)
    try {
      const { uploadAttachment } = await import('../lib/serveClient')
      for (const p of paths) {
        const up = await uploadAttachment(convId, p)
        if (up) {
          setPendingFiles((cur) => [...cur, { name: up.name, path: up.path, size: up.size }])
        } else {
          pushUploadError(p.split(/[\\/]/).pop() || p)
        }
      }
    } finally {
      setUploading(false)
    }
  }

  // While a turn runs, Enter steers it (non-interrupting redirect). Idle →
  // normal send.
  const onPrimary = () => {
    if (running) return steerSubmit()
    return submit()
  }

  return (
    <div className="flex h-full flex-col">
      <div
        ref={scrollRef}
        onScroll={onScroll}
        onWheel={onUserScrollIntent}
        onTouchMove={onUserScrollIntent}
        onKeyDown={onUserScrollIntent}
        onPointerDown={onPointerDown}
        onPointerUp={onPointerUpWindow}
        onPointerLeave={onPointerUpWindow}
        className="flex-1 space-y-4 overflow-y-auto px-6 py-5"
      >
        {messages.length === 0 && xiheConfig.api_key_set === false && (
          <div className="mt-10 flex justify-center">
            <WelcomeCard onGoSettings={() => setTab('manage')} />
          </div>
        )}
        {messages.length === 0 && xiheConfig.api_key_set !== false && (
          <div className="mt-10 text-center text-sm text-ink-4">
            <BrandMark className="mx-auto h-14 w-14" />
            <div className="mt-3">发送消息开始对话</div>
            {!serveConnected && (
              <div className="mt-1 text-xs text-warning/70">xihe未连接，等待启动…</div>
            )}
          </div>
        )}
        {messages.map((m, i) => {
          const showReset = m.roundStart || m.dividerOnly
          const divider = showReset
            ? resetDividerLabel(m.resetReason)
            : needsDivider(messages, i)
          return (
            <div key={m.id}>
              {divider && (
                <div className="py-1.5 text-center text-[10px] text-ink-5">
                  {showReset ? (
                    <span className="inline-flex items-center gap-1 rounded-md bg-elevated/60 px-2 py-0.5 text-ink-4">
                      {divider}
                    </span>
                  ) : (
                    divider
                  )}
                </div>
              )}
              {m.dividerOnly ? null : m.role === 'user' ? (
                <UserRow
                  m={m}
                  i={i}
                  editing={editingId === m.id}
                  editText={editText}
                  copied={copiedId === m.id}
                  disabled={pending}
                  deletable={!pending && m.msgId != null}
                  cbs={userCbs}
                />
              ) : (
                <AssistantRow
                  m={m}
                  i={i}
                  convId={activeConvId ?? ''}
                  running={running}
                  pending={pending}
                  isRaw={rawIds.has(m.id)}
                  copied={copiedId === m.id}
                  cbs={assistantCbs}
                />
              )}
            </div>
          )
        })}
        <div ref={bottomRef} className="h-px" />
      </div>
      <div className="border-t border-line p-3">
        {!!uploadErrors.length && (
          <div className="mb-2 flex flex-wrap gap-1.5">
            {uploadErrors.map((er) => (
              <span
                key={er.name}
                className="inline-flex items-center gap-1 rounded-lg border border-danger/40 bg-danger/10 px-2 py-1 text-xs text-danger"
              >
                <ShieldAlert className="h-3.5 w-3.5 shrink-0" />
                <span className="max-w-[200px] truncate" title={er.name}>
                  {er.name}
                </span>
                上传失败
              </span>
            ))}
          </div>
        )}
        {!!pendingFiles.length && !running && (
          <div className="mb-2 flex flex-wrap gap-1.5">
            {pendingFiles.map((f, idx) => {
              const isImg = /\.(png|jpe?g|gif|webp|bmp)$/i.test(f.path)
              return (
                <span
                  key={`${f.path}:${idx}`}
                  className="group/att inline-flex items-center gap-1 rounded-lg border border-line bg-panel px-2 py-1 text-xs text-ink-3"
                  title={f.path}
                >
                  {isImg ? (
                    <img src={localImgUrl(f.path)} alt="" className="h-6 w-6 rounded object-cover" />
                  ) : (
                    <FileText className="h-3.5 w-3.5 shrink-0" />
                  )}
                  <span className="max-w-[160px] truncate">{f.name}</span>
                  <button
                    onClick={() => setPendingFiles((cur) => cur.filter((x) => x.path !== f.path))}
                    className="rounded p-0.5 text-ink-5 hover:bg-elevated hover:text-ink-2"
                    title="移除"
                  >
                    <X className="h-3 w-3" />
                  </button>
                </span>
              )
            })}
          </div>
        )}
        <div
          onClick={(e) => {
            // The visible input bar has padding the textarea doesn't cover, so
            // clicking the padding (most of the box) misses the field. Treat the
            // whole bar as the input: a click on the bar itself focuses it.
            // (e.target === e.currentTarget → the click landed on the padding/
            // gap, not on the textarea or a button, which handle themselves.)
            if (e.target === e.currentTarget) inputRef.current?.focus()
          }}
          className="flex items-end gap-2 rounded-xl bg-panel px-3 py-2"
        >
          <div className="relative mb-0.5 shrink-0">
            <button
              onClick={(e) => { e.stopPropagation(); setWsPickerOpen((v) => !v) }}
              title={mentionWs
                ? `${mentionWs.name} — ${mentionWs.workdir}（点击调整工作空间；下一条消息生效）`
                : '未绑定工作空间 — 点击绑定（相对路径与 @ 引用需要）'}
              className={cn(
                'flex max-w-[10rem] items-center gap-1 rounded-lg px-2 py-1.5 text-xs transition',
                mentionWs
                  ? 'bg-elevated text-ink-2 hover:bg-app'
                  : 'border border-dashed border-line-strong text-ink-4 hover:text-ink-2',
                wsPickerOpen && 'bg-app text-ink',
              )}
            >
              <FolderTree className={cn('h-3.5 w-3.5 shrink-0', mentionWs ? 'text-brand' : 'text-ink-4')} />
              <span className="max-w-[6.5rem] truncate">{mentionWs ? mentionWs.name : '未绑定'}</span>
            </button>
            {wsPickerOpen && (
              <div
                className="absolute bottom-full left-0 z-40 mb-1 w-72 rounded-lg border border-line bg-elevated p-1.5 shadow-lg"
                onClick={(e) => e.stopPropagation()}
              >
                <div className="px-2 py-1 text-[10px] uppercase tracking-wide text-ink-5">
                  工作空间 — 当前对话（下一条消息生效）
                </div>
                {workspaces.length === 0 && (
                  <div className="px-2 py-2 text-xs text-ink-4">
                    尚无工作空间。在左侧边栏创建后即可绑定。
                  </div>
                )}
                {workspaces.map((w) => (
                  <button
                    key={w.id}
                    onClick={() => {
                      if (activeConvId) bindConversationWorkspace(activeConvId, w.id)
                      setWsPickerOpen(false)
                    }}
                    className={cn(
                      'flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left hover:bg-app',
                      w.id === boundWsId && 'bg-app',
                    )}
                  >
                    <FolderTree className={cn('h-3.5 w-3.5 shrink-0', w.id === boundWsId ? 'text-brand' : 'text-ink-4')} />
                    <span className="min-w-0 flex-1 truncate text-xs text-ink-2">{w.name}</span>
                    <span className="min-w-0 max-w-[45%] truncate text-[10px] text-ink-5">{w.workdir}</span>
                    {w.id === boundWsId && (
                      <span className="shrink-0 text-[10px] text-brand">当前</span>
                    )}
                  </button>
                ))}
                {mentionWs && (
                  <button
                    onClick={() => {
                      if (activeConvId) bindConversationWorkspace(activeConvId, null)
                      setWsPickerOpen(false)
                    }}
                    className="mt-0.5 flex w-full items-center rounded-md px-2 py-1.5 text-left text-xs text-ink-4 hover:bg-app hover:text-ink-2"
                  >
                    取消绑定（变回通用对话）
                  </button>
                )}
              </div>
            )}
          </div>
          <button
            onClick={() => activeConvId && void resetConversation(activeConvId)}
            disabled={!serveConnected || !activeConvId || running}
            title="重置上下文：保留对话历史，清空 agent 对本轮之前内容的记忆（历史中会出现分隔线）"
            className="mb-0.5 rounded-lg p-1.5 text-ink-4 transition hover:bg-elevated hover:text-warning disabled:opacity-30 disabled:hover:bg-transparent"
          >
            <RotateCcw className="h-4 w-4" />
          </button>
          <button
            onClick={() => void pickAndUpload()}
            disabled={!serveConnected || !activeConvId || running || uploading}
            title={uploading ? '上传中…' : '添加附件（文件随消息发送给 agent）'}
            className="mb-0.5 rounded-lg p-1.5 text-ink-4 transition hover:bg-elevated hover:text-ink disabled:opacity-30 disabled:hover:bg-transparent"
          >
            <Paperclip className="h-4 w-4" />
          </button>
          <button
            onClick={() => setPlanMode((v) => !v)}
            disabled={!serveConnected || running}
            title="plan 模式：消息只读探查并产出计划，批准后自动开始执行；再次点击关闭"
            className={cn(
              'mb-0.5 rounded-lg p-1.5 transition disabled:opacity-30',
              planMode
                ? 'bg-brand/15 text-brand'
                : 'text-ink-4 hover:bg-elevated hover:text-ink'
            )}
          >
            <MapIcon className="h-4 w-4" />
          </button>
          <div className="relative min-w-0 flex-1">
          {/* @-mention picker (workspace-bound conversations only). The index
              caches per workspace; fsVersion bumps invalidate. */}
          {mention.open && mentionWs && (
            <FileMention
              items={mention.items}
              index={mention.index}
              onHover={(i) => setMention((m) => ({ ...m, index: i }))}
              onSelect={(it) => selectMention(it)}
            />
          )}
          <textarea
            ref={inputRef}
            value={input}
            onChange={(e) => {
              setInput(e.target.value)
              updateMention(e.target.value, e.target.selectionStart ?? undefined)
            }}
            onPaste={(e) => {
              const cd = e.clipboardData
              // 剪贴板带文件（截图 Ctrl+V、复制的文件）→ 直接上传成附件
              // chip，字节已在 File 里，不经 preload 读盘桥；阻止默认行为
              // 免得文件名被当文本粘进输入框。
              if (cd && cd.files?.length) {
                e.preventDefault()
                const convId = activeConvId
                const files = Array.from(cd.files)
                if (!convId || uploading) return
                setUploading(true)
                void (async () => {
                  try {
                    const { uploadFile } = await import('../lib/serveClient')
                    for (const f of files) {
                      const up = await uploadFile(convId, f)
                      if (up) {
                        setPendingFiles((cur) => [
                          ...cur,
                          { name: up.name, path: up.path, size: up.size },
                        ])
                      } else {
                        pushUploadError(f.name || 'clipboard file')
                      }
                    }
                  } finally {
                    setUploading(false)
                  }
                })()
                return
              }
              // 复制消息/历史时常带尾随换行，粘贴进输入框后多出空行；去掉尾部
              // 空白，保留中间内容与行内格式。无尾随空白时走默认粘贴。
              const text = cd ? cd.getData('text') : ''
              if (!text) return
              const cleaned = text.replace(/\s+$/, '')
              if (cleaned === text) return
              e.preventDefault()
              const ta = e.currentTarget
              const next =
                input.slice(0, ta.selectionStart ?? 0) +
                cleaned +
                input.slice(ta.selectionEnd ?? 0)
              setInput(next)
              const pos = (ta.selectionStart ?? 0) + cleaned.length
              requestAnimationFrame(() => {
                if (inputRef.current) {
                  inputRef.current.selectionStart = pos
                  inputRef.current.selectionEnd = pos
                }
              })
            }}
            onKeyDown={(e) => {
              // Mention picker drives the keys while open: ↑↓ move, Enter/Tab
              // select (NOT send), Esc closes. Falls through when closed.
              if (mention.open && mention.items.length > 0) {
                if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
                  e.preventDefault()
                  const d = e.key === 'ArrowDown' ? 1 : -1
                  setMention((m) => ({
                    ...m,
                    index: (m.index + d + m.items.length) % m.items.length,
                  }))
                  return
                }
                if (e.key === 'Enter' || e.key === 'Tab') {
                  e.preventDefault()
                  selectMention(mention.items[mention.index])
                  return
                }
                if (e.key === 'Escape') {
                  e.preventDefault()
                  setMention((m) => ({ ...m, open: false }))
                  return
                }
              }
              // Only a bare Enter sends; Shift+Enter and Ctrl+Enter both
              // newline (textarea default inserts the line for either —
              // Ctrl alone types nothing extra, the Enter carries it).
              if (e.key === 'Enter' && !e.shiftKey && !e.ctrlKey && !e.metaKey) {
                e.preventDefault()
                onPrimary()
              }
            }}
            rows={1}
            placeholder={
              running
                ? '追加指示（steer 改向，不打断）…'
                : '输入消息，Enter 发送，Shift/Ctrl+Enter 换行…'
            }
            className="max-h-32 w-full flex-1 resize-none bg-transparent text-sm outline-none placeholder:text-ink-4"
          />
          </div>
          {running ? (
            <div className="flex items-end gap-2">
              {input.trim() && (
                <button
                  onClick={steerSubmit}
                  title="改向当前回合（steer，不打断）"
                  className="rounded-lg bg-amber-600 p-2 text-white hover:bg-amber-500"
                >
                  <Navigation className="h-4 w-4" />
                </button>
              )}
              <button
                onClick={() => interrupt()}
                title="停止生成"
                className="rounded-lg bg-contrast p-2 text-white hover:brightness-125"
              >
                <Square className="h-4 w-4" />
              </button>
            </div>
          ) : (
            <button
              onClick={submit}
              disabled={(!input.trim() && !pendingFiles.length) || !serveConnected}
              title={!serveConnected ? 'xihe未连接' : undefined}
              className="rounded-lg bg-brand p-2 text-white disabled:opacity-30"
            >
              <Send className="h-4 w-4" />
            </button>
          )}
        </div>
      </div>
      {previewPath && (
        <FileOverlay path={previewPath} onClose={() => setPreviewPath(null)} />
      )}
    </div>
  )
}
