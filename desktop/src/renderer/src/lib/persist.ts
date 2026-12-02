// Persistence for workspace entities + per-conversation bindings, backed by a
// plaintext JSON file at ~/.xihe-desktop/workspaces.json (read/written through
// the desktop IPC bridge in main — the renderer never touches the filesystem).
// The file is pretty-printed so it's easy to inspect or hand-edit.
//
// One file holds all desktop view state, split by ownership:
//   { "workspaces": Workspace[], "convWorkspace": Record<convId, workspaceId>,
//     "windows": [{id, workspaceId, convId, tabs, active}] }
//
// The binding map is deliberately separate from ConvMeta because
// syncConversations rebuilds ConvMeta from the server on every
// select/connect/turn-complete; keeping bindings here means they survive those
// rebuilds by construction — there is nothing on ConvMeta to drop.

import { desktop, type WindowState, type WindowStore } from './desktop'
export type { WindowStore }

/** Load + defensively validate the store file. Missing/corrupt → empty. */
export async function loadWindowStore(): Promise<WindowStore> {
  const data = await desktop.windowsLoad()
  const windows: WindowState[] = []
  if (Array.isArray(data?.windows)) {
    for (const w of data.windows) {
      if (!w || typeof w !== 'object' || typeof w.id !== 'string') continue
      const tabsByWorkspace: WindowState['tabsByWorkspace'] = {}
      const tbw = w.tabsByWorkspace
      if (tbw && typeof tbw === 'object') {
        for (const [k, rec] of Object.entries(tbw)) {
          const r = rec as { tabs?: unknown; active?: unknown } | null
          if (!r || typeof r !== 'object') continue
          tabsByWorkspace[k] = {
            tabs: Array.isArray(r.tabs)
              ? r.tabs.filter((p): p is string => typeof p === 'string')
              : [],
            active: typeof r.active === 'string' ? r.active : null,
          }
        }
      }
      windows.push({
        id: w.id,
        workspaceId: typeof w.workspaceId === 'string' ? w.workspaceId : null,
        convId: typeof w.convId === 'string' ? w.convId : null,
        tabsByWorkspace,
      })
    }
  }
  return { windows }
}

/** Persist the layout (main writes atomically). Fire-and-forget at call sites:
 *  in-memory state is the UI's source of truth; the file is the persisted copy. */
export async function saveWindowStore(data: WindowStore): Promise<void> {
  await desktop.windowsSave(data)
}
