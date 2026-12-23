import { app, shell, BrowserWindow, clipboard, ClipboardItem, dialog, ipcMain, nativeTheme, Notification, net, protocol } from 'electron'
import { join, isAbsolute, dirname, basename, relative } from 'path'
import { pathToFileURL, fileURLToPath } from 'url'
import { appendFileSync, existsSync, promises as fs } from 'fs'
import { ServeSupervisor, serveLogPath, type XiheStatus, type XiheStatusState } from './serve'
import { BrowserPanelController } from './browserPanel'
import { readXiheConfig, writeXiheConfig, type XiheConfigPatch } from './xiheConfig'
import { gitStatus, gitHeadFile, gitLsFiles } from './git'
import {
  createTerminal,
  attachTerminal,
  writeTerminal,
  resizeTerminal,
  killTerminal,
  listTerminals,
  killAllTerminals,
  setTermPusher,
} from './terminals'
import { desktopDataDir } from './dataDir'
import { ensureCliOnPath } from './path-register'

// 单实例锁：双击两次（或残留进程 + 新开）会起两个桌面端、两个 serve 抢
// 127.0.0.1:7788 —— 后到者 bind 失败 (winerror 10048)。拿不到锁的实例直接
// 退出；second-instance 事件里聚焦已存在的窗口。必须在 whenReady 之前申请。
// userData 先钉到固定目录再申请锁：dev（默认 userData="Electron"）与打包
// （userData="xihe-agent"）形态的锁各自独立——两个形态并存时锁形同虚设，
// 双 Electron main 各 spawn 一个 serve，7788 端口 10048 拉锯（12-17 事故：
// 状态灯反复翻转 52 个 cycle）。统一 userData 让锁跨形态生效。
app.setPath('userData', desktopDataDir())
const gotSingleInstanceLock = app.requestSingleInstanceLock()

// xfile:// serves LOCAL IMAGE FILES to the renderer (rendered charts from
// image_render turns, browser screenshots…). A privileged custom scheme is
// the only way that works from BOTH origins the renderer runs on (http dev
// server and file:// build) — plain file:// subresources are blocked from
// http pages. URLs carry a dummy host (`xfile://local/`) + one percent-
// encoded path segment (see lib/localImage.ts): standard schemes reject
// empty hosts, and a raw drive letter would be misparsed as the host.
// Must be registered before app ready; images + pdf (Chromium's built-in
// PDF viewer renders inside an iframe via xfile).
protocol.registerSchemesAsPrivileged([
  { scheme: 'xfile', privileges: { standard: true, secure: true, supportFetchAPI: false, stream: true } },
])
const IMAGE_EXT = /\.(png|jpe?g|gif|webp|svg|bmp|ico)$/i
const PDF_EXT = /\.pdf$/i
if (!gotSingleInstanceLock) {
  app.exit(0)
}
app.on('second-instance', () => {
  if (mainWin) {
    if (mainWin.isMinimized()) mainWin.restore()
    mainWin.focus()
  }
})

// Chromium 启动噪音(均无害:GPU 硬解回退软解;后台公网探测在气隙必 reset),
// app 实际走 ws://localhost,与此无关,仅压日志。对应日志签名 kTransientFailure /
// net_error -101。全部须在 app ready 前设。(GPU 仍残留则再加 disable-gpu。)
app.disableHardwareAcceleration()
app.commandLine.appendSwitch('disable-background-networking')
app.commandLine.appendSwitch('disable-component-update')
app.commandLine.appendSwitch('disable-client-side-phishing-detection')
app.commandLine.appendSwitch('disable-sync')
app.commandLine.appendSwitch(
  'disable-features',
  'Translate,MediaRouter,OptimizationHints,OptimizationGuideModelDownloading,InterestFeedContentSuggestions'
)

// Workspace IPC — pure-desktop file tree (no serve involvement). Writes are
// sandboxed to a workspace root via resolveInsideWorkspace() below; reads stay
// unsandboxed (local single-user app, absolute-path validation only).

// One window's persisted view state (mirrors the renderer's WindowState in
// lib/desktop.ts — main doesn't import renderer modules). Validated loosely on
// load; the renderer re-validates before use.
interface WindowState {
  id: string
  workspaceId: string | null
  convId: string | null
  tabsByWorkspace: Record<string, { tabs: string[]; active: string | null }>
}

/** Normalize one tabsByWorkspace value: keep string→string[] entries. */
function normTabsByWs(v: unknown): Record<string, { tabs: string[]; active: string | null }> {
  const out: Record<string, { tabs: string[]; active: string | null }> = {}
  if (!v || typeof v !== 'object') return out
  for (const [k, rec] of Object.entries(v as Record<string, unknown>)) {
    const r = rec as { tabs?: unknown; active?: unknown } | null
    if (!r || typeof r !== 'object') continue
    out[k] = {
      tabs: Array.isArray(r.tabs)
        ? r.tabs.filter((p): p is string => typeof p === 'string')
        : [],
      active: typeof r.active === 'string' ? r.active : null,
    }
  }
  return out
}

// Directories that bloat a code tree without adding value; hidden regardless of
// the dotfile decision below (node_modules/.git alone dwarf everything else).
const SKIP_DIRS = new Set([
  'node_modules', '.git', '.svn', '.hg', 'dist', 'build', 'out',
  '.cache', '.next', '.vite', '.turbo', '__pycache__', '.pytest_cache',
])

const MAX_READ = 1024 * 1024 // 1 MiB — larger files are truncated, still readable
const SNIFF = 8192 // bytes scanned for a NUL to detect binary files

/** True if the buffer looks binary (a NUL byte in the first SNIFF bytes). */
function isBinary(buf: Buffer): boolean {
  const len = Math.min(buf.length, SNIFF)
  for (let i = 0; i < len; i++) if (buf[i] === 0) return true
  return false
}

// Window-layout store (desktop-local; the workspace registry and conversation
// bindings live on the SERVE side — sessions.db is their durable home):
//   ~/.xihe-desktop/windows.json
//   { "windows": [{id, workspaceId, convId, tabs, active}] }
function workspaceStoreDir(): string {
  return desktopDataDir()
}
function windowsStorePath(): string {
  return join(workspaceStoreDir(), 'windows.json')
}

/** The serve hub's workspace registry (allowed write roots come from there —
 * sessions.db is the durable home of workspaces, not this desktop's file). */
async function serveWorkspaces(): Promise<{ workdir?: unknown }[]> {
  try {
    const r = await net.fetch('http://127.0.0.1:7788/workspaces')
    if (!r.ok) return []
    const data = (await r.json()) as { workspaces?: unknown }
    return Array.isArray(data.workspaces) ? (data.workspaces as { workdir?: unknown }[]) : []
  } catch {
    return []
  }
}

// Desktop-local settings, same plaintext convention:
//   ~/.xihe-desktop/settings.json  { "theme", "layoutMode" }
// Theming is a desktop capability — config.yaml carries NO theme keys by
// design; the resolved light/dark is PUSHED to xihe as browser runtime state.
type ThemeMode = 'dark' | 'light' | 'system'
type LayoutMode = 'chat' | 'workbench'
const THEME_MODES: readonly string[] = ['dark', 'light', 'system']
const LAYOUT_MODES: readonly string[] = ['chat', 'workbench']
let currentTheme: ThemeMode = 'dark'
let currentLayoutMode: LayoutMode = 'chat'

function settingsStorePath(): string {
  return join(workspaceStoreDir(), 'settings.json')
}

async function readSettings(): Promise<{ theme: ThemeMode; layoutMode: LayoutMode }> {
  try {
    const parsed = JSON.parse(
      await fs.readFile(settingsStorePath(), 'utf8')
    ) as { theme?: unknown; layoutMode?: unknown }
    const t = parsed?.theme
    const l = parsed?.layoutMode
    return {
      theme: typeof t === 'string' && THEME_MODES.includes(t) ? (t as ThemeMode) : 'dark',
      layoutMode: typeof l === 'string' && LAYOUT_MODES.includes(l) ? (l as LayoutMode) : 'chat',
    }
  } catch {
    return { theme: 'dark', layoutMode: 'chat' }
  }
}

async function writeSettings(
  theme: ThemeMode,
  layoutMode: LayoutMode
): Promise<boolean> {
  try {
    await fs.mkdir(workspaceStoreDir(), { recursive: true })
    const filePath = settingsStorePath()
    const tmp = filePath + '.tmp'
    await fs.writeFile(tmp, JSON.stringify({ theme, layoutMode }, null, 2), 'utf8')
    await fs.rename(tmp, filePath)
    return true
  } catch {
    return false
  }
}

// Workspace-root sandbox — confines DESTRUCTIVE writes to a known workspace.
// Roots are the authoritative workdirs from the serve workspace registry, realpath-resolved
// on each call so add/remove are honoured. realpath() on both sides defeats
// symlink/junction escapes; a not-yet-existing target resolves via its parent.

type FsFailReason = 'outsideWorkspace' | 'exists' | 'notFound' | 'io'
export type FsResult = { ok: true } | { ok: false; reason: FsFailReason }

/** Realpath-resolved workdirs of every workspace (existing dirs only) — from
 * the serve registry (its durable home). */
async function allowedRoots(): Promise<string[]> {
  const workspaces = await serveWorkspaces()
  const roots: string[] = []
  for (const w of workspaces) {
    const wd = w?.workdir
    if (typeof wd !== 'string' || !wd) continue
    try {
      roots.push(await fs.realpath(wd))
    } catch {
      // root itself missing — can't write under it; skip
    }
  }
  return roots
}

/** `relative(root, real)` not escaping upward and not absolute → inside. */
function isInsideRoot(root: string, real: string): boolean {
  const rel = relative(root, real)
  return rel === '' || (!rel.startsWith('..') && !isAbsolute(rel))
}

/** Resolve *target* to a canonical real path and confirm it's under some
 *  workspace root. Existing → realpath; not-yet-existing (create / rename
 *  destination) → realpath(parent) + basename. Never throws — returns a
 *  typed failure the handler passes straight to the renderer. */
async function resolveInsideWorkspace(
  target: string
): Promise<{ ok: true; real: string } | { ok: false; reason: FsFailReason }> {
  if (typeof target !== 'string' || !isAbsolute(target)) {
    return { ok: false, reason: 'outsideWorkspace' }
  }
  let real: string
  try {
    real = await fs.realpath(target)
  } catch {
    try {
      const parentReal = await fs.realpath(dirname(target))
      real = join(parentReal, basename(target))
    } catch {
      return { ok: false, reason: 'io' }
    }
  }
  const roots = await allowedRoots()
  if (roots.length === 0 || !roots.some((r) => isInsideRoot(r, real))) {
    return { ok: false, reason: 'outsideWorkspace' }
  }
  return { ok: true, real }
}

const fsFail = (reason: FsFailReason): FsResult => ({ ok: false, reason })

function reasonOf(e: unknown, missing: FsFailReason = 'io'): FsFailReason {
  const code = (e as NodeJS.ErrnoException | undefined)?.code
  if (code === 'ENOENT') return 'notFound'
  if (code === 'EEXIST' || code === 'ENOTEMPTY') return 'exists'
  return missing
}

// xihe serve supervisor — the main process owns the `xihe serve` child
// lifecycle. See ./serve.ts and [[0026]]. The renderer reads process-level
// status via `xihe:status`.
let supervisor: ServeSupervisor | null = null

// Browser-panel snap bridge (see ./browserPanel.ts). Created in whenReady —
// the supervisor isn't up yet at createWindow time, hence the lazy getters.
let browserPanel: BrowserPanelController | null = null

/** Resolved light/dark for the current theme mode. must run AFTER the
 *  themeSource assignment — shouldUseDarkColors reflects it synchronously. */
function effectiveDark(): boolean {
  return currentTheme === 'dark' ||
    (currentTheme === 'system' && nativeTheme.shouldUseDarkColors)
}

/** Best-effort push of the resolved appearance to xihe, so CDP Chrome
 *  launches matching the app (xihe persists it as browser runtime state, not
 *  config). Skipped when serve isn't up yet — the serve-ready transition
 *  re-pushes with the latest value. */
function pushAppearance(): void {
  const base = supervisor?.baseUrl() ?? 'http://127.0.0.1:7788'
  void fetch(`${base}/browser/appearance`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ dark: effectiveDark() }),
  }).catch(() => {
    // serve down (boot race / restart) — not an error; next transition re-pushes
  })
}

function registerIpc(): void {
  ipcMain.handle('desktop:ping', () => 'pong')
  // System toast from the renderer (cron-result pushes). Main-process
  // Notification + AppUserModelId is the reliable path on Windows — the
  // renderer's web Notification silently fails in dev/unpackaged builds.
  ipcMain.handle('desktop:notify', (_e, title: string, body: string) => {
    if (!Notification.isSupported()) return false
    new Notification({ title: String(title).slice(0, 60), body: String(body).slice(0, 200) }).show()
    return true
  })

  // xihe:status pull — covers the window where a `running` push landed before
  // did-finish-load (pushed events aren't reliably delivered until then).
  ipcMain.handle('xihe:status', () => supervisor?.snapshot() ?? null)

  // Window-layout store (workspace registry + bindings live on serve).
  // Missing/corrupt file → empty; renderer never touches the fs.
  ipcMain.handle('windows:load', async () => {
    try {
      const raw = await fs.readFile(windowsStorePath(), 'utf8')
      const parsed = JSON.parse(raw) as { windows?: unknown }
      const windows: WindowState[] = []
      if (Array.isArray(parsed.windows)) {
        for (const w of parsed.windows) {
          const rec = w as Partial<WindowState> | null
          if (!rec || typeof rec !== 'object' || typeof rec.id !== 'string') continue
          windows.push({
            id: rec.id,
            workspaceId: typeof rec.workspaceId === 'string' ? rec.workspaceId : null,
            convId: typeof rec.convId === 'string' ? rec.convId : null,
            tabsByWorkspace: normTabsByWs(rec.tabsByWorkspace),
          })
        }
      }
      return { windows }
    } catch {
      return { windows: [] }
    }
  })

  // Atomic write (tmp + rename) so a crash mid-write can't corrupt the file.
  ipcMain.handle('windows:save', async (_e, data: unknown) => {
    if (!data || typeof data !== 'object') return false
    try {
      await fs.mkdir(workspaceStoreDir(), { recursive: true })
      const filePath = windowsStorePath()
      const tmp = filePath + '.tmp'
      await fs.writeFile(tmp, JSON.stringify(data, null, 2), 'utf8')
      await fs.rename(tmp, filePath)
      return true
    } catch {
      return false
    }
  })

  // xihe config — panel edits ~/.xihe-agent/config.yaml directly (line-patch,
  // comment-preserving). serve reads config.yaml at boot, so edits need
  // serve:restart to take effect.
  ipcMain.handle('xiheConfig:load', async () => readXiheConfig())
  ipcMain.handle('xiheConfig:save', async (_e, data: XiheConfigPatch) => writeXiheConfig(data))
  ipcMain.handle('serve:restart', async () => {
    supervisor?.restart()
    return !!supervisor
  })

  // Open serve.log with the OS default app — the not_found card offers it so
  // the user can read the raw spawn error. Touched into existence first: a
  // spawn that died before any output would leave nothing to open.
  ipcMain.handle('shell:openServeLog', async () => {
    try {
      const p = serveLogPath()
      await fs.mkdir(dirname(p), { recursive: true })
      await (await fs.open(p, 'a')).close()
      const err = await shell.openPath(p)
      return !err
    } catch {
      return false
    }
  })

  // Desktop-local settings + theme apply. Click-to-apply: nativeTheme flips
  // the renderer's prefers-color-scheme immediately, settings.json persists
  // across launches, and the resolved light/dark is pushed to xihe so the
  // browser panel's Chrome matches.
  ipcMain.handle('settings:load', async () => readSettings())
  ipcMain.handle('app:setTheme', async (_e, theme: unknown) => {
    if (typeof theme !== 'string' || !THEME_MODES.includes(theme)) {
      return { ok: false }
    }
    currentTheme = theme as ThemeMode
    nativeTheme.themeSource = currentTheme
    const persisted = await writeSettings(currentTheme, currentLayoutMode)
    pushAppearance()
    return { ok: true, theme: currentTheme, persisted }
  })

  // Layout mode (chat vs workbench) is a pure renderer concern — persist only.
  ipcMain.handle('app:setLayoutMode', async (_e, mode: unknown) => {
    if (typeof mode !== 'string' || !LAYOUT_MODES.includes(mode)) {
      return { ok: false }
    }
    currentLayoutMode = mode as LayoutMode
    const persisted = await writeSettings(currentTheme, currentLayoutMode)
    return { ok: true, layoutMode: currentLayoutMode, persisted }
  })

  // File-tree git decorations. Event-driven from the renderer (fsVersion /
  // manual refresh) — never polled; git.ts enforces the timeout.
  ipcMain.handle('git:status', async (_e, workdir: unknown) => {
    if (typeof workdir !== 'string') return { ok: false, reason: 'error' }
    return gitStatus(workdir)
  })

  // HEAD version of one file — the base for the editor's gutter change marks.
  ipcMain.handle('git:headFile', async (_e, path: unknown) => {
    if (typeof path !== 'string' || !isAbsolute(path)) return { ok: false, reason: 'error' }
    return gitHeadFile(path)
  })

  // Tracked-file list for the @-mention picker (fallback to renderer's
  // recursive listDir when the workspace isn't a git repo).
  ipcMain.handle('git:lsFiles', async (_e, workdir: unknown) => {
    if (typeof workdir !== 'string') return { ok: false, reason: 'error' }
    return gitLsFiles(workdir)
  })

  // --- Shell panel (multi-instance local terminals) --------------------------
  // Events push through main's window; the pusher runs at emit time so a
  // recreated window (dev reload) still receives them.
  const pushToWin = (channel: string, payload: unknown): void => {
    const wc = mainWin?.webContents
    if (wc && !wc.isDestroyed()) wc.send(channel, payload)
  }
  setTermPusher((ev) => pushToWin('term:event', ev))

  ipcMain.handle('term:create', (_e, cwd: unknown, cols: unknown, rows: unknown) => {
    return createTerminal(
      typeof cwd === 'string' && cwd ? cwd : undefined,
      typeof cols === 'number' ? cols : 100,
      typeof rows === 'number' ? rows : 30
    )
  })
  ipcMain.handle('term:attach', (_e, id: unknown) =>
    typeof id === 'number' ? attachTerminal(id) : { ok: false, reason: 'bad id' }
  )
  ipcMain.handle('term:input', (_e, id: unknown, data: unknown) => {
    if (typeof id === 'number' && typeof data === 'string') writeTerminal(id, data)
    return true
  })
  ipcMain.handle('term:resize', (_e, id: unknown, cols: unknown, rows: unknown) => {
    if (typeof id === 'number' && typeof cols === 'number' && typeof rows === 'number')
      resizeTerminal(id, cols, rows)
    return true
  })
  ipcMain.handle('term:kill', (_e, id: unknown) =>
    typeof id === 'number' ? killTerminal(id) : false
  )
  ipcMain.handle('term:list', () => listTerminals())

  // Browser panel: renderer reports the placeholder rect (CSS px, relative to
  // the content area) or null to un-track. All Win32 work is in serve; main
  // only does DPI math and event wiring (browserPanel.ts).
  ipcMain.handle('browser:setSnapRegion', (_e, rect: unknown, mode?: unknown) => {
    browserPanel?.setSnapRegion(
      (rect as never) ?? null,
      mode === 'float' ? 'float' : 'hide'
    )
    return true
  })
  ipcMain.handle('browser:setPanelActive', (_e, active: unknown) => {
    browserPanel?.setPanelActive(active === true)
    return true
  })

  ipcMain.handle('dialog:openDirectory', async () => {
    const res = await dialog.showOpenDialog({
      title: '选择工作空间目录',
      properties: ['openDirectory', 'createDirectory'],
    })
    if (res.canceled || res.filePaths.length === 0) return null
    return res.filePaths[0]
  })

  // 附件选择（聊天上传）。返回原始路径列表——真正的上传走 serve HTTP
  // （渲染层 fetch multipart），不在这里读文件。
  ipcMain.handle('dialog:openFiles', async () => {
    const res = await dialog.showOpenDialog({
      title: '选择要发送的文件',
      properties: ['openFile', 'multiSelections'],
    })
    if (res.canceled) return []
    return res.filePaths
  })

  // 附件上传的内容读取：任意类型（含二进制），上限与 serve 的
  // /upload 一致（50MB）。渲染层拿到 ArrayBuffer 后经 FormData 上传。
  ipcMain.handle('fs:readAttachment', async (_e, filePath: unknown) => {
    if (typeof filePath !== 'string' || !isAbsolute(filePath)) return null
    try {
      const stat = await fs.stat(filePath)
      if (!stat.isFile() || stat.size > 50 * 1024 * 1024) return null
      const buf = await fs.readFile(filePath)
      return buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.byteLength)
    } catch {
      return null
    }
  })

  // Returns the absolute child `path` ready-made: the renderer cannot import
  // node's `path` and would otherwise have to do OS-separator-aware joins
  // (Windows backslashes) itself — a whole class of bugs avoided for free.
  ipcMain.handle('fs:listDir', async (_e, dirPath: unknown) => {
    if (typeof dirPath !== 'string' || !isAbsolute(dirPath)) return []
    try {
      const entries = await fs.readdir(dirPath, { withFileTypes: true })
      const out: { name: string; dir: boolean; path: string }[] = []
      for (const ent of entries) {
        // Keep dotfiles (.gitignore/.env/.editorconfig…) — useful in a code
        // workspace; the heavy noise is caught by SKIP_DIRS above.
        if (SKIP_DIRS.has(ent.name)) continue
        out.push({ name: ent.name, dir: ent.isDirectory(), path: join(dirPath, ent.name) })
      }
      out.sort((a, b) => (a.dir === b.dir ? a.name.localeCompare(b.name) : a.dir ? -1 : 1))
      return out
    } catch {
      return [] // unreadable / not a dir / missing — render as empty
    }
  })

  ipcMain.handle('fs:readFile', async (_e, filePath: unknown) => {
    if (typeof filePath !== 'string' || !isAbsolute(filePath)) {
      return { ok: false, reason: 'invalid' as const }
    }
    try {
      const stat = await fs.stat(filePath)
      if (!stat.isFile()) return { ok: false, reason: 'notFile' as const }
      const size = stat.size

      // Binary guard: sniff the leading bytes once.
      const sniff = Buffer.alloc(Math.min(SNIFF, size))
      const fd0 = await fs.open(filePath, 'r')
      try {
        await fd0.read(sniff, 0, sniff.length, 0)
      } finally {
        await fd0.close()
      }
      if (isBinary(sniff)) return { ok: false, reason: 'binary' as const, size }

      if (size > MAX_READ) {
        const buf = Buffer.alloc(MAX_READ)
        const fd = await fs.open(filePath, 'r')
        try {
          await fd.read(buf, 0, MAX_READ, 0)
        } finally {
          await fd.close()
        }
        return { ok: true as const, content: buf.toString('utf8'), size, truncated: true }
      }
      const content = await fs.readFile(filePath, 'utf8')
      return { ok: true as const, content, size, truncated: false }
    } catch {
      return { ok: false, reason: 'notFound' as const }
    }
  })

  // Destructive writes (sandboxed to a workspace root). The renderer can't
  // import node `path`, so create/rename take parent+name / path+newName and
  // main joins — the renderer never builds a path itself.

  // Atomic: tmp + rename.
  ipcMain.handle('fs:writeFile', async (_e, filePath: unknown, content: unknown) => {
    if (typeof filePath !== 'string' || typeof content !== 'string') return fsFail('io')
    const r = await resolveInsideWorkspace(filePath)
    if (!r.ok) return r
    try {
      await fs.mkdir(dirname(r.real), { recursive: true })
      const tmp = r.real + '.tmp'
      await fs.writeFile(tmp, content, 'utf8')
      await fs.rename(tmp, r.real)
      return { ok: true }
    } catch (e) {
      return fsFail(reasonOf(e))
    }
  })

  // Create an empty file named *name* inside *parentDir*.
  ipcMain.handle('fs:createFile', async (_e, parentDir: unknown, name: unknown) => {
    if (typeof parentDir !== 'string' || typeof name !== 'string' || !name.trim()) return fsFail('io')
    const r = await resolveInsideWorkspace(join(parentDir, name.trim()))
    if (!r.ok) return r
    try {
      await fs.writeFile(r.real, '', 'utf8')
      return { ok: true }
    } catch (e) {
      return fsFail(reasonOf(e))
    }
  })

  // Create a directory named *name* inside *parentDir* (recursive).
  ipcMain.handle('fs:createDir', async (_e, parentDir: unknown, name: unknown) => {
    if (typeof parentDir !== 'string' || typeof name !== 'string' || !name.trim()) return fsFail('io')
    const r = await resolveInsideWorkspace(join(parentDir, name.trim()))
    if (!r.ok) return r
    try {
      await fs.mkdir(r.real, { recursive: true })
      return { ok: true }
    } catch (e) {
      return fsFail(reasonOf(e))
    }
  })

  // Delete a file or directory (recursive). Renderer confirms first.
  ipcMain.handle('fs:delete', async (_e, target: unknown) => {
    if (typeof target !== 'string') return fsFail('io')
    const r = await resolveInsideWorkspace(target)
    if (!r.ok) return r
    try {
      // Explorer parity: delete goes to the recycle bin (undoable), not a
      // hard rm. rm only as fallback when the trash refuses.
      try {
        await shell.trashItem(r.real)
        return { ok: true }
      } catch {
        const st = await fs.stat(r.real)
        if (st.isDirectory()) await fs.rm(r.real, { recursive: true })
        else await fs.unlink(r.real)
        return { ok: true }
      }
    } catch (e) {
      return fsFail(reasonOf(e))
    }
  })

  // User-initiated copy/move (hover action + drag): unlike agent writes these
  // are NOT sandboxed to a workspace — the user picked both ends by hand — so
  // only the path shape is validated. Destination = targetDir + basename(src).
  async function userCopyMove(
    copy: boolean, src: unknown, targetDir: unknown
  ): Promise<FsResult> {
    if (typeof src !== 'string' || typeof targetDir !== 'string' || !isAbsolute(src) || !isAbsolute(targetDir)) {
      return fsFail('io')
    }
    try {
      const st = await fs.stat(src)
      if (!st.isFile() && !st.isDirectory()) return fsFail('notFound')
      await fs.access(targetDir)
    } catch {
      return fsFail('notFound')
    }
    const dest0 = join(targetDir, basename(src))
    // Explorer semantics: dropping a file where it already is = no-op, not
    // an error (dragging back to the origin dir must not fail).
    if (dest0.toLowerCase() === src.toLowerCase()) return { ok: true }
    // Explorer collision behavior ("保留两者"): a taken destination name
    // chains another " - 副本" (131.docx → 131 - 副本 → 131 - 副本 - 副本) —
    // for BOTH copy and move (move keep-both moves the source to the
    // suffixed name; nothing is lost). Each retry re-checks the CURRENT
    // directory state, not the original name.
    let dest = dest0
    const dot = dest.lastIndexOf('.')
    const ext = dot > dest.lastIndexOf('\\') && dot > dest.lastIndexOf('/') ? dest.slice(dot) : ''
    const stem = () => (ext ? dest.slice(0, dest.length - ext.length) : dest)
    try {
      for (;;) {
        await fs.access(dest)
        dest = `${stem()} - 副本${ext}`
      }
    } catch {
      /* name free — proceed */
    }
    try {
      if (copy) {
        await fs.cp(src, dest, { recursive: true })
      } else {
        await fs.rename(src, dest)
      }
      return { ok: true }
    } catch (e) {
      return fsFail(reasonOf(e))
    }
  }

  ipcMain.handle('fs:copy', (_e, src: unknown, targetDir: unknown) =>
    userCopyMove(true, src, targetDir))
  ipcMain.handle('fs:move', (_e, src: unknown, targetDir: unknown) =>
    userCopyMove(false, src, targetDir))

  // System-clipboard file bridge (Windows Explorer interop). Electron 44 maps
  // the 'text/uri-list' MIME type to the OS's native copied-files format
  // (CF_HDROP on Windows) in BOTH directions, so Explorer / WeCom / tree all
  // speak one format. Windows paths round-trip via pathToFileURL/fileURLToPath
  // (drive letters, percent-encoding, CJK names).
  ipcMain.handle('clip:readFiles', async (): Promise<{ paths: string[]; move: boolean }> => {
    try {
      const items = await clipboard.read()
      for (const item of items) {
        if (!item.types.includes('text/uri-list')) continue
        const blob = await item.getType('text/uri-list')
        const text = await blob.text()
        const paths = text
          .split(/\r?\n/)
          .map((u) => u.trim())
          .filter((u) => u.startsWith('file://'))
          .map((u) => {
            try {
              return fileURLToPath(u)
            } catch {
              return ''
            }
          })
          .filter((p): p is string => isAbsolute(p))
        // Cut-intent tracking is app-side (Electron 44 has no clipboard
        // readBuffer/writeBuffer for the OS 'Preferred DropEffect' format):
        // honor our own Ctrl+X only when the clipboard still holds exactly
        // what we put there — anything pasted over it (Explorer etc.) reads
        // as a plain copy.
        const same =
          clipEffectPaths.length === paths.length &&
          clipEffectPaths.every((p, i) => p.toLowerCase() === paths[i]?.toLowerCase())
        return { paths, move: clipEffect === 'move' && same }
      }
      return { paths: [], move: false }
    } catch {
      return { paths: [], move: false }
    }
  })
  // Cut-intent tracker for clip:readFiles (see its comment for why this is
  // app-side rather than an OS clipboard format).
  let clipEffect: 'copy' | 'move' = 'copy'
  let clipEffectPaths: string[] = []
  ipcMain.handle(
    'clip:writeFiles',
    async (_e, paths: unknown, effect: unknown): Promise<boolean> => {
      if (!Array.isArray(paths)) return false
      const list = paths.filter((p): p is string => typeof p === 'string' && isAbsolute(p))
      if (list.length === 0) return false
      try {
        await clipboard.write([
          new ClipboardItem({ 'text/uri-list': list.map((p) => pathToFileURL(p).href).join('\r\n') }),
        ])
        clipEffect = effect === 'move' ? 'move' : 'copy'
        clipEffectPaths = list
        return true
      } catch {
        return false
      }
    }
  )
  // Terminal paste. Read goes through main: it doesn't depend on the
  // renderer's clipboard permission/activation semantics, and it keeps the
  // text-clipboard surface beside clip:readFiles/clip:writeFiles.
  ipcMain.handle('clip:readText', async (): Promise<string> => {
    try {
      return await clipboard.readText()
    } catch (err) {
      console.warn('[clipboard] readText failed:', err)
      return ''
    }
  })

  // Rename: change *path*'s name to *newName* (same directory).
  ipcMain.handle('fs:rename', async (_e, path: unknown, newName: unknown) => {
    if (typeof path !== 'string' || typeof newName !== 'string' || !newName.trim()) return fsFail('io')
    const a = await resolveInsideWorkspace(path)
    if (!a.ok) return a
    const b = await resolveInsideWorkspace(join(dirname(path), newName.trim()))
    if (!b.ok) return b
    try {
      await fs.rename(a.real, b.real)
      return { ok: true }
    } catch (e) {
      return fsFail(reasonOf(e))
    }
  })
}

// The main window is created HIDDEN on launch and only shown once xihe serve
// is ready (status 'running') — so the user never waits on a "xihe启动中" UI.
// A safety timeout (SHOW_FORCED_AFTER_MS) guarantees we never trap them on a
// blank launch if serve is slow or crash-looping: better to surface the window
// with the bad status than leave nothing on screen.
let mainWin: BrowserWindow | null = null
let mainShown = false
const SHOW_FORCED_AFTER_MS = 12_000

/** Reveal the hidden main window once. Idempotent — called from the serve
 *  'running'/'errored' status push and the safety timeout alike. */
function maybeShowMain(): void {
  if (mainShown || !mainWin || mainWin.isDestroyed()) return
  // Maximize while still hidden so the first frame already has the final
  // bounds (maximizing after show flashes the 1280x820 default first).
  mainWin.maximize()
  mainWin.show()
  mainShown = true
}

function createWindow(): void {
  // Dev: app path = desktop/ project root. Absent in stripped-down layouts —
  // guard so the window still opens without an icon.
  const iconPath = join(app.getAppPath(), 'resources', 'icon.png')
  mainWin = new BrowserWindow({
    width: 1280,
    height: 820,
    minWidth: 960,
    minHeight: 600,
    show: false,
    autoHideMenuBar: true,
    backgroundColor: nativeTheme.shouldUseDarkColors ? '#0a0a0a' : '#f5f6f8',
    title: 'xihe',
    ...(existsSync(iconPath) ? { icon: iconPath } : {}),
    webPreferences: {
      preload: join(__dirname, '../preload/index.js'),
      sandbox: false,
      contextIsolation: true
    }
  })
  mainWin.on('closed', () => { mainWin = null; mainShown = false })

  // In-page find (Ctrl+F / F3 / Shift+F3): the renderer owns the search-bar
  // UI (app-styled) but findInPage/stopFindInPage live on webContents (main
  // side only, contextIsolation). forward:true on F3/Enter wraps around.
  mainWin.webContents.on('before-input-event', (e, input) => {
    if (input.type !== 'keyDown') return
    const ctrl = input.control || input.meta
    const wc = mainWin?.webContents
    if (!wc) return
    if (ctrl && input.key.toLowerCase() === 'f') {
      wc.send('find:open')
      e.preventDefault()
    } else if (input.key === 'F3') {
      wc.send('find:next', input.shift ? -1 : 1)
      e.preventDefault()
    }
  })

  // Match count (findInPage's async result) back to the find bar — without it
  // the user can't tell "no matches" from "matches exist but unrendered".
  mainWin.webContents.on('found-in-page', (_e, result) => {
    mainWin?.webContents.send('find:result', {
      ordinal: result.activeMatchOrdinal,
      matches: result.matches,
    })
  })

  // Search text in → webContents.findInPage; '' or missing → stopFindInPage
  // (clears Chromium's yellow highlights). findInPage highlights LIVE DOM
  // text only — collapsed trace cards / virtualized-off messages are not
  // searched until expanded/scroll-into-view (known limit).
  ipcMain.handle('find:start', (e, text: unknown, forward: unknown) => {
    const wc = mainWin?.webContents
    if (!wc) return null
    const q = typeof text === 'string' ? text : ''
    if (!q) {
      wc.stopFindInPage('clearSelection')
      return null
    }
    wc.findInPage(q, { forward: forward !== false, findNext: true })
    return null
  })
  ipcMain.handle('find:stop', () => {
    mainWin?.webContents.stopFindInPage('clearSelection')
    return null
  })

  // NOTE: no ready-to-show event consumed — reveal is driven by
  // did-finish-load (createWindow tail) + serve-status terminal states +
  // the 12s safety timeout, whichever lands first.
  mainWin.webContents.setWindowOpenHandler(({ url }) => {
    shell.openExternal(url)
    return { action: 'deny' }
  })

  // electron-vite: dev server URL in dev, built file in production.
  const devUrl = process.env['ELECTRON_RENDERER_URL']
  // Reveal as soon as the renderer has LOADED (not serve-ready): the React
  // UI renders immediately with its disconnected states ("xihe未连接，等待
  // 启动…" + empty lists), and serve data streams in when the link comes up.
  // Waiting for serve kept the window hidden 1-2s+ with nothing to show for
  // it; the UI is the loading state now.
  const t0 = Date.now()
  const logBoot = (m: string) => {
    try {
      appendFileSync(serveLogPath(), `[boot-probe] +${Date.now() - t0}ms ${m}\n`)
    } catch { /* best-effort */ }
  }
  mainWin.webContents.once('dom-ready', () => logBoot('renderer dom-ready'))
  // Reveal on ready-to-show (Chromium's FIRST COMPOSITED FRAME, not just
  // DOM-loaded): showing at did-finish-load flashes the system-white window
  // for the ~100-300ms before the compositor commits the dark content.
  // did-finish-load stays as the deferred-serve-spawn trigger only.
  const reveal = () => {
    logBoot('renderer ready-to-show — window SHOWN (first frame composited)')
    maybeShowMain()
  }
  mainWin.once('ready-to-show', reveal)
  mainWin.webContents.once('did-finish-load', () => {
    logBoot('renderer did-finish-load (deferred serve spawn fires here)')
  })
  // Fallbacks when ready-to-show never fires (hung compositor): the load
  // promise + terminal serve states + 12s timer still reveal.
  mainWin.webContents.once('did-finish-load', () => {
    setTimeout(() => { if (!mainShown) reveal() }, 1_000)
  })
  mainWin.once('closed', () => {
    mainWin?.off?.('ready-to-show', reveal)
  })
  if (devUrl) {
    void mainWin.loadURL(devUrl)
  } else {
    void mainWin.loadFile(join(__dirname, '../renderer/index.html'))
  }
}

app.whenReady().then(async () => {
  // 首启把内嵌 CLI 接入 PATH（幂等、容错、不阻塞），让终端能直接敲 `xihe`
  void ensureCliOnPath()
  // Windows toasts need an explicit AppUserModelId — without it main-process
  // Notifications (cron results etc.) silently no-op.
  app.setAppUserModelId('com.xihe.desktop')
  // Apply persisted theme BEFORE the first window so the splash background and
  // the renderer's prefers-color-scheme are right on the first frame.
  const settings = await readSettings()
  currentTheme = settings.theme
  currentLayoutMode = settings.layoutMode
  nativeTheme.themeSource = currentTheme
  // system mode: an OS theme flip changes the resolved appearance — re-push so
  // the Chrome (dark holds --force-dark-mode; light follows the OS) matches.
  nativeTheme.on('updated', () => {
    if (currentTheme === 'system') pushAppearance()
  })

  registerIpc()
  try {
    appendFileSync(serveLogPath(), '[boot-probe] app-ready: creating window\n')
  } catch { /* best-effort */ }
  createWindow() // hidden — revealed on renderer load (UI-first); serve data streams in

  // xfile:///<percent-encoded absolute path> → the local file (images + pdf).
  // The renderer encodes the whole path as one segment — a raw drive letter
  // (`C:`) would otherwise be swallowed as the URL host.
  protocol.handle('xfile', (req) => {
    const path = decodeURIComponent(new URL(req.url).pathname).replace(/^\//, '')
    if (!IMAGE_EXT.test(path) && !PDF_EXT.test(path))
      return new Response('images and pdf only', { status: 403 })
    return net.fetch(pathToFileURL(path).toString())
  })

  browserPanel = new BrowserPanelController({
    getBaseUrl: () => supervisor?.baseUrl() ?? 'http://127.0.0.1:7788',
    getWin: () => mainWin,
  })

  // serve spawns with no --config, so xihe resolves ~/.xihe-agent/config.yaml
  // (single source — no env injection; the panel edits that file directly via
  // the xiheConfig:save IPC). onStatus pushes state to the renderer AND reveals
  // the main window once serve is ready. start() is fire-and-forget.
  let lastServeState: XiheStatusState | null = null
  supervisor = new ServeSupervisor({
    onStatus: (s: XiheStatus) => {
      const wc = mainWin?.webContents
      if (wc && !wc.isDestroyed()) wc.send('xihe:status', s)
      // Reveal the window once serve is usable (or definitively broken —
      // including not_found, which never transitions to running) so what the
      // user sees is already ready, never a "starting" wait.
      if (s.state === 'running' || s.state === 'errored' || s.state === 'not_found') {
        maybeShowMain()
      }
      // A fresh serve has no snap state — re-snap the browser panel once it's
      // up (only on the transition; liveness re-emits running only on change).
      if (s.state === 'running' && lastServeState !== 'running') {
        browserPanel?.onServeRunning()
        // A fresh serve process lost the in-memory appearance too — re-push so
        // gateway-triggered Chrome launches keep matching the app's theme.
        pushAppearance()
      }
      lastServeState = s.state
    },
  })
  // Spawn serve AFTER the renderer has loaded: the python child's cold
  // start (dependency imports are CPU-heavy) competes with the renderer's
  // module fetch+parse for the same cores — launching both at once starved
  // the renderer 1-2s (measured: UI instant with the spawn suppressed,
  // slow with it enabled). The renderer's disconnected states cover the gap.
  const bootServe = () => { supervisor?.start() }
  if (mainWin?.webContents) {
    mainWin.webContents.once('did-finish-load', bootServe)
  } else {
    bootServe()
  }

  // Safety net: if serve hasn't reached 'running' by now (slow boot, or
  // crash-loop flapping), show the window anyway so the status is visible.
  setTimeout(() => maybeShowMain(), SHOW_FORCED_AFTER_MS)

  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) {
      createWindow()
      // Dock re-open after close: the user explicitly asked for the window, so
      // show it even if serve happens to be mid-(re)boot.
      maybeShowMain()
    }
  })
})

// Tree-kill the OWNED serve child on quit (adopted/dev serves are left alone).
// No preventDefault — we want the app to actually quit. stop() is idempotent.
app.on('before-quit', () => {
  browserPanel?.release()
  supervisor?.stop()
  // Owned shell sessions must not outlive the app.
  killAllTerminals()
})

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') app.quit()
})
