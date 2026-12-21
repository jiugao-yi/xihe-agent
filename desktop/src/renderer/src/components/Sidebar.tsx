import { useEffect, useRef, useState } from 'react'
import {
  ChevronLeft,
  ChevronRight,
  Folder,
  FolderPlus,
  Loader2,
  MessageSquare,
  PanelLeftClose,
  PanelLeftOpen,
  Pencil,
  Plus,
  RefreshCw,
  Sparkles,
  Trash2,
  Wifi,
  WifiOff,
} from 'lucide-react'
import { useStore, type ConvMeta, type Workspace } from '../appStore'
import { cn } from '../lib/cn'
import { desktop } from '../lib/desktop'
import { Resizer, usePanelSize } from './Resizer'

// Aside width INCLUDING the 48px icon rail; the content column flexes the rest.
const MIN_SIDEBAR_W = 208

export function Sidebar() {  const conversations = useStore((s) => s.conversations)
  const activeConvId = useStore((s) => s.activeConvId)
  const serveConnected = useStore((s) => s.serveConnected)
  const serveVersion = useStore((s) => s.serveVersion)
  const serveModel = useStore((s) => s.serveModel)
  const xiheConfig = useStore((s) => s.xiheConfig)
  const xiheStatus = useStore((s) => s.xiheStatus)
  const newConversation = useStore((s) => s.newConversation)
  const selectConversation = useStore((s) => s.selectConversation)
  const deleteConversation = useStore((s) => s.deleteConversation)
  const refreshConversation = useStore((s) => s.refreshConversation)
  const renameConversation = useStore((s) => s.renameConversation)
  const regenerateTitle = useStore((s) => s.regenerateTitle)
  const workspaces = useStore((s) => s.workspaces)
  const addWorkspace = useStore((s) => s.addWorkspace)
  const removeWorkspace = useStore((s) => s.removeWorkspace)
  const openConversationInWorkspace = useStore((s) => s.openConversationInWorkspace)
  const openWorkspace = useStore((s) => s.openWorkspace)
  const exitWorkspace = useStore((s) => s.exitWorkspace)
  const activeWorkspaceId = useStore((s) => s.activeWorkspaceId)
  const convWorkspace = useStore((s) => s.convWorkspace)
  // Which content root the column shows. 'convs' is the default view; 'ws'
  // swaps in the workspace list. In a workspace view the header collapses to
  // a back arrow + name, as before.
  const [railTab, setRailTab] = useState<'convs' | 'ws'>('convs')
  // Collapsed = whole sidebar folds to a thin strip (like the file-tree
  // EdgeStrip); the strip's icons re-expand into the matching root.
  const [collapsed, setCollapsed] = useState(false)
  const [sidebarW, setSidebarW] = usePanelSize('sidebarWidth', 256, MIN_SIDEBAR_W)
  const asideRef = useRef<HTMLElement>(null)

  // In workspace view the sidebar scopes to one workspace's conversations;
  // convWorkspace is what filters them down to this workspace.
  const activeWsObj = activeWorkspaceId
    ? workspaces.find((w) => w.id === activeWorkspaceId)
    : undefined
  // Same shell-leads ordering as the root conversation list (sidebar): an
  // unsent 新对话 is the active intent — the store projection's sort sinks
  // shells (its "most recent" must skip empty shells), so re-sort here.
  const boundConvs = activeWorkspaceId
    ? conversations
        .filter((c) => convWorkspace[c.id] === activeWorkspaceId)
        .sort((a, b) => {
          if (a.synced !== b.synced) return a.synced ? 1 : -1
          return (b.updatedAt ?? '').localeCompare(a.updatedAt ?? '')
        })
    : []

  // Fully-collapsed state — a thin strip visually identical to the file-tree /
  // chat panels' EdgeStrip (the icon rail folds away too). The two nav roots
  // stay reachable: clicking one expands AND switches to it.
  if (collapsed) {
    return (
      <aside className="flex w-9 shrink-0 flex-col items-center gap-2 border-r border-line bg-panel/50 pt-3 text-ink-4 transition hover:bg-elevated hover:text-ink">
        <button
          onClick={() => setCollapsed(false)}
          title="展开侧栏"
          className="rounded p-1"
        >
          <PanelLeftOpen className="h-4 w-4" />
        </button>
        <button
          onClick={() => {
            setRailTab('convs')
            setCollapsed(false)
            if (activeWorkspaceId) exitWorkspace()
          }}
          title="对话"
          className="rounded p-1"
        >
          <MessageSquare className="h-3.5 w-3.5" />
        </button>
        <button
          onClick={() => {
            setRailTab('ws')
            setCollapsed(false)
          }}
          title="工作空间"
          className="rounded p-1"
        >
          <Folder className="h-3.5 w-3.5" />
        </button>
      </aside>
    )
  }

  return (
    <aside
      ref={asideRef}
      className="relative flex shrink-0 overflow-hidden border-r border-line bg-panel/50"
      style={{ width: sidebarW }}
    >
      <div className="flex min-h-0 min-w-0 flex-1">
      {/* Icon rail — the two navigation roots. 对话 is the default column. */}
      <div className="flex w-12 shrink-0 flex-col items-center gap-1 border-r border-line py-3">
        <button
          onClick={() => {
            setRailTab('convs')
            // Inside a workspace the railTab branch is masked by
            // activeWorkspaceId — navigating to 对话 must leave the view.
            if (activeWorkspaceId) exitWorkspace()
          }}
          title="对话"
          className={cn(
            'flex h-9 w-9 items-center justify-center rounded-lg transition',
            railTab === 'convs' && !activeWorkspaceId
              ? 'bg-brand/20 text-brand'
              : 'text-ink-4 hover:bg-elevated hover:text-ink-2'
          )}
        >
          <MessageSquare className="h-4 w-4" />
        </button>
        <button
          onClick={() => setRailTab('ws')}
          title="工作空间"
          className={cn(
            'flex h-9 w-9 items-center justify-center rounded-lg transition',
            railTab === 'ws' || activeWorkspaceId
              ? 'bg-accent/20 text-accent'
              : 'text-ink-4 hover:bg-elevated hover:text-ink-2'
          )}
        >
          <Folder className="h-4 w-4" />
        </button>
      </div>

      {/* Content column — one of the two roots, or the in-workspace view.
          Header is a FileTree-style tool row: icon + title … [collapse]. */}
      <div className="flex min-w-0 flex-1 flex-col">
      {activeWorkspaceId ? (
        <div className="flex items-center gap-2 border-b border-line px-3 py-2">
          <Folder className="h-3.5 w-3.5 shrink-0 text-accent" />
          <span className="flex-1 truncate text-xs font-medium" title={activeWsObj?.workdir}>
            {activeWsObj?.name ?? '工作空间'}
          </span>
          <button
            onClick={exitWorkspace}
            title="退出工作空间"
            className="rounded p-1 text-ink-4 transition hover:bg-elevated hover:text-ink"
          >
            <ChevronLeft className="h-3.5 w-3.5" />
          </button>
          <button
            onClick={() => setCollapsed(true)}
            title="折叠侧栏"
            className="rounded p-1 text-ink-4 transition hover:bg-elevated hover:text-ink-2"
          >
            <PanelLeftClose className="h-3.5 w-3.5" />
          </button>
        </div>
      ) : (
        <div className="flex items-center justify-end gap-2 border-b border-line px-3 py-2">
          <button
            onClick={() => setCollapsed(true)}
            title="折叠侧栏"
            className="rounded p-1 text-ink-4 transition hover:bg-elevated hover:text-ink-2"
          >
            <PanelLeftClose className="h-3.5 w-3.5" />
          </button>
        </div>
      )}
      {/* Frozen action row — OUTSIDE the scroll container: with a long
          conversation list the 新对话 entry must stay reachable without
          scrolling back up. Only the conversation list (in-workspace view
          and the root list) has one; the workspace registry itself does
          not (you don't create chats from the directory of spaces — you
          enter one first). */}
      {activeWorkspaceId ? (
        <div className="flex shrink-0 items-center gap-1 px-2 pb-1 pt-1.5">
          <button
            onClick={() => openConversationInWorkspace(activeWorkspaceId)}
            className="flex flex-1 items-center gap-1.5 rounded-md border border-dashed border-line-strong/70 px-2.5 py-1.5 text-left text-xs text-ink-4 transition hover:border-ink-4 hover:text-ink-2"
          >
            <Plus className="h-3 w-3" /> 新对话
          </button>
        </div>
      ) : railTab !== 'ws' ? (
        <div className="flex shrink-0 items-center gap-1 px-2 pb-1 pt-1.5">
          <button
            onClick={() => newConversation()}
            className="flex flex-1 items-center gap-1.5 rounded-md border border-dashed border-line-strong/70 px-2.5 py-1.5 text-left text-xs text-ink-4 transition hover:border-ink-4 hover:text-ink-2"
          >
            <Plus className="h-3 w-3" /> 新对话
          </button>
          {serveConnected && (
            <button
              onClick={() => void refreshConversation()}
              title="从xihe重新拉取会话列表"
              className="rounded-md p-1.5 text-ink-4 transition hover:bg-elevated hover:text-ink-2"
            >
              <RefreshCw className="h-3 w-3" />
            </button>
          )}
        </div>
      ) : null}
      <nav className="min-w-0 flex-1 space-y-0.5 overflow-y-auto px-2">
        {activeWorkspaceId ? (
          // convWorkspace binding scopes this list to the workspace; new convs
          // started here are auto-bound to it.
          <>
            {boundConvs.map((c) => (
              <ConversationRow
                key={c.id}
                conv={c}
                active={c.id === activeConvId}
                onSelect={() => selectConversation(c.id)}
                onRename={(t) => void renameConversation(c.id, t)}
                // 重新生成标题需要真实 transcript（0 消息会话 serve 400 no-user-message）
                onRegenerate={c.synced && (c.msgCount ?? 1) > 0
                  ? () => regenerateTitle(c.id) : undefined}
                onRefresh={() => void refreshConversation(c.id)}
                onDelete={() => void deleteConversation(c.id)}
              />
            ))}
            {boundConvs.length === 0 && (
              <div className="px-2.5 py-1.5 text-xs text-ink-4">暂无会话</div>
            )}
          </>
        ) : railTab === 'ws' ? (
          <>
            {workspaces.map((w) => (
              <div key={w.id} className="group relative">
                <button
                  onClick={() => openWorkspace(w.id)}
                  title={w.workdir}
                  className="flex w-full flex-col gap-1 rounded-lg px-2.5 py-2 text-left transition hover:bg-elevated/50"
                >
                  <div className="flex items-center gap-2">
                    <Folder className="h-3.5 w-3.5 shrink-0 text-accent" />
                    <span className="truncate text-sm">{w.name}</span>
                  </div>
                  <span className="ml-5 truncate rounded bg-accent/10 px-1 text-[10px] text-accent">
                    {w.workdir}
                  </span>
                </button>
                <button
                  onClick={(e) => {
                    e.stopPropagation()
                    if (window.confirm(`删除工作空间「${w.name}」？绑定的会话将变为通用。`))
                      removeWorkspace(w.id)
                  }}
                  title="删除工作空间"
                  className="absolute right-1 top-2 rounded p-0.5 text-ink-4 opacity-0 transition hover:text-danger group-hover:opacity-100"
                >
                  <Trash2 className="h-3 w-3" />
                </button>
              </div>
            ))}
            <button
              onClick={async () => {
                const dir = await desktop.openDirectory()
                if (!dir) return // user cancelled the picker
                // window.prompt is unsupported in Electron (returns null) — name defaults to the basename.
                addWorkspace(dir)
              }}
              className="flex w-full items-center gap-1.5 rounded-md border border-dashed border-line-strong/70 px-2.5 py-1.5 text-left text-xs text-ink-4 transition hover:border-ink-4 hover:text-ink-2"
            >
              <FolderPlus className="h-3 w-3" /> 添加工作空间
            </button>
            {workspaces.length === 0 && (
              <div className="px-2.5 py-1.5 text-xs text-ink-4">暂无工作空间</div>
            )}
          </>
        ) : (
          <>
            <ConvGroups
              conversations={conversations}
              convWorkspace={convWorkspace}
              workspaces={workspaces}
              activeConvId={activeConvId}
              selectConversation={selectConversation}
              renameConversation={renameConversation}
              regenerateTitle={regenerateTitle}
              refreshConversation={refreshConversation}
              deleteConversation={deleteConversation}
              serveConnected={serveConnected}
              openWorkspace={openWorkspace}
            />
            {conversations.length === 0 && (
              <div className="px-2.5 py-1.5 text-xs text-ink-4">暂无会话</div>
            )}
          </>
        )}
      </nav>

      <div className="space-y-2 border-t border-line p-3">
        <div
          className={cn(
            'flex items-center gap-1.5 text-[11px]',
            serveConnected
              ? 'text-success/90'
              : xiheStatus?.state === 'not_found'
                ? 'text-danger/90'
                : 'text-warning/80'
          )}
          title={xiheStatus?.state === 'not_found'
            ? xiheStatus.message
            : xiheStatus?.state === 'running'
              ? xiheStatus.message ?? undefined  // adopt-after-failed-restart explains itself here
              : undefined}
        >
          {serveConnected ? (
            <>
              <Wifi className="h-3 w-3" /> xihe运行中{serveVersion ? ` · v${serveVersion}` : ''}
            </>
          ) : xiheStatus?.state === 'not_found' ? (
            <>
              <WifiOff className="h-3 w-3" /> xihe未安装 — pip install -e .
            </>
          ) : (
            <>
              <WifiOff className="h-3 w-3" />{' '}
              {xiheStatus?.state === 'errored'
                ? xiheStatus.message ?? 'xihe未运行'
                : xiheStatus?.state === 'stopped'
                  ? xiheStatus.message ?? 'xihe未运行'
                  : 'xihe启动中…'}
            </>
          )}
        </div>
      </div>
      </div>
      </div>

      {!collapsed && (
        <Resizer
          axis="col"
          title="拖动调整侧栏宽度"
          onMove={(x) => {
            const el = asideRef.current
            if (!el) return
            const w = x - el.getBoundingClientRect().left
            const max = Math.max(window.innerWidth - 420, MIN_SIDEBAR_W)
            setSidebarW(Math.min(Math.max(w, MIN_SIDEBAR_W), max))
          }}
          className="absolute right-0 top-0 h-full w-1.5 translate-x-1/2"
        />
      )}
    </aside>
  )
}

/** A single conversation row in the sidebar: the title (click to open), with a
 *  hover toolbar of rename / sync / delete. Rename swaps the title for an inline
 *  input — Enter or blur commits, Escape cancels. Extracted so the workspace
 *  view and the plain conversation list share one implementation. */
function ConversationRow({
  conv,
  active,
  onSelect,
  onRename,
  onRegenerate,
  onRefresh,
  onDelete,
  refreshTitle,
}: {
  conv: ConvMeta
  active: boolean
  onSelect: () => void
  onRename: (title: string) => void
  onRegenerate?: () => void
  onRefresh?: () => void
  onDelete: () => void
  refreshTitle?: string
}) {
  const [editing, setEditing] = useState(false)
  const [regenBusy, setRegenBusy] = useState(false)
  const [draft, setDraft] = useState(conv.title)
  const inputRef = useRef<HTMLInputElement>(null)

  // Focus + select-all on enter so continued typing replaces the old title.
  useEffect(() => {
    if (editing) {
      inputRef.current?.focus()
      inputRef.current?.select()
    }
  }, [editing])
  // Mirror outside title changes (e.g. a serve-generated title landing via
  // sync) into the draft while NOT editing, so reopening the editor shows the
  // current title.
  useEffect(() => {
    if (!editing) setDraft(conv.title)
  }, [conv.title, editing])

  const commit = () => {
    const t = draft.trim()
    setEditing(false)
    if (!t || t === conv.title) return
    onRename(t)
  }

  return (
    <div className="group relative">
      {editing ? (
        <input
          ref={inputRef}
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onClick={(e) => e.stopPropagation()}
          onKeyDown={(e) => {
            if (e.key === 'Enter') {
              e.preventDefault()
              commit()
            } else if (e.key === 'Escape') {
              e.preventDefault()
              setEditing(false)
            }
          }}
          onBlur={commit}
          className="w-full rounded-md border border-brand/60 bg-panel px-2 py-1.5 text-xs text-ink outline-none"
        />
      ) : (
        <button
          onClick={onSelect}
          className={cn(
            'flex w-full items-center rounded-md px-2.5 py-1.5 text-left text-xs transition',
            active
              ? 'bg-elevated text-ink'
              : 'text-ink-3 hover:bg-elevated/50 hover:text-ink'
          )}
        >
          {conv.running && (
            <Loader2 className="h-3 w-3 shrink-0 animate-spin text-brand" aria-label="处理中" />
          )}
          <span className="min-w-0 flex-1 truncate pr-12">{conv.title}</span>
        </button>
      )}
      {!editing && (
        <div className="absolute right-1 top-1/2 flex -translate-y-1/2 gap-0.5 opacity-0 transition group-hover:opacity-100">
          <button
            onClick={(e) => {
              e.stopPropagation()
              setDraft(conv.title)
              setEditing(true)
            }}
            title="重命名会话"
            className="rounded p-0.5 text-ink-4 transition hover:text-success"
          >
            <Pencil className="h-3 w-3" />
          </button>
          {onRegenerate && (
            <button
              onClick={(e) => {
                e.stopPropagation()
                if (regenBusy) return
                setRegenBusy(true)
                Promise.resolve(onRegenerate()).finally(() => setRegenBusy(false))
              }}
              title="AI 重新生成标题"
              disabled={regenBusy}
              className="rounded p-0.5 text-ink-4 transition hover:text-brand disabled:opacity-50"
            >
              {regenBusy ? (
                <Loader2 className="h-3 w-3 animate-spin" />
              ) : (
                <Sparkles className="h-3 w-3" />
              )}
            </button>
          )}
          {onRefresh && (
            <button
              onClick={(e) => {
                e.stopPropagation()
                onRefresh()
              }}
              title={refreshTitle ?? '从xihe同步该会话历史'}
              className="rounded p-0.5 text-ink-4 transition hover:text-accent"
            >
              <RefreshCw className="h-3 w-3" />
            </button>
          )}
          <button
            onClick={(e) => {
              e.stopPropagation()
              onDelete()
            }}
            title="删除会话"
            className="rounded p-0.5 text-ink-4 transition hover:text-danger"
          >
            <Trash2 className="h-3 w-3" />
          </button>
        </div>
      )}
    </div>
  )
}

/** Collapsed groups show at most this many rows; the rest behind 查看全部. */
const GROUP_PREVIEW = 5

/** The conversation list grouped by workspace binding: bound groups first
 *  (workspace order of appearance, conversations time-desc inside), the
 *  unbound 默认 group always last. Group header: collapse toggle + workspace
 *  name (hover: full path; click name → open the workspace view). Per-group
 *  collapse/expand and show-all state is local to the component. */
function ConvGroups({
  conversations,
  convWorkspace,
  workspaces,
  activeConvId,
  selectConversation,
  renameConversation,
  regenerateTitle,
  refreshConversation,
  deleteConversation,
  serveConnected,
  openWorkspace,
}: {
  conversations: ConvMeta[]
  convWorkspace: Record<string, string>
  workspaces: Workspace[]
  activeConvId: string | null
  selectConversation: (id: string) => void
  renameConversation: (id: string, title: string) => void
  regenerateTitle: (id: string) => Promise<string | null>
  refreshConversation: (id?: string) => Promise<void>
  deleteConversation: (id: string) => void
  serveConnected: boolean
  openWorkspace: (id: string) => void
}) {
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({})
  const [showAll, setShowAll] = useState<Record<string, boolean>>({})

  // Bound groups keyed by workspace id, 默认 (null) keyed by 'default'.
  const groups = new Map<string, { ws: Workspace | null; convs: ConvMeta[] }>()
  for (const c of conversations) {
    const wsId = convWorkspace[c.id]
    const ws = wsId ? workspaces.find((w) => w.id === wsId) ?? null : null
    const key = ws?.id ?? 'default'
    let g = groups.get(key)
    if (!g) {
      g = { ws, convs: [] }
      groups.set(key, g)
    }
    g.convs.push(c)
  }
  for (const g of groups.values()) {
    // Unsent local shells (no server row yet) always lead their group:
    // they're the active intent, newest by definition, and have no server
    // timestamp to sort by.
    g.convs.sort((a, b) => {
      if (a.synced !== b.synced) return a.synced ? 1 : -1
      return (b.updatedAt ?? '').localeCompare(a.updatedAt ?? '')
    })
  }
  // Group order = the workspace list's own order (server: updated_at DESC);
  // 默认 always last. Workspaces with no conversations stay hidden.
  const ordered = [
    ...workspaces.flatMap((w) => (groups.get(w.id) ? [groups.get(w.id)!] : [])),
    ...(groups.has('default') ? [groups.get('default')!] : []),
  ]

  if (ordered.length === 0) return null
  return (
    <div className="pb-2">
      {ordered.map((g, gi) => {
        const key = g.ws?.id ?? 'default'
        const isCollapsed = !!collapsed[key]
        const visible = isCollapsed
          ? []
          : showAll[key]
            ? g.convs
            : g.convs.slice(0, GROUP_PREVIEW)
        const hidden = g.convs.length - visible.length
        return (
          <section key={key}>
            {gi > 0 && (
              // hairline separator + breathing room between groups
              <div className="my-2 border-t border-line/60" />
            )}
            {/* Group header = the name itself; hover reveals workdir, the
                count rides its right; the chevron collapses. Clicking the
                name enters the workspace (折叠与进入分离：箭头管折叠). */}
            <div className="group/h flex h-7 items-center gap-1 pl-1 pr-1.5">
              {/* Chevron LEFT of the name — collapse lives on the arrow,
                  entering the workspace on the name; separated hit areas
                  (the arrow sandwiched between name and count mis-clicked). */}
              <button
                onClick={() => setCollapsed((s) => ({ ...s, [key]: !isCollapsed }))}
                title={isCollapsed ? '展开' : '折叠'}
                className="flex h-5 w-5 shrink-0 items-center justify-center rounded text-ink-4 transition hover:text-ink-2"
              >
                <ChevronRight
                  className={cn(
                    'h-3 w-3 transition-transform duration-150',
                    isCollapsed ? '' : 'rotate-90'
                  )}
                />
              </button>
              <button
                onClick={() => g.ws && openWorkspace(g.ws.id)}
                title={g.ws ? `${g.ws.name} — ${g.ws.workdir}（点击进入）` : '未绑定工作空间的会话'}
                disabled={!g.ws}
                className={cn(
                  'flex min-w-0 flex-1 items-baseline gap-1.5 text-left text-[10px] uppercase tracking-widest',
                  g.ws ? 'cursor-pointer text-ink-4 transition hover:text-ink-2' : 'text-ink-4/80'
                )}
              >
                <span className="truncate font-medium">{g.ws ? g.ws.name : '默认'}</span>
                <span className="shrink-0 tabular-nums tracking-normal text-ink-4/60">
                  {g.convs.length}
                </span>
              </button>
            </div>
            {visible.map((c) => (
              <ConversationRow
                key={c.id}
                conv={c}
                active={c.id === activeConvId}
                onSelect={() => selectConversation(c.id)}
                onRename={(t) => void renameConversation(c.id, t)}
                onRegenerate={
                  serveConnected && c.synced ? () => regenerateTitle(c.id) : undefined
                }
                onRefresh={serveConnected ? () => void refreshConversation(c.id) : undefined}
                refreshTitle="从xihe同步该会话历史"
                onDelete={() => void deleteConversation(c.id)}
              />
            ))}
            {!isCollapsed && hidden > 0 && (
              <button
                onClick={() => setShowAll((s) => ({ ...s, [key]: true }))}
                className="block px-3.5 py-1 text-[10px] text-ink-4 transition hover:text-ink-2"
              >
                查看全部 {hidden}
              </button>
            )}
            {!isCollapsed && showAll[key] && g.convs.length > GROUP_PREVIEW && (
              <button
                onClick={() => setShowAll((s) => ({ ...s, [key]: false }))}
                className="block px-3.5 py-1 text-[10px] text-ink-4 transition hover:text-ink-2"
              >
                收起
              </button>
            )}
          </section>
        )
      })}
    </div>
  )
}
