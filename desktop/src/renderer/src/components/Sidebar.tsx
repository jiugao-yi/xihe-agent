import { useEffect, useRef, useState } from 'react'
import {
  ChevronLeft,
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
import { useStore, type ConvMeta } from '../appStore'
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
  const boundConvs = activeWorkspaceId
    ? conversations.filter((c) => convWorkspace[c.id] === activeWorkspaceId)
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
      <nav className="min-w-0 flex-1 space-y-0.5 overflow-y-auto px-2">
        {activeWorkspaceId ? (
          // convWorkspace binding scopes this list to the workspace; new convs
          // started here are auto-bound to it.
          <>
            <button
              onClick={() => openConversationInWorkspace(activeWorkspaceId)}
              className="flex w-full items-center gap-1.5 rounded-md border border-dashed border-line-strong/70 px-2.5 py-1.5 text-left text-xs text-ink-4 transition hover:border-ink-4 hover:text-ink-2"
            >
              <Plus className="h-3 w-3" /> 新对话
            </button>
            {boundConvs.map((c) => (
              <ConversationRow
                key={c.id}
                conv={c}
                active={c.id === activeConvId}
                onSelect={() => selectConversation(c.id)}
                onRename={(t) => void renameConversation(c.id, t)}
                onRegenerate={c.synced ? () => regenerateTitle(c.id) : undefined}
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
            <div className="flex items-center gap-1">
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
            {conversations.map((c) => (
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
          title={xiheStatus?.state === 'not_found' ? xiheStatus.message : undefined}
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
