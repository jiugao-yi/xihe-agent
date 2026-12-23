// ServeSupervisor — the main process owns the `xihe serve` child lifecycle.
//
// Per [[0026]] the desktop ships xihe as a *built-in* agent: the user never
// runs `xihe serve` and never sees the word "serve" in the UI. This module is
// the single chokepoint that makes that true: it spawns / health-checks /
// restarts / kills the serve child, and reports process-level status to the
// renderer over the `xihe:status` IPC channel.
//
// 认领制（serve 本就是多端复用的共享资源）：boot 先探活——端口上有健康的
// xihe 就直接采用（adopted，owned=false），不管它是谁拉的（gateway 的
// serve_spawn / 手动 xihe serve 同样用）；端口上没有才 spawn 自己的 child
// （owned=true）。自动路径永不 kill；唯一 kill 入口是显式重启（设置面板
// 「重启xihe」→ 强制杀 holder + 拉自己的，保证新代码生效）。多端并发
// spawn 由端口天然仲裁：绑定输家 10048 退出，下一次 boot 探活到赢家的
// serve → 认领，收敛。adopted serve 死了且 ~10s 无人拉起 → 桌面升级为
// owner 自己 spawn（单端场景自愈）。
//
// Status contract lives here (canonical); preload + renderer/lib/desktop.ts
// redeclare the same shape across the bundle boundary (preload and the renderer
// browser bundle can't import from main).

import { spawn, type ChildProcess } from 'child_process'
import { createServer } from 'net'
import { join, isAbsolute } from 'path'
import {
  createWriteStream, statSync, renameSync, unlinkSync, type WriteStream,
} from 'fs'
import { killTree, findPidOnPort, findPidsOnPortAsync } from './proc'
import { desktopDataDir } from './dataDir'

export type XiheStatusState = 'starting' | 'running' | 'stopped' | 'errored' | 'not_found'

export interface XiheStatus {
  state: XiheStatusState
  /** true = we spawned it; false = adopted an external/dev serve. Drives
   *  whether we kill on quit and whether restart is our job. */
  owned: boolean
  version: string | null
  host: string
  port: number
  pid?: number | null
  /** human detail (esp. on errored). */
  message?: string
}

interface Health {
  ok: boolean
  version: string
}

// Readiness (just-spawned → first /health): tight poll, short fetch timeout,
// give up flagging `errored` after this many ms (liveness then keeps watching).
const READINESS_INTERVAL_MS = 400
const READINESS_TIMEOUT_MS = 30_000
const READINESS_FETCH_MS = 1_000
// Steady-state liveness: infrequent poll, longer fetch timeout (a half-open
// TCP slot can otherwise hang ~20s — AbortController caps it; 5s also covers
// the serve-side SQLite busy_timeout=5s worst case).
const LIVENESS_INTERVAL_MS = 6_000
const LIVENESS_FETCH_MS = 5_000
// One missed probe ≠ dead: serve's single event loop is routinely blocked a
// few seconds by sync handlers (SQLite writes, disk scans, CDP probe) while a
// turn is running. Only report stopped after N consecutive misses (~18s); a
// real process exit is reported by the child 'exit' handler within seconds.
const LIVENESS_FAIL_THRESHOLD = 3
// Adopted serve dropped: re-probe this often (don't spawn our own — the dev is
// probably restarting it; racing for the port would double-spawn).
const ADOPT_REPROBE_MS = 3_000
// Backoff cadence (ms) for owned-child restart after an unexpected exit.
const BACKOFF_MS = [1_000, 2_000, 5_000]
// Circuit breaker: after this many consecutive spawn/readiness failures we
// STOP auto-retrying and park in `errored` with the last stderr tail attached
// — an infinite retry loop (port 7788 stuck bound by a half-killed old serve,
// or a config.yaml that crashes serve at boot) otherwise reads as an eternal
// "xihe未就绪" with no way to see why. A manual restart() (or a successful
// boot) resets the counter.
const MAX_RESTART_FAILURES = 6
// serve.log rotation threshold — at open, an oversized log is renamed to
// serve.log.old (dropping any previous .old) so the file can't grow forever.
const SERVE_LOG_MAX_BYTES = 5 * 1024 * 1024
// Boot-stderr ring buffer: cap both the chunk count and the rendered tail so
// an exit-before-ready dump never grows unbounded (it is raw, unbounded stream
// data; the steady-state log stays capped by SERVE_LOG_MAX_BYTES).
const STDERR_TAIL_CHUNKS = 64
const STDERR_TAIL_CHARS = 8 * 1024

export interface ServeSupervisorOptions {
  host?: string
  port?: number
  bin?: string
  onStatus?: (s: XiheStatus) => void
}

/**
 * Resolve the `xihe serve` binary the desktop supervises.
 * Priority: explicit opts.bin / XIHE_BIN → bundled CLI shipped inside the
 * packaged app (extraResources → <resources>/bin/xihe/xihe[.exe]) → PATH `xihe`.
 * The bundled CLI makes the packaged desktop self-contained: end users get a
 * working agent without pre-installing the Python package.
 */
function resolveXiheBin(explicit?: string): string {
  if (explicit) return explicit
  const exe = process.platform === 'win32' ? 'xihe.exe' : 'xihe'
  const bundled = join(
    (process as unknown as { resourcesPath?: string }).resourcesPath ?? '',
    'bin',
    'xihe',
    exe,
  )
  try {
    if (bundled && statSync(bundled).isFile()) return bundled
  } catch {
    /* dev mode / no bundled CLI — fall through to PATH */
  }
  return 'xihe'
}

/** Where spawn stderr/stdout lands (~/.xihe-desktop/serve.log). The
 *  not_found status card offers to open it for the cmd.exe error text. */
export function serveLogPath(): string {
  return join(desktopDataDir(), 'serve.log')
}

export class ServeSupervisor {
  private readonly host: string
  private readonly port: number
  private readonly bin: string
  private readonly onStatus: (s: XiheStatus) => void
  private status: XiheStatus
  private child: ChildProcess | null = null
  private owned = false
  private stopped = false
  private timer: ReturnType<typeof setTimeout> | null = null
  private backoffIdx = 0
  private restartFailures = 0
  /** boot 单飞令牌：递增序号，旧 boot 在 await 点检测到被替代即中止 */
  private bootSeq = 0
  private lastExitDetail = ''
  private livenessFailures = 0
  /** consecutive adoptReprobe misses — 认领的 serve 死亡升级 spawn 的计数 */
  private adoptFailures = 0
  private readinessDeadline = 0
  /** Dev convenience: --force-restart-serve on Electron argv → always
   *  forceOwn (kill whatever serves, spawn our own) so `npm run dev:restart`
   *  runs the current code instead of adopting a stale serve. */
  private forceSpawn = false
  private logStream: WriteStream | null = null
  // Boot-time stderr capture (see pipeLogs): the serve child's stderr is only
  // mirrored while it has not yet reported ready, as a last-resort record of
  // "python wouldn't start". Once ready, the child's own agent-serve.log owns
  // all run-time logging — the desktop stops duplicating it. stderrTail keeps
  // the most recent bytes so an exit-before-ready can dump the real cause.
  private bootReady = false
  private stderrTail: (() => string) | null = null

  constructor(opts: ServeSupervisorOptions = {}) {
    this.host = opts.host ?? '127.0.0.1'
    this.port = opts.port ?? 7788
    this.bin = resolveXiheBin(opts.bin ?? process.env.XIHE_BIN)
    // `npm run dev:restart` → electron-vite forwards this flag on Electron's
    // argv (via ELECTRON_CLI_ARGS) — always forceOwn so dev runs current code
    // instead of adopting a stale serve.
    this.forceSpawn = process.argv.includes('--force-restart-serve')
    this.onStatus = opts.onStatus ?? (() => {})
    this.status = {
      state: 'starting',
      owned: false,
      version: null,
      host: this.host,
      port: this.port,
      pid: null,
      message: '正在启动xihe…',
    }
  }

  /** Latest status snapshot — the renderer pulls this on mount to cover the
   *  pre-`did-finish-load` window where pushes may be dropped. */
  snapshot(): XiheStatus {
    return { ...this.status }
  }

  /** Base URL for direct HTTP calls into the serve child (browser-panel snap
   *  uses the /browser/* endpoints; the renderer stays on serveClient). */
  baseUrl(): string {
    return `http://${this.host}:${this.port}`
  }

  /** Entry point. Fire-and-forget from `app.whenReady` (never awaited there) —
   *  the initial probe + spawn run asynchronously. */
  start(): void {
    this.writeLine('[boot-probe] supervisor.start() — begin boot')
    void this.boot()
  }

  /** Restart the serve so config.yaml edits take effect (serve reads config
   *  only at boot). Called from the `serve:restart` IPC when the user hits
   *  重启xihe in the config panel — the ONLY kill path (认领制下自动路径
   *  永不 kill，包括 adopted serve）。forceOwn boot: probe → kill whatever
   *  holds the port → wait for release → spawn our own child. */
  restart(): void {
    if (this.stopped) return
    this.clearTimer()
    this.restartFailures = 0
    this.backoffIdx = 0
    this.owned = false
    this.child = null
    this.emit('starting', { message: '正在重启xihe以应用配置…', version: null })
    void this.boot(true)
  }

  private async boot(forceOwn = false): Promise<void> {
    // 单飞令牌：restart() 与 scheduleRestart（child 退出）可能并发触发两个
    // boot——旧 boot 在每个 await 点被新 boot 作废，杜绝双 spawn 绑定赛跑
    // （实测双 boot 各 spawn 一个 child，输家 10048 退出，刷出 WS 重连风暴）。
    const seq = ++this.bootSeq
    // 认领制：端口上有健康的 xihe（谁拉的都一样）→ 直接采用，不杀不抢；
    // 端口上没有（或显式重启 / dev forceSpawn）→ spawn 自己的 child。
    const superseded = () => this.stopped || seq !== this.bootSeq
    if (this.forceSpawn) forceOwn = true
    const h = await this.probe(READINESS_FETCH_MS)
    this.writeLine(`[boot-probe] probe -> ${h ? `healthy(v${h.version})` : 'absent'}${forceOwn ? ' forceOwn' : ''}`)
    if (superseded()) return
    if (h && !forceOwn) {
      this.owned = false
      this.child = null
      this.emit('running', { version: h.version, message: undefined })
      this.scheduleLiveness()
      return
    }
    if (h) {
      this.writeLine('[boot-probe] forceOwn: killing existing serve...')
      await this.killExistingServe()
      this.writeLine('[boot-probe] forceOwn: entering waitForPortFree')
      const freed = await this.waitForPortFree()
      this.writeLine(`[boot-probe] forceOwn: waitForPortFree -> ${freed}`)
      if (superseded()) return
      if (this.stopped) return
      // Kill didn't take (holder still healthy at the deadline) — spawning
      // would 10048-loop into the restart backoff. Adopt the survivor and
      // surface the failure instead.
      if (!freed) {
        this.owned = false
        this.child = null
        this.emit('running', {
          version: h.version,
          message: '重启失败：旧 xihe 进程未能停止（端口仍被占用），已继续使用现有实例',
        })
        this.scheduleLiveness()
        return
      }
    }
    this.spawnChild()
  }

  /** Kill whatever xihe serve(s) hold our port (best-effort). Only called
   *  after /health confirmed a xihe is there, so we never kill an unrelated
   *  app. ALL holders die: a restart-race can leave more than one (external
   *  spawner + desktop child interleave) — killing only the first leaves the
   *  survivor to 10048-loop every fresh child (2026-12-23 settings-restart
   *  storm: two listeners, one killed, new child bounced 16 cycles).
   *  Async: the netstat lookup measured 2.5s on a busy machine — execSync
   *  froze the main process that long; the async form only awaits inside
   *  boot()'s superseded guard. */
  private async killExistingServe(): Promise<void> {
    this.writeLine('[boot-probe] killExistingServe: locating pid...')
    const pids = await findPidsOnPortAsync(this.port)
    if (pids.length) {
      this.writeLine(`[boot-probe] killExistingServe: taskkill tree pids=${pids.join(',')}`)
      for (const pid of pids) killTree(pid)
      this.writeLine('[boot-probe] killExistingServe: taskkill returned')
    } else {
      this.writeLine('[boot-probe] killExistingServe: NO PID found on port!')
    }
  }

  /** Wait until the killed serve is really gone before spawning the fresh
   *  child. TWO conditions, not one: /health silent (app gone) AND a trial
   *  bind succeeds (kernel socket released — Windows lingers the listening
   *  socket ~500ms after taskkill; a child spawned into that window dies
   *  10048, the 2026-12-21 dev:restart loop). Returns false when /health
   *  STILL answers at the deadline — the kill didn't take (taskkill failed
   *  or findPidOnPort missed), and the caller must not spawn into the
   *  live serve. */
  private async waitForPortFree(): Promise<boolean> {
    const deadline = Date.now() + 5_000
    let iter = 0
    for (;;) {
      const h = await this.probe(READINESS_FETCH_MS)
      if (!h && (await this.trialBind())) return true
      iter += 1
      if (iter <= 3 || iter % 10 === 0)
        this.writeLine(`[boot-probe] waitForPortFree iter=${iter}: health=${!!h} waiting...`)
      if (Date.now() > deadline) return !h
      await new Promise((r) => setTimeout(r, 200))
    }
  }

  /** Trial-bind the port and release immediately — true iff the kernel will
   *  let a fresh listener bind it. SO_REUSEADDR semantics differ per OS;
   *  Node's listen() matches what a real server would face closely enough
   *  for this gate (Windows blocks a second bind while the dead owner's
   *  socket lingers, which is exactly the race being detected). */
  private trialBind(): Promise<boolean> {
    return new Promise((resolve) => {
      const srv = createServer()
      srv.once('error', () => resolve(false))
      srv.once('listening', () => srv.close(() => resolve(true)))
      srv.listen(this.port, this.host)
    })
  }

  private spawnChild(): void {
    if (this.stopped) return
    this.writeLine('[boot-probe] spawnChild — spawning xihe serve')
    this.owned = true
    this.livenessFailures = 0
    this.emit('starting', { message: '正在启动xihe…', version: null })

    const args = ['serve', '--host', this.host, '--port', String(this.port)]
    // On Windows, spawning `xihe` needs PATHEXT resolution → shell. An absolute
    // XIHE_BIN is spawned directly (predictable, no transient cmd.exe). With
    // shell, the command must be ONE string — an args array + shell trips
    // Node's DEP0190 (unescaped concat); args here are fixed literals anyway.
    const useShell = process.platform === 'win32' && !isAbsolute(this.bin)
    const command = useShell ? [this.bin, ...args].join(' ') : this.bin
    let child: ChildProcess
    try {
      child = spawn(command, useShell ? undefined : args, {
        shell: useShell,
        windowsHide: true,
        // POSIX: new process group so `kill(-pid)` reaches any subprocess;
        // Windows kills via `taskkill /T` instead (detached irrelevant there).
        detached: process.platform !== 'win32',
        env: { ...process.env },
      })
    } catch (e) {
      this.emit('errored', { message: `无法启动xihe：${errMsg(e)}` })
      this.scheduleRestart()
      return
    }
    this.child = child
    this.bootReady = false
    this.stderrTail = null
    this.pipeLogs(child)

    // With shell:true a missing binary does NOT fire 'error' — cmd.exe runs,
    // prints "'xihe' 不是内部或外部命令" to stderr, exits 1. Sniff for that
    // so the exit handler can distinguish "xihe 未安装" (terminal, no retry)
    // from a crash worth backing off on.
    let binMissing = false
    // cmd.exe writes the localized "not recognized" message in the OEM
    // codepage (GBK on zh-CN Windows), not UTF-8 — decode both, match either.
    const gbkDecoder = new TextDecoder('gbk')
    child.stderr?.on('data', (d: Buffer | string) => {
      if (typeof d === 'string') {
        if (d.includes('不是内部或外部命令') || d.includes('is not recognized')) {
          binMissing = true
        }
        return
      }
      const u8 = d.toString('utf8')
      if (u8.includes('不是内部或外部命令') || u8.includes('is not recognized')) {
        binMissing = true
        return
      }
      try {
        if (gbkDecoder.decode(d).includes('不是内部或外部命令')) {
          binMissing = true
        }
      } catch {
        /* no gbk in ICU — utf8 path already covers English locales */
      }
    })

    child.on('exit', (code, signal) => {
      if (this.stopped) return // expected — we killed it on quit
      if (!this.owned) return // not ours to manage
      this.child = null
      // Died before readiness → boot stderr is the only copy of the cause
      // (no agent-serve.log exists for a process that never came up). Dump its
      // tail into serve.log so the crash stays diagnosable.
      if (!this.bootReady) {
        if (binMissing) {
          // Retrying can't help until the user installs xihe — park in not_found
          // (restart()/a fresh launch re-probes PATH).
          this.emit('not_found', { message: this.notFoundMessage() })
          return
        }
        try {
          if (this.stderrTail) {
            const tail = this.stderrTail()
            if (tail) this.writeLine(`serve died before ready; boot stderr tail: ${tail}`)
          }
        } catch {
          /* best-effort */
        }
      } else {
        // A ready child that later died already logged its run in
        // agent-serve.log — the desktop only records the exit itself.
        this.writeLine(`serve exited: code=${code} signal=${signal ?? ''}`)
      }
      this.lastExitDetail = `exit code=${code} signal=${signal ?? ''}`
      this.emit('stopped', {
        message: `xihe进程退出（${this.lastExitDetail}），将重启…`,
        version: null,
      })
      this.scheduleRestart()
    })
    child.on('error', (e) => {
      if (this.stopped) return
      this.child = null
      const m = errMsg(e)
      if (/ENOENT|not found/i.test(m)) {
        this.emit('not_found', { message: this.notFoundMessage() })
        return
      }
      this.lastExitDetail = m
      this.emit('errored', { message: `xihe启动失败：${m}` })
      this.scheduleRestart()
    })

    // Readiness: poll /health until it answers or the deadline passes.
    this.readinessDeadline = Date.now() + READINESS_TIMEOUT_MS
    this.scheduleReadiness()
  }

  private notFoundMessage(): string {
    return this.bin === 'xihe'
      ? '未找到 xihe 命令 — 先 pip install -e . （或设 XIHE_BIN 指向可执行文件），再点「重启xihe」'
      : `XIHE_BIN 指向的 ${this.bin} 不存在 — 修正环境变量后点「重启xihe」`
  }

  private scheduleReadiness(): void {
    // Central single-timer-slot guard: a reschedule AFTER an await must not
    // clobber a restart timer the exit handler armed when child went null.
    if (this.owned && !this.child) return
    this.setTimer(() => void this.readinessTick(), READINESS_INTERVAL_MS)
  }

  private async readinessTick(): Promise<void> {
    if (this.stopped) return
    // child===null on an owned serve → the exit handler armed a restart; any
    // rescheduling here would clobber that single-timer-slot restart.
    if (this.owned && !this.child) return
    const h = await this.probe(READINESS_FETCH_MS)
    if (this.stopped) return
    // Post-await re-check: a probe in flight when the child died must not
    // emit 'running' or reset the restart-failure breaker for a dead process.
    if (this.owned && !this.child) return
    if (h) {
      // /health answers ≠ MY child is up: another endpoint's serve (gateway
      // spawn) also answers. Gate on child LIVENESS — shell-spawn makes
      // child.pid the cmd.exe wrapper, so PID equality can never work. A
      // child that lost the bind race exits (10048) within moments; a dead
      // child must not reset the restart breaker (the exit handler owns the
      // restart and boot() takes the port back).
      if (this.child && (this.child.killed || this.child.exitCode !== null)) {
        return
      }
      this.backoffIdx = 0
      this.livenessFailures = 0
      this.restartFailures = 0
      // First readiness: stop mirroring boot stderr — a healthy child owns its
      // run-time log now. Record the boundary once (not on later liveness
      // confirmations of the same process).
      if (!this.bootReady) {
        this.bootReady = true
        this.writeLine(`serve ready on http://${this.host}:${this.port} (${h.version}) — runtime log: agent-serve.log`)
      }
      this.emit('running', { version: h.version, message: undefined })
      this.scheduleLiveness()
      return
    }
    if (Date.now() > this.readinessDeadline) {
      // Gave up waiting for readiness. Don't kill — hand off to liveness: if the
      // child is just slow it'll flip to running; if it died the exit handler
      // already scheduled a restart.
      this.emit('errored', {
        message: `xihe启动超时（${READINESS_TIMEOUT_MS / 1000}s 内未就绪）`,
      })
      // child===null → the exit handler owns the lifecycle and armed a restart;
      // rescheduling liveness would clobber that timer (single timer slot).
      if (this.child) this.scheduleLiveness()
      return
    }
    this.scheduleReadiness()
  }

  private scheduleLiveness(): void {
    // Same central guard as scheduleReadiness (single timer slot).
    if (this.owned && !this.child) return
    this.setTimer(() => void this.livenessTick(), LIVENESS_INTERVAL_MS)
  }

  private async livenessTick(): Promise<void> {
    if (this.stopped) return
    // Same single-timer-slot rule as readinessTick: while child===null the
    // exit handler owns the lifecycle and its restart timer must survive.
    if (this.owned && !this.child) return
    const h = await this.probe(LIVENESS_FETCH_MS)
    if (this.stopped) return
    // Post-await re-check (probe raced the exit handler): without it a stale
    // OK resets the restart-failure breaker and the circuit never opens.
    if (this.owned && !this.child) return
    if (h) {
      // Same misattribution gate as readinessTick: a dying child (bind lost,
      // exit handler about to fire) must not read a foreign holder's /health
      // as its own liveness — that resets the breaker and defeats the circuit.
      if (this.child && (this.child.killed || this.child.exitCode !== null)) {
        return
      }
      this.backoffIdx = 0
      this.restartFailures = 0
      if (this.status.state !== 'running') {
        this.emit('running', { version: h.version, message: undefined })
      }
      this.scheduleLiveness()
      return
    }
    // /health failed.
    this.livenessFailures += 1
    const judged = this.livenessFailures >= LIVENESS_FAIL_THRESHOLD
    if (this.owned) {
      // Owned but unresponsive. If the process is still alive it may recover
      // (and if it's actually dead, the exit handler owns the restart).
      if (judged && this.child && !this.child.killed && this.status.state !== 'stopped') {
        this.emit('stopped', {
          message: `xihe连续${this.livenessFailures}次未响应 /health（约${Math.round(
            (this.livenessFailures * LIVENESS_INTERVAL_MS) / 1000,
          )}s），等待恢复…`,
          version: null,
        })
      }
      // child===null → the exit handler armed a restart; rescheduling
      // liveness here would clobber that pending restart timer (single
      // timer slot) and the supervisor would probe a dead port forever.
      if (this.child) this.scheduleLiveness()
    } else {
      // Adopted external serve dropped — don't spawn over the dev's port; just
      // re-probe slowly until it comes back.
      if (judged) {
        if (this.status.state !== 'stopped') {
          this.emit('stopped', { message: 'xihe未运行，等待…', version: null })
        }
        this.setTimer(() => void this.adoptReprobe(), ADOPT_REPROBE_MS)
      } else {
        this.scheduleLiveness()
      }
    }
  }

  private async adoptReprobe(): Promise<void> {
    if (this.stopped) return
    const h = await this.probe(READINESS_FETCH_MS)
    if (this.stopped) return
    if (h) {
      this.adoptFailures = 0
      this.livenessFailures = 0
      this.emit('running', { version: h.version, message: undefined })
      this.scheduleLiveness()
    } else {
      this.adoptFailures += 1
      if (this.adoptFailures >= 3) {
        // adopted serve 死了 ~10s 仍无人拉起——升级为 owner 自己 spawn
        // （单端场景自愈；多端场景若另一端也拉了，绑定输家下一次 boot 认领）。
        this.adoptFailures = 0
        this.owned = true
        void this.boot()
        return
      }
      this.setTimer(() => void this.adoptReprobe(), ADOPT_REPROBE_MS)
    }
  }

  private scheduleRestart(): void {
    if (this.stopped) return
    this.restartFailures += 1
    if (this.restartFailures >= MAX_RESTART_FAILURES) {
      // Circuit open: stop the infinite retry loop. Surface the last failure
      // with a stderr tail from serve.log so the user (or the settings panel)
      // can see the real cause — a stuck port (old serve not fully dead) or a
      // config.yaml that crashes serve at boot.
      const tail = this.logTail()
      // 熔断时端口上若仍有非自己 child 的 xihe（绑定竞争的赢家），明示——
      // 这不是"修好了"，是别人的 serve 在占位。
      const holder = findPidOnPort(this.port)
      const holderHint = holder
        ? `端口 ${this.port} 被外部 xihe 进程（PID ${holder}）占用 — 已停止自动替换。`
        : ''
      this.emit('errored', {
        message:
          `xihe连续${this.restartFailures}次启动失败，已停止自动重启。${holderHint}` +
          (tail ? `\n最近日志：${tail}` : ''),
        version: null,
      })
      return
    }
    const delay = BACKOFF_MS[Math.min(this.backoffIdx, BACKOFF_MS.length - 1)]
    this.backoffIdx += 1
    this.setTimer(() => {
      if (this.stopped) return
      // Re-boot (probe → kill any holder → spawn), not a bare spawnChild: a
      // child that lost a bind race to another endpoint's serve would 10048
      // forever against the surviving holder — boot() takes the port back.
      void this.boot()
    }, delay)
  }

  /** Best-effort tail of serve.log (last ~600 chars, single line) for the
   *  circuit-breaker message. */
  private logTail(): string {
    try {
      const { readFileSync } = require('fs') as typeof import('fs')
      const raw = readFileSync(serveLogPath(), 'utf8')
      const tail = raw.slice(-600).replace(/\s+/g, ' ').trim()
      return tail || ''
    } catch {
      return ''
    }
  }

  /** Idempotent. Called from `before-quit`. Tree-kills the owned child; leaves
   *  an adopted external serve alone. */
  stop(): void {
    if (this.stopped) return
    this.stopped = true
    this.clearTimer()
    if (this.owned && this.child) {
      killTree(this.child.pid)
      this.child = null
    }
    this.logStream?.end()
    this.logStream = null
  }

  private setTimer(fn: () => void, ms: number): void {
    this.clearTimer()
    this.timer = setTimeout(fn, ms)
  }

  private clearTimer(): void {
    if (this.timer) {
      clearTimeout(this.timer)
      this.timer = null
    }
  }

  private emit(state: XiheStatusState, patch: Partial<XiheStatus> = {}): void {
    this.status = {
      ...this.status,
      state,
      owned: this.owned,
      pid: this.owned ? (this.child?.pid ?? null) : null,
      ...patch,
    }
    // Desktop owns serve.log — record each of its own status transitions here
    // (this is the front end logging the front end). Message only when present
    // so repetitive re-confirmations of the same state stay one line.
    if (patch.message) {
      this.writeLine(`[${state}] ${patch.message}`)
    }
    this.onStatus(this.snapshot())
  }

  /** GET /health with a hard timeout. Validates the body shape (not just HTTP
   *  200) so a different app squatting the port isn't mistaken for xihe. */
  private async probe(timeoutMs: number): Promise<Health | null> {
    const url = `http://${this.host}:${this.port}/health`
    const ctrl = new AbortController()
    const t = setTimeout(() => ctrl.abort(), timeoutMs)
    try {
      const r = await fetch(url, { signal: ctrl.signal })
      if (!r.ok) { void r.body?.cancel(); return null }
      const j = (await r.json()) as unknown
      if (
        j &&
        typeof j === 'object' &&
        (j as { ok?: unknown }).ok === true &&
        typeof (j as { version?: unknown }).version === 'string'
      ) {
        return { ok: true, version: (j as { version: string }).version }
      }
      return null
    } catch {
      return null // unreachable / timeout / malformed — all "not up"
    } finally {
      clearTimeout(t)
    }
  }

  /** Capture only the serve child's boot-time stderr into serve.log.
   *
   *  No stdout mirroring: a running serve owns every line of its own running
   *  log in agent-serve.log, so duplicating the console here would double it
   *  (and at a different, date-less format). The one thing the desktop must
   *  retain is the "python wouldn't start" case — a child that dies before
   *  readiness has no agent-serve.log to read, and its cmd/import stderr is
   *  the only diagnostic. So stderr is mirrored only while `bootReady` is
   *  false; the tail is kept either way so an exit-before-ready can dump it.
   *  Best-effort; the stream opens once per app run (see openLogStream). */
  private pipeLogs(child: ChildProcess): void {
    try {
      if (!this.logStream) this.logStream = this.openLogStream()
      const buf: Buffer[] = []
      child.stderr?.on('data', (d: Buffer | string) => {
        buf.push(d as Buffer)
        if (buf.length > STDERR_TAIL_CHUNKS) buf.shift()
        if (!this.bootReady) {
          this.logStream?.write(d)
        }
      })
      this.stderrTail = () => Buffer.concat(buf).toString('utf8').slice(-STDERR_TAIL_CHARS)
    } catch {
      /* logging is best-effort */
    }
  }

  /** Append one line written by the desktop process itself (a status
   *  transition, spawn/crash/health) to serve.log — this is the "front end
   *  logs its own behavior" surface. Never mixes bytes from the child. */
  private writeLine(msg: string): void {
    try {
      if (!this.logStream) this.logStream = this.openLogStream()
      this.logStream.write(`[${new Date().toISOString()}] ${msg}\n`)
    } catch {
      /* logging is best-effort */
    }
  }

  private openLogStream(): WriteStream {
    const path = serveLogPath()
    try {
      if (statSync(path).size > SERVE_LOG_MAX_BYTES) {
        try {
          unlinkSync(`${path}.old`)
        } catch {
          /* no previous rotation — fine */
        }
        renameSync(path, `${path}.old`)
      }
    } catch {
      /* fresh file / stat race — just append */
    }
    const s = createWriteStream(path, { flags: 'a' })
    s.write(`\n--- xihe serve ${new Date().toISOString()} ---\n`)
    return s
  }
}

function errMsg(e: unknown): string {
  return e instanceof Error ? e.message : String(e)
}
