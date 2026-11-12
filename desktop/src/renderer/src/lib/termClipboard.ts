import type { Terminal } from '@xterm/xterm'
import { desktop } from './desktop'
import { copyText } from './clipboard'

/** Terminal clipboard interaction shared by both viewers so the local
 *  (ShellPanel) and remote (TerminalPanel) terminals behave the same — xterm
 *  ships none, and unintercepted Ctrl+C reaches the pty as SIGINT even with a
 *  selection. Keys match ev.code (physical), so non-Latin layouts work.
 *  Paste goes through term.paste (newline normalization + bracketed-paste
 *  wrapping) → onData, so each panel keeps its own transport (local pty /
 *  ssh stream); allowPaste=false for read-only viewers (agent conv/proc
 *  channels). Returns a disposer for the host-level contextmenu listener. */
export function attachTermClipboard(
  term: Terminal,
  host: HTMLElement,
  allowPaste: boolean
): () => void {
  // Async continuations (clipboard IPC round-trip) can resolve after the
  // panel effect tore the terminal down — every entry point checks this.
  let disposed = false
  // Selection cleared after a successful copy (Windows Terminal semantics) —
  // otherwise it survives streaming output and every later Ctrl+C is swallowed.
  const doCopy = async (): Promise<void> => {
    if (disposed) return
    const sel = term.getSelection()
    if (sel && (await copyText(sel))) term.clearSelection()
  }
  const doPaste = async (): Promise<void> => {
    if (disposed) return
    if (!allowPaste) return
    try {
      const text = await desktop.clipReadText()
      if (text) term.paste(text)
    } catch {
      /* clipboard unavailable — nothing to paste */
    }
  }
  term.attachCustomKeyEventHandler((ev) => {
    if (ev.type !== 'keydown') return true
    const code = ev.code
    const ctrl = ev.ctrlKey && !ev.altKey
    // preventDefault before returning false: xterm's false path skips its own
    // preventDefault, so Chromium would run the native paste/copy on the
    // helper textarea and xterm's paste listener delivers the text a second time.
    if (ctrl && code === 'KeyC' && term.hasSelection()) {
      ev.preventDefault()
      void doCopy()
      return false
    }
    if (ctrl && code === 'Insert') {
      ev.preventDefault()
      void doCopy()
      return false
    }
    if (!allowPaste) return true
    if (ctrl && code === 'KeyV') {
      ev.preventDefault()
      void doPaste()
      return false
    }
    if (ev.shiftKey && !ev.ctrlKey && !ev.altKey && code === 'Insert') {
      ev.preventDefault()
      void doPaste()
      return false
    }
    return true
  })
  // Capture phase: on macOS xterm's contextmenu handler
  // (rightClickSelectsWord) rewrites the selection to the word under the
  // cursor — it must not run before the selection is read.
  const onCtx = (e: MouseEvent): void => {
    e.preventDefault()
    if (term.hasSelection()) void doCopy()
    else if (allowPaste) void doPaste()
    else term.write('\x1b[90m只读频道：选中内容后右键可复制\x1b[0m\r\n')
  }
  host.addEventListener('contextmenu', onCtx, true)
  return () => {
    disposed = true
    host.removeEventListener('contextmenu', onCtx, true)
  }
}
