// Client for `xihe serve` (HTTP + WebSocket). The desktop owns no engine — it
// drives xihe over this neutral protocol. Server counterpart: gateway/serve/
// (one module per business: app/chat/admin/browser/terminal/knowledge).

/** Per-turn token usage carried on the `complete` event and historical
 *  assistant bubbles (`calls` = model invocations within the turn). */
export interface TurnUsage {
  prompt: number
  completion: number
  total: number
  calls?: number
}

export type ServeEventBase = { seq?: number }
export type ServeEvent =
  | { type: 'hello'; version: string; channel: 'stream' | 'control'; model?: string; capabilities?: string[] }
  | { type: 'attached'; session_key: string; running: boolean; missed?: boolean }
  /** 定时任务结果推送（DesktopChannel）：投递目标会话 + 文本（[定时任务: …] 前缀） */
  | { type: 'cron_result'; session_key: string; text: string }
  /** agent 主动媒体投递（send_image/send_file 落库后的推送） */
  | { type: 'assistant_push'; session_key: string; kind: 'image' | 'file'; path: string; caption: string }
  /** Cross-endpoint reset (bridge /reset, CLI, another window) — live round divider */
  | { type: 'session_reset'; session_key: string; origin?: string }
  | { type: 'turn_start'; turn_id: string; session_key: string; auto_reset?: string | null; activity_at?: string }
  | { type: 'text_delta'; turn_id: string; session_key: string; text: string; by?: string }
  | { type: 'thought_delta'; turn_id: string; session_key: string; text: string; by?: string }
  | { type: 'tool_call'; turn_id: string; session_key: string; name: string; args: string; by?: string; id?: number; tool_goal?: string }
  | { type: 'tool_result'; turn_id: string; session_key: string; name: string; result: string; elapsed: number; truncated?: boolean; by?: string; id?: number }
  /** 轮次耗时归因（agent turn_complete 触发，无 span 明细）——明细经
   *  getConvTiming 懒加载。 */
  | { type: 'turn_trace'; turn_id: string; session_key: string; total_ms: number; status?: string; attribution: Record<string, number> }
  /** 实时 span 批量帧：按 serve 的 flush 节奏合帧（一次 set 应用整批）；
   *  运行中行 duration_ms 缺省，前端按 started_at 本地跳秒。 */
  | { type: 'span_frames'; turn_id: string; session_key: string; frames: Array<{ phase: 'start' | 'end'; seq: number; parent_seq?: number | null; kind?: string; name?: string | null; started_at?: number; duration_ms?: number; by?: string; tool_goal?: string; attrs?: Record<string, unknown> }> }
  /** id=组 id（并发同规则聚组）；members 带全量成员（solo 恒 1 条）。
   *  成员加入时同组 id 整卡重推——消费端幂等 upsert。 */
  | { type: 'approval_request'; turn_id: string; session_key: string; id: string; name: string; summary: string; args?: string; members?: { id: string; name: string; summary: string; args?: string }[] }
  | { type: 'approval_resolved'; turn_id: string; session_key: string; id: string; group?: string; approved: boolean; reason: string }
  | { type: 'clarify_request'; turn_id: string; session_key: string; id: string; question: string; options: string[] }
  | { type: 'clarify_resolved'; turn_id: string; session_key: string; id: string; status: string; answer?: string | null }
  | { type: 'complete'; turn_id: string; session_key: string; text: string; reason?: string; session_id?: string; usage?: TurnUsage; activity_at?: string; user_msg_id?: string }
  | { type: 'error'; turn_id?: string; session_key?: string; message: string; activity_at?: string }
  /** Auto-title landed on the server (aux-LLM background thread, after the
   *  turn's terminal) — live sidebar updates without a /sessions pull.
   *  Two pushes per first turn: provisional (opening line) then refined;
   *  clients replace only provisional/untitled titles. */
  | { type: 'title_updated'; session_key: string; session_id?: string; title: string; provisional?: boolean }

export interface ServeHealth {
  ok: boolean
  version: string
  service: string
  model: string
  capabilities: string[]
}

// Default to the standard `xihe serve` port. Override with setServeBase()
// (e.g. from settings) if a different port/instance is used.
let baseUrl = 'http://127.0.0.1:7788'
let wsBase = 'ws://127.0.0.1:7788'
let streamUrl = wsBase + '/stream'
let controlUrl = wsBase + '/control'

export function setServeBase(url: string): void {
  const u = url.replace(/\/$/, '')
  baseUrl = u
  wsBase = u.replace(/^http/, 'ws')
  streamUrl = wsBase + '/stream'
  controlUrl = wsBase + '/control'
}

async function getJson<T>(path: string): Promise<T | null> {
  try {
    const r = await fetch(`${baseUrl}${path}`)
    if (!r.ok) return null
    return (await r.json()) as T
  } catch {
    return null // serve down / unreachable
  }
}

export function getHealth(): Promise<ServeHealth | null> {
  return getJson<ServeHealth>('/health')
}

/** Generic mutating request → boolean (ok flag). */
async function requestJson(
  path: string, method: string, body?: unknown
): Promise<boolean> {
  try {
    const r = await fetch(`${baseUrl}${path}`, {
      method,
      headers: { 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
    })
    if (!r.ok) return false
    return ((await r.json()) as { ok?: boolean }).ok === true
  } catch {
    return false
  }
}

/** POST /test-connection — server-side model-endpoint probe (serve POSTs a
 *  minimal chat completion to {base_url}/chat/completions with the stored
 *  key). The renderer never sees the key, so the test must run inside serve.
 *  Optional overrides carry *unsaved* form edits (base_url / api_key / model)
 *  so「测试连接」can probe what the user just typed; absent fields fall back
 *  to the saved config.yaml. */
export interface TestConnectionResult {
  ok: boolean
  status_code: number | null
  error: string | null
  note?: string | null
  model_configured?: string | null
}

export interface TestConnectionOverrides {
  base_url?: string
  api_key?: string
  model?: string
}

export function testConnection(overrides?: TestConnectionOverrides): Promise<TestConnectionResult | null> {
  return postJson<TestConnectionResult>('/test-connection', overrides)
}

export interface HistoryMessage {
  role: string
  content: string
  /** serve row id (messages.id, uuid) — one name for one concept across the
   *  stack (DB id → fold msg_id → API msg_id params → this field). User
   *  bubbles: delete/resend target; assistant bubbles: trace anchor. */
  msg_id?: string | null
  /** Assistant bubble: the turn's traceable id (turn_traces lookup key for
   *  the timing card's lazy load). */
  turn_id?: string
  /** Compact timing summary from the history payload (turn row only) — the
   *  card mounts on every recorded turn; spans/attribution lazy-load. */
  timing?: { total_ms: number; status?: string }
  /** Tool-call count folded into this assistant turn (>0 → desktop shows a
   *  "N 个工具" trace header before the trace is even loaded). */
  tools?: number
  /** True when the turn had persisted reasoning — desktop shows a 思考 badge
   *  and mounts the trace before the trace is lazy-loaded. */
  has_reasoning?: boolean
  /** True when the turn never closed with a final reply (interrupted mid-loop
   *  or the serve process died mid-turn) — desktop shows a 未完成 badge
   *  instead of rendering the folded tool calls as a finished reply. */
  incomplete?: boolean
  /** ISO timestamp from the serve DB row — rendered as HH:mm on the bubble. */
  ts?: string
  /** Token usage persisted on the turn's final assistant row (cost badge). */
  usage?: TurnUsage
  /** First folded message of a post-reset round — the client draws a reset
   *  divider before it. */
  round_start?: boolean
  /** Why the reset happened ('manual' | 'idle' | 'daily'); absent when the
   *  boundary predates reason persistence. */
  reset_reason?: string
  /** User-message attachment metadata (name/path/size, images also carry a
   *  vision `desc`) — the bubble renders content + attachment chips; the
   *  model-facing hint text never reaches the persisted content. */
  attachments?: { name: string; path: string; size?: number; desc?: string }[]
}

export interface HistoryResponse {
  messages: HistoryMessage[]
  /** Non-null when a reset happened but its round has no messages yet —
   *  the client draws a trailing divider ('' = reason unknown). */
  pending_reset?: string | null
}

export function getHistory(convId: string): Promise<HistoryResponse | null> {
  return getJson<HistoryResponse>(
    `/convs/${encodeURIComponent(convId)}/messages`
  )
}

/** One event in a lazily-loaded historical trace (shape matches the live
 *  TraceEvent variants, minus runtime-only fields like elapsed/ts). A turn's
 *  reasoning is reconstructed as 'thought' items interleaved with 'tool' items
 *  in the order they occurred. */
export type HistoryTraceEvent =
  | {
      kind: 'tool'
      name: string
      args: string
      status: 'done'
      /** Tool output (server-truncated to ~4000 chars) when the trace was
       *  enriched with results; absent for older traces served before result
       *  enrichment. */
      result?: string
      truncated?: boolean
      /** 模型声明的本次调用意图（meta.tool_goals 按 tool_call_id 配对）。 */
      tool_goal?: string
      /** 审批决议（危险操作审批门注入 result JSON，trace 端点提取）——
       *  历史回合里“这次调用被人工批准/拒绝过”的持久痕迹。 */
      approval?: { decision: string; summary: string; reason?: string; always?: boolean }
    }
  | { kind: 'thought'; text: string }

/** `GET /convs/{id}/trace/{msg_id}` — lazy-fetch a turn's tool calls by the
 *  anchor row id (uuid) attached to its assistant bubble. Called on trace
 *  expand. */
export function getTrace(convId: string, msgId: string): Promise<HistoryTraceEvent[]> {
  return getJson<{ trace: HistoryTraceEvent[] }>(
    `/convs/${encodeURIComponent(convId)}/trace/${encodeURIComponent(msgId)}`
  ).then((r) => r?.trace ?? [])
}

/** One row of a turn's flattened span list (turn_traces event rows —
 *  adjacency list: seq = DFS creation order, parentSeq → tree rebuild
 *  client-side). durationMs absent = the span was still running. Parallel
 *  tool siblings overlap in time (各自记 begin→end) — the waterfall renders
 *  that as-is; percentages come from `attribution` (wall-clock owned_ms,
 *  sums ≤100%), never from summing durations. */
export interface TimingSpan {
  seq: number
  parentSeq?: number | null
  name?: string | null
  kind: string
  /** epoch ms — wall-clock; running rows tick against it directly. */
  startedAt?: number
  durationMs?: number | null
  /** 模型声明的本次调用意图（history: JOIN messages.goal; live: span 帧）。 */
  tool_goal?: string
  /** Delegation label on streamed subagent rows (subagent-N / slug). */
  by?: string
  attrs?: Record<string, unknown>
}

/** One turn's timing record (GET /convs/{id}/timing/{turn_id}). */
export interface TurnTiming {
  turnId: string
  totalMs: number
  status?: string
  attribution: Record<string, number>
  counts?: Record<string, number>
  topTools?: { name: string; durationMs: number; approvalMs?: number }[]
  spans?: TimingSpan[]
  /** Turn-start epoch (turn row) — waterfall x-axis anchor; absent on live
   *  timing (which uses min(spans.startedAt) until settled). */
  turnStartedAt?: number
}

export interface SpanTreeNode extends TimingSpan { children: SpanTreeNode[] }

/** Rebuild the span tree from the flat adjacency-list rows (seq/parentSeq). */
export function buildSpanTree(rows: TimingSpan[]): SpanTreeNode[] {
  const nodes: SpanTreeNode[] = rows.map((r) => ({ ...r, children: [] }))
  const bySeq = new Map(nodes.map((n) => [n.seq, n]))
  const roots: SpanTreeNode[] = []
  for (const n of nodes) {
    const p = n.parentSeq != null ? bySeq.get(n.parentSeq) : undefined
    if (p) p.children.push(n)
    else roots.push(n)
  }
  return roots
}

/** Serve-side timing record — snake_case as the API ships it; mapped to the
 *  camelCase UI shape below (same boundary conversion as fetchHistory). */
interface RawTimingSpan {
  seq: number
  parent_seq?: number | null
  name?: string | null
  kind: string
  tool_goal?: string
  started_at?: number
  duration_ms?: number | null
  attrs?: Record<string, unknown>
}

interface RawTiming {
  turn_id: string
  total_ms?: number
  status?: string
  turn_started_at?: number
  attribution?: Record<string, number>
  counts?: Record<string, number>
  spans?: RawTimingSpan[]
}

function mapSpan(s: RawTimingSpan): TimingSpan {
  return {
    seq: s.seq,
    parentSeq: s.parent_seq,
    name: s.name,
    kind: s.kind,
    tool_goal: s.tool_goal,
    startedAt: s.started_at,
    durationMs: s.duration_ms,
    by: (s.attrs as { by?: string } | undefined)?.by,
    attrs: s.attrs,
  }
}

/** `GET /convs/{id}/timing/{turn_id}` — one turn's timing span tree, lazy
 *  fetched when the timing card expands (live turns already hold the compact
 *  attribution from the turn_trace event; history turns fetch everything). */
export function getConvTiming(convId: string, turnId: string): Promise<TurnTiming | null> {
  return getJson<{ session_key: string; timing: RawTiming | null }>(
    `/convs/${encodeURIComponent(convId)}/timing/${encodeURIComponent(turnId)}`
  ).then((r) => {
    const t = r?.timing
    if (!t) return null
    return {
      turnId: t.turn_id,
      totalMs: t.total_ms ?? 0,
      status: t.status,
      turnStartedAt: t.turn_started_at,
      attribution: t.attribution ?? {},
      counts: t.counts ?? {},
      spans: (t.spans ?? []).map(mapSpan),
    }
  })
}

/** `GET /toolresult?path=` — full content of a tool result spilled to the
 *  server's side-store (the trace/WS payload only carries the first ~15k
 *  chars). The path comes from the truncated text itself
 *  ("Full output saved to: <path>"). Returns null when serve rejects the
 *  read (path escaped the side-store dir / file gone). */
export function getFullToolResult(path: string): Promise<string | null> {
  return getJson<{ ok: boolean; content?: string }>(
    `/toolresult?path=${encodeURIComponent(path)}`
  ).then((r) => (r?.ok && typeof r.content === 'string' ? r.content : null))
}

/** `GET /toolargs?id=` — full args of a LIVE tool call (the tool_call event
 *  carries the first 500 chars + this id). Null = unknown/evicted (ring is
 *  bounded; history turns carry full args via the trace endpoint). */
export function getToolArgs(id: number): Promise<string | null> {
  return getJson<{ ok: boolean; args?: string }>(`/toolargs?id=${id}`).then(
    (r) => (r?.ok && typeof r.args === 'string' ? r.args : null)
  )
}

/** 聊天附件（`POST /convs/{id}/upload`，multipart）：落 serve 的
 *  AGENT_HOME/uploads/<conv>/，返回服务器端绝对路径 + 原始文件名，
 *  随 send 帧的 attachments 字段回传。null = 上传失败（网络/超限）。
 * 内容经 preload 的 fs:readAttachment（读小文件的受限桥）拿 ArrayBuffer。 */
export interface UploadedAttachment {
  path: string
  name: string
  size: number
}

export async function uploadAttachment(
  convId: string,
  filePath: string
): Promise<UploadedAttachment | null> {
  try {
    const buf = await window.desktop.readAttachment(filePath)
    if (!buf) return null
    const blob = new Blob([buf])
    const name = filePath.split(/[\\/]/).pop() || 'attachment'
    return uploadFile(convId, new File([blob], name))
  } catch {
    return null
  }
}

/** Paste-path upload: the clipboard already handed us the bytes as a File
 *  (screenshot / copied file) — no preload disk bridge needed. */
export async function uploadFile(
  convId: string,
  file: File
): Promise<UploadedAttachment | null> {
  try {
    const form = new FormData()
    form.append('file', file, file.name || 'attachment')
    const r = await fetch(`${baseUrl}/convs/${encodeURIComponent(convId)}/upload`, {
      method: 'POST',
      body: form,
    })
    if (!r.ok) return null
    const data = (await r.json()) as UploadedAttachment
    return data.path ? data : null
  } catch {
    return null
  }
}

/** One conversation row from `GET /sessions` (recent-first, every endpoint).
 *  `workspace_id` is the server-side workspace binding (null = unbound). */
export interface SessionRow {
  session_key: string
  title: string | null
  updated_at: string | null
  msg_count: number
  workspace_id?: string | null
  running?: boolean
}

/** One workspace row from `GET /workspaces` (the server is the durable home;
 *  ids are client-issued, upserted on announce). */
export interface WorkspaceRow {
  id: string
  name: string
  workdir: string
  created_at?: string | null
  updated_at?: string | null
}

/** null = request failed (serve down / non-200) — DISTINCT from a
 *  successful empty registry: consumers must not treat a failure as "no
 *  workspaces" (clobbering local state) nor an empty registry as a
 *  failure (refusing to propagate deletions). */
export function listWorkspaces(): Promise<WorkspaceRow[] | null> {
  return getJson<{ workspaces: WorkspaceRow[] }>('/workspaces')
    .then((r) => r?.workspaces ?? [])
}

export function upsertWorkspace(
  body: { id: string; name: string; workdir: string }
): Promise<boolean> {
  return requestJson(`/workspaces/${encodeURIComponent(body.id)}`, 'PUT', body)
}

export function deleteWorkspace(id: string): Promise<boolean> {
  return requestJson(`/workspaces/${encodeURIComponent(id)}`, 'DELETE')
}

/** Re-bind (or unbind: null) a conversation's workspace — server truth. */
export function setConvWorkspace(
  convKey: string,
  workspaceId: string | null
): Promise<boolean> {
  return requestJson(
    `/convs/${encodeURIComponent(convKey)}/workspace`, 'POST',
    { workspace_id: workspaceId })
}

/** POST /convs — the ONE conversation-creation entry. The server is the
 *  sole issuer of session_keys; clients never construct keys. Optional
 *  title/workspace_id ride the body (the workspace binding is the only
 *  way to give a conversation a cwd). */
export interface CreatedConversation {
  session_key: string
  title: string | null
  session_id: string
  /** Server-clock timestamp (server format — local time, no Z): the sidebar
   *  sorts conversations by string compare on it, so the client must reuse
   *  the server's value/format, never mint a UTC ISO string. */
  updated_at?: string | null
}

export function createConversation(body?: { title?: string; workspace_id?: string }): Promise<CreatedConversation | null> {
  return postJson<CreatedConversation>('/convs', body)
}

export function listSessions(): Promise<SessionRow[]> {
  return getJson<{ sessions: SessionRow[] }>('/sessions').then((r) => r?.sessions ?? [])
}

// Read-only listings for the "管理" panel (GET /mcp /skills /cron). envelope
// keys + field names must match gateway/serve/admin.py exactly or getJson silently
// returns null → [].

/** One configured MCP server. `tools` is the count it registered; `connected`
 *  is false for configured-but-not-yet-connected servers. */
export interface McpServer {
  name: string
  transport: 'http' | 'stdio'
  tools: number
  connected: boolean
}

export function listMcp(): Promise<McpServer[]> {
  return getJson<{ servers: McpServer[] }>('/mcp').then((r) => r?.servers ?? [])
}

/** One discovered skill (bundled or user). `source` marks user-created (editable)
 *  vs bundled (read-only); the raw filesystem path is not exposed. */
export interface SkillInfo {
  name: string
  description: string
  category: string | null
  source: 'user' | 'bundled'
}

export function listSkills(): Promise<SkillInfo[]> {
  return getJson<{ skills: SkillInfo[] }>('/skills').then((r) => r?.skills ?? [])
}

/** One scheduled cron job (curated summary — full prompts/scripts are not sent). */
export interface CronJobInfo {
  job_id: string
  name: string
  schedule: string
  repeat: string
  enabled: boolean
  state?: string
  next_run_at: string | null
  last_run_at: string | null
  last_status: string | null
  last_error?: string | null
  deliver?: string
  origin?: { platform: string; chat_id: string } | null
  prompt?: string
  script?: string | null
  no_agent?: boolean
}

/** Scheduler liveness. */
export interface SchedulerHealth {
  running: boolean
  alive: boolean
  last_tick_ago: number | null
  agent_set: boolean
  adapter_set: boolean
}

export function listCron(): Promise<{ jobs: CronJobInfo[]; scheduler: SchedulerHealth | null }> {
  return getJson<{ jobs: CronJobInfo[]; scheduler: SchedulerHealth }>('/cron').then((r) =>
    r ? { jobs: r.jobs ?? [], scheduler: r.scheduler ?? null } : { jobs: [], scheduler: null }
  )
}

/** One persisted cron run (output/<job_id>/<timestamp>.md, newest first). */
export interface CronRunInfo {
  run_at: string
  content: string
}

export function listCronRuns(jobId: string, limit = 10): Promise<CronRunInfo[]> {
  return getJson<{ runs: CronRunInfo[] }>(`/cron/${encodeURIComponent(jobId)}/runs?limit=${limit}`).then(
    (r) => r?.runs ?? []
  )
}

export function deleteCron(jobId: string): Promise<{ ok: boolean; error?: string }> {
  return fetch(`${baseUrl}/cron/${encodeURIComponent(jobId)}`, { method: 'DELETE' })
    .then((r) => r.json())
}

export function cronAction(
  jobId: string,
  action: 'run' | 'pause' | 'resume'
): Promise<{ ok: boolean; error?: string }> {
  return fetch(`${baseUrl}/cron/${encodeURIComponent(jobId)}/${action}`, { method: 'POST' })
    .then((r) => r.json())
}

/** One specialist-agent spec — verbatim from its `<agent_home>/agents/<slug>.yaml`
 *  minus api_key (never echoed; only api_key_set crosses the wire). Fields may
 *  be absent; xihe applies its own defaults at load time. Empty model/base_url/
 *  api_key/max_iterations mean "inherit the main config". */
export interface SpecialistSpec {
  name?: string
  description?: string
  persona?: string
  toolsets?: string[]
  skills?: string[]
  model?: string
  base_url?: string
  api_key?: string
  max_iterations?: number
  project_context?: boolean
  enabled?: boolean
}

/** One row of GET /specialists — the raw spec plus the write-only-key flag.
 * `bundled`: the winning spec comes from src/agents (产品内置专家，不受
 * specialists.enabled 影响)；编辑会生成用户覆盖副本，删除副本即恢复内置。 */
export interface SpecialistEntry {
  slug: string
  spec: SpecialistSpec
  api_key_set: boolean
  bundled: boolean
}

/** One configured MCP server (for the specialist editor's per-server chips:
 *  selecting a server writes `mcp-<name>` into the spec's toolsets). */
export interface SpecialistMcpServer {
  name: string
  tools: number
  connected: boolean
}

/** One toolset catalog entry — `label` is the Chinese display name, `tools`
 *  the resolved tool count (0 for auto-populated groups with nothing
 *  registered yet). */
export interface SpecialistToolset {
  name: string
  label: string
  description: string
  tools: number
}

/** GET /specialists — every agents/*.yaml plus the toolset catalog (valid
 *  toolset names for the editor's chips), the MCP server list, and the
 *  dispatch tools the CURRENT process registered (synced live — every write
 *  and list read reconciles the registry with the yaml state). */
export interface SpecialistsInfo {
  specialists: SpecialistEntry[]
  /** config.yaml specialists.enabled — false = dispatch off, user
   *  run_*_agent not registered no matter how many files exist (distinct
   *  from 未注册, which means validation/collision dropped the entry). */
  specialists_enabled: boolean
  toolsets: SpecialistToolset[]
  mcp_servers: SpecialistMcpServer[]
  registered: string[]
}

export function listSpecialists(): Promise<SpecialistsInfo | null> {
  return getJson<SpecialistsInfo>('/specialists')
}

/** PUT /specialists/{slug} — write one specialist file (create or replace).
 *  api_key absent = keep the file's existing key; empty string = clear it. */
export function putSpecialist(
  slug: string,
  spec: SpecialistSpec
): Promise<{ ok: boolean; slug: string; warnings?: string[] } | null> {
  return fetch(`${baseUrl}/specialists/${encodeURIComponent(slug)}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ spec }),
  })
    .then((r) => (r.ok ? r.json() : null))
    .catch(() => null)
}

/** DELETE /specialists/{slug} — remove one specialist file. */
export function deleteSpecialist(slug: string): Promise<boolean> {
  return fetch(`${baseUrl}/specialists/${encodeURIComponent(slug)}`, { method: 'DELETE' })
    .then((r) => r.ok)
    .catch(() => false)
}

async function postJson<T>(path: string, body?: unknown): Promise<T | null> {
  try {
    const r = await fetch(`${baseUrl}${path}`, {
      method: 'POST',
      ...(body !== undefined && {
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      }),
    })
    if (!r.ok) return null
    return (await r.json()) as T
  } catch {
    return null // serve down / unreachable
  }
}

// ---- capability store (GET /store + POST /store/*). Envelope keys must
// match gateway/serve/admin.py exactly or getJson silently returns null.

/** One credential field an MCP catalog item needs at install time. */
export interface StoreConfigField {
  key: string
  label: string
  type?: string
  required?: boolean
}

/** One store catalog item joined with install state (GET /store). Secrets
 * never cross the wire — only which config keys are filled (`secrets_set`). */
export interface StoreItem {
  id: string
  type: 'skill' | 'mcp'
  title: string
  description?: string
  version?: string
  source_name?: string
  installed: boolean
  installed_version?: string | null
  upgradable?: boolean
  orphan?: boolean
  /** Read-only row for a manually-configured resource (config.yaml /
   *  skills dir) — no install/update/uninstall semantics. */
  manual?: boolean
  /** Catalog skill that's on disk outside the store ledger (hand-placed copy)
   *  — shows as installed, with a provenance badge. */
  hand_installed?: boolean
  unsupported?: string
  config_schema?: StoreConfigField[]
  secrets_set?: Record<string, boolean>
  /** Agent keys the item is mounted to ('main' or a specialist slug). */
  mounted?: string[]
}

export interface StoreSource {
  name: string
  ok: boolean
  error: string | null
}

export interface StoreView {
  items: StoreItem[]
  sources: StoreSource[]
}

/** GET /store — aggregated catalog + install state. */
export function listStore(): Promise<StoreView | null> {
  return getJson<StoreView>('/store')
}

/** POST /store/refresh — force re-fetch of every catalog source. */
export function refreshStore(): Promise<StoreView | null> {
  return postJson<StoreView>('/store/refresh')
}

/** POST /store/install — `config` carries MCP credential values; they are
 * only sent, never read back (the response carries no secret material). */
export function installStoreItem(
  type: 'skill' | 'mcp',
  id: string,
  config?: Record<string, string>
): Promise<{ ok: boolean; error?: string; mounted_hint?: string } | null> {
  return postStoreJson('/store/install', { type, id, config: config ?? {} })
}

export function uninstallStoreItem(
  type: 'skill' | 'mcp',
  id: string
): Promise<{ ok: boolean; error?: string } | null> {
  return postStoreJson('/store/uninstall', { type, id })
}

/** POST /store/mount — replace-semantics: `targets` is the full new mount
 * list ('main' = needs a serve restart; specialist slugs apply hot). */
export function mountStoreItem(
  type: 'skill' | 'mcp',
  id: string,
  targets: string[]
): Promise<
  | {
      ok: boolean
      error?: string
      mounted?: string[]
      effect?: Record<string, 'restart' | 'hot'>
    }
  | null
> {
  return postStoreJson('/store/mount', { type, id, targets })
}

async function postStoreJson<T>(path: string, body: unknown): Promise<T | null> {
  try {
    const r = await fetch(`${baseUrl}${path}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    })
    // Error bodies ({ok:false,error}) arrive with 4xx status but still parse.
    return (await r.json()) as T
  } catch {
    return null // serve down / unreachable
  }
}

/** `POST /convs/{id}/reset` starts a fresh session round (same conversation). */
export function resetSession(convId: string): Promise<boolean> {
  return postJson<{ reset: boolean }>(
    `/convs/${encodeURIComponent(convId)}/reset?origin=desktop`
  ).then((r) => !!r?.reset)
}

// ---- memory + KBS (GET/PUT/DELETE /memory, GET /kbs, GET /kbs/page). Served
// by gateway/serve/knowledge.py — envelope keys must match exactly.

/** One long-term memory entry. Keys are a flat namespace; specialists
 *  conventionally prefix theirs `agent:<slug>:` (the browser groups on it). */
export interface MemoryEntry {
  key: string
  value: string
}

/** GET /memory — flat entries sorted by key (the memories table; no
 *  corrupt-store protocol — rows can't fail to parse). */
export interface MemoryView {
  items: MemoryEntry[]
  count: number
}

export function listMemory(): Promise<MemoryView | null> {
  return getJson<MemoryView>('/memory')
}

/** PUT/DELETE /memory result — `error` carries the serve-side message on
 *  4xx (injection scan, rename race). */
export interface MemoryWriteResult {
  ok: boolean
  key?: string
  renamed_from?: string
  deleted?: boolean
  error?: string
}

/** PUT /memory — upsert one entry; `previousKey` renames in the same write. */
export function putMemory(
  key: string,
  value: string,
  previousKey?: string
): Promise<MemoryWriteResult | null> {
  return sendJsonExpectError<MemoryWriteResult>('/memory', 'PUT', {
    key,
    value,
    previous_key: previousKey,
  })
}

/** DELETE /memory?key= — idempotent (`deleted` false when already gone). */
export function deleteMemory(key: string): Promise<MemoryWriteResult | null> {
  return sendJsonExpectError<MemoryWriteResult>(
    `/memory?key=${encodeURIComponent(key)}`,
    'DELETE'
  )
}

async function sendJsonExpectError<T>(
  path: string,
  method: string,
  body?: unknown
): Promise<T | null> {
  try {
    const r = await fetch(`${baseUrl}${path}`, {
      method,
      ...(body !== undefined && {
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      }),
    })
    // Error bodies ({ok:false,error}) arrive with 4xx status but still parse.
    return (await r.json()) as T
  } catch {
    return null // serve down / unreachable
  }
}

/** One wiki page (entity/insight/concept) from GET /kbs — stem-scanned with
 *  index enrichment; `rel` is the root-relative posix path (may be Chinese). */
export interface KbsPageInfo {
  rel: string
  stem: string
  type: 'entity' | 'insight' | 'concept'
  domain: string | null
  title: string
  summary: string
  bytes: number
  mtime: string
}

/** Core wiki files (active/recent/index/log) and domain hubs. */
export interface KbsWikiFile {
  rel: string
  title: string
  kind: 'core' | 'hub'
}

/** One staging candidate (meta/candidates/*.md). */
export interface KbsCandidate {
  rel: string
  title: string
  status: 'open' | 'promoted' | 'merged' | 'dropped' | 'unknown'
  updated?: string | null
  domains?: string[]
  related_topic?: string
  next_action?: string
  why_it_matters?: string
  resolved_at?: string
  resolution_target?: string
}

export interface KbsDomain {
  slug: string
  aliases: string[]
}

/** Digest mirroring the kbs_status tool: lint health, active workstreams. */
export interface KbsStatusDigest {
  root?: string
  initialized?: boolean
  lint_status?: Record<string, unknown> & {
    lint_count?: number
    total_pages?: number
    last_lint?: string
  }
  last_lint_age_hours?: number | null
  lint_stale?: boolean
  active_workstreams?: string[] | null
  recent_update_rows?: number | null
  hints?: string[]
  message?: string
}

/** GET /kbs — one aggregate for the whole browser view. `enabled` false =
 *  config kbs.enabled off; `initialized` false = root missing. */
export interface KbsView {
  enabled: boolean
  initialized: boolean
  root: string
  status: KbsStatusDigest
  domains: KbsDomain[]
  pages: KbsPageInfo[]
  wiki: KbsWikiFile[]
  candidates: KbsCandidate[]
}

export function listKbs(): Promise<KbsView | null> {
  return getJson<KbsView>('/kbs')
}

/** GET /kbs/page?path= — one markdown page, full content (never truncated);
 *  `ok` false with `error` (path-rejected / not-found) is a normal body, not
 *  a status code. */
export interface KbsPage {
  ok: boolean
  rel?: string
  title?: string
  content?: string
  bytes?: number
  error?: string
}

export function getKbsPage(rel: string): Promise<KbsPage | null> {
  return getJson<KbsPage>(`/kbs/page?path=${encodeURIComponent(rel)}`)
}

/** `POST /convs/{id}/truncate` rolls a conversation back: the user row
 * `fromMsgId` (uuid) and everything after it is deleted (desktop 重新发送). */
export function truncateConversation(convId: string, fromMsgId: string): Promise<boolean> {
  return postJson<{ ok: boolean }>(
    `/convs/${encodeURIComponent(convId)}/truncate`,
    { from_msg_id: fromMsgId }
  ).then((r) => !!r?.ok)
}

// ---- browser panel (GET /browser/status + POST /browser/*). The Chrome
// window itself is snapped by main via serve; these are the panel's
// lifecycle queries (poll/launch/un-hide).

/** GET /browser/status — agent CDP Chrome process/window state. `rect` is
 *  [l,t,r,b] physical px; `snapped` the last snap rect [x,y,w,h]. */
export interface BrowserStatus {
  ok: boolean
  supported: boolean
  port?: number
  running?: boolean
  pid?: number | null
  hwnd?: number | null
  snapped?: number[] | null
  hidden?: boolean
  rect?: number[] | null
}

export function getBrowserStatus(): Promise<BrowserStatus | null> {
  return getJson<BrowserStatus>('/browser/status')
}

/** POST /browser/launch — cold-start the CDP Chrome (up to ~8s; the response
 *  already carries the fresh status). */
export function launchBrowser(): Promise<BrowserStatus | null> {
  return postJson<BrowserStatus>('/browser/launch')
}

/** POST /browser/show — re-show the hidden snapped Chrome at its cached rect
 *  (placeholder-click recovery; empty body is the contract). */
export function showBrowser(): Promise<BrowserStatus | null> {
  return postJson<BrowserStatus>('/browser/show')
}

/** POST /browser/hide — hide the snapped Chrome (tab switched away from the
 *  chat layout; serve's foreground guard no-ops if the user is IN Chrome). */
export function hideBrowser(): Promise<BrowserStatus | null> {
  return postJson<BrowserStatus>('/browser/hide')
}

/** POST /browser/restart — kill + relaunch the CDP Chrome so a pushed
 *  appearance (theme) applies to the new launch. Blocking (taskkill + port
 *  poll + relaunch, up to ~8s); response carries `restarted` + fresh status.
 *  Login state survives (cdp-profile); open tabs do not. */
export function restartBrowser(): Promise<(BrowserStatus & { restarted?: boolean }) | null> {
  return postJson<BrowserStatus & { restarted?: boolean }>('/browser/restart')
}

// ---- ssh live terminal (GET /ssh/live, WS /ssh/live/stream). Served by
// gateway/serve/terminal.py — these back the terminal panel: sessions live
// in the SERVE process (shared with the agent's ssh tools), the panel is
// just a viewer + second keyboard. Connections are agent-initiated only.

/** One watched ssh session from GET /ssh/live. `key` is the registry key
 *  (`session_key|alias` — the stream route's address); `name` is the display
 *  alias. `offset` is the ring's write cursor (chars ever); `buffered` how
 *  much scrollback is still retained; `session_key` groups sessions to the
 *  conversation whose agent connected them. */
export interface SshLiveSession {
  key: string
  name: string
  host: string
  user: string
  mode: string
  session_key: string
  cols: number | null
  rows: number | null
  alive: boolean
  offset: number
  buffered: number
  last_input: string | null
  last_activity: number | null
  closed: boolean
}

/** Null = serve unreachable (fetch failed) — callers keep retrying instead of
 *  mistaking an outage for "sessions gone". */
export function getSshLive(): Promise<SshLiveSession[] | null> {
  return getJson<{ sessions: SshLiveSession[] }>('/ssh/live').then(
    (r) => (r ? r.sessions ?? [] : null)
  )
}

/** Server→client frames on /ssh/live/stream. `d.o` is the char offset AFTER
 *  the frame's text — the resume cursor for reconnects. `i` attributes a
 *  write (agent vs user) on top of the pty echo that's already in the data.
 *  `resize` is the pty size change (echoed from THIS viewer's fit, or pushed
 *  when ANOTHER viewer resized the shared pty — adopt it either way). */
export type SshStreamFrame =
  | {
      t: 'meta'
      key: string
      name: string
      host?: string
      user?: string
      mode?: string
      session_key?: string
      cols?: number | null
      rows?: number | null
      offset: number
      base: number
    }
  | { t: 'd'; o: number; s: string }
  | { t: 'i'; who: string; s: string }
  | { t: 'resize'; cols: number; rows: number }
  | { t: 'x'; reason: string }
  | { t: 'err'; reason: string }

export interface SshStream {
  /** Send keystrokes/lines to the remote channel (term.onData wiring). */
  send: (text: string) => void
  /** Resize the shared pty (panel geometry changed → remote follows). */
  resize: (cols: number, rows: number) => void
  close: () => void
}

/** Open the terminal stream for one session. `from` resumes at a prior
 *  cursor; omit for first attach (serve sends the last ~8k of scrollback).
 * Resolves once the WS is open; rejects when the upgrade fails (serve down,
 * or the session no longer exists — the browser WS API hides the status). */
export function connectSshStream(
  key: string,
  from: number | undefined,
  onFrame: (f: SshStreamFrame) => void,
  onStatus: (connected: boolean) => void
): Promise<SshStream> {
  const q = from !== undefined ? `&from=${from}` : ''
  return new Promise((resolve, reject) => {
    let ws: WebSocket
    try {
      ws = new WebSocket(`${wsBase}/ssh/live/stream?key=${encodeURIComponent(key)}${q}`)
    } catch (e) {
      reject(e)
      return
    }
    let settled = false
    ws.onopen = () => {
      if (settled) return
      settled = true
      onStatus(true)
      resolve({
        send: (text) => {
          if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ t: 'input', s: text }))
        },
        resize: (cols, rows) => {
          if (ws.readyState === WebSocket.OPEN)
            ws.send(JSON.stringify({ t: 'resize', cols, rows }))
        },
        close: () => {
          try {
            ws.close()
          } catch {
            /* noop */
          }
        },
      })
    }
    ws.onmessage = (ev) => {
      try {
        onFrame(JSON.parse(ev.data) as SshStreamFrame)
      } catch {
        /* ignore malformed frame */
      }
    }
    ws.onclose = () => {
      onStatus(false)
      if (!settled) {
        settled = true
        reject(new Error('ssh stream closed before open'))
      }
    }
    ws.onerror = () => {
      if (!settled) {
        settled = true
        reject(new Error('ssh stream connect failed'))
      }
    }
  })
}

// ---- agent local channels (GET /local/live, WS /local/live/stream, POST
// /local/live/stop). Backs the terminal panel's agent tabs: every
// conversation's `terminal` console (kind 'conv') and every resident process
// (kind 'proc') streams into serve's channel registry; this is a read-only
// viewer (no input path) plus a stop button for live processes.

/** One channel row from GET /local/live. `offset`/`buffered` are the ring
 *  cursors (attach/resume addressing); proc rows also carry pid/start/exit. */
export interface LocalChannel {
  key: string
  kind: 'conv' | 'proc'
  name: string
  session_key: string
  running: boolean
  command: string | null
  cwd: string | null
  offset: number
  buffered: number
  pid?: number | null
  started_at?: number | null
  exit_code?: number | null
}

/** Null = serve unreachable — same contract as getSshLive. */
export function getLocalChannels(): Promise<LocalChannel[] | null> {
  return getJson<{ channels: LocalChannel[] }>('/local/live').then((r) =>
    r ? r.channels ?? [] : null
  )
}

/** Server→client frames on /local/live/stream. `d.o` is the char offset AFTER
 *  the frame's text — the resume cursor for reconnects (same contract as the
 *  ssh stream). */
export type LocalStreamFrame =
  | {
      t: 'meta'
      key: string
      kind: 'conv' | 'proc'
      name: string
      session_key: string
      offset: number
      base: number
      running: boolean
      command: string | null
      cwd: string | null
    }
  | { t: 'd'; o: number; s: string }

export interface LocalStream {
  close: () => void
}

/** Open one agent local channel's stream. `from` resumes at a prior cursor;
 * omit for first attach (serve sends the last ~8k of scrollback). Resolves
 * once the WS is open; rejects when the upgrade fails (serve down, or the
 * channel is gone — only proc channels vanish; conv keys are created on
 * demand). */
export function connectLocalStream(
  key: string,
  from: number | undefined,
  onFrame: (f: LocalStreamFrame) => void,
  onStatus: (connected: boolean) => void
): Promise<LocalStream> {
  const q =
    (key ? `key=${encodeURIComponent(key)}` : '') + (from !== undefined ? `&from=${from}` : '')
  return new Promise((resolve, reject) => {
    let ws: WebSocket
    try {
      ws = new WebSocket(`${wsBase}/local/live/stream?${q}`)
    } catch (e) {
      reject(e)
      return
    }
    let settled = false
    ws.onopen = () => {
      if (settled) return
      settled = true
      onStatus(true)
      resolve({
        close: () => {
          try {
            ws.close()
          } catch {
            /* noop */
          }
        },
      })
    }
    ws.onmessage = (ev) => {
      try {
        onFrame(JSON.parse(ev.data) as LocalStreamFrame)
      } catch {
        /* ignore malformed frame */
      }
    }
    ws.onclose = () => {
      onStatus(false)
      if (!settled) {
        settled = true
        reject(new Error('local stream closed before open'))
      }
    }
    ws.onerror = () => {
      if (!settled) {
        settled = true
        reject(new Error('local stream connect failed'))
      }
    }
  })
}

/** POST /local/live/stop — kill a channel's live resident process (the panel
 *  stop button). 404 (unknown/dead channel) resolves to ok:false, not null —
 *  it's a benign race when the process just exited on its own. */
export function stopLocalChannel(key: string): Promise<{ ok: boolean } | null> {
  return postStoreJson<{ ok: boolean }>('/local/live/stop', { key })
}

/** `DELETE /convs/{id}` deletes a conversation + its transcript server-side. */
export function deleteSession(convId: string): Promise<boolean> {
  return fetch(`${baseUrl}/convs/${encodeURIComponent(convId)}`, { method: 'DELETE' })
    .then((r) => (r.ok ? r.json() : null))
    .then((r: { deleted?: boolean } | null) => !!r?.deleted)
    .catch(() => false) // serve down / unreachable
}

/** `POST /convs/{id}/deleteturn` removes ONE turn (user row + its agent
 * reply rows, up to the next real user row) — later turns survive. */
export function deleteTurn(convId: string, userMsgId: string): Promise<boolean> {
  return postJson<{ ok: boolean }>(
    `/convs/${encodeURIComponent(convId)}/deleteturn`,
    { user_msg_id: userMsgId }
  ).then((r) => !!r?.ok)
}

/** `POST /convs/{id}/title` renames a conversation server-side. */
export function setConversationTitle(convId: string, title: string): Promise<boolean> {
  return fetch(`${baseUrl}/convs/${encodeURIComponent(convId)}/title`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ title }),
  })
    .then((r) => (r.ok ? r.json() : null))
    .then((r: { ok?: boolean } | null) => !!r?.ok)
    .catch(() => false) // serve down / unreachable
}

/** `POST /convs/{id}/title/regenerate` regenerates the title from the first
 *  exchange via the auxiliary LLM. Returns the new title, or null on failure. */
export function regenerateConversationTitle(convId: string): Promise<string | null> {
  return fetch(
    `${baseUrl}/convs/${encodeURIComponent(convId)}/title/regenerate`,
    { method: 'POST' },
  )
    .then((r) => (r.ok ? r.json() : null))
    .then((r: { title?: string } | null) => r?.title ?? null)
    .catch(() => null) // serve down / unreachable
}

export interface ServeStream {
  /** `plan` runs the turn in plan mode (read-only roster + approval card;
   *  approval auto-starts the execution turn). The turn's cwd comes from the
   *  conversation's workspace binding server-side (unbound turns resolve
   *  relative paths against AGENT_HOME/default_workspace). `regenerate`
   *  injects a no-persist "answer independently" hint — the user is
   *  re-asking after rolling back a previous answer. */
  sendTurn: (
    convId: string,
    text: string,
    sessionKey?: string,
    plan?: boolean,
    regenerate?: boolean,
    attachments?: { path: string; name: string; size?: number; desc?: string }[]
  ) => boolean
  /** True while the underlying socket is OPEN — guards that must not treat a
   *  stale replaced stream as live (orphaned pending-bubble checks). */
  isOpen: () => boolean
  /** Re-attach this (new) socket to a conv whose turn is still running
   *  server-side after a reconnect — its deltas/complete resume flowing here.
   *  serve acks with an `attached` event carrying `running`; false means no
   *  live turn (nothing will stream). */
  attach: (convId: string, sessionKey?: string, lastSeq?: number) => void
  interrupt: (convId: string, sessionKey?: string) => void
  /** Non-interrupting redirect of the running turn; no-op if idle. */
  steer: (convId: string, text: string, sessionKey?: string) => void
  /** Answer the active turn's pending approval (card buttons). always pairs
   *  with approval: remember this exact call for the rest of the session. */
  approve: (convId: string, id: string, approved: boolean, always?: boolean, sessionKey?: string) => void
  /** Answer the active turn's pending clarify (card option click / free text). */
  answerClarify: (convId: string, id: string, answer: string, sessionKey?: string) => void
  close: () => void
}

/**
 * Open the streaming WebSocket. Resolves with a control handle once connected;
 * rejects if the connection fails before opening. `onStatus(false)` fires on
 * any later drop so the caller can fall back / reconnect.
 */
export function connectStream(
  onEvent: (e: ServeEvent) => void,
  onStatus: (connected: boolean) => void
): Promise<ServeStream> {
  // Dual channel (hub protocol split): /stream is the session-affine event
  // flow (attach + approval/clarify answers + all turn events), /control
  // carries commands (send/interrupt/steer). Both must open before the
  // stream is usable; either closing reports disconnected so the caller's
  // reconnect logic reopens both.
  return new Promise((resolve, reject) => {
    let streamWs: WebSocket
    let controlWs: WebSocket
    try {
      streamWs = new WebSocket(streamUrl)
      controlWs = new WebSocket(controlUrl)
    } catch (e) {
      reject(e)
      return
    }
    let settled = false
    // Neutralized before closing: closeBoth() runs on supersede (a newer
    // stream replaces this one). Without it, the OLD socket's onclose fires
    // afterwards and reports status=false for a stream the app no longer
    // uses — arming a reconnect timer that kills the HEALTHY new stream
    // (the 3s reconnect storm loop).
    let superseded = false
    const closeBoth = () => {
      superseded = true
      for (const w of [streamWs, controlWs]) {
        try { w.close() } catch { /* noop */ }
      }
    }
    const fail = (why: string) => {
      if (settled) return
      settled = true
      closeBoth()
      // Report the drop even on the pre-open failure path — the caller set
      // serveConnected=true optimistically and must see it flip back, or
      // the UI shows connected through the whole retry window.
      onStatus(false)
      reject(new Error(why))
    }
    streamWs.onmessage = (ev) => {
      try {
        onEvent(JSON.parse(ev.data) as ServeEvent)
      } catch {
        /* ignore malformed frame */
      }
    }
    const onDrop = () => {
      if (superseded) return
      onStatus(false)
      if (!settled) fail('ws closed before open')
    }
    streamWs.onclose = onDrop
    controlWs.onclose = onDrop
    streamWs.onerror = () => fail('stream ws connect failed')
    controlWs.onerror = () => fail('control ws connect failed')
    const ready = () => streamWs.readyState === WebSocket.OPEN &&
      controlWs.readyState === WebSocket.OPEN
    const tryResolve = () => {
      if (settled || !ready()) return
      settled = true
      onStatus(true)
      // Frame field contract: tests/protocol_snapshots.json is the
      // authoritative sample set (Python constructors in
      // core/protocols/serve_client.py mirror it) — keep the field sets of
      // the frames built below in sync with it.
      resolve({
        sendTurn: (convId, text, sessionKey, plan, regenerate, attachments) => {
          if (!ready()) return false
          const frame: Record<string, unknown> = { type: 'send', conv: convId, text, origin: 'desktop' }
          if (sessionKey) frame.session_key = sessionKey
          if (plan) frame.plan = true
          if (regenerate) frame.regenerate = true
          if (attachments?.length) frame.attachments = attachments
          controlWs.send(JSON.stringify(frame))
          return true
        },
        isOpen: () => ready(),
        interrupt: (convId, sessionKey) => {
          if (controlWs.readyState === WebSocket.OPEN)
            controlWs.send(JSON.stringify(
              sessionKey
                ? { type: 'interrupt', session_key: sessionKey }
                : { type: 'interrupt', conv: convId }))
        },
        attach: (convId, sessionKey, lastSeq) => {
          if (streamWs.readyState === WebSocket.OPEN) {
            const frame: Record<string, unknown> =
              sessionKey
                ? { type: 'attach', session_key: sessionKey }
                : { type: 'attach', conv: convId }
            if (lastSeq != null && sessionKey) frame.last_seq = lastSeq
            streamWs.send(JSON.stringify(frame))
          }
        },
        steer: (convId, text, sessionKey) => {
          if (controlWs.readyState === WebSocket.OPEN)
            controlWs.send(JSON.stringify(
              sessionKey
                ? { type: 'steer', session_key: sessionKey, text }
                : { type: 'steer', conv: convId, text }))
        },
        approve: (convId, id, approved, always, sessionKey) => {
          // Commands ride /control (CQRS: stream = events, control = commands)
          // — the same entry bridges and the CLI use.
          if (controlWs.readyState === WebSocket.OPEN)
            controlWs.send(JSON.stringify({
              type: 'approve', id, approved,
              session_key: sessionKey || undefined, conv: convId,
              always: always || undefined,
            }))
        },
        answerClarify: (convId, id, answer, sessionKey) => {
          if (controlWs.readyState === WebSocket.OPEN)
            controlWs.send(JSON.stringify({
              type: 'clarify', id, answer,
              session_key: sessionKey || undefined, conv: convId,
            }))
        },
        close: closeBoth,
      })
    }
    streamWs.onopen = tryResolve
    controlWs.onopen = tryResolve
  })
}
