import { Terminal } from '@xterm/xterm'
import { FitAddon } from '@xterm/addon-fit'
import { attachTermClipboard } from './termClipboard'

/** The shared xterm view both terminal panels render into — one config so the
 *  local (ShellPanel) and remote (TerminalPanel) terminals look and behave
 *  identically, plus fit addon and clipboard wiring. The pty starts at 100×30
 *  and follows the viewer's fitted size via the panel's own resize transport. */
export function createTermView(
  host: HTMLElement,
  allowPaste: boolean
): { term: Terminal; fit: FitAddon; disposeClipboard: () => void } {
  const term = new Terminal({
    cols: 100,
    rows: 30,
    fontFamily: 'Consolas, "Courier New", monospace',
    fontSize: 12,
    cursorBlink: true,
    scrollback: 5000,
    theme: {
      background: '#0a0a0a',
      foreground: '#d4d4d4',
      cursor: '#d4d4d4',
      selectionBackground: '#64748b',
    },
  })
  const fit = new FitAddon()
  term.loadAddon(fit)
  term.open(host)
  const disposeClipboard = attachTermClipboard(term, host, allowPaste)
  return { term, fit, disposeClipboard }
}
