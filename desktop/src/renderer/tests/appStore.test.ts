// Store-layer test harness for 批 2/3: drives the real appStore against a
// fake serve — fetch is intercepted for /health /sessions /convs; WS event
// frames are injected through the connectStream mock. State-machine
// assertions run directly against useStore.getState().convs (messages live
// on the record since 批 3; `sessions` is a read-only projection).

import { beforeEach, describe, expect, it, vi } from 'vitest'

// ---- environment shims (must land before importing appStore) ----
// desktop.ts reads window.desktop at module level; persist.ts only wraps it.
const desktopStub = {
  windowsLoad: vi.fn(async (): Promise<{ windows: { id: string; workspaceId: string | null; convId: string | null; tabsByWorkspace: Record<string, { tabs: string[]; active: string | null }> }[] }> => ({ windows: [] })),
  windowsSave: vi.fn(async () => undefined),
  xiheConfigLoad: vi.fn(async () => ({})),
  settingsLoad: vi.fn(async () => ({ theme: 'dark', layoutMode: 'chat' })),
  notify: vi.fn(),
}
;(globalThis as unknown as { window: unknown }).window = { desktop: desktopStub }

// serveClient mock: record + reply per HTTP call; connectStream gives a
// controllable fake stream whose frames funnel into the app's event handler.
type HttpHandler = (
  path: string,
  init?: { body?: unknown },
) => Promise<unknown>

let httpHandler: HttpHandler = async () => null

const fakeStream = {
  frames: [] as Array<(e: unknown) => void>,
  attach: vi.fn(),
  sendTurn: vi.fn(() => true),
  interrupt: vi.fn(),
  steer: vi.fn(),
  approve: vi.fn(),
  answerClarify: vi.fn(),
  isOpen: vi.fn(() => true),
  close: vi.fn(),
}
let onEvent: ((e: unknown) => void) | null = null

vi.mock('../src/lib/serveClient', async () => {
  return {
    getHealth: async () => httpHandler('/health'),
    listSessions: async () => {
      const r = (await httpHandler('/sessions')) as { sessions?: unknown[] } | null
      return (r?.sessions ?? []) as never[]
    },
    listWorkspaces: async () => httpHandler('/workspaces'),
    createConversation: async (body?: unknown) => httpHandler('/convs', { body }),
    deleteSession: async () => httpHandler('/delete'),
    setConversationTitle: async () => httpHandler('/title'),
    regenerateConversationTitle: async () => httpHandler('/title/regenerate'),
    getHistory: async () => {
      const r = (await httpHandler('/history')) as { messages?: unknown[] } | null
      return (r ?? { messages: [] }) as never
    },
    truncateConversation: async () => httpHandler('/truncate'),
    resetSession: async () => httpHandler('/reset'),
    setConvWorkspace: async () => httpHandler('/workspace'),
    connectStream: async (handler: (e: unknown) => void, onStatus: (c: boolean) => void) => {
      onEvent = handler
      onStatus(true)
      return fakeStream
    },
    listMcp: async () => [],
    listSkills: async () => [],
    listCron: async () => ({ jobs: [], scheduler: null }),
    getTrace: async () => ({ trace: [] }),
    getConvTiming: async () => null,
  }
})

const { useStore } = await import('../src/appStore')

const T0 = '2025-01-01 10:00:00'
const T1 = '2025-01-01 11:00:00'
const KEY = 'agent:main:ns:dm:chat1'

function createReply(session_key: string, updated_at?: string) {
  return { session_key, title: null, session_id: 's1', updated_at: updated_at ?? null }
}
function fire(e: Record<string, unknown>) {
  onEvent?.(e)
}

beforeEach(() => {
  vi.clearAllMocks()
  onEvent = null
  httpHandler = async () => null
  useStore.setState({
    convs: {},
    conversations: [],
    convWorkspace: {},
    convSessionKeys: {},
    sessions: {},
    activeConvId: null,
    serveConnected: false,
    workspaces: [],
    activeWorkspaceId: null,
  })
})

/** Bring the store to "connected with an open stream": real connectServe over
 *  the mocked health/fetch/WS. syncConversations' /sessions and history fetch
 *  go to the CURRENT httpHandler — set it before calling. */
async function connectedServe() {
  httpHandler = async (path) => {
    if (path === '/health')
      return { ok: true, version: 'v', service: 's', model: 'm', capabilities: [] }
    if (path === '/sessions') return { sessions: [] }
    return null
  }
  await useStore.getState().connectServe()
}

describe('批 2 回归 1/2: 新对话 shell —— 不发 POST、无残留', () => {
  it('点 N 次新对话产生 N 个 shell record，全部无 server 行、无 POST', async () => {
    httpHandler = vi.fn(async () => null)
    const ids: string[] = []
    for (let i = 0; i < 3; i++) {
      ids.push((await useStore.getState().newConversationAsync())!)
    }
    const s = useStore.getState()
    expect(Object.keys(s.convs).length).toBe(3)
    for (const id of ids) {
      expect(s.convs[id].phase).toBe('shell')
      expect(s.convs[id].title).toBe('新对话')
    }
    // 投影同步：3 条 conversation、synced=false、无 sessionKey/seq
    expect(s.conversations.length).toBe(3)
    expect(s.conversations.every((c) => !c.synced)).toBe(true)
    expect(Object.keys(s.convSessionKeys).length).toBe(0)

    // 逐个删除（本地 shell 不走 DELETE）→ 全投影清净
    httpHandler = async () => ({ deleted: true })
    for (const id of ids) await useStore.getState().deleteConversation(id)
    const after = useStore.getState()
    expect(Object.keys(after.convs).length).toBe(0)
    expect(after.conversations.length).toBe(0)
    expect(after.convWorkspace).toEqual({})
    expect(after.convSessionKeys).toEqual({})
  })
})

describe('批 2 回归 3/4/5: 首条消息物化', () => {
  it('send → POST /convs（带 workspace）→ re-key → 事件路由到新 id', async () => {
    const shellId = (await useStore.getState().newConversationAsync())!
    await connectedServe()
    let createdCount = 0
    let sendKey: string | undefined
    fakeStream.sendTurn.mockImplementation((...args: unknown[]) => {
      sendKey = args[0] as string
      return true
    })
    httpHandler = async (path) => {
      if (path === '/convs') {
        createdCount++
        return createReply(KEY, T0)
      }
      return null
    }
    await useStore.getState().sendMessage('你好')
    const s = useStore.getState()
    expect(createdCount).toBe(1)
    expect(s.convs[KEY].phase).toBe('live')
    expect(s.convs[KEY].sessionKey).toBe(KEY)
    expect(s.convs[shellId]).toBeUndefined()
    // 选择跟随（用户仍在 shell 上）
    expect(s.activeConvId).toBe(KEY)
    // sendTurn 用的是物化后的 id
    expect(sendKey).toBe(KEY)
    // optimistic 气泡 re-key 到 sessions[KEY]
    expect(s.sessions[KEY].length).toBe(2)
    expect(s.sessions[KEY][0].content).toBe('你好')

    // title_updated 两段推送：provisional（开场行）先落，refined 后到覆盖；
    // 用户改名（titleProvisional 清除）后 refined 不得覆盖
    fire({ type: 'title_updated', session_key: KEY, title: '招呼临时', provisional: true })
    expect(useStore.getState().convs[KEY].title).toBe('招呼临时')
    expect(useStore.getState().convs[KEY].titleProvisional).toBe(true)
    fire({ type: 'title_updated', session_key: KEY, title: '招呼记录', provisional: false })
    expect(useStore.getState().convs[KEY].title).toBe('招呼记录')
    expect(useStore.getState().convs[KEY].titleProvisional).toBe(false)
    expect(useStore.getState().conversations.find((c) => c.id === KEY)?.title).toBe('招呼记录')
    // 用户改名后事件不再覆盖（rename 先落 server——mock /title 成功——
    // 失败时 rename 直接 return，本地也不改，所以这里必须让 POST 成功）
    httpHandler = async (path) => (path === '/title' ? { ok: true } : null)
    await useStore.getState().renameConversation(KEY, '手动名')
    fire({ type: 'title_updated', session_key: KEY, title: '又生成', provisional: false })
    expect(useStore.getState().convs[KEY].title).toBe('手动名')
    expect(useStore.getState().convs[KEY].titleProvisional).toBe(false)
  })

  it('慢网络双击发送 → 单个 server 行，且两条消息都可达（F1 回归）', async () => {
    const shellId = (await useStore.getState().newConversationAsync())!
    await connectedServe()
    let createdCount = 0
    let resolveCreate: ((v: unknown) => void) | null = null
    const sentKeys: (string | undefined)[] = []
    fakeStream.sendTurn.mockImplementation((...args: unknown[]) => {
      sentKeys.push(args[0] as string | undefined)
      return true
    })
    httpHandler = async (path) => {
      if (path === '/convs') {
        createdCount++
        await new Promise((r) => (resolveCreate = r))
        return createReply(KEY, T0)
      }
      return null
    }
    const first = useStore.getState().sendMessage('第一条')
    // 第二次点击在 POST 在途时进来 → 等同一个 createInFlight，不重发 POST。
    // 先让两个 send 都跑到各自的 await（first: POST gate，second: waiter）。
    const second = useStore.getState().sendMessage('第二条')
    await new Promise((r) => setTimeout(r, 0))
    // release the pending create → handler returns createReply → materialize
    resolveCreate!({})
    await Promise.all([first, second])
    await new Promise((r) => setTimeout(r, 0))
    expect(createdCount).toBe(1)
    const s = useStore.getState()
    expect(s.convs[KEY].phase).toBe('live')
    expect(s.convs[shellId]).toBeUndefined()
    // F1：两条消息都必须以物化后的 id 发出（keyless/壳 id 发送 = 静默丢失）
    expect(sentKeys).toHaveLength(2)
    expect(sentKeys[0]).toBe(KEY)
    expect(sentKeys[1]).toBe(KEY)
    // 两条消息都进了物化后的会话（无静默丢失）
    expect(s.sessions[KEY].filter((m) => m.role === 'user').map((m) => m.content))
      .toEqual(['第一条', '第二条'])
  })

  it('POST 失败 → 回 shell + 错误气泡，不发 turn', async () => {
    const shellId = (await useStore.getState().newConversationAsync())!
    await connectedServe()
    httpHandler = async () => null // create fails
    await useStore.getState().sendMessage('你好')
    const s = useStore.getState()
    expect(s.convs[shellId].phase).toBe('shell')
    expect(s.convs[shellId].createInFlight).toBeUndefined()
    const msgs = s.sessions[shellId]
    expect(msgs.some((m) => m.error)).toBe(true)
    expect(fakeStream.sendTurn).not.toHaveBeenCalled()
  })

  it('发送期间切换会话 → 选择不被拉回', async () => {
    // three shells; send from the middle one, switch to the first mid-POST
    const stay = (await useStore.getState().newConversationAsync())!
    const sendShell = (await useStore.getState().newConversationAsync())!
    const third = (await useStore.getState().newConversationAsync())!
    expect(useStore.getState().activeConvId).toBe(third)
    useStore.setState({ activeConvId: sendShell })
    await connectedServe()
    expect(useStore.getState().activeConvId).toBe(sendShell)
    httpHandler = async (path) => {
      if (path === '/convs') {
        // POST in flight: user switches away during the await
        useStore.getState().selectConversation(stay)
        return createReply(KEY, T0)
      }
      return null
    }
    await useStore.getState().sendMessage('你好')
    // Materialize swapped the shell's record but NOT the user's selection.
    expect(useStore.getState().activeConvId).toBe(stay)
    expect(useStore.getState().convs[KEY].phase).toBe('live')
  })
})

describe('批 2 回归 6: sync 与物化并发 → 无双行', () => {
  it('物化后 sync 到同一 server 行 → 单条 record', async () => {
    const shellId = (await useStore.getState().newConversationAsync())!
    await connectedServe()
    httpHandler = async (path) => {
      if (path === '/convs') return createReply(KEY, T0)
      if (path === '/sessions')
        return { sessions: [{ session_key: KEY, title: null, updated_at: T1, msg_count: 2 }] }
      return null
    }
    await useStore.getState().sendMessage('你好')
    await useStore.getState().refreshConversation()
    const s = useStore.getState()
    expect(Object.keys(s.convs).length).toBe(1)
    expect(s.conversations.length).toBe(1)
    expect(s.conversations[0].id).toBe(KEY)
    expect(s.conversations[0].synced).toBe(true)
    expect(s.activeConvId).toBe(KEY)
  })

  it('P1: sync rows 落后于物化（GET 先于 POST 到达）→ live conv 不被丢弃', async () => {
    const shellId = (await useStore.getState().newConversationAsync())!
    await connectedServe()
    // POST /convs succeeds and materializes the shell; the CONCURRENT
    // /sessions snapshot predates it (GET lost the race server-side) —
    // rows carry nothing. The live record must survive the merge.
    httpHandler = async (path) => {
      if (path === '/convs') return createReply(KEY, T0)
      if (path === '/sessions') return { sessions: [] }
      return null
    }
    const sendP = useStore.getState().sendMessage('你好')
    // fire the racing sync while the POST is in flight; its rows were
    // fetched before the server saw the create
    const syncP = useStore.getState().syncConversations()
    await Promise.all([sendP, syncP])
    const s = useStore.getState()
    // survived the merge (not dropped by the live-row sweep)
    expect(s.convs[KEY]).toBeDefined()
    expect(s.convs[KEY].phase).toBe('live')
    expect(s.conversations.some((c) => c.id === KEY)).toBe(true)
    // messages intact (own open chat must not go blank)
    expect(s.sessions[KEY].length).toBe(2)
    // next sync (server caught up) merges cleanly, no duplicate
    httpHandler = async (path) => {
      if (path === '/convs') return createReply(KEY, T0)
      if (path === '/sessions')
        return { sessions: [{ session_key: KEY, title: null, updated_at: T1, msg_count: 2 }] }
      return null
    }
    await useStore.getState().syncConversations()
    expect(Object.keys(useStore.getState().convs).length).toBe(1)
  })
})

describe('批 2 回归 7: 删除 live 会话 → 全投影清净', () => {
  it('delete live conv', async () => {
    const shellId = (await useStore.getState().newConversationAsync())!
    await connectedServe()
    httpHandler = async (path) => {
      if (path === '/convs') return createReply(KEY, T0)
      if (path === '/delete') return { deleted: true }
      return null
    }
    await useStore.getState().sendMessage('你好')
    fire({ type: 'turn_start', turn_id: 't1', session_key: KEY, activity_at: T1 })
    await useStore.getState().deleteConversation(KEY)
    const s = useStore.getState()
    expect(s.convs[KEY]).toBeUndefined()
    expect(s.conversations).toEqual([])
    expect(s.convWorkspace).toEqual({})
    expect(s.convSessionKeys).toEqual({})
    expect(s.sessions[KEY]).toBeUndefined()
  })
})

describe('批 2 回归 8: 排序随事件即时归位', () => {
  it('turn_start/complete 的 activity_at 驱动排序，不回卷', async () => {
    await connectedServe()
    httpHandler = async (path) => {
      if (path === '/sessions')
        return {
          sessions: [
            { session_key: 'kA', title: 'A', updated_at: T0, msg_count: 1 },
            { session_key: 'kB', title: 'B', updated_at: T1, msg_count: 1 },
          ],
        }
      return null
    }
    // refreshConversation targets the active conv — pick one first.
    useStore.setState({ activeConvId: 'kA' })
    await useStore.getState().refreshConversation()
    let s = useStore.getState()
    expect(s.conversations.map((c) => c.id)).toEqual(['kB', 'kA'])
    // kB 有了新活动 → 仍在前；kA 的事件活动晚于快照 → kA 归位到前
    fire({ type: 'turn_start', turn_id: 't1', session_key: 'kA', activity_at: '2025-01-01 12:00:00' })
    s = useStore.getState()
    expect(s.conversations.map((c) => c.id)).toEqual(['kA', 'kB'])
    // 一次旧快照 sync 不得回卷事件已写的 activity
    await useStore.getState().refreshConversation()
    expect(useStore.getState().conversations.map((c) => c.id)).toEqual(['kA', 'kB'])
  })

  it('complete 清 running 并结算 ownTurn', async () => {
    await connectedServe()
    httpHandler = async (path) => {
      if (path === '/sessions')
        return { sessions: [{ session_key: KEY, title: 'x', updated_at: T0, msg_count: 1 }] }
      return null
    }
    await useStore.getState().refreshConversation()
    useStore.setState({
      sessions: { [KEY]: [{ id: 'm1', role: 'assistant', content: '', pending: true }] },
    })
    useStore.setState((s) => ({
      convs: { ...s.convs, [KEY]: { ...s.convs[KEY], ownTurn: true, running: true,
        messages: [{ id: 'm1', role: 'assistant', content: '', pending: true }] } },
    }))
    fire({ type: 'complete', turn_id: 't1', session_key: KEY, text: 'ok', activity_at: T1 })
    const s = useStore.getState()
    expect(s.convs[KEY].running).toBeUndefined()
    expect(s.convs[KEY].ownTurn).toBeUndefined()
    expect(s.convs[KEY].activityAt).toBe(T1)
    expect(s.convs[KEY].messages![0].pending).toBe(false)
  })
})

describe('投影一致性', () => {
  it('mutateConv 后 conversations/convWorkspace/convSessionKeys 同步', async () => {
    const shellId = (await useStore.getState().newConversationAsync({ workspaceId: 'ws1' }))!
    let s = useStore.getState()
    expect(s.convWorkspace[shellId]).toBe('ws1')
    expect(s.conversations.find((c) => c.id === shellId)?.synced).toBe(false)

    await connectedServe()
    httpHandler = async (path) => {
      if (path === '/convs') return createReply(KEY, T0)
      return null
    }
    await useStore.getState().sendMessage('hi')
    s = useStore.getState()
    expect(s.convWorkspace[KEY]).toBe('ws1')
    expect(s.convSessionKeys[KEY]).toBe(KEY)
    expect(s.conversations.find((c) => c.id === KEY)?.synced).toBe(true)

    // 事件 seq 进 record——经 50ms delta flush 缓冲（每事件 mutateConv 会
    // 重建全投影 + IPC persist，per-chunk 税已移除），flush 后落定
    fire({ type: 'text_delta', turn_id: 't', session_key: KEY, text: 'x', seq: 5 })
    expect(useStore.getState().convs[KEY].lastSeq).toBeUndefined()
    await new Promise((r) => setTimeout(r, 80))
    expect(useStore.getState().convs[KEY].lastSeq).toBe(5)

    // 改绑定 → 投影换键
    useStore.setState({ workspaces: [{ id: 'ws2', name: 'w2', workdir: 'd' }] })
    useStore.getState().bindConversationWorkspace(KEY, 'ws2')
    expect(useStore.getState().convWorkspace[KEY]).toBe('ws2')
    useStore.getState().bindConversationWorkspace(KEY, null)
    expect(useStore.getState().convWorkspace[KEY]).toBeUndefined()
  })

  it('重命名（shell 与 live 各一路径）', async () => {
    const shellId = (await useStore.getState().newConversationAsync())!
    await useStore.getState().renameConversation(shellId, '我的草稿')
    expect(useStore.getState().conversations[0].title).toBe('我的草稿')

    await connectedServe()
    httpHandler = async (path) => {
      if (path === '/convs') return createReply(KEY, T0)
      if (path === '/title') return { ok: true }
      return null
    }
    await useStore.getState().sendMessage('hi')
    await useStore.getState().renameConversation(KEY, '正式名')
    expect(useStore.getState().convs[KEY].title).toBe('正式名')
  })

  it('openConversationInWorkspace 复用空 shell / 新建即绑定', async () => {
    useStore.setState({ workspaces: [{ id: 'ws1', name: 'w', workdir: 'd' }] })
    await useStore.getState().openConversationInWorkspace('ws1')
    let s = useStore.getState()
    const first = s.activeConvId!
    expect(s.convs[first].workspaceId).toBe('ws1')
    // 再点一次：空 shell 复用，不叠加
    await useStore.getState().openConversationInWorkspace('ws1')
    s = useStore.getState()
    expect(Object.keys(s.convs).length).toBe(1)
    expect(s.activeConvId).toBe(first)
  })
})

describe('批 3: messages 归位 + 守卫简化', () => {
  /** live conv with loaded messages (one settled exchange) */
  async function liveConv(messages: unknown[] = [
    { id: 'u1', role: 'user', content: 'hi', ts: T0 },
    { id: 'a1', role: 'assistant', content: 'ok', ts: T0 },
  ]) {
    httpHandler = async (path) => {
      if (path === '/health')
        return { ok: true, version: 'v', service: 's', model: 'm', capabilities: [] }
      if (path === '/sessions')
        return { sessions: [{ session_key: KEY, title: 'x', updated_at: T0, msg_count: 2 }] }
      if (path === '/history') return { messages }
      return null
    }
    await useStore.getState().connectServe()
    // connectServe fires sync+load without awaiting (void); let the chain land
    await new Promise((r) => setTimeout(r, 0))
    await useStore.getState().refreshConversation()
    return useStore.getState().convs[KEY]
  }

  it('refetch 竞态：ownTurn 在途时快照不覆盖乐观行', async () => {
    await liveConv()
    // user sends mid-refetch: optimistic pair appended, ownTurn set
    useStore.setState({ activeConvId: KEY })
    // simulate a send in flight on KEY
    useStore.setState((s) => ({
      convs: {
        ...s.convs,
        [KEY]: {
          ...s.convs[KEY],
          ownTurn: true,
          messages: [
            ...(s.convs[KEY].messages ?? []),
            { id: 'u2', role: 'user', content: '第二条', ts: T1 },
            { id: 'a2', role: 'assistant', content: '', pending: true },
          ],
        },
      },
    }))
    const before = useStore.getState().convs[KEY].messages!
    await useStore.getState().refreshConversation() // refetchConv guarded
    const after = useStore.getState().convs[KEY].messages!
    expect(after).toBe(before)
    expect(after.some((m) => m.pending)).toBe(true)
  })

  it('trim 后重开 → 懒加载恢复消息', async () => {
    await liveConv()
    expect(useStore.getState().convs[KEY].messages!.length).toBe(2)
    // force-evict (simulate trim: messages = undefined, the projection
    // follows in the same set — trimSessions writes exactly this)
    useStore.setState((s) => ({
      convs: { ...s.convs, [KEY]: { ...s.convs[KEY], messages: undefined } },
      sessions: {},
    }))
    expect(useStore.getState().sessions[KEY]).toBeUndefined()
    // reopen: selectConversation triggers lazy loadActiveHistory
    useStore.setState({ activeConvId: KEY })
    await useStore.getState().selectConversation(KEY)
    await new Promise((r) => setTimeout(r, 50))
    expect(useStore.getState().convs[KEY].messages!.length).toBe(2)
    // projection serves the refetched list
    expect(useStore.getState().sessions[KEY].length).toBe(2)
  })

  it('删除记录后消息不可达（无泄漏引用）', async () => {
    await liveConv()
    expect(useStore.getState().sessions[KEY]).toBeDefined()
    httpHandler = async (path) => {
      if (path === '/delete') return { deleted: true }
      return null
    }
    await useStore.getState().deleteConversation(KEY)
    const s = useStore.getState()
    expect(s.convs[KEY]).toBeUndefined()
    expect(s.sessions[KEY]).toBeUndefined()
    // a late event for the deleted conv routes nowhere (no record, no bubble)
    fire({ type: 'text_delta', turn_id: 't', session_key: KEY, text: 'x', seq: 9 })
    expect(useStore.getState().sessions[KEY]).toBeUndefined()
    expect(Object.keys(useStore.getState().convs).length).toBe(0)
  })
})

describe('批 4: 启动链编排', () => {
  it('bootstrapSession: hydrate → connect → 激活 restored conv（load + attach）', async () => {
    desktopStub.windowsLoad.mockResolvedValue({
      windows: [{ id: 'main', workspaceId: null, convId: KEY, tabsByWorkspace: {} }],
    })
    httpHandler = async (path) => {
      if (path === '/health')
        return { ok: true, version: 'v', service: 's', model: 'm', capabilities: [] }
      if (path === '/sessions')
        return { sessions: [{ session_key: KEY, title: 'x', updated_at: T0, msg_count: 2 }] }
      if (path === '/history')
        return { messages: [{ id: 'u1', role: 'user', content: 'hi' }] }
      return null
    }
    await useStore.getState().bootstrapSession()
    const s = useStore.getState()
    expect(s.activeConvId).toBe(KEY)
    expect(s.convs[KEY].phase).toBe('live')
    // activated: transcript loaded AND event stream attached under the server key
    expect(s.convs[KEY].messages!.length).toBe(1)
    expect(s.sessions[KEY].length).toBe(1)
    expect(fakeStream.attach).toHaveBeenCalledWith(KEY, KEY, undefined)
  })

  it('restored conv 已不存在 → 自动选最近会话，restored 不复活', async () => {
    desktopStub.windowsLoad.mockResolvedValue({
      windows: [{ id: 'main', workspaceId: null, convId: 'agent:main:ns:dm:gone', tabsByWorkspace: {} }],
    })
    httpHandler = async (path) => {
      if (path === '/health')
        return { ok: true, version: 'v', service: 's', model: 'm', capabilities: [] }
      if (path === '/sessions')
        return { sessions: [{ session_key: KEY, title: 'x', updated_at: T0, msg_count: 1 }] }
      if (path === '/history') return { messages: [] }
      return null
    }
    await useStore.getState().bootstrapSession()
    expect(useStore.getState().activeConvId).toBe(KEY)
    expect(Object.keys(useStore.getState().convs)).toEqual([KEY])
  })

  it('并发 sync 不双跑（in-flight 合并）', async () => {
    await connectedServe()
    let fetches = 0
    let release: ((v: unknown) => void) | null = null
    httpHandler = async (path) => {
      if (path === '/sessions') {
        fetches++
        await new Promise((r) => (release = r))
        return { sessions: [{ session_key: KEY, title: 'x', updated_at: T0, msg_count: 1 }] }
      }
      return null
    }
    const a = useStore.getState().syncConversations()
    const b = useStore.getState().syncConversations()
    release!(null)
    await Promise.all([a, b])
    // one /sessions fetch for the overlapping pair (the queued follow-up, if
    // any, fires only 300ms later and finds the same rows)
    expect(fetches).toBe(1)
    expect(Object.keys(useStore.getState().convs).length).toBe(1)
  })
})
