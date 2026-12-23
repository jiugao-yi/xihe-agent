// Cross-platform process-tree kill + port→PID lookup, used by ServeSupervisor
// (xihe serve).
//
// Why not `child.kill()`: on win32 Node only TerminateProcess'es the single
// PID. xihe's console_script trampoline spawns python as a child (would be
// orphaned), so a process-tree kill is required to actually clean up.

import { spawnSync, execSync, execFile } from 'child_process'

/** Best-effort kill of an entire process tree rooted at `pid`. Never throws.
 *  - Windows: `taskkill /PID <pid> /T /F` walks the tree.
 *  - POSIX:   `process.kill(-pid, 'SIGTERM')` (callers spawn `detached:true`
 *             so the child leads its own process group). */
export function killTree(pid: number | null | undefined): void {
  if (pid == null) return
  try {
    if (process.platform === 'win32') {
      // Synchronous on purpose: killTree runs from before-quit, and a
      // fire-and-forget taskkill is torn down with the exiting Electron
      // process before it finishes the tree — orphaning the serve child
      // (port still bound, ~/.xihe-agent still locked). Blocking ~1s at
      // quit is the price of a reliable kill.
      spawnSync('taskkill', ['/PID', String(pid), '/T', '/F'], {
        windowsHide: true,
        timeout: 10_000,
      })
    } else {
      process.kill(-pid, 'SIGTERM')
    }
  } catch {
    /* best effort — process may already be gone */
  }
}

/** Resolve the PID listening on `port`, or null. Used by ServeSupervisor to
 *  find a stale serve left on the port so it can kill+replace it with a fresh
 *  child. Best-effort — any error (command missing, no listener) → null, which
 *  the caller treats as "nothing to kill".
 *  - Windows: parse `netstat -ano` for the LISTENING line on `:port`. The port
 *    is matched with a word boundary so port 778 isn't confused with 7788.
 *  - POSIX:   `lsof -ti tcp:<port>` prints the PID directly.
 *
 *  The SYNC form is for the exit path (before-quit / circuit-breaker message)
 *  only. The boot/restart path must use the async form: on a busy machine the
 *  netstat execSync measured 2.5s of main-process freeze (2026-12-23 boot
 *  probes). The historical "async regressed" note was about lookup failures
 *  racing an unguarded boot — boot() now has the superseded() single-flight
 *  token, and the async variant awaits INSIDE that guard. */
export function findPidOnPort(port: number): number | null {
  try {
    if (process.platform === 'win32') {
      const out = execSync('netstat -ano', { windowsHide: true, encoding: 'utf8' })
      return parseNetstat(out, port)
    }
    const out = execSync(`lsof -ti tcp:${port}`, { encoding: 'utf8' })
    const first = Number(out.trim().split('\n')[0])
    return Number.isFinite(first) && first > 0 ? first : null
  } catch {
    return null
  }
}

/** Async twin of findPidOnPort — never blocks the main process. Use in boot/
 *  restart paths (callers are async and superseded-guarded). Returns ALL
 *  holders (a race can leave more than one; the sync single form is for
 *  display purposes only). */
export function findPidsOnPortAsync(port: number): Promise<number[]> {
  return new Promise((resolve) => {
    if (process.platform === 'win32') {
      execFile('netstat', ['-ano'], { windowsHide: true }, (err, stdout) => {
        if (err) return resolve([])
        resolve(parseNetstatPids(String(stdout), port))
      })
      return
    }
    execFile('lsof', ['-ti', `tcp:${port}`], {}, (err, stdout) => {
      if (err) return resolve([])
      resolve(String(stdout).trim().split('\n')
        .map((l) => Number(l))
        .filter((n) => Number.isFinite(n) && n > 0))
    })
  })
}

function parseNetstatPids(out: string, port: number): number[] {
  // ALL listening PIDs on the port — a restart-race can leave more than one
  // holder (external spawner + desktop child interleave). Killing only the
  // first leaves the survivor to 10048-loop the fresh child.
  const portRe = new RegExp(`:${port}\\b`)
  const pids = new Set<number>()
  for (const line of out.split(/\r?\n/)) {
    if (!line.includes('LISTENING') || !portRe.test(line)) continue
    const m = line.match(/(\d+)\s*$/)
    if (m) pids.add(Number(m[1]))
  }
  return [...pids]
}

function parseNetstat(out: string, port: number): number | null {
  const pids = parseNetstatPids(out, port)
  return pids[0] ?? null
}
