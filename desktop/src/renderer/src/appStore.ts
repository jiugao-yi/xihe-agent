import { create } from 'zustand'
import {
  connectStream,
  deleteSession,
  deleteTurn as deleteTurnApi,
  getConvTiming,
  getHealth,
  getHistory,
  truncateConversation,
  getTrace,
  listCron,
  createConversation,
  listMcp,
  listSessions,
  listWorkspaces,
  upsertWorkspace,
  deleteWorkspace,
  setConvWorkspace,
  listSkills,
  resetSession,
  setConversationTitle,
  regenerateConversationTitle,
  type CronJobInfo,
  type McpServer,
  type SchedulerHealth,
  type ServeEvent,
  type ServeStream,
  type SkillInfo,
  type TurnTiming,
} from './lib/serveClient'
import { loadWindowStore, saveWindowStore } from './lib/persist'
import type { TurnUsage } from './lib/serveClient'
import {
  desktop,
  type XiheStatus,
  type XiheConfig,
  type XiheConfigPatch,
  type ThemeMode,
  type LayoutMode,
  type WindowState,
} from './lib/desktop'

/** One conversation. `id` is the conversation identifier (serve session_key tail; minted locally pre-first-send). */
export interface ConvMeta {
  id: string
  title: string
  /** Server-side last-activity timestamp (ISO) — syncs fill it; local-only
   *  convs (never sent) have none. Sidebar group sorting keys off it. */
  updatedAt?: string
  /** sync-row message count (undefined for local shells) — 0 = conversation
   *  exists but never had a transcript (no title regenerate possible) */
  msgCount?: number
  /** true once this conv exists on the server (sent at least once, or seen in
   *  /sessions). An unsent "新对话" is local-only and can be removed without a
   *  server round-trip — DELETE on a conv serve never created returns
   *  deleted:false, which must not block local removal. */
  synced?: boolean
  /** A turn is streaming in this conversation right now (serve truth on
   *  sync; WS turn_start/complete keep it live between syncs). Sidebar
   *  badges the title with a spinner. */
  running?: boolean
}

/** A reusable working directory the user can bind a conversation to. Desktop-only;
 *  serve is workspace-unaware. Persisted in localStorage (lib/persist). */
export interface Workspace {
  id: string
  name: string
  workdir: string
}

export type TraceEvent =
  | { kind: 'thought'; text: string; ts?: number; by?: string }
  | { kind: 'tool'; name: string; args: string; status: 'running' | 'done' | 'interrupted'; elapsed?: number; result?: string; truncated?: boolean; ts?: number; by?: string; id?: number; tool_goal?: string; approval?: { decision: string; summary: string; reason?: string; always?: boolean } }
  | { kind: 'steer'; text: string }

/** Approval card state on an assistant bubble — set by approval_request,
 *  settled by the user's buttons (optimistic) or approval_resolved (timeout /
 *  interrupt / reply from another client), expired when the turn ends with a
 *  card still pending.
 *
 *  并发同规则聚组：id 是组 id，members 带全量成员（solo 恒 1 条）。组按钮
 *  裁决整组（发组 id），成员行按钮单独裁决（发成员 id）——逐行覆盖组裁决。 */
export interface ApprovalMember {
  id: string
  name: string
  summary: string
  args?: string
  status: 'pending' | 'approved' | 'denied'
}

export interface PendingApproval {
  id: string
  name: string
  summary: string
  status: 'pending' | 'approved' | 'denied' | 'expired'
  /** Raw tool-args JSON (serve-side cap 64K) — the 查看变更 preview reads it.
   *  Absent on older cores / non-args events. */
  args?: string
  members?: ApprovalMember[]
}

/** Clarify card state on an assistant bubble — set by clarify_request,
 *  settled by the user's answer (optimistic) or clarify_resolved. */
export interface PendingClarify {
  id: string
  question: string
  options: string[]
  status: 'pending' | 'answered' | 'expired'
  /** The delivered answer once known (own click or the resolved event). */
  answer?: string
}

/** One-shot comparison payload for a diff tab (Monaco DiffEditor). */
export interface EditorDiffPayload {
  title: string
  oldText: string
  newText: string
  oldHeader?: string
  newHeader?: string
  language?: string
}

/** A tab in the workbench editor area. `file` tabs are keyed by absolute path
 *  (one tab per file, re-opened tabs are re-activated); `diff` tabs are
 *  ephemeral snapshots opened from diff cards / approval cards. */
export interface EditorTab {
  id: string
  kind: 'file' | 'diff'
  title: string
  /** file tabs: the absolute path on disk. */
  path?: string
  diff?: EditorDiffPayload
}

export interface Message {
  id: string
  role: 'user' | 'assistant'
  content: string
  /** 附件（仅用户消息）：live 发送时本地记录；历史同步时来自 serve 的
   *  attachments 列（图片带 desc 描述，气泡可作 title 展示）。图片路径
   *  渲染经 xfile:// 特权协议。 */
  attachments?: { name: string; path: string; size?: number; desc?: string }[]
  /** ISO timestamp — set locally on live sends, from serve DB rows on
   *  history sync. Rendered as HH:mm on the message bubble. */
  ts?: string
  /** serve row uuid of the user row (history-synced messages only) — addresses
   * the message server-side for resend truncation. */
  msgId?: string
  pending?: boolean
  error?: boolean
  /** live approval cards for this turn — 并发 Wave 可同时挂多张卡（不同
   *  规则各一张），同规则成员聚在一张组卡里 */
  pendingApprovals?: PendingApproval[]
  /** live clarify card for this turn (at most one) */
  pendingClarify?: PendingClarify
  /** Stop clicked — optimistic, shown until the turn finalises */
  stopping?: boolean
  /** Turn ended because the user stopped it (authoritative, from complete.reason) */
  interrupted?: boolean
  /** Historical turns: serve reported the turn never finished (interrupted
   *  mid-loop / serve process died mid-turn) — renders a 未完成 badge. */
  incomplete?: boolean
  /** ordered tool/thought events for an assistant turn (rendered as a trace) */
  trace?: TraceEvent[]
  /** Historical turns: serve row uuid to lazy-fetch `trace` on expand (absent
   *  on live turns, which accumulate trace from the stream). */

  /** Historical turns: tool-call count shown in the trace header before the
   *  trace is lazy-loaded (>0 → render the collapsed header). */
  toolsCount?: number
  /** Historical turns: serve reported persisted reasoning — mount the trace
   *  (with a 思考 badge) before lazy-load, so reasoning-only turns are visible. */
  hasReasoning?: boolean
  /** Token usage of this turn (live: from the complete event; history: from
   *  the persisted final assistant row) — rendered as a cost badge. */
  usage?: TurnUsage
  /** Assistant turn's traceable id (live: from the turn_trace event;
   *  history: serve row turn_id) — key for the timing card's lazy fetch. */
  turnId?: string
  /** 轮次耗时归因（live: turn_trace 事件自带 attribution；history: 随 trace
   *  懒加载）— spans 明细在卡片展开时经 getConvTiming 拉取。 */
  timing?: TurnTiming
  /** History-synced only: first message of a post-reset round — a reset
   *  divider renders before it. */
  roundStart?: boolean
  /** Reset reason label source ('manual' | 'idle' | 'daily'); absent when
   *  the boundary predates reason persistence. */
  resetReason?: string
  /** Synthetic trailing marker: render ONLY the reset divider, no bubble —
   *  a reset whose round has no messages yet. */
  dividerOnly?: boolean
}

/** Conversation lifecycle phase: a shell exists only locally (never sent),
 *  materializing covers the first-send POST /convs, live = the server row
 *  exists and the record's id IS the session_key. */
export type ConvPhase = 'shell' | 'materializing' | 'live'

/** Internal per-conversation truth (state.convs). The public faces
 *  (conversations / convWorkspace / convSessionKeys / sessions) are derived
 *  projections refreshed by projectConvs() inside mutateConv. */
export interface ConvRecord {
  /** live: server session_key; shell: 'local-<uid>' — never routes events. */
  id: string
  phase: ConvPhase
  title: string
  /** sort truth: event activity_at vs sync-row updated_at, newer wins */
  activityAt?: string
  /** message count from the sync row — gates UI actions that need a real
   *  transcript (e.g. 重新生成标题 is a 400 on a 0-message conversation). */
  msgCount?: number
  running?: boolean
  /** local seed (create body); after live the sync row's workspace_id wins */
  workspaceId?: string
  /** live 后 = id；shell 期 undefined（不做 sentinel） */
  sessionKey?: string
  lastSeq?: number
  /** loaded transcript; undefined = not yet loaded (lazy refetch on open);
   *  [] while a shell. Written ONLY via mutateConv (批 3). */
  messages?: Message[]
  /** materializing 段的 POST /convs（双发守卫：同 shell 的后续 send 等它）。
   *  resolves with the MATERIALIZED session key（re-key 落定后），null = 失败/
   *  壳被删——等待者据此继续或中止。 */
  createInFlight?: Promise<string | null>
  /** Current title is the auto-title's provisional opening line — replaceable
   *  by the refined title_updated event; user rename clears it. */
  titleProvisional?: boolean
  /** 本端发起的 turn 在途（原 localInflight 语义） */
  ownTurn?: boolean
  /** 跨端 turn_start 去重（原 seenTurnStarts 语义） */
  lastSeenTurnId?: string
}

function uid(): string {
  return typeof crypto !== 'undefined' && 'randomUUID' in crypto
    ? crypto.randomUUID()
    : Math.random().toString(36).slice(2)
}

function baseNameOf(p: string): string {
  return p.split(/[\\/]/).filter(Boolean).pop() ?? p
}

/** Conversation sort: by activityAt (desc), undefined/-Infinity last — so
 *  unsent shells SINK (auto-pick's "most recent" never lands on an empty
 *  shell). Sidebar's shell-pinning-at-top is its own synced-aware sort —
 *  the two orderings are intentionally different views. Used by the
 *  projection and sync's insertion — one ordering, no re-sort drift. */
function convSortKey(r: ConvRecord): number {
  return r.phase !== 'live' || !r.activityAt ? -Infinity : Date.parse(r.activityAt) || 0
}

function sortConvs(list: ConvRecord[]): ConvRecord[] {
  return list.slice().sort((a, b) => convSortKey(b) - convSortKey(a))
}

/** Recompute every derived projection from convs. Call ONLY inside a single
 *  set() right after the convs write — one mutate = one set = one render.
 *  `sessions` is a projection too (批 3): {id: messages} for records whose
 *  messages are loaded; message arrays keep their reference, so component
 *  selectors don't rerender on unrelated meta mutations. */
function projectConvs(s: Pick<DesktopState, 'convs'>): Partial<DesktopState> {
  const conversations: ConvMeta[] = sortConvs(Object.values(s.convs)).map((r) => ({
    id: r.id,
    title: r.title,
    updatedAt: r.activityAt,
    synced: r.phase === 'live',
    msgCount: r.msgCount,
    running: r.running || undefined,
  }))
  const convWorkspace: Record<string, string> = {}
  const convSessionKeys: Record<string, string> = {}
  const sessions: Record<string, Message[]> = {}
  for (const r of Object.values(s.convs)) {
    if (r.workspaceId) convWorkspace[r.id] = r.workspaceId
    if (r.phase === 'live') convSessionKeys[r.id] = r.sessionKey ?? r.id
    if (r.messages !== undefined) sessions[r.id] = r.messages
  }
  return { conversations, convWorkspace, convSessionKeys, sessions }
}

export interface DesktopState {
  // [[0026]]: xihe is the single BUILT-IN agent; claude/codex are reached via
  // its external_agent tool, never as peer desktop agents.
  /** internal conversation truth (批 2 归一) — the ONLY writer is
   *  mutateConv / materializeConv below; every other face is a projection. */
  convs: Record<string, ConvRecord>
  /** all conversations of the built-in agent; a new one = a new conversation id */
  conversations: ConvMeta[]
  /** conversation currently shown in the chat panel; null = no conversation
   *  selected (empty list / boot) → chat shows a "start new chat" CTA. */
  activeConvId: string | null
  /** model name of the connected serve (from /health); null until connected */
  serveModel: string | null
  /** projection of convs.messages: {convId: loaded transcript}. A missing key =
   *  not yet loaded (lazy refetch on open). NEVER write here — write
   *  record.messages via mutateConv. */
  sessions: Record<string, Message[]>
  serveConnected: boolean
  serveVersion: string | null
  /** Process-level status of the built-in xihe serve, pushed by main
   *  (`xihe:status`) and pulled on mount. Two-source design: this (main truth)
   *  decides WHEN to attempt a connection; `serveConnected` (WS truth) decides
   *  whether streaming actually SUCCEEDED. See applyXiheStatus for coordination. */
  xiheStatus: XiheStatus | null
  /** Desktop-wide process-level listings for the "管理" panel.
   *  Loaded lazily by loadManageData() when the panel mounts / serve connects —
   *  not fetched on every connectServe (avoid hitting 3 endpoints nobody opens). */
  mcpServers: McpServer[]
  skills: SkillInfo[]
  cronJobs: CronJobInfo[]
  schedulerHealth: SchedulerHealth | null
  /** active right-pane tab (chat vs manage/store full-window pages). Lifted
   *  into the store so a workspace-open action can land the user on the chat tab. */
  activeTab: 'chat' | 'manage' | 'store' | 'knowledge'
  /** Browser-panel visibility. Lifted into the store so the stream handler can
   *  auto-open it when the agent uses a browser tool (the snapped Chrome then
   *  appears without a manual toggle). */
  showBrowser: boolean
  /** True after the user explicitly closed the panel — suppresses auto-open
   *  for the rest of the current turn; the next sendMessage re-arms it. */
  browserAutoMuted: boolean
  setShowBrowser: (v: boolean) => void
  /** Close the panel WITHOUT muting auto-open — for non-user closings
   *  (switching conversations), where a later browser tool call in the new
   *  conversation should still auto-open the panel. */
  dismissBrowserPanel: () => void
  /** Terminal-panel visibility (bottom drawer over the chat). Fully manual —
   *  nothing auto-opens it; the user toggles the toolbar button. */
  showTerminal: boolean
  setShowTerminal: (v: boolean) => void
  /** Pending terminal-panel focus: the next new resident-process channel
   *  under the active conversation's session. Consumed by the panel, or
   *  dropped when the user has pinned a tab. (Auto-OPEN was removed — this
   *  only steers the tab when the panel is ALREADY open.) */
  agentTermTarget:
    | { kind: 'conv'; key: string }
    | { kind: 'proc'; sessionKey: string }
    | null
  clearAgentTermTarget: () => void
  /** Shell-panel visibility (the user's local terminals — a window-level
   *  bottom drawer, full-width in every layout). Pure user toggle, scoped to
   *  neither conversation nor workspace. */
  showShell: boolean
  setShowShell: (v: boolean) => void
  /** 全屏看图:聊天气泡里的渲染图/内嵌图/mermaid 图太小看不清,点击放大。
   *  src 已是可直接加载的 URL(xfile:/http:/data:),name 为角标显示用的文件名。 */
  lightbox: { src: string; name?: string } | null
  openLightbox: (src: string, name?: string) => void
  closeLightbox: () => void
  /** One-shot command delivered when a Play entry (editor tab / tree row)
   *  opens the panel — runs in a NEW shell tab, then cleared. */
  shellCmdDraft: string | null
  openShellPanel: (cmd?: string) => void
  clearShellCmdDraft: () => void
  /** conversation id → serve session_key (recorded from turn_start). The terminal
   *  panel uses the ACTIVE conversation's key when quick-connecting so the
   *  session is grouped with it; agent-triggered sessions carry it already. */
  convSessionKeys: Record<string, string>
  /** reusable working-directory entities (desktop-only, persisted) */
  workspaces: Workspace[]
  /** conversation id → workspace_id binding; the single source of truth for which
   *  workspace a conversation is bound to (kept off ConvMeta so it survives
   *  syncConversations rebuilds). Absent key = 通用/unbound. */
  convWorkspace: Record<string, string>
  /** Non-null while "inside" a workspace: the sidebar then shows that
   *  workspace's bound conversations instead of the full list, and the file
   *  tree is shown on the right. null = the ordinary conversation list. */
  activeWorkspaceId: string | null
  /** Effective xihe config from ~/.xihe-agent/config.yaml (single source).
   *  Empty until hydrateXiheConfig() runs on mount; api_key is present only as
   *  api_key_set (never the plaintext). */
  xiheConfig: XiheConfig
  sendMessage: (
    text: string,
    plan?: boolean,
    regenerate?: boolean,
    attachments?: { name: string; path: string; size?: number; desc?: string }[]
  ) => Promise<void>
  /** Resend a user message: truncate the conversation to before it (serve
   * rows + local state) and send its text again as a fresh turn. No-ops while
   * a turn is streaming or serve is unreachable. */
  resendMessage: (index: number) => Promise<void>
  /** Edit a user message and resend it: same rollback as resendMessage, but
   * the edited text replaces the original as the fresh turn. */
  editAndResendMessage: (index: number, newText: string) => Promise<void>
  /** Regenerate an assistant reply: keep the user message before it, truncate
   * from the turn's first row, and re-send that user message. */
  regenerateMessage: (index: number) => Promise<void>
  /** Delete one turn (its user row + agent reply rows; later turns survive).
   * Addressed by any message index in the turn — walks up to the owning
   * user row. No-op while a turn is streaming or serve unreachable. */
  deleteTurn: (index: number) => Promise<void>
  interrupt: () => void
  steer: (text: string) => void
  /** Answer the active turn's pending approval card (approve/deny buttons).
   *  always pairs with approval ("本会话不再询问" — session memory server-side). */
  approve: (id: string, approved: boolean, always?: boolean) => void
  /** Answer the active turn's pending clarify card (option click / free text). */
  answerClarify: (id: string, answer: string) => void
  newConversation: () => void
  /** Create a LOCAL shell conversation (no server row; the first send
   *  materializes it — POST /convs happens then, with the binding). */
  newConversationAsync: (opts?: { workspaceId?: string }) => Promise<string | null>
  selectConversation: (convId: string) => void
  resetConversation: (convId: string) => Promise<void>
  deleteConversation: (convId: string) => Promise<void>
  /** Rename a conversation. Connected + already on the server → POST /title
   *  (persists; xihe's auto-title skips sessions that already have a title, so a
   *  manual rename sticks). An unsent "新对话" (synced !== true) has no serve
   *  session yet → skip the round-trip and rename locally only (its first send
   *  will create the session and run auto-title, which may overwrite — an
   *  accepted edge case). */
  renameConversation: (convId: string, title: string) => Promise<void>
  /** Regenerate a conversation's title server-side (aux LLM over the first
   *  exchange). Returns the new title or null on failure (serve down / no
   *  session / no user message). On success the local list is updated. */
  regenerateTitle: (convId: string) => Promise<string | null>
  /** Reload a conversation's transcript from serve + refresh the list (picks up
   *  serve-generated titles). `convId` targets a specific conversation (the
   *  per-conv refresh button — opens it + reloads); omit for the active one. */
  refreshConversation: (convId?: string) => Promise<void>
  setTab: (tab: 'chat' | 'manage' | 'store' | 'knowledge') => void
  addWorkspace: (workdir: string, name?: string) => void
  removeWorkspace: (id: string) => void
  openConversationInWorkspace: (workspaceId: string) => Promise<void>
  /** Bind (or unbind with null) a conversation's workspace AFTER creation —
   *  the header buttons' "先绑定工作空间" entry point. Binding is metadata
   *  only: the file tree / workbench / sidebar scoping follow immediately,
   *  and the agent picks up the cwd on the NEXT send (prior turns ran
   *  unscoped and are not re-interpreted). */
  bindConversationWorkspace: (convId: string, workspaceId: string | null) => void
  /** Enter a workspace: scope the sidebar to its conversations, pick the most
   *  recent bound one (or seed a fresh bound conv if it has none), land on the
   *  chat tab. The middle/right panes follow because the active conv is bound. */
  openWorkspace: (workspaceId: string) => void
  /** Leave workspace view; the sidebar returns to the full conversation list. */
  exitWorkspace: () => void
  hydrateWorkspaceStore: () => Promise<string | null>
  /** App-mount boot chain: hydrate window state → connect serve (sync prefers
   *  the restored conv) → activate the picked conv. Single sequential chain —
   *  component code never calls the stages individually. */
  bootstrapSession: () => Promise<void>
  /** Read effective xihe config from ~/.xihe-agent/config.yaml into state. */
  hydrateXiheConfig: () => Promise<void>
  /** Desktop theme mode. 'dark' until hydrateTheme() reads the persisted
   *  value (~/.xihe-desktop/settings.json — desktop-local, never xihe
   *  config). The html.light class toggle driven by it lives in App.tsx. */
  theme: ThemeMode
  hydrateTheme: () => Promise<void>
  /** Apply + persist a theme immediately (click-to-apply; main flips
   *  nativeTheme and pushes the resolved light/dark to xihe so the browser
   *  panel's Chrome matches). */
  setTheme: (t: ThemeMode) => Promise<void>
  /** Layout mode: chat (conversation-centric, default) vs workbench
   *  (editor-centric — tree left / editor center / chat right). Hydrated from
   *  the same settings.json as theme; switching persists immediately. */
  layoutMode: LayoutMode
  setLayoutMode: (m: LayoutMode) => Promise<void>
  /** Workbench editor tabs. Session-scoped (not persisted). */
  editorTabs: EditorTab[]
  activeTabId: string | null
  /** Open (or re-activate) a file tab by absolute path. */
  openFileTab: (path: string) => void
  /** Open a new ephemeral diff tab from a snapshot payload. */
  openDiffTab: (diff: EditorDiffPayload) => void
  closeTab: (id: string) => void
  setActiveTab: (id: string) => void
  /** Close every file tab at *path* or under it (tree delete follow-up). */
  closeTabsUnder: (path: string) => void
  /** Close every editor tab (context-menu 关闭全部). */
  closeAllTabs: () => void
  /** Re-point a file tab whose path was renamed in the tree (id is path-keyed).
   *  An unsaved draft keyed by the old path is not carried over — the tab
   *  reloads from disk. */
  renameTabPath: (oldPath: string, newPath: string) => void
  /** Bumped whenever workspace files change on disk (agent write_file/patch
   *  results, desktop-side CRUD, editor saves) — the file tree, git status
   *  and open editor tabs re-read on change of this counter. */
  fsVersion: number
  bumpFsVersion: () => void
  /** Line-patch xihe config.yaml with the given keys (comment-preserving), then
   *  re-read effective values into state. Returns whether the write succeeded.
   *  Edits take effect on the running serve only after serveRestart(). */
  saveXiheConfig: (patch: XiheConfigPatch) => Promise<boolean>
  /** `prefer` = the boot chain's restored conv id, passed into the first sync
   *  (pickActive preference). Later callers (xihe:status push) omit it — the
   *  preference rides state.restorePref so ANY sync trigger honors it. */
  connectServe: (prefer?: string | null) => Promise<boolean>
  /** Rebuild the conversation list from serve /sessions (exposed for the
   *  boot-race tests; the boot chain goes through connectServe). */
  syncConversations: (prefer?: string | null) => Promise<void>
  /** One-shot restored-conv preference consumed by sync's pickActive —
   *  written by bootstrapSession, survives any sync trigger. */
  restorePref: string | null
  /** Apply a process-level status update from main. running → drive connectServe
   *  (the real connect trigger now); stopped/errored → drop serveConnected and
   *  stop the WS client from racing main's restart. */
  applyXiheStatus: (s: XiheStatus) => void
  /** Pull MCP/skills/cron listings from serve into state (no-op unless serve is
   *  connected). Called on ManagePanel mount + when serve connects; also wired
   *  to the panel's refresh button. */
  loadManageData: () => Promise<void>
  /** Lazy-load a historical turn's tool-call trace from serve by its anchor
   *  row id, writing it onto the message so the trace panel can render it.
   *  No-op if the message isn't found or already has a trace. */
  loadTrace: (convId: string, msgId: string) => Promise<void>
}

// View-state restore bookkeeping. `wsHydrated` gates the window-state writer —
// before the store file has been read, boot-time nulls must not clobber it.
// The restored conv id is NOT a module variable: the boot chain
// (bootstrapSession) passes it through hydrate → connect → sync as a local.
let wsHydrated = false
// Workspace view to restore once the registry arrives (hydrate ran while
// offline — refreshWorkspaces re-evaluates and consumes it).
let restoredWorkspaceId: string | null = null
// Stable identity of THIS window's persisted record. Future extra windows
// each carry their own entry in windows.json's `windows` array.
const WINDOW_ID = 'main'

// Editor-tab sets per workspace (key = workspace id, '' = unbound view). The
// live editorTabs/activeTabId ARE the currently-mounted bucket; a workspace
// switch parks the outgoing set here and mounts the incoming one (swap
// subscription below). Seeded from windows.json at hydrate; buckets of
// workspaces that no longer exist are dropped at persist time.
let tabBuckets: Record<string, { tabs: EditorTab[]; active: string | null }> = {}

/** Bucket key for the current view: the workspace the ACTIVE conversation is
 *  bound to (what the tree/editor act on), '' when unbound. */
function tabKeyOf(s: { activeConvId: string | null; convs: Record<string, ConvRecord> }): string {
  return (s.activeConvId && s.convs[s.activeConvId]?.workspaceId) || ''
}

/** This window's persisted record — a pure function of live state + the tab
 *  buckets, so every writer computes it fresh with no copy to keep in sync. */
function windowRecordOf(s: {
  activeConvId: string | null
  activeWorkspaceId: string | null
  workspaces: Workspace[]
}): WindowState {
  const tabsByWorkspace: WindowState['tabsByWorkspace'] = {}
  for (const [k, b] of Object.entries(tabBuckets)) {
    // Unknown workspace id → KEEP the bucket, not drop: hydrate runs before
    // connect (registry still empty) — a cold-start persist here would wipe
    // the user's saved tabs for workspaces whose rows haven't arrived.
    // Stale-id pruning is the workspace delete's job (its own flow).
    const tabs: string[] = []
    let active: string | null = null
    for (const t of b.tabs) {
      if (t.kind === 'file' && t.path) {
        tabs.push(t.path)
        if (t.id === b.active) active = t.path
      }
    }
    if (tabs.length > 0) tabsByWorkspace[k] = { tabs, active }
  }
  return {
    id: WINDOW_ID,
    workspaceId: s.activeWorkspaceId,
    convId: s.activeConvId,
    tabsByWorkspace,
  }
}

/** Resident transcript cache ceiling — beyond this, oldest non-active convs are
 *  evicted from `sessions` (their transcript refetches lazily on reopen). */
const MAX_SESSIONS = 16

export const useStore = create<DesktopState>()((set, get) => {
  /** session_key of a live conv (undefined for shells). */
  function convKeyOf(convId: string | null | undefined): string | undefined {
    if (!convId) return undefined
    const r = get().convs[convId]
    return r?.phase === 'live' ? (r.sessionKey ?? r.id) : r?.sessionKey
  }
  let stream: ServeStream | null = null
  let deliberateClose = false
  let reconnectTimer: ReturnType<typeof setTimeout> | null = null
  // Guards connectServe against concurrent re-entry: the xihe:status pull and
  // push can both fire on the same `running` transition, and App mount calls us
  // once too. serveConnected alone can't dedup (it flips only after the async
  // getHealth resolves), so an in-flight flag is needed.
  let connectInFlight = false

  // Delta coalescing: text/thought deltas arrive once per model chunk — one
  // zustand set + one render per chunk made long turns quadratic (every delta
  // re-rendered the transcript). Buffer per conv, apply as ONE patch per
  // ~50ms; any non-delta event flushes first so trace ordering holds. While
  // the chat tab is hidden the flush is postponed (nothing paints) and
  // complete/error still force-flush.
  type DeltaOp = (m: Message) => Message
  const deltaBuf = new Map<string, DeltaOp[]>()
  // convId → highest event seq not yet written to the record (drains with
  // the delta flush — per-event mutateConv would rebuild the projections
  // and fire an IPC persist per chunk).
  const seqBuf = new Map<string, number>()
  let deltaTimer: ReturnType<typeof setTimeout> | null = null

  function bufferDelta(convId: string | undefined, op: DeltaOp) {
    if (!convId) return
    const ops = deltaBuf.get(convId)
    if (ops) ops.push(op)
    else deltaBuf.set(convId, [op])
    if (hiddenDeltaPause && get().activeTab === 'chat') {
      hiddenDeltaPause = false   // tab visible again — resume flushing
    }
    scheduleDeltaFlush()
  }

  // Set while the chat tab is hidden and deltas stay parked (no timer
  // spinning). The next delta event OR the next visible-tab interaction
  // reschedules the flush.
  let hiddenDeltaPause = false

  function scheduleDeltaFlush() {
    if (deltaTimer) return
    // Hidden tab: park instead of scheduling (and no 200ms self-loop —
    // complete/error force-flush, and bufferDelta reschedules once the
    // tab is visible again).
    if (get().activeTab !== 'chat') {
      hiddenDeltaPause = true
      return
    }
    hiddenDeltaPause = false
    deltaTimer = setTimeout(() => {
      deltaTimer = null
      if (deltaBuf.size === 0) return
      if (get().activeTab !== 'chat') {
        hiddenDeltaPause = true
        return
      }
      flushDeltas()
    }, 50)
  }

  /** Apply every conv's buffered delta ops as one message patch + one set. */
  function flushDeltas() {
    // Seq bumps buffered alongside deltas drain here (one mutateConv per
    // touched conv instead of one per event).
    if (seqBuf.size === 0 && deltaBuf.size === 0) return
    for (const [convId, seq] of seqBuf) {
      seqBuf.delete(convId)
      mutateConv(convId, (r) => (seq > (r.lastSeq ?? 0) ? { ...r, lastSeq: seq } : r))
    }
    for (const [convId, ops] of [...deltaBuf]) {
      deltaBuf.delete(convId)
      if (ops.length === 0) continue
      patchPending(convId, (m) => ops.reduce((mm, op) => op(mm), m))
    }
  }

  /** Keep the resident transcript cache bounded: evict the oldest
   * non-protected convs' messages (undefined = not loaded — reopening
   * lazily refetches from serve). Protected: the active conv and any conv
   * with an own turn in flight. */
  function trimSessions() {
    const s = get()
    const keys = Object.keys(s.convs).filter((k) => s.convs[k].messages !== undefined)
    if (keys.length <= MAX_SESSIONS) return
    const protect = new Set([s.activeConvId ?? ''])
    for (const k of keys) {
      if (s.convs[k].ownTurn) protect.add(k)
    }
    let excess = keys.length - MAX_SESSIONS
    const evict: string[] = []
    for (const k of keys) {
      if (excess <= 0) break
      if (protect.has(k)) continue
      evict.push(k)
      excess--
    }
    for (const k of evict) mutateConv(k, (r) => ({ ...r, messages: undefined }))
  }

  function retryStreamConnection() {
    if (reconnectTimer || deliberateClose) return
    // Don't hammer /stream while main reports the serve process is down (or
    // still starting) — main owns the restart, and reconnecting would race it.
    // Only retry transient socket blips that happen WHILE running.
    const st = get().xiheStatus?.state
    if (st && st !== 'running') return
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null
      void openStream()
    }, 3000)
  }

  async function openStream() {
    if (deliberateClose) return
    // A previous stream may still be OPEN (its drop never fired — reconnect
    // raced a half-open socket): close it FIRST or both stay subscribed and
    // every event fans out to N desktops, duplicating every tool row.
    stream?.close()
    stream = null
    try {
      stream = await connectStream(handleEvent, (connected) => {
        set({ serveConnected: connected })
        if (!connected && !deliberateClose) retryStreamConnection()
      })
      await resyncAfterReconnect()
    } catch {
      if (!deliberateClose) retryStreamConnection()
    }
  }

  /** After (re)connecting: re-attach ONLY (按需请求契约——health 之外的接口
   *  事件驱动/按需触发). Missed events replay from last_seq (A-only: 缺什么
   *  补什么，不查转写本渲染); a turn that COMPLETED while we were away is
   *  settled by the attached{running:false} ack's force-refetch. No whole-list
   *  refetch here — it was the request storm while serve flapped. */
  async function resyncAfterReconnect() {
    const convId = get().activeConvId
    if (!convId || !get().serveConnected) return
    stream?.attach(convId, convKeyOf(convId), get().convs[convId]?.lastSeq)
  }

  function handleEvent(e: ServeEvent) {
    // Events address conversations by their full session_key; the local
    // sessions map is keyed by the key's tail segment (the id desktop
    // mints pre-first-send and serve derives into the key) — derive it once.
    const conv = (e as { session_key?: string }).session_key || ''
    // Replayed history (attach catch-up of SETTLED turns, replay:true) is
    // not live: reprocessing it would re-render old turns and settle the
    // current pending bubble with a stale complete. Active-turn replay
    // (unmarked) flows normally. Same chokepoint semantics as the CLI.
    if ((e as { replay?: boolean }).replay) return
    // Protocol errors (missing_session_key / empty_text) carry no
    // conversation — dropping them silently would strand the sender's
    // pending bubble. Surface on the ACTIVE conversation's bubble.
    if (e.type === 'error' && !conv) {
      const active = get().activeConvId
      if (active) patchPending(active, (m) => ({
        ...m,
        content: `⚠️ ${e.message}`,
        pending: false,
        error: true,
        trace: sweepRunningTools(m.trace),
      }))
      return
    }
    // Track the per-conversation event seq — the next attach resumes
    // replay from here (A-only: missed events replay, no refetch). Buffers
    // with the delta flush instead of a per-event mutateConv: seq bumps
    // ride the SAME 50ms coalesced write (a per-delta full projection
    // rebuild + windowsSave IPC is a per-chunk tax — probe: 20 deltas → 21
    // IPC writes).
    const evSeq = (e as { seq?: number }).seq
    const isDelta = e.type === 'text_delta' || e.type === 'thought_delta'
    if (evSeq && conv) {
      seqBuf.set(conv, Math.max(seqBuf.get(conv) ?? 0, evSeq))
    }
    // Non-delta events flush any buffered deltas first — a tool_call/complete
    // must observe the text that streamed before it (and drain seqBuf).
    if (!isDelta) flushDeltas()
    if (e.type === 'text_delta')
      bufferDelta(conv, (m) => {
        return { ...m, content: m.content + e.text, pending: true }
      })
    else if (e.type === 'thought_delta')
      // Accumulate consecutive reasoning deltas into one thought entry — but
      // only within the same source (`by`): claude's thinking must not glue
      // onto the main agent's mid-stream.
      bufferDelta(conv, (m) => {
        const trace = m.trace ? m.trace.slice() : []
        const last = trace[trace.length - 1]
        if (last && last.kind === 'thought' && last.by === e.by)
          trace[trace.length - 1] = { ...last, text: last.text + e.text }
        else trace.push({ kind: 'thought', text: e.text, ts: Date.now(), by: e.by })
        return { ...m, trace }
      })
    else if (e.type === 'tool_call') {
      // Agent picked up a browser tool → surface the panel so the snapped
      // Chrome is visible without a manual toggle (unless the user closed it).
      if (e.name.startsWith('browser_') && !get().browserAutoMuted) {
        set({ showBrowser: true })
      }
      patchPending(conv, (m) => {
        const trace = m.trace ? m.trace.slice() : []
        trace.push({ kind: 'tool', name: e.name, args: e.args, status: 'running', ts: Date.now(), by: e.by, id: e.id, tool_goal: e.tool_goal })
        return { ...m, trace }
      })
    }
    else if (e.type === 'tool_result') {
      // Agent-side file writes move disk state under the workspace — bump so
      // the tree / git status / open editor tabs re-read.
      if (e.name === 'write_file' || e.name === 'patch') {
        set((s) => ({ fsVersion: s.fsVersion + 1 }))
      }
      // Pair the result with its running tool_call by echoed ring id —
      // exact even for parallel same-name tools. A result whose id matches
      // nothing (duplicate resolve / stale) is dropped.
      patchPending(conv, (m) => {
        if (!m.trace) return m
        const trace = m.trace.slice()
        const idx = trace.findIndex(
          (t) => t.kind === 'tool' && t.status === 'running' && t.id === e.id)
        if (idx < 0) return { ...m, trace }
        const cur = trace[idx]
        if (cur.kind === 'tool')
          trace[idx] = { ...cur, status: 'done', elapsed: e.elapsed, result: e.result, truncated: e.truncated }
        return { ...m, trace }
      })
    }
    else if (e.type === 'turn_start') {
      // Sidebar spinner: this conv has a live turn now (cleared on
      // complete/error — syncConversations re-syncs serve truth later).
      setConvRunning(conv, true)
      // Server-clock activity bump (sort key, same clock as /sessions rows).
      if (e.activity_at) bumpActivity(conv, e.activity_at)
      // Record the conv's serve session_key — the terminal panel joins
      // desktop quick-connects to the conversation they were opened from.
      if (e.session_key && !get().convs[conv]?.sessionKey)
        mutateConv(conv, (r) => ({ ...r, sessionKey: e.session_key }))
      // Cross-endpoint turn (bridge/CLI initiated): render the triggering
      // user message from the frame. The SENDING endpoint already appended
      // it optimistically — dedupe by the turn's identity: text-equality
      // alone would swallow two IDENTICAL consecutive messages from another
      // endpoint (same text, different turn).
      const t = e as { text?: string; attachments?: { name: string; path: string; size?: number; desc?: string }[]; origin?: string }
      if (t.text && t.origin !== 'desktop' && get().serveConnected) {
        const seenTurn = get().convs[conv]?.lastSeenTurnId
        mutateConv(conv, (r) => ({ ...r, lastSeenTurnId: e.turn_id }))
        if (seenTurn !== e.turn_id) {
          const msg: Message = {
            id: uid(), role: 'user', content: t.text,
            ts: new Date().toISOString(),
            ...(t.attachments?.length ? { attachments: t.attachments } : {}),
          }
          mutateMessages(conv, (list) => [...list, msg])
        }
      }
      // This send crossed a reset boundary server-side (auto reset fires
      // inside get_or_create_session, after our optimistic append): flag the
      // just-appended user bubble so the round divider shows live, not only
      // after the next transcript refetch.
      if (e.auto_reset) {
        mutateMessages(conv, (list) => {
          for (let i = list.length - 1; i >= 0; i--) {
            if (list[i].role === 'user') {
              const next = list.slice()
              next[i] = { ...next[i], roundStart: true, resetReason: e.auto_reset ?? undefined }
              return next
            }
          }
          return null
        }, { onlyIfLoaded: true })
      }
      // The pending assistant bubble is created optimistically in
      // sendMessage. Interrupt targets the conversation, not turn_id.
    } else if (e.type === 'span_frames') {
      // 实时 span 批量帧：时间线随轮次生长，一次 set 应用整批（运行中行
      // durationMs 缺省，前端按 started_at 本地跳秒）。
      mutateMessages(conv, (list) => {
        for (let i = list.length - 1; i >= 0; i--) {
          const m = list[i]
          if (m.role === 'assistant' && m.pending) {
            const t = m.timing ?? { turnId: e.turn_id, totalMs: 0, attribution: {} }
            const spans = (t.spans ?? []).slice()
            for (const f of e.frames) {
              if (f.phase === 'start') {
                spans.push({ seq: f.seq, parentSeq: f.parent_seq, kind: f.kind ?? 'tool',
                             name: f.name ?? null, startedAt: f.started_at, by: f.by,
                             tool_goal: f.tool_goal, attrs: f.attrs })
              } else {
                const idx = spans.findIndex((x) => x.seq === f.seq)
                if (idx >= 0) spans[idx] = { ...spans[idx], durationMs: f.duration_ms,
                                             attrs: f.attrs ?? spans[idx].attrs }
              }
            }
            const next = list.slice()
            next[i] = { ...m, turnId: e.turn_id, timing: { ...t, spans } }
            return next
          }
        }
        return null
      }, { onlyIfLoaded: true })
    } else if (e.type === 'turn_trace') {
      // 轮末耗时归因：结算本轮 timing（保留已累积的 spans，卡片切归因形态）。
      mutateMessages(conv, (list) => {
        for (let i = list.length - 1; i >= 0; i--) {
          const m = list[i]
          if (m.role === 'assistant' && m.pending) {
            const t = m.timing ?? { turnId: e.turn_id, attribution: {} }
            const next = list.slice()
            next[i] = {
              ...m,
              turnId: e.turn_id,
              timing: { ...t, totalMs: e.total_ms ?? 0, status: e.status,
                        attribution: e.attribution ?? {} },
            }
            return next
          }
        }
        return null
      }, { onlyIfLoaded: true })
    } else if (e.type === 'assistant_push') {
      // agent 主动媒体投递（send_image/send_file）的 live 显示。持久态里
      // 投递记录并入该轮气泡（serve fold 从 tool 行 meta.deliveries 提取），
      // 临时态必须同构：把图挂到本轮 pending 气泡的 attachments 上，而不是
      // 追加独立 caption 气泡——否则 turn 结束 refetch 替换后"消息闪现又消失"。
      // （0082：live/持久两形态一致性。）turn 未进行（无 pending 气泡，如 cron
      // 推送无轮上下文）→ 无处可挂，跳过（该场景持久态也不落会话历史）。
      // Rides the turn-event fanout: a REPLAYED push must be skipped too —
      // the attachment already lives on the pending bubble from the live copy.
      if ((e as { replay?: boolean }).replay) return
      const convId = e.session_key
      const loaded = convId != null && get().convs[convId]?.messages !== undefined
      if (loaded) {
        patchPending(convId, (m) => {
          return {
            ...m,
            attachments: [
              ...(m.attachments ?? []),
              { name: e.path?.split(/[\\/]/).pop() ?? '', path: e.path,
                desc: e.caption || undefined },
            ],
          }
        })
      } else {
        void syncConversations()
      }
    } else if (e.type === 'cron_result') {
      // 定时任务结果推送（DesktopChannel，serve 模式）：已加载的会话就地
      // 追加一条；未加载只刷新列表。非当前会话时弹系统通知。
      // Replay guard same as assistant_push — the row is in the DB; a
      // replayed copy must not double-append. (Notification still fires:
      // knowing the job finished is not duplicated by a bubble.)
      if ((e as { replay?: boolean }).replay) return
      const convId = e.session_key
      if (convId && get().convs[convId]?.messages !== undefined) {
        mutateMessages(convId, (list) => [
          ...list,
          { id: uid(), role: 'assistant', content: e.text ?? '' },
        ])
      }
      void syncConversations()
      // 任务跑完，调度列表里的 next/last/state 已变——顺带刷新管理面板数据
      void get().loadManageData()
      const isActive = get().activeConvId === convId
      if (!isActive) {
        // 主进程通知（web Notification 在 Windows 开发构建下静默失败）
        void desktop.notify('xihe 定时任务', (e.text ?? '').slice(0, 120))
      }
    } else if (e.type === 'session_reset') {
      // Cross-endpoint reset (bridge /reset, CLI): draw the round divider
      // live. The resetting endpoint already refetched its own view.
      const conv = e.session_key || ''
      if (!conv) return
      mutateMessages(conv, (list) => [
        ...list,
        { id: uid(), role: 'assistant', content: '', dividerOnly: true,
          resetReason: 'manual' },
      ])
    } else if (e.type === 'attached') {
      // serve's attach ack. running=false with a local pending bubble → the
      // turn settled server-side while we were disconnected; no complete is
      // coming, so force-refetch to replace the stale bubble with the
      // persisted reply (refetchConv's normal guard would skip it). Without a
      // pending bubble the resync refetch already covers staleness.
      // `missed` = our last_seq fell behind the replay ring's reach
      // (long disconnect): the missed events (settled turns, resets) can't
      // be reconstructed by replay — refetch the transcript. Guarded like
      // every refetch: a force under a live/local turn would wipe the
      // optimistic user row + pending bubble. A turn still running while
      // we were away defers its refetch to the terminal event.
      if (e.missed && !e.running && !hasOwnTurn(e.session_key)) {
        void refetchConv(e.session_key, true)
      }
      if (!e.running && !hasOwnTurn(e.session_key)) {
        const list = get().convs[e.session_key]?.messages ?? []
        if (list.some((m) => m.role === 'assistant' && m.pending))
          void settleDroppedTurn(e.session_key)
      }
    } else if (e.type === 'approval_request') {
      patchPending(conv, (m) => {
        // 组请求整卡重推（成员加入时同组 id 再发一次）：幂等 upsert——已裁
        // 决成员的状态保留，新成员以 pending 落位。
        const prev = (m.pendingApprovals ?? []).find((c) => c.id === e.id)
        const rawMembers = e.members?.length
          ? e.members
          : [{ id: e.id, name: e.name, summary: e.summary, args: e.args }]
        const card: PendingApproval = {
          id: e.id,
          name: e.name,
          summary: e.summary,
          status: 'pending',
          args: e.args,
          members: rawMembers.map((mem) => ({
            ...mem,
            status: prev?.members?.find((x) => x.id === mem.id)?.status ?? 'pending',
          })),
        }
        const list = prev
          ? (m.pendingApprovals ?? []).map((c) => (c.id === e.id ? card : c))
          : [...(m.pendingApprovals ?? []), card]
        return { ...m, pendingApprovals: list }
      })
    } else if (e.type === 'clarify_request') {
      patchPending(conv, (m) => ({
        ...m,
        pendingClarify: {
          id: e.id,
          question: e.question,
          options: e.options ?? [],
          status: 'pending',
        },
      }))
    } else if (e.type === 'clarify_resolved') {
      // Authoritative for every path but our own click (which settles
      // optimistically below): the other client's answer, timeout, interrupt.
      patchPending(conv, (m) => {
        const cl = m.pendingClarify
        if (!cl || cl.id !== e.id || cl.status !== 'pending') return m
        return {
          ...m,
          pendingClarify: {
            ...cl,
            status: e.status === 'answered' ? 'answered' : 'expired',
            answer: e.answer ?? undefined,
          },
        }
      })
    } else if (e.type === 'approval_resolved') {
      // Every resolution path lands here — the other client's reply, timeout,
      // interrupt. Our own button click already settled the card optimistically;
      // this is authoritative for everything else. id=成员 id（按成员结算行）。
      patchPending(conv, (m) => ({
        ...m,
        pendingApprovals: settleApproval(m.pendingApprovals ?? [], e.id, e.approved),
      }))
    } else if (e.type === 'complete') {
      setOwnTurn(conv, false)
      setConvRunning(conv, false)
      // Back-annotate the turn's optimistic user row with its serve row id
      // (event carries it post-persist) — the finished turn is immediately
      // deletable/resendable without waiting for a refetch.
      if (e.user_msg_id) {
        mutateMessages(conv, (list) => {
          for (let i = list.length - 1; i >= 0; i--) {
            const m = list[i]
            if (m.role === 'user') {
              if (m.msgId == null)
                return list.map((x, j) => (j === i ? { ...x, msgId: e.user_msg_id } : x))
              break // the turn's own user row, already annotated
            }
          }
          return null
        })
      }
      // Turn settled: drop a proc target the turn may still hold (a start
      // whose channel never appeared).
      {
        const t = get().agentTermTarget
        if (t?.kind === 'proc' && convKeyOf(conv) === t.sessionKey)
          set({ agentTermTarget: null })
      }
      const interrupted = e.reason === 'interrupted'
      // chat() returns "API error: …" as text instead of raising — flag it so
      // the bubble renders as an error, not a normal reply.
      const failed = e.reason === 'api_error' || e.reason === 'api_timeout'
      patchPending(conv, (m) => ({
        ...m,
        // On interrupt keep the partial text already streamed; don't overwrite
        // it with the agent's "[interrupted]" marker.
        content: interrupted ? m.content : e.text || m.content,
        pending: false,
        stopping: undefined,
        interrupted: interrupted || undefined,
        error: failed || undefined,
        usage: e.usage,
        pendingApprovals: expireApprovals(m.pendingApprovals),
        pendingClarify: expireClarify(m.pendingClarify),
        trace: sweepRunningTools(m.trace, interrupted ? 'interrupted' : 'done'),
      }))
      // Activity clock: the event carries the SERVER's activity timestamp —
      // bump the conversation's sort key immediately (in phase with every
      // other view), no /sessions pull needed to re-sort.
      if (e.activity_at) bumpActivity(conv, e.activity_at)
      if (get().serveConnected) {
        // Refresh the conversation list (message counts; title arrives via
        // the title_updated event, not this pull).
        void syncConversations()
      }
      trimSessions()
    } else if (e.type === 'error') {
      // error events key by session_key (key-direct protocol); the local
      // conv id is its tail segment.
      const conv = e.session_key || undefined
      if (!conv) return
      if (e.activity_at) bumpActivity(conv, e.activity_at)
      setOwnTurn(conv, false)
      patchPending(conv, (m) => ({
        ...m,
        content: `⚠️ ${e.message}`,
        pending: false,
        stopping: undefined,
        error: true,
        pendingApprovals: expireApprovals(m.pendingApprovals),
        pendingClarify: expireClarify(m.pendingClarify),
        trace: sweepRunningTools(m.trace),
      }))
      setConvRunning(conv, false)
    } else if (e.type === 'title_updated') {
      // Auto-title landed on the server. TWO pushes per first turn:
      // provisional (opening line, ~1s) then refined (aux LLM). Guard:
      // user-named titles (titleProvisional cleared by rename) never
      // clobber; replaceable = '新对话' / empty / the sync-merge uuid-tail
      // fallback (a key-tail "title" is the no-title-yet marker — without
      // this clause the event is permanently rejected and the sidebar
      // sticks with garbage).
      if (e.session_key && e.title) {
        const keyTail = e.session_key.split(':').pop() ?? ''
        mutateConv(e.session_key, (r) => {
          const replaceable = !r.title || r.title === '新对话'
            || r.titleProvisional === true || r.title === keyTail
          if (!replaceable) return r
          return { ...r, title: e.title, titleProvisional: e.provisional === true }
        })
      }
    }
    // hello: connection metadata, already applied via connectServe
  }

  /** attach acked running=false while we held a pending bubble: the turn ended
   *  server-side while we were disconnected. Adopt the persisted transcript —
   *  but when it shows the turn never actually finished (serve process died
   *  mid-turn / interrupted elsewhere), the force-refetch alone would silently
   *  swap the in-flight bubble for a folded tool-call history that reads like
   *  a finished reply. Say so instead. */
  async function settleDroppedTurn(convId: string) {
    const mapped = await refetchConv(convId, true)
    if (!mapped) return
    // 排队中下一轮的乐观气泡（user+pending，serve 行还没落）只存在于本地
    // ——快照必然没有它们；整表采用必须把这对补回来，否则用户气泡消失
    // 直到手动刷新。判别：快照尾部的 user 行内容 == 本地尾部 user 内容
    // → 这是断线前已完成的那轮本身（快照已覆盖，勿补）；不同 → 是更新的
    // 排队轮，补。取当前状态尾部（fetch 期间 delta 可能已推进）。
    const cur = get().convs[convId]?.messages ?? []
    const tailUser = cur[cur.length - 2]
    const tailPending = cur[cur.length - 1]
    const snapLastUser = [...mapped].reverse().find((m) => m.role === 'user')
    const isNewerQueuedTurn =
      tailUser?.role === 'user' && !tailUser.msgId &&
      tailPending?.role === 'assistant' && tailPending.pending &&
      tailUser.content !== snapLastUser?.content
    if (isNewerQueuedTurn) {
      mutateConv(convId, (r) => ({ ...r, messages: [...mapped, tailUser, tailPending] }))
    }
    const last = mapped[mapped.length - 1]
    // Normal finish: the transcript ends with a settled assistant reply.
    // A trailing USER row is not "dropped" either — the turn's reply may
    // still be mid-persist (refetch raced the settle); re-check shortly,
    // and only flag an interruption when a genuinely incomplete tail is
    // there to show.
    if (last && last.role === 'assistant' && !last.incomplete) return
    if (!last || last.role === 'user') {
      await new Promise((r) => setTimeout(r, 500))
      const again = await refetchConv(convId, true)
      if (again && again[again.length - 1]?.role === 'assistant'
          && !again[again.length - 1].incomplete) return
    }
    mutateMessages(convId, (list) => [
      ...list,
      {
        id: uid(),
        role: 'assistant',
        content: '⚠️ 连接中断，本轮回复未完成。已执行的工具调用结果已保留，可点上方未完成标记旁的「继续」按钮续跑。',
        error: true,
      },
    ])
  }

  /** Record-backed ownTurn read (localInflight semantics). */
  function hasOwnTurn(convId: string): boolean {
    return get().convs[convId]?.ownTurn === true
  }

  function setOwnTurn(convId: string, own: boolean) {
    mutateConv(convId, (r) =>
      own ? { ...r, ownTurn: true } : { ...r, ownTurn: undefined })
  }

  function patchPending(convId: string | undefined, fn: (m: Message) => Message) {
    if (!convId) return
    mutateMessages(convId, (list) => {
      let idx = -1
      for (let i = list.length - 1; i >= 0; i--) {
        if (list[i].role === 'assistant' && list[i].pending) {
          idx = i
          break
        }
      }
      // No pending bubble — normally events can't precede the optimistic bubble
      // sendMessage creates, but after a reconnect resync replaced the
      // transcript, resumed deltas arrive with no bubble to land on. Create one
      // (which also loads the list for an unloaded conv — the cross-endpoint
      // fallback bubble path).
      if (idx < 0) {
        const fresh: Message = { id: uid(), role: 'assistant', content: '', pending: true }
        return [...list, fn(fresh)]
      }
      const next = list.slice()
      next[idx] = fn(next[idx])
      return next
    })
  }

  /** Flip a conversation's sidebar running flag in place (WS turn lifecycle:
   *  turn_start / complete / error). No-op for unknown conv ids — a conv the
   *  list doesn't know (e.g. deleted mid-turn) needs no badge. */
  function setConvRunning(convId: string, running: boolean) {
    mutateConv(convId, (r) =>
      !!r.running === running ? r : { ...r, running: running || undefined })
  }

  /** Set a conversation's sort key from the SERVER's activity clock (the
   *  activity_at field on turn_start/complete). Events and /sessions rows
   *  share one clock/format, so the sidebar's ordering never depends on
   *  when a sync snapshot happened to land. */
  function bumpActivity(convId: string, activityAt: string) {
    mutateConv(convId, (r) => {
      // keep the newer of event vs row (string compare, one format)
      if (r.activityAt && r.activityAt >= activityAt) return r
      return { ...r, activityAt: activityAt }
    })
  }

  /** Make a conversation the ACTIVE one, live: load (or refetch) its
   *  transcript, then attach its event stream — view = subscribe (turns
   *  started from ANY endpoint: bridge chat, cron, CLI... stream here
   *  live). The attach is deferred until the history load settles: events
   *  already flowing would arrive BEFORE the transcript refetch lands —
   *  patchPending's fallback bubble would render thinking ABOVE the
   *  still-unfetched user row. */
  async function activateConversation(convId: string) {
    if (get().convs[convId]?.messages !== undefined) {
      await refetchConv(convId)
    } else {
      await loadActiveHistory()
    }
    stream?.attach(convId, convKeyOf(convId), get().convs[convId]?.lastSeq)
  }

  // Bumped by addWorkspace/removeWorkspace. refreshWorkspaces discards its
  // fetch result when the version moved during the await: the rows predate
  // the local change (a pre-removal snapshot would resurrect the deleted
  // workspace, a pre-add one would drop the new one) — the next refresh
  // lands the settled truth instead.
  let wsRegistryVersion = 0

  /** Re-pull the workspace registry. serve rows win (the server is the
   *  durable home — remote deletions propagate, including to an EMPTY
   *  registry); a failed request (null) clobbers nothing; a LOCAL change
   *  during the fetch defers to the next refresh rather than racing the
   *  stale snapshot against it. */
  async function refreshWorkspaces() {
    const v0 = wsRegistryVersion
    const rows = await listWorkspaces()
    if (rows === null) return // request failed — keep local state
    if (wsRegistryVersion !== v0) return
    const workspaces = rows.map((r) => ({
      id: r.id, name: r.name, workdir: r.workdir,
    }))
    // Re-evaluate the restored workspace view: hydrate ran pre-connect
    // (empty registry forced activeWorkspaceId null) — the first successful
    // pull restores it if the window record asked for it.
    const wanted = restoredWorkspaceId
    const ok = wanted != null && workspaces.some((w) => w.id === wanted)
    set({
      workspaces,
      ...(ok ? { activeWorkspaceId: wanted } : {}),
    })
    restoredWorkspaceId = null
  }

  /** Rebuild the conversation list from serve `/sessions`: server rows
   *  update title/order; local unsent new conversations (not yet on the server)
   *  are preserved at the top. Never touches messages. */
  let syncInFlight = false
  let syncQueued = false
  /** `explicitPrefer` is the boot chain's restored conv id: honored only when
   *  no conv is active yet and the record survived on the server; dropped
   *  otherwise (the auto-pick or the user's selection stands). Also honored
   *  via the store's restorePref (survives ANY sync trigger — see pickActive). */
  async function syncConversations(explicitPrefer?: string | null) {
    if (!get().serveConnected) return
    // Coalesce: event bursts (complete + cron_result + reconnect) each fire a
    // sync; overlap runs the same requests N times. One in-flight + one
    // queued follow-up max.
    if (syncInFlight) { syncQueued = true; return }
    syncInFlight = true
    const prevActive = get().activeConvId
    const rows = await listSessions()
    // Merge into convs: server rows upsert live records (field-level
    // newest-wins: events already wrote title/activityAt/running between
    // snapshots and a stale snapshot row must not rewind them); live rows the
    // server no longer lists are dropped; non-live shells survive untouched
    // (their id never matches a server key, so no ghost-row path exists).
    // The merge runs against CURRENT state (get() again after the await) —
    // not the pre-await snapshot — so a materialize during the await doesn't
    // resurface a duplicate shell.
    const serverIds = new Set(rows.map((r) => r.session_key))
    const before = get().convs
    const mergedConvs: Record<string, ConvRecord> = {}
    const seen = new Set<string>()
    for (const r of rows) {
      if (seen.has(r.session_key)) continue
      seen.add(r.session_key)
      const local = before[r.session_key]
      // Title fallback chain (user's call): server title → local rename →
      // session_key (the tail uuid DISTINGUISHES untitled conversations —
      // all-'新对话' made them unresumable) → full key. For NEW conversations
      // the uuid tail is a seconds-window placeholder only: the provisional/
      // refined title_updated events replace it (guard treats key-tail as
      // provisional). Old sessions without a title keep it permanently.
      const localTitle = local?.title
      const title = r.title
        ?? (localTitle && localTitle !== '新对话' ? localTitle : undefined)
        ?? r.session_key.split(':').pop()
        ?? r.session_key
      // Keep the NEWER of the row's updated_at and any event-bumped local
      // value: activity events (turn_start/complete carry activity_at) land
      // between snapshots and must not be rewound by an older snapshot row.
      const rowAt = r.updated_at ?? undefined
      const localAt = local?.activityAt
      const activityAt = rowAt && localAt
        ? (rowAt > localAt ? rowAt : localAt)
        : (rowAt ?? localAt)
      mergedConvs[r.session_key] = {
        id: r.session_key,
        phase: 'live',
        title,
        sessionKey: r.session_key,
        activityAt,
        msgCount: r.msg_count ?? undefined,
        // Server-wins: a disconnect that crossed a turn's end never delivers
        // the complete event — local running=true would otherwise pin the
        // sidebar spinner forever (title/activity are the local-wins fields;
        // running is serve lifecycle truth).
        running: r.running ?? undefined,
        workspaceId: r.workspace_id ?? local?.workspaceId,
        // Optimistic rows survive the snapshot replace — phase/ownTurn/messages
        // are local truth the row can't know (materializing turns, queued turns).
        ...(local?.phase != null ? { phase: local.phase } : {}),
        ...(local?.messages !== undefined ? { messages: local.messages } : {}),
        ...(local?.ownTurn != null ? { ownTurn: local.ownTurn } : {}),
        ...(local?.lastSeenTurnId != null ? { lastSeenTurnId: local.lastSeenTurnId } : {}),
        ...(local?.lastSeq != null ? { lastSeq: local.lastSeq } : {}),
        ...(local?.titleProvisional != null ? { titleProvisional: local.titleProvisional } : {}),
      }
    }
    for (const rec of Object.values(before)) {
      if (rec.phase !== 'live') mergedConvs[rec.id] = rec
      // A live record the server's rows don't know YET (its GET raced the
      // first send's POST /convs and lost): keep it — dropping it would
      // vanish the conversation (sidebar + open chat) until the next sync.
      else if (!serverIds.has(rec.sessionKey ?? '') && !seen.has(rec.id)) {
        mergedConvs[rec.id] = rec
      }
    }
    // Nothing selected yet (fresh boot, or the user just deleted the last conv)
    // and the server has history → land on the most recent so the chat isn't an
    // empty CTA despite a populated list. Self-limiting: once a conv is active
    // this never overrides the user's selection. A restored lastView convId
    // (app restart, passed by the boot chain) outranks recency.
    const sorted = sortConvs(Object.values(mergedConvs))
    // The boot chain's restored-conv preference survives ANY sync trigger:
    // xihe:status-driven connectServe (racing the chain's own call) omits
    // `prefer`, so it must be readable from store state — one-shot, cleared
    // on consumption.
    const pendingRestore = get().restorePref
    const prefer = pendingRestore ?? explicitPrefer
    if (pendingRestore) set({ restorePref: null })
    const pickActive =
      prevActive ??
      (prefer && prefer in mergedConvs
        ? prefer
        : sorted.length > 0
          ? sorted[0].id
          : null)
    // Workspace bindings are server truth now (sessions.workspace_id). When
    // the server has none but a legacy local binding exists under the conv's
    // tail id, migrate it ONCE onto the server key and push it up
    // (pre-key-migration rows had local ids).
    const oldWs = get().convWorkspace
    const wsUpserts: Array<[string, string]> = []
    for (const r of rows) {
      if (r.workspace_id) continue
      const tail = r.session_key.split(':').pop() ?? ''
      const legacy = oldWs[tail] ?? oldWs[`desktop-${tail}`]
      if (legacy) {
        mergedConvs[r.session_key].workspaceId = legacy
        wsUpserts.push([r.session_key, legacy])
      }
    }
    set((s) => ({
      convs: mergedConvs,
      activeConvId: pickActive,
      ...projectConvs({ convs: mergedConvs }),
    }))
    if (wsUpserts.length) {
      persistWs()
      for (const [key, wid] of wsUpserts) void setConvWorkspace(key, wid)
    }
    // A binding may reference a workspace this client has never seen (e.g.
    // the CLI registering its launch dir server-side) — without the registry
    // row the sidebar would park such conversations in 默认. Re-pull the
    // registry when any row references an unknown id.
    if (rows.some((r) => r.workspace_id
        && !get().workspaces.some((w) => w.id === r.workspace_id))) {
      void refreshWorkspaces()
    }
    syncInFlight = false
    if (syncQueued) {
      syncQueued = false
      setTimeout(() => void syncConversations(), 300)
    }
  }

  /** Fetch + map a conversation's transcript from serve into Message[]. Shared
   *  by lazy first-load (loadActiveHistory) and forced reload (refreshConversation). */
  async function fetchHistory(convId: string): Promise<Message[]> {
    const resp = await getHistory(convId)
    const msgs = resp?.messages ?? []
    const mapped: Message[] = msgs
      .filter((m) => m.role === 'user' || m.role === 'assistant')
      .map((m) => ({
        id: uid(),
        role: m.role as 'user' | 'assistant',
        content: m.content,
        ts: m.ts,
        // Fold output carries the serve row id as msg_id — one name for the
        // same concept everywhere (user rows: delete/resend target; assistant
        // rows: trace anchor).
        msgId: typeof m.msg_id === 'string' ? m.msg_id : undefined,
        turnId: m.role === 'assistant' && typeof m.turn_id === 'string' ? m.turn_id : undefined,
        timing: m.role === 'assistant' && m.timing && typeof m.timing.total_ms === 'number'
          ? { turnId: m.turn_id ?? '', totalMs: m.timing.total_ms,
              status: m.timing.status, attribution: {} }
          : undefined,
        toolsCount: typeof m.tools === 'number' ? m.tools : undefined,
        hasReasoning: m.has_reasoning === true,
        incomplete: m.incomplete === true,
        usage: m.usage,
        roundStart: m.round_start || undefined,
        resetReason: m.reset_reason,
        attachments: m.attachments?.length ? m.attachments : undefined,
      }))
    // A reset with no messages in its round yet: append a trailing divider
    // so the reset is visible immediately, not only on the next message.
    if (resp?.pending_reset != null) {
      mapped.push({
        id: `reset-pending-${convId}`,
        role: 'assistant',
        content: '',
        dividerOnly: true,
        resetReason: resp.pending_reset || undefined,
      })
    }
    return mapped
  }

  /** Replace a conv's transcript with freshly fetched history. Skips while a
   *  turn is streaming — a replace would wipe the in-flight bubble (its
   *  正在思考… hint plus any already-streamed text) and leave a blank gap
   *  until the next delta auto-recreates one. `force` bypasses the guard for
   *  a turn serve confirmed already settled (the attached{running:false}
   *  ack): the stale bubble must be replaced by the persisted final text.
   *  Returns the applied transcript, or null when skipped. */
  async function refetchConv(convId: string, force = false): Promise<Message[] | null> {
    // Guard by record state (批 3): ownTurn covers a locally-initiated turn
    // (its user row + bubble exist client-side; a stale snapshot would wipe
    // them), and materializing covers optimistic rows the server can't know
    // yet. A cross-endpoint turn's fallback bubble has NO user row before it
    // (ownTurn unset) — the refetch is what brings that row in, so it is not
    // guarded. `force` bypasses both: serve confirmed the turn settled.
    const guarded = () => {
      const r = get().convs[convId]
      if (!r) return false
      return r.ownTurn === true || r.phase === 'materializing'
    }
    if (!force && guarded()) return null
    const mapped = await fetchHistory(convId)
    if (!force && guarded()) return null
    mutateConv(convId, (r) =>
      r.messages === mapped ? r : { ...r, messages: mapped })
    return mapped
  }

  /** Lazy-load persisted history from serve for the active conversation
   *  (first open only — skips if already loaded). */
  async function loadActiveHistory() {
    if (!get().serveConnected) return
    const convId = get().activeConvId
    if (!convId || get().convs[convId]?.messages !== undefined) return
    const mapped = await fetchHistory(convId)
    // Post-await guard (批 3, by record state): the conv is still active; a
    // turn started mid-fetch (ownTurn / materializing) owns optimistic rows
    // the stale snapshot must not wipe; a bubble orphaned by a dead socket
    // (stream closed) must not block history loading forever.
    if (convId !== get().activeConvId) return
    const r = get().convs[convId]
    if (!r) return
    if ((r.ownTurn === true || r.phase === 'materializing')
        && get().serveConnected && stream?.isOpen()) return
    if (r.messages !== undefined) return // raced a load/refetch that landed first
    mutateConv(convId, (rec) => ({ ...rec, messages: mapped }))
  }

  /** Mirror workspaces + bindings to ~/.xihe-desktop/workspaces.json. Called
   *  after every mutation; fire-and-forget — state is the UI's source of truth,
   *  the file is the persisted copy. */
  function persistWs(): void {
    void saveWindowStore({ windows: [windowRecordOf(get())] })
  }

  /** Shared rollback for 重新发送/编辑重发/重新生成: pull a fresh transcript,
   *  truncate the conversation at the user bubble addressed by `index`, adopt
   *  the post-truncate truth, then send `text` (null = re-send the row's own
   *  content). No-op while a turn is streaming or serve is unreachable. */
  async function rollbackAndSend(index: number, text: string | null,
                                 opts: { regenerate?: boolean } = {}) {
    const convId = get().activeConvId
    if (!convId || !get().serveConnected) {
      console.warn('[rollback] skipped: no active conv or serve disconnected')
      return
    }
    if ((get().convs[convId]?.messages ?? []).some((m) => m.role === 'assistant' && m.pending)) {
      console.warn('[rollback] skipped: a turn is still streaming')
      return
    }
    const mapped = await fetchHistory(convId)
    const target = mapped[index]
    if (!target || target.role !== 'user' || target.msgId == null) {
      console.warn('[rollback] skipped: no user row with a msg_id at index', index)
      return
    }
    const ok = await truncateConversation(convId, target.msgId)
    if (!ok) {
      console.warn('[rollback] truncate refused by serve (turn in progress?)')
      return
    }
    // Adopt the post-truncate truth (everything before the target), then
    // let the normal send path append + stream the fresh turn. `regenerate`
    // tells serve to inject a no-persist "answer independently" hint — the
    // industry regenerate semantics: the model must not anchor on its own
    // earlier answer to the same prompt.
    mutateConv(convId, (r) => ({ ...r, messages: mapped.slice(0, index) }))
    // 重发保留原消息的附件（serve 重新注入路径提示，模型上下文不丢）。
    get().sendMessage(text ?? target.content, undefined, opts.regenerate, target.attachments)
  }

  /** The ONE write primitive for conversation meta. Applies fn to the record
   *  (null return = delete), rewrites convs, refreshes every derived
   *  projection (incl. sessions) in the SAME set, and triggers persistWs. A
   *  no-op write (record absent or fn returns the same object) does not set. */
  function mutateConv(
    id: string,
    fn: (r: ConvRecord) => ConvRecord | null,
  ): void {
    const prev = get().convs[id]
    if (!prev) return
    const next = fn(prev)
    set((s) => {
      const convs = { ...s.convs }
      if (next === null) delete convs[id]
      else {
        if (next === prev) return {}
        convs[id] = next
      }
      return { convs, ...projectConvs({ convs }) }
    })
    persistWs()
  }

  /** Message-list write primitive (批 3): patch record.messages through
   *  mutateConv. fn gets the current list ([] when not yet loaded — unless
   *  onlyIfLoaded) and returns the next list, or null for no change. An
   *  undefined record / absent record is a no-op: events route only to convs
   *  the sidebar knows. */
  function mutateMessages(
    convId: string,
    fn: (list: Message[]) => Message[] | null,
    opts: { onlyIfLoaded?: boolean } = {},
  ): void {
    mutateConv(convId, (r) => {
      const prev = r.messages
      if (prev === undefined && opts.onlyIfLoaded) return r
      const next = fn(prev ?? [])
      if (next === null || next === prev) return r
      return { ...r, messages: next }
    })
  }

  /** The ONE re-key point: a shell's server conversation arrived — move the
   *  whole record (messages included) under its server session_key, flip
   *  phase to live, and pull activeConvId along only if the user is still on
   *  the shell. Returns false when the shell no longer exists (e.g. deleted
   *  mid-POST — the create is then dropped locally; serve-side the row is
   *  empty and harmless). */
  function materializeConv(shellId: string, created: {
    session_key: string
    title?: string | null
    updated_at?: string | null
  }): boolean {
    const shell = get().convs[shellId]
    if (!shell || shell.phase === 'live') return false
    const newId = created.session_key
    const record: ConvRecord = {
      ...shell,
      id: newId,
      phase: 'live',
      sessionKey: newId,
      createInFlight: undefined,
      // Server row beats nothing: a renamed shell kept its title; otherwise
      // the server title (if any) lands; the initial '新对话' stays otherwise
      // until title_updated / sync.
      title: shell.title !== '新对话' ? shell.title : (created.title ?? shell.title),
      ...(created.updated_at ? { activityAt: created.updated_at } : {}),
    }
    set((s) => {
      const convs = { ...s.convs }
      delete convs[shellId]
      convs[newId] = record
      return {
        convs,
        activeConvId: s.activeConvId === shellId ? newId : s.activeConvId,
        ...projectConvs({ convs }),
      }
    })
    persistWs()
    return true
  }

  return {
    conversations: [],
    convs: {},
    activeConvId: null,
    restorePref: null,
    serveModel: null,
    sessions: {}, // projection of convs (empty until the first record write)
    serveConnected: false,
    serveVersion: null,
    // null until the first xihe:status push/pull lands (main starts the serve
    // child on app boot and reports back within ~1s).
    xiheStatus: null,
    // Empty until loadManageData() runs (ManagePanel mount / serve connect).
    mcpServers: [],
    skills: [],
    cronJobs: [],
    schedulerHealth: null,
    activeTab: 'chat',
    showBrowser: false,
    browserAutoMuted: false,
    showTerminal: false,
    agentTermTarget: null,
    showShell: false,
    shellCmdDraft: null,
    lightbox: null,
    convSessionKeys: {},
    // Empty until the boot chain's hydrate stage loads
    // ~/.xihe-desktop/workspaces.json (file IO is async, so the store can't
    // seed synchronously).
    workspaces: [],
    convWorkspace: {},
    activeWorkspaceId: null,
    // Empty until hydrateXiheConfig() reads ~/.xihe-agent/config.yaml on mount
    // (file IO is async). Keys present here are EFFECTIVE values (file value or
    // xihe's default); api_key only as api_key_set.
    xiheConfig: {},
    // 'dark' both as the persisted default and pre-hydrate stand-in, so the
    // first paint already matches the last session's likely look.
    theme: 'dark',
    layoutMode: 'chat',
    editorTabs: [],
    activeTabId: null,
    fsVersion: 0,

    hydrateTheme: async () => {
      const s = await desktop.settingsLoad()
      set({ theme: s.theme, layoutMode: s.layoutMode })
    },
    setTheme: async (t) => {
      set({ theme: t })
      await desktop.setTheme(t)
    },
    setLayoutMode: async (m) => {
      set({ layoutMode: m })
      await desktop.setLayoutMode(m)
    },

    openFileTab: (path) => {
      const id = 'file:' + path
      set((s) => {
        if (s.editorTabs.some((t) => t.id === id)) return { activeTabId: id }
        return {
          editorTabs: [...s.editorTabs, { id, kind: 'file', title: baseNameOf(path), path }],
          activeTabId: id,
        }
      })
    },

    openDiffTab: (diff) => {
      const id = 'diff:' + uid()
      set((s) => ({
        editorTabs: [...s.editorTabs, { id, kind: 'diff', title: diff.title, diff }],
        activeTabId: id,
      }))
    },

    closeTab: (id) => {
      set((s) => {
        const idx = s.editorTabs.findIndex((t) => t.id === id)
        if (idx < 0) return {}
        const tabs = s.editorTabs.filter((t) => t.id !== id)
        const activeTabId =
          s.activeTabId === id ? (tabs[Math.min(idx, tabs.length - 1)]?.id ?? null) : s.activeTabId
        return { editorTabs: tabs, activeTabId }
      })
    },

    setActiveTab: (id) => set({ activeTabId: id }),

    closeTabsUnder: (path) => {
      set((s) => {
        const keep = (t: EditorTab) =>
          !(t.kind === 'file' && t.path && (t.path === path || t.path.startsWith(path + '\\') || t.path.startsWith(path + '/')))
        const tabs = s.editorTabs.filter(keep)
        if (tabs.length === s.editorTabs.length) return {}
        return {
          editorTabs: tabs,
          activeTabId: tabs.some((t) => t.id === s.activeTabId) ? s.activeTabId : (tabs[tabs.length - 1]?.id ?? null),
        }
      })
    },

    closeAllTabs: () => set({ editorTabs: [], activeTabId: null }),

    renameTabPath: (oldPath, newPath) => {
      set((s) => {
        let changed = false
        const tabs = s.editorTabs.map((t) => {
          if (t.kind !== 'file' || !t.path) return t
          if (t.path === oldPath) {
            changed = true
            return { ...t, id: 'file:' + newPath, path: newPath, title: baseNameOf(newPath) }
          }
          if (t.path.startsWith(oldPath + '\\') || t.path.startsWith(oldPath + '/')) {
            changed = true
            const p = newPath + t.path.slice(oldPath.length)
            return { ...t, id: 'file:' + p, path: p, title: baseNameOf(p) }
          }
          return t
        })
        if (!changed) return {}
        return {
          editorTabs: tabs,
          activeTabId: s.activeTabId === 'file:' + oldPath ? 'file:' + newPath : s.activeTabId,
        }
      })
    },

    bumpFsVersion: () => set((s) => ({ fsVersion: s.fsVersion + 1 })),

    sendMessage: async (text: string, plan?: boolean, regenerate?: boolean, attachments?: { name: string; path: string; size?: number; desc?: string }[]) => {
      let convId = get().activeConvId
      if (!convId) return

      // Local shell (unsent 新对话): materialize the server conversation NOW
      // (first-send semantics, the CLI's anti-empty-row rule) via
      // materializeConv — the ONE re-key point. A failed materialize ABORTS
      // the send (the error bubble below shows why) — falling through would
      // send under the provisional id with no key: events can never match,
      // the stuck-thinking bug class. A second send click during the POST
      // waits on the same createInFlight promise instead of re-issuing the
      // POST (two server rows for one shell).
      const shell = get().convs[convId]
      if (shell && shell.phase !== 'live') {
        const shellId = convId
        let waiter: Promise<string | null> | null =
          get().convs[shellId]?.createInFlight ?? null
        if (waiter) {
          // Another send's POST materialized this shell while we waited.
          // The waiter resolves with the NEW key (the record re-keyed —
          // `convs[shellId]` no longer exists) or null (create failed /
          // shell deleted mid-POST): the awaiting sender either continues
          // under the live id or aborts; sending under the dead 'local-*'
          // id would vanish the message (stuck-thinking bug class).
          convId = await waiter.catch(() => null)
          if (!convId) return
        } else if (get().serveConnected) {
          const wid = get().convs[shellId]?.workspaceId
          // A shell the user RENAMED locally carries its title into the
          // create body (server-persisted; auto-title skips titled rows).
          const shellTitle = shell.title !== '新对话' ? shell.title : undefined
          const create = createConversation({
            ...(wid ? { workspace_id: wid } : {}),
            ...(shellTitle ? { title: shellTitle } : {}),
          })
          // The in-flight marker resolves with the MATERIALIZED key only
          // after the re-key has fully landed — a concurrent send waiting on
          // it must observe the live record, not the still-materializing one
          // (the POST's own resolution races the set() by one microtask).
          let resolveDone: (key: string | null) => void = () => undefined
          const voided: Promise<string | null> = new Promise((res) => { resolveDone = res })
          mutateConv(shellId, (r) =>
            r.phase === 'shell' ? { ...r, phase: 'materializing', createInFlight: voided } : r)
          const created = await create
          if (created) {
            const moved = materializeConv(shellId, created)
            // The shell vanished mid-POST (deleted): the server row is empty
            // and harmless; drop the send either way.
            resolveDone(moved ? created.session_key : null)
            if (!moved) return
            convId = created.session_key
          } else {
            // Create failed (serve up, request failed) → back to shell + abort.
            mutateConv(shellId, (r) => ({ ...r, phase: 'shell', createInFlight: undefined }))
            mutateMessages(shellId, (list) => [
              ...list,
              { id: uid(), role: 'user', content: text,
                ts: new Date().toISOString(),
                ...(attachments?.length ? { attachments } : {}) },
              { id: uid(), role: 'assistant',
                content: '⚠️ 创建会话失败（serve 未响应），消息未发送。请重试。',
                ts: new Date().toISOString(), pending: false, error: true },
            ])
            resolveDone(null)
            return
          }
        }
      }

      const userMsg: Message = {
        id: uid(), role: 'user', content: text, ts: new Date().toISOString(),
        ...(attachments?.length ? { attachments } : {}),
      }
      const pending: Message = { id: uid(), role: 'assistant', content: '', pending: true, ts: new Date().toISOString() }
      // A fresh turn re-arms the browser panel's auto-open (an explicit close
      // only mutes within that turn). The terminal drawer stays muted — its
      // close means "stop popping this session" until a manual reopen.
      mutateMessages(convId, (list) => [...list, userMsg, pending])
      set({ browserAutoMuted: false })

      if (get().serveConnected && stream) {
        // The turn's cwd comes from the conversation's workspace binding
        // server-side (unbound turns resolve relative paths against
        // AGENT_HOME/default_workspace) — no cwd rides the frame.
        // Event routing is attach-driven (CQRS): subscribe this conv's event
        // stream BEFORE the send — turn events arrive on the stream socket,
        // the control socket only carries the command. Attach WITH last_seq:
        // a seq-less attach replays the whole event ring (settled turns
        // re-fanout; before the replay filter this re-processed them live).
        stream.attach(convId, convKeyOf(convId), get().convs[convId]?.lastSeq)
        setOwnTurn(convId, true)
        const sent = stream.sendTurn(convId, text, convKeyOf(convId),
          plan || undefined, regenerate || undefined,
          attachments?.length ? attachments : undefined)
        if (sent) {
          return
        }
        // sendTurn refused (stale closed socket — `stream` is only ever
        // replaced, never nulled, so it stays truthy) → fall through to the
        // error branch instead of spinning forever.
      }
      setOwnTurn(convId, false)
      // Not connected to serve — no mock fallback. Mark the pending bubble as
      // an error so the user sees the message didn't go through.
      mutateMessages(convId, (list) =>
        list.map((m) =>
          m.id === pending.id
            ? {
                ...m,
                content: '⚠️ xihe未连接，无法发送。请在「设置」页检查连接后重试。',
                pending: false,
                error: true,
              }
            : m
        ))
    },

    // Live-sent messages carry no serve row id, so both rollback paths re-pull
    // the transcript before addressing the target server-side (indexes match
    // 1:1: the local list is either built from this same reshape or mirrors it).
    resendMessage: (index) => rollbackAndSend(index, null),

    editAndResendMessage: async (index, newText) => {
      const t = newText.trim()
      if (!t) return
      await rollbackAndSend(index, t)
    },

    regenerateMessage: async (index) => {
      // Same rollback as 重新发送, addressed at the prompt row: truncate AT
      // the user message (deleting it together with the reply), then re-send
      // its content — flagged so serve injects the "answer independently"
      // hint (industry regenerate semantics: the model must not see its own
      // earlier answer to this prompt as something to defer to).
      // A turn folds into 1-2 assistant rows (process frame + final), so
      // index-1 may land on the process row — walk up to the nearest user row.
      const msgs = get().convs[get().activeConvId ?? '']?.messages ?? []
      let target = index - 1
      while (target >= 0 && msgs[target] && msgs[target].role !== 'user') target -= 1
      await rollbackAndSend(target, null, { regenerate: true })
    },

    deleteTurn: async (index) => {
      // Walk up from the addressed row to the turn's owning user row (folded
      // turns = 1-2 assistant rows; index may be on the process row).
      const convId = get().activeConvId
      if (!convId || !get().serveConnected) return
      const msgs = get().convs[convId]?.messages ?? []
      let target = index
      while (target >= 0 && msgs[target] && msgs[target].role !== 'user') target -= 1
      const row = target >= 0 ? msgs[target] : undefined
      if (!row || row.msgId == null) {
        console.warn('[deleteTurn] skipped: no user row with a msg_id above index', index)
        return
      }
      const ok = await deleteTurnApi(convId, row.msgId)
      if (!ok) {
        console.warn('[deleteTurn] refused by serve (turn in progress or gone)')
        return
      }
      // Adopt serve truth (fold history without the deleted turn; later
      // turns survive — the next user row starts the following turn).
      await refetchConv(convId, true)
    },

    interrupt: () => {
      const convId = get().activeConvId
      if (!convId) return
      if (!stream) return
      stream.interrupt(convId, convKeyOf(convId))
      // Optimistic: show "正在停止…" right away so the click feels responsive.
      // Authoritative state arrives with `complete` (interrupted badge if the
      // turn really stopped, normal finalize if it finished first).
      patchPending(convId, (m) => ({ ...m, stopping: true }))
    },

    steer: (text) => {
      const convId = get().activeConvId
      if (!convId) return
      if (!stream) return
      stream.steer(convId, text, convKeyOf(convId))
      // serve injects the steer into the running turn silently (no WS event
      // back), so echo it into the turn's trace so the user sees their redirect
      // landed — in arrival order relative to tools/thoughts.
      patchPending(convId, (m) => {
        const trace = m.trace ? m.trace.slice() : []
        trace.push({ kind: 'steer', text })
        return { ...m, trace }
      })
    },

    approve: (id, approved, always) => {
      const convId = get().activeConvId
      if (!convId) return
      if (!stream) return
      stream.approve(convId, id, approved, always, convKeyOf(convId))
      // Optimistic settle so the buttons react instantly; the server's
      // approval_resolved for our own click is a no-op (status already set).
      // id 是组 id（组按钮）时整组结算；是成员 id（行按钮）时只结算该行。
      patchPending(convId, (m) => ({
        ...m,
        pendingApprovals: settleApproval(m.pendingApprovals ?? [], id, approved),
      }))
    },

    answerClarify: (id, answer) => {
      const convId = get().activeConvId
      const text = answer.trim()
      if (!convId || !text) return
      if (!stream) return
      stream.answerClarify(convId, id, text, convKeyOf(convId))
      patchPending(convId, (m) => {
        const cl = m.pendingClarify
        if (!cl || cl.id !== id || cl.status !== 'pending') return m
        return { ...m, pendingClarify: { ...cl, status: 'answered', answer: text } }
      })
    },

    newConversation: () => {
      // Blank reuse guard: an active UNSNT shell (no messages yet — it never
      // reached the server) is reused instead of stacking local entries.
      const convId = get().activeConvId
      const cur = convId ? get().convs[convId] : undefined
      if (cur && cur.phase !== 'live' && (cur.messages ?? []).length === 0) return
      // Inherit the active conversation's workspace binding — a new chat
      // opened while working in a workspace keeps that context (cwd, @
      // mentions, relative paths), matching the workspace-view fast path.
      const activeWid = cur?.workspaceId
      void get().newConversationAsync(activeWid ? { workspaceId: activeWid } : undefined)
    },

    newConversationAsync: (opts?: { workspaceId?: string }) => {
      // LOCAL SHELL only — no POST /convs, no server row: a conversation is
      // real when it has interacted (same semantics as the CLI: first send
      // materializes it). Clicking 新对话 repeatedly then closing leaves no
      // 0-message rows behind. The first sendMessage creates the server
      // session (with the workspace binding) and swaps the local shell's id
      // for the server key — the "stuck 正在思考" bug class can't recur
      // because the shell never sends frames or subscribes events under
      // its provisional id.
      const convId = 'local-' + uid()
      set((s) => {
        const record: ConvRecord = {
          id: convId,
          phase: 'shell',
          title: '新对话',
          messages: [],
          // Seed the workspace binding on the record (sidebar grouping, file
          // tree, the input-bar chip read the projection; the first send
          // carries it into the create body).
          ...(opts?.workspaceId ? { workspaceId: opts.workspaceId } : {}),
        }
        const convs = { ...s.convs, [convId]: record }
        return {
          convs,
          activeConvId: convId,
          ...projectConvs({ convs }),
        }
      })
      persistWs()
      trimSessions()
      return Promise.resolve(convId)
    },

    selectConversation: (convId) => {
      set({ activeConvId: convId })
      void activateConversation(convId)
    },

    resetConversation: async (convId) => {
      // Connected: reset server-side — a fresh context round under the same
      // conv. The transcript spans rounds server-side, so reload it (the
      // pre-reset history stays visible); the title is conversation-scoped
      // and survives the round switch. Offline: nothing server-backed to keep.
      if (!get().serveConnected) {
        mutateConv(convId, (r) => ({ ...r, messages: [] }))
        return
      }
      const ok = await resetSession(convId)
      if (!ok) return
      await refetchConv(convId)
    },

    deleteConversation: async (convId) => {
      const wasActive = get().activeConvId === convId
      // If the live conv has a running turn, stop it first — otherwise the
      // turn keeps persisting and get_or_create_session would resurrect the
      // session we just deleted on its next write.
      if (wasActive) {
        const list = get().convs[convId]?.messages ?? []
        if (list.some((m) => m.role === 'assistant' && m.pending) && stream) {
          stream.interrupt(convId, convKeyOf(convId))
        }
      }
      const conv = get().convs[convId]
      // Connected AND already on the server (sent once / seen in /sessions)
      // → delete server-side, bail on real failure. An unsent "新对话" never
      // reached serve, so remove it locally without a round-trip — otherwise
      // DELETE returns deleted:false and the entry gets stuck undeletable.
      if (get().serveConnected && conv?.phase === 'live') {
        const ok = await deleteSession(convId)
        if (!ok) return
      }
      set((s) => {
        // Record deletion IS transcript deletion (messages live on the record);
        // projections follow from convs in the same set.
        const convs = { ...s.convs }
        delete convs[convId]
        const remaining = sortConvs(Object.values(convs))
        // Deleted the active one → fall back to the next conversation, or null
        // when that was the last one (the chat panel then shows its "start new
        // chat" empty state instead of forcing a phantom 新对话 back into
        // existence — the undeletable-conversation bug).
        const activeConvId =
          convId === s.activeConvId
            ? remaining.length > 0
              ? remaining[0].id
              : null
            : s.activeConvId
        return {
          convs, activeConvId,
          ...projectConvs({ convs }),
        }
      })
      // Deleted the active conversation → the fallback selection was never
      // opened this session; activate it like selectConversation does (load
      // + attach), else it renders blank AND misses live turns until
      // manually re-selected.
      if (wasActive) void activateConversation(get().activeConvId ?? '')
    },

    renameConversation: async (convId, title) => {
      const t = title.trim()
      if (!t) return
      const conv = get().convs[convId]
      // Connected AND already on the server → persist the rename there.
      // xihe's auto-title skips sessions that already have a title, so once this
      // lands the manual rename won't be overwritten. An unsent "新对话" has no
      // session yet → skip the POST (it 404s) and keep the name locally; its
      // first send creates the session and may auto-title over it (edge case).
      if (get().serveConnected && conv?.phase === 'live') {
        const ok = await setConversationTitle(convId, t)
        if (!ok) return
      }
      // User-named: the refined auto-title event must not clobber this.
      mutateConv(convId, (r) => ({ ...r, title: t, titleProvisional: false }))
    },

    regenerateTitle: async (convId) => {
      if (!get().serveConnected) return null
      const title = await regenerateConversationTitle(convId)
      if (title) {
        mutateConv(convId, (r) => ({ ...r, title, titleProvisional: false }))
      } else {
        // Silent null made the click a no-op with zero feedback (the 400
        // "no user message" case — e.g. a legacy empty session row).
        void desktop.notify('标题重新生成失败',
          '该会话还没有可用的对话内容，无法生成标题。')
      }
      return title
    },

    // Reload the active conversation from serve: re-pull its transcript (so the
  // chat reflects server truth, e.g. after an external edit) AND refresh the
  // conversation list (which is how serve-generated titles sync back). Skips
  // the message reload while a turn is streaming — it would drop the in-flight
  // assistant bubble whose deltas are still arriving.
  refreshConversation: async (convId) => {
    if (!get().serveConnected) return
    // Target the given conversation (per-conv refresh button) or fall back to
    // the active one (top refresh button).
    const target = convId ?? get().activeConvId
    if (!target) return
    // Open the target if it isn't already active. selectConversation leaves the
    // workspace view intact (it doesn't touch activeWorkspaceId), so refreshing
    // a conv from inside a workspace doesn't kick you out of it.
    if (target !== get().activeConvId) get().selectConversation(target)
    // Force-reload its transcript from serve (overrides the lazy-load cache);
    // refetchConv skips while a turn is streaming.
    await refetchConv(target)
    // Refresh the list too — this is how serve-generated titles sync back.
    await syncConversations()
  },

    setTab: (tab) => {
      set({ activeTab: tab })
      // Returning to the chat tab: catch up any deltas buffered while hidden
      // (they were parked, not timer-spun).
      if (tab === 'chat') {
        hiddenDeltaPause = false
        flushDeltas()
      }
    },

    // Opening (by click or auto) re-arms auto-open; closing mutes it for the
    // rest of the current turn so a running agent's later browser calls don't
    // fight the user's explicit close.
    setShowBrowser: (v) =>
      set(
        v
          ? { showBrowser: true, browserAutoMuted: false }
          : { showBrowser: false, browserAutoMuted: true }
      ),

    dismissBrowserPanel: () => set({ showBrowser: false }),

    // Terminal drawer: pure user toggle — nothing auto-opens it.
    setShowTerminal: (v) => set({ showTerminal: v }),
    clearAgentTermTarget: () => set({ agentTermTarget: null }),

    // Shell drawer: pure user toggle (no agent-driven auto-open).
    // openShellPanel with a cmd runs it in a new shell tab (Play entry point).
    setShowShell: (v) => set({ showShell: v }),
    openShellPanel: (cmd) =>
      set({ showShell: true, shellCmdDraft: cmd != null ? cmd : null }),
    clearShellCmdDraft: () => set({ shellCmdDraft: null }),

    openLightbox: (src, name) => set({ lightbox: { src, name } }),
    closeLightbox: () => set({ lightbox: null }),

    addWorkspace: (workdir, name) => {
      // Default name = last path segment (pure JS; the renderer can't use
      // node's `path`). User-supplied name wins if non-empty.
      const seg = workdir.split(/[\\/]/).filter(Boolean).pop()
      const ws: Workspace = {
        id: 'ws-' + uid(),
        name: name?.trim() || seg || workdir,
        workdir,
      }
      set((s) => ({ workspaces: [...s.workspaces, ws] }))
      wsRegistryVersion++
      persistWs()
      // Announce to serve — the server is the durable home (upsert by id;
      // cross-endpoint identity is the id, not the local file).
      if (get().serveConnected) void upsertWorkspace(ws)
    },

    removeWorkspace: (id) => {
      wsRegistryVersion++
      // Drop bindings to the removed workspace; bound conversations are NOT
      // deleted — they fall back to 通用 (the projection key vanishes →
      // chip/tree follow on their own).
      const bound = Object.values(get().convs)
        .filter((r) => r.workspaceId === id)
        .map((r) => r.id)
      for (const cid of bound) mutateConv(cid, (r) => ({ ...r, workspaceId: undefined }))
      set((s) => ({ workspaces: s.workspaces.filter((w) => w.id !== id) }))
      persistWs()
      // Mirror the removal on serve: delete the registry row and clear the
      // server-side bindings of its conversations (they fall back to 通用).
      if (get().serveConnected) {
        void deleteWorkspace(id)
        for (const cid of bound) {
          const key = get().convs[cid]?.sessionKey ?? cid
          void setConvWorkspace(key, null)
        }
      }
    },

    bindConversationWorkspace: (convId, workspaceId) => {
      const rec = get().convs[convId]
      if (!rec) return
      if (workspaceId && !get().workspaces.some((w) => w.id === workspaceId)) return
      // null = unbind back to 通用
      mutateConv(convId, (r) => ({ ...r, workspaceId: workspaceId ?? undefined }))
      // Server is the durable home of the binding — mirror the rebind.
      if (get().serveConnected) {
        const key = get().convs[convId]?.sessionKey ?? convId
        void setConvWorkspace(key, workspaceId)
      }
    },

    // Advanced path: always open a FRESH conversation bound to this workspace,
    // and land on the chat tab. Unlike newConversation it always binds — this
    // is the workspace fast path (also the "新对话" button inside workspace view).
    openConversationInWorkspace: async (workspaceId) => {
      if (!get().workspaces.some((w) => w.id === workspaceId)) return
      // Reuse the active conv if it's still a blank LOCAL shell (never sent —
      // no server row exists) already bound to this workspace — repeated
      // clicks in workspace view reuse it instead of stacking shells.
      const activeConvId = get().activeConvId
      const cur = activeConvId ? get().convs[activeConvId] : undefined
      if (
        cur &&
        cur.phase !== 'live' &&
        (cur.messages ?? []).length === 0 &&
        !cur.running &&
        cur.workspaceId === workspaceId
      ) {
        return
      }
      // The server is the sole key issuer — POST /convs first with the
      // workspace binding in the create body (server-side binding), then
      // mirror locally. (A locally-minted tail id would make send frames
      // keyless — serve rejects them, and events keyed by the full server
      // key can never match the local pending bubble: the "stuck 正在思考"
      // bug.)
      const convId = await get().newConversationAsync({ workspaceId })
      if (!convId) return
      mutateConv(convId, (r) => ({ ...r, workspaceId }))
      set({ activeTab: 'chat' })
      // Landing on chat from a hidden-tab state: flush parked deltas (the
      // bare set above bypasses setTab's flush).
      hiddenDeltaPause = false
      flushDeltas()
      persistWs()
    },

    // Enter a workspace: the sidebar becomes scoped to this workspace's
    // conversations (left = history), the active conv drives the chat (middle)
    // and its binding drives the tree (right). Select the most recent bound
    // conversation; if there is none yet, seed a fresh bound one so the middle
    // pane isn't empty.
    openWorkspace: (workspaceId) => {
      if (!get().workspaces.some((w) => w.id === workspaceId)) return
      const bound = Object.values(get().convs)
        .filter((r) => r.workspaceId === workspaceId)
        .sort((a, b) => convSortKey(b) - convSortKey(a))
      if (bound.length > 0) {
        set({
          activeWorkspaceId: workspaceId,
          activeTab: 'chat',
          activeConvId: bound[0].id,
        })
        // Landing on chat from a hidden-tab state: flush parked deltas
        // (the bare set above bypasses setTab's flush).
        hiddenDeltaPause = false
        flushDeltas()
        // activate (not bare loadActiveHistory): the picked conv must also
        // ATTACH its event stream, or turns started elsewhere never stream
        // here (view = subscribe).
        void activateConversation(bound[0].id)
      } else {
        // No history yet — seed a blank bound conversation.
        get().openConversationInWorkspace(workspaceId)
        set({ activeWorkspaceId: workspaceId })
        void loadActiveHistory()
      }
    },

    exitWorkspace: () => set({ activeWorkspaceId: null }),

    // Load ~/.xihe-desktop/workspaces.json into state. Called from the boot
    // chain (bootstrapSession) — never concurrently with connectServe (that
    // ordering is what used to need the restored-conv replay race patch).
    // Also restores this window's last view: the workspace the sidebar was
    // scoped to, and each workspace's file tabs (seeded as buckets; the swap
    // subscription mounts the right one). Returns the restored conv id for
    // the chain's pickActive preference.
    hydrateWorkspaceStore: async (): Promise<string | null> => {
      // Window layout from the desktop-local file; the workspace registry and
      // conversation bindings come from serve (syncConversations merges them).
      const data = await loadWindowStore()
      const win = data.windows.find((w) => w.id === WINDOW_ID) ?? data.windows[0]
      const restoredConvId = win?.convId ?? null
      const seeded: typeof tabBuckets = {}
      for (const [k, rec] of Object.entries(win?.tabsByWorkspace ?? {})) {
        const tabs: EditorTab[] = rec.tabs.map((p) => ({
          id: 'file:' + p,
          kind: 'file',
          title: baseNameOf(p),
          path: p,
        }))
        seeded[k] = {
          tabs,
          active:
            rec.active != null && tabs.some((t) => t.id === 'file:' + rec.active)
              ? 'file:' + rec.active
              : (tabs[tabs.length - 1]?.id ?? null),
        }
      }
      tabBuckets = seeded
      wsHydrated = true
      const wsId = win?.workspaceId ?? null
      // The workspace registry comes from serve (its durable home); the local
      // file no longer carries it. Offline (null) → empty until serve connects.
      // A restorable view id survives as restorePref does for convs: the boot
      // chain runs BEFORE connect, so the first pull usually sees an empty
      // registry — refreshWorkspaces re-evaluates it on arrival.
      restoredWorkspaceId = wsId
      const rows = await listWorkspaces() ?? []
      const workspaces: Workspace[] = rows.map((r) => ({
        id: r.id, name: r.name, workdir: r.workdir,
      }))
      const wsOk = wsId != null && workspaces.some((w) => w.id === wsId)
      set({
        workspaces,
        activeWorkspaceId: wsOk ? wsId : null,
      })
      restoredWorkspaceId = wsOk ? null : wsId
      // Remount the current key's bucket: the swap subscription mounted an
      // empty one at boot (buckets weren't seeded yet when the store started).
      const cur = tabBuckets[tabKeyOf(get())] ?? { tabs: [], active: null }
      useStore.setState({ editorTabs: cur.tabs, activeTabId: cur.active })
      return restoredConvId
    },

    /** Boot chain (App mount): hydrate the window file FIRST, then connect
     *  (sync carries the restored conv as pickActive preference), then
     *  activate the picked conv (load + attach — cross-endpoint turns stream
     *  immediately). Sequential on purpose: the old concurrent mount raced
     *  hydrate against connect's sync and needed a replay patch to recover. */
    bootstrapSession: async () => {
      const restored = await get().hydrateWorkspaceStore()
      // Stash the preference in store state: a xihe:status-driven
      // connectServe may run the first sync BEFORE the chain's own call —
      // a chain-parameter `prefer` would be lost; the store field survives
      // any trigger (consumed once by pickActive).
      if (restored) set({ restorePref: restored })
      // Gate on main's serve state: connecting while main is force-replacing
      // the serve (dev:restart / settings restart) would land on the OLD
      // process — its data renders, then the kill tears the connection down.
      // Only gate when main has SPOKEN (a non-starting status was pushed or
      // pulled): no status at all (tests, or a main older than this protocol)
      // means nobody is replacing anything — connect immediately.
      const st0 = get().xiheStatus?.state
      if (st0 && st0 !== 'running' && st0 !== 'not_found' && st0 !== 'errored') {
        await new Promise<void>((resolve) => {
          let settled = false
          const done = () => { if (!settled) { settled = true; off(); resolve() } }
          const off = useStore.subscribe((s) => {
            const st = s.xiheStatus?.state
            if (st === 'running' || st === 'not_found' || st === 'errored') done()
          })
          // Bounded: main's 12s forced-show/liveness guarantees a terminal
          // state; resolve regardless so hydrate-only boot still completes.
          setTimeout(done, 15_000)
        })
      }
      if (get().xiheStatus?.state !== 'not_found' && get().xiheStatus?.state !== 'errored') {
        await get().connectServe(restored)
      }
      const active = get().activeConvId
      if (active) await activateConversation(active)
    },

    hydrateXiheConfig: async () => {
      const xiheConfig = await desktop.xiheConfigLoad()
      set({ xiheConfig })
    },

    // Patch config.yaml then re-read effective values (no secret in state —
    // api_key returns only as api_key_set). Edits apply to the RUNNING serve
    // only after serveRestart() (serve reads config at boot).
    saveXiheConfig: async (patch) => {
      const ok = await desktop.xiheConfigSave(patch)
      if (ok) {
        const xiheConfig = await desktop.xiheConfigLoad()
        set({ xiheConfig })
      }
      return ok
    },

    loadManageData: async () => {
      // No-op when serve isn't up — the panel shows empty + the effect re-fires
      // once serveConnected flips true (App calls connectServe on mount).
      if (!get().serveConnected) return
      const [mcpServers, skills, cron] = await Promise.all([
        listMcp(),
        listSkills(),
        listCron(),
      ])
      set({
        mcpServers,
        skills,
        cronJobs: cron.jobs,
        schedulerHealth: cron.scheduler,
      })
    },

    loadTrace: async (convId, msgId) => {
      // No-op if the message is gone or already has a trace (re-expand guard).
      const list = get().convs[convId]?.messages ?? []
      const idx = list.findIndex((m) => m.msgId === msgId)
      if (idx < 0 || list[idx].trace) return
      const msg = list[idx]
      // Trace + timing load together on the same expand — the timing card
      // needs the turn's turn_id, which only history rows carry.
      const [trace, timing] = await Promise.all([
        getTrace(convId, msgId),
        msg.turnId && !msg.timing ? getConvTiming(convId, msg.turnId) : Promise.resolve(null),
      ])
      mutateMessages(convId, (cur) => {
        const i = cur.findIndex((m) => m.msgId === msgId)
        if (i < 0 || cur[i].trace) return null // raced / already loaded
        const next = cur.slice()
        next[i] = { ...next[i], trace: trace as TraceEvent[], timing: timing ?? next[i].timing }
        return next
      }, { onlyIfLoaded: true })
    },

    syncConversations: (prefer?: string | null) => syncConversations(prefer),

    applyXiheStatus: (s) => {
      set({ xiheStatus: s })
      if (s.state === 'running') {
        // main reports serve up → drive the (idempotent) streaming connect.
        // Skip when already connected (App-mount connectServe may have got there
        // first) to avoid opening a second WS.
        if (!get().serveConnected) void get().connectServe()
      } else {
        // starting | stopped | errored → not streaming. Drop serveConnected at
        // once (don't wait for the socket to notice) and arm deliberateClose so
        // any pending reconnect no-ops while main restarts; connectServe clears
        // it when `running` returns.
        if (get().serveConnected) set({ serveConnected: false })
        deliberateClose = true
      }
    },

    connectServe: async (prefer?: string | null) => {
      // Idempotent vs concurrent re-entry (xihe:status pull+push + App mount).
      if (connectInFlight || get().serveConnected) return get().serveConnected
      connectInFlight = true
      try {
        const health = await getHealth()
        if (!health) {
          set({ serveConnected: false })
          return false
        }
        deliberateClose = false
        set({
          serveConnected: true,
          serveVersion: health.version,
          serveModel: health.model,
        })
        void openStream()
        // The workspace registry was empty while serve was down (hydrate ran
        // pre-connect) — refill it now; workspaces live on serve.
        void refreshWorkspaces()
        // Sync the conversation list first (it may auto-select a conv when
        // none is active — the boot chain's restored id, if the record
        // survived), THEN load that conv's history — firing both concurrently
        // makes load bail on the pre-sync null activeConvId and leaves the
        // just-selected conv empty. Awaited: the boot chain reads activeConvId
        // right after connectServe resolves.
        await syncConversations(prefer).then(() => loadActiveHistory())
        return true
      } finally {
        connectInFlight = false
      }
    },
  }
})

/** Workspace-scoped editor tabs: when the active conversation's workspace
 *  binding changes, park the open tabs in the outgoing bucket and mount the
 *  incoming one — switching workspaces swaps the open files along with the
 *  tree. Registered BEFORE the persist writer so buckets are current when the
 *  record is built. */
let mountedTabKey: string | null = null
useStore.subscribe((s, prev) => {
  const key = tabKeyOf(s)
  if (key !== mountedTabKey) {
    const parked = mountedTabKey
    mountedTabKey = key
    // The set that moved the key didn't touch tabs — s.editorTabs are still
    // the outgoing set. Park them, then mount the incoming bucket.
    if (parked != null) tabBuckets[parked] = { tabs: s.editorTabs, active: s.activeTabId }
    const mount = tabBuckets[key] ?? { tabs: [], active: null }
    tabBuckets[key] = mount
    useStore.setState({ editorTabs: mount.tabs, activeTabId: mount.active })
    return
  }
  if (s.editorTabs !== prev.editorTabs || s.activeTabId !== prev.activeTabId) {
    tabBuckets[key] = { tabs: s.editorTabs, active: s.activeTabId }
  }
})

/** Persist this window's view state to workspaces.json, debounced: workspace
 *  view + open conversation + editor tabs (one `windows` record — a pure
 *  function of state, see windowRecordOf). Workspace/binding mutations persist
 *  immediately via persistWs; this subscription covers view/tab changes,
 *  which no action hook owns. Gated on hydration so boot-time defaults never
 *  clobber a file not yet read. */
let viewPersistTimer: ReturnType<typeof setTimeout> | null = null
useStore.subscribe((s, prev) => {
  if (!wsHydrated) return
  const conv = s.activeConvId
  const prevConv = prev.activeConvId
  if (
    conv === prevConv &&
    s.activeWorkspaceId === prev.activeWorkspaceId &&
    s.editorTabs === prev.editorTabs &&
    s.activeTabId === prev.activeTabId
  )
    return
  if (viewPersistTimer) clearTimeout(viewPersistTimer)
  viewPersistTimer = setTimeout(() => {
    const st = useStore.getState()
    void saveWindowStore({
      windows: [windowRecordOf(st)],
    })
  }, 400)
})

/** Mark any still-running tool entries when a turn ends — an interrupt can
 * leave a tool mid-flight with no matching tool_result (avoids stuck spinners).
 * `to` controls the final status: 'done' for a normal/errored end, 'interrupted'
 * when the user stopped the turn (so the tool reads as cancelled, not ✓).
 * Returns the same array reference if nothing changed. */
function sweepRunningTools(trace?: TraceEvent[], to: 'done' | 'interrupted' = 'done'): TraceEvent[] | undefined {
  if (!trace || !trace.length) return trace
  let changed = false
  const next = trace.map((t) => {
    if (t.kind === 'tool' && t.status === 'running') {
      changed = true
      return { ...t, status: to }
    }
    return t
  })
  return changed ? next : trace
}

/** A pending approval outliving its turn (complete/error with no
 *  approval_resolved — e.g. the socket dropped) reads as unanswered. */
function expireApprovals(list?: PendingApproval[]): PendingApproval[] {
  return (list ?? []).map((c) => (c.status === 'pending' ? { ...c, status: 'expired' } : c))
}

/** 落一份审批裁决。targetId 是组 id → 整组 pending 成员一起结算（组按钮 /
 *  文本 y/n/a 的组裁决）；是成员 id → 只结算该成员（桌面逐行覆盖）。
 *  全组结算后卡片翻终态：全批准=approved，否则 denied（混合时逐行徽章
 *  才是真相，顶徽章只表达"是否全部放行"）。 */
function settleApproval(
  list: PendingApproval[], targetId: string, approved: boolean,
): PendingApproval[] {
  let hit = false
  const next = list.map((c) => {
    const isGroup = c.id === targetId
    const rowHit = c.members?.some(
      (mem) => mem.id === targetId && mem.status === 'pending',
    )
    if (!isGroup && !rowHit) return c
    hit = true
    const members = (c.members ?? []).map((mem): ApprovalMember =>
      mem.status === 'pending' && (isGroup || mem.id === targetId)
        ? { ...mem, status: approved ? 'approved' : 'denied' }
        : mem)
    const allSettled = members.every((mem) => mem.status !== 'pending')
    return {
      ...c,
      members,
      status: allSettled && c.status === 'pending'
        ? (approved && members.every((mem) => mem.status === 'approved')
          ? 'approved' : 'denied')
        : c.status,
    }
  })
  return hit ? next : list
}

/** Same contract for a pending clarify. */
function expireClarify(cl?: PendingClarify): PendingClarify | undefined {
  if (!cl || cl.status !== 'pending') return cl
  return { ...cl, status: 'expired' }
}
