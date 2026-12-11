# 桌面会话状态重构 — 批 2/3 实施规格

（承接已完成的批 1：title_updated / activity_at 事件已落地，commit aa6c7f7。）

## 目标（来自设计评审，已与用户对齐）

消除"加小改动就出 bug"的结构根因：
1. 会话身份散在 5 张平行 map（conversations / sessions / convWorkspace / convSessionKeys / convSeqs）+ 3 个闭包集合——re-key/清理要在 ≥8 处手工同步
2. 生命周期（shell → materializing → live）靠 synced flag + convSessionKeys 有无 + materializing Map + localInflight 四个分散信号隐式推断
3. sync 是整表快照替换，与事件驱动互踩

## 批 2 —— ConvRecord 归一（本批，纯桌面，不改协议）

### 新内部真相

```ts
type ConvPhase = 'shell' | 'materializing' | 'live'

interface ConvRecord {
  id: string                 // live: server session_key；shell: 'local-<uid>'，永不参与事件路由
  phase: ConvPhase
  title: string              // 初始 '新对话'
  activityAt?: string        // 排序真相：事件 activity_at / sync 行 updated_at 取新
  running?: boolean
  workspaceId?: string       // 本地 seed（create 参数）；live 后由 sync 行 workspace_id 采纳
  sessionKey?: string        // live 后 = id；shell 期 undefined，不做 sentinel
  lastSeq?: number
  messages?: Message[]       // null = 未加载（lazy refetch）；shell 期 = []
  createInFlight?: Promise<void>   // materializing 段的 POST /convs（双发守卫）
  ownTurn?: boolean          // 本端发起的 turn 在途（原 localInflight 语义）
  lastSeenTurnId?: string    // 跨端 turn_start 去重（原 seenTurnStarts）
}
```

### 归一 store 与投影

- `state.convs: Record<string, ConvRecord>` 是唯一写者目标
- **写原语只有一个**：`mutateConv(id, fn: (r: ConvRecord) => ConvRecord | null)`（null = 删除记录）——内部完成：convs 更新 + 派生投影刷新（见下）+ persistWs 触发
- **re-key 只有一个点**：`materializeConv(shellId, created)`——整条 record 搬家换 id，从 5 处手工同步变搬一个对象。投影层同步换键。
- 旧公开字段变**派生 selector**（组件零改动，批 2 验收后批 4 再删）：
  - `conversations` → `Object.values(convs)` 映射成 ConvMeta（{id, title, updatedAt: activityAt, synced: phase==='live', running}）
  - `convWorkspace` → 投影 {id: workspaceId}
  - `convSessionKeys` → 投影 {id: sessionKey}（仅 live）
  - `convSeqs` → 投影 {id: lastSeq}
  - `sessions` → 投影 {id: messages}（批 2 先保留 sessions 为独立 map 与 convs 并行——messages 是最大字段，迁移放批 3；批 2 的 ConvRecord.messages 留 undefined 不用）
- 闭包集合归位：`materializing` Map、`seenTurnStarts` Map、`localInflight` Set 的**语义**并入 record（createInFlight / lastSeenTurnId / ownTurn）；批 2 允许闭包与 record 并存过渡（读 record 优先），批 4 删闭包。

### 逐块迁移写者（本批完成）

- `newConversationAsync` → `mutateConv`（插入 shell record）
- `sendMessage` 物化分支 → `materializeConv`（唯一 re-key）+ phase 状态机（shell→materializing→live，失败回 shell + 错误气泡）
- `deleteConversation` → `mutateConv(id, () => null)`（记录删除即全投影清理——幽灵行整类消失）
- `renameConversation` / `bindConversationWorkspace` / `setConvRunning` / `bumpActivity` / title_updated 事件 → `mutateConv`
- `syncConversations` merge → 写 convs（live 补/改、server 没有的 live 行删除；不覆盖事件已写的 title/activity/running——字段级取新）
- `handleEvent` 的 turn_start/complete/error meta 面 → `mutateConv`（messages 面仍走原 sessions map 路径）

### 硬性验收（回归清单，全部必须过）

1. 新对话点 N 次再关闭 → DB 无空行、侧栏无残留（幽灵行）
2. 新对话置顶（shell 恒组首；materialize 后按 activityAt）
3. 首条消息发送 → 物化换 id，事件流/消息正常，标题经 title_updated 即时出现
4. 双击快速发送（慢网络模拟：POST delay）→ 单个 server 行
5. 发送期间切换会话 → 选择不被拉回
6. sync 与物化并发（注入事件触发 sync）→ 无双行
7. 删除会话 → conversations/convWorkspace/convSessionKeys/convSeqs 投影全部清净
8. 排序：turn_start/complete 事件后立即归位，不再抖动
9. 现有 pytest 全绿（内核未动）+ tsc 0 错 + npm run dev 手测冒烟

### 实施纪律

- 每个写者迁移后立即跑 tsc；全部完成后跑回归清单（可在 store 层写最小测试：mock serveClient 的 fetch/ws，直接断言 convs 状态机迁移——报告建议的测试基座，批 2 必须建立）
- 不动：Message 类型、trace 层、批 1 已交付的事件消费逻辑语义
- 兼容投影是过渡手段：**禁止新代码直接读 5 张旧 map**（新代码一律读 convs / ConvRecord）

## 批 3 —— sessions 并入 + 守卫简化（本批实施规格）

批 2 已落地（commit 56ddea3）：convs/ConvRecord/mutateConv/materializeConv/投影/测试基座。批 3 目标：

### 3.1 messages 归位
- `state.sessions: Record<string, Message[]>` 删除；消息住 `record.messages`（undefined = 未加载）
- `sessions` 变投影（与批 2 的其他投影同批生成）——消费方（ChatPanel 等经 `useStore(s => s.sessions[...])`）零改动
- trimSessions 改 per-conv `messages = undefined`（LRU：保护 active 与 ownTurn 的记录）
- patchPending/refetchConv/loadActiveHistory/rollbackAndSend/settleDroppedTurn/handleEvent 的 messages 写全部经 mutateConv；re-key（materialize）天然带消息搬家

### 3.2 守卫简化（状态机判断替代地鼠补丁）
- refetchConv 的 localTurn 守卫 → `record.ownTurn`
- loadActiveHistory 的 post-await 三重守卫 → phase/active 判断
- settleDroppedTurn 尾部配对补偿 → 按 phase 判（materializing 段乐观行幸免于快照替换）
- patchPending 的"无 bubble 凭空造" fallback 保留（跨端事件仍需要）

### 3.3 验收
- 批 2 的 12 个 vitest 用例全过（必要时随接口微调断言，语义不得放宽）
- 新增用例：refetch 竞态（ownTurn 时不覆盖）、trim 后重开懒加载、删除记录后消息不可达（无泄漏引用）
- tsc 0 错 + npm run build 成功 + pytest 749（内核未动）
- 组件零改动（messages 经投影消费）

### 3.4 纪律
- 不改 serveClient/协议；不动批 1 事件消费语义
- 仍不 commit（统一验收提交）

## 批 4 —— 收尾（实施规格）

- 启动链编排：App mount 的三个并发 useEffect（hydrateWorkspaceStore / connectServe / hydrateXiheConfig+theme）中会话相关者改**单链 async**（hydrate → connect → sync → activate restored），消灭 hydrate 竞态重放段
- persistWs/windowRecordOf 改读 convs（投影已同批一致）
- 删除兼容投影层中已无消费方的项（逐个 grep 消费方，仍有消费方的不删、注明）
- 回归：vitest 全过 + 启动竞态新用例（restored conv 激活且 attach）+ build/pytest

