---
type: insight
title: 三端会话打通——hub-and-spoke 架构定调（已实施）
slug: 0060_unified-session-hub-architecture
tags:
  - architecture
  - sessions
  - gateway
  - serve
  - cli
status: active
created: 2026-10-22
updated: 2026-12-14
confidence: high
derived_from:
  - wiki/concepts/0011_gateway-architecture.md
  - wiki/concepts/0024_desktop-serve-protocol.md
  - wiki/concepts/0031_workspace-cwd-binding.md
  - wiki/concepts/0048_sessions-messages-reset.md
  - wiki/concepts/0052_three-mode-architecture.md
related_stories: []
supersedes: []
superseded_by: []
---

# 三端会话打通——hub-and-spoke 架构定调（已实施）

> **状态：已实施（2026-11-26 落地，[[0077_unified-session-hub-implementation]]；2026-12-04 多端认领协调/单 serve 收敛为 [[0078]]）。本页保留为设计定调存档；以下标 ⚠️ 的条目为实施后的方向修正。** 2026-10-22 会话内多轮锤炼定稿（用户连续质询驱动：统一进程 → bot 免重启热插拔 → 桥进程分离 → workspace/并发语义 → 通信方式）。2026-11-26 二轮设计增量（多端同见同续/企微 bind 语义/包布局）补入「设计增量（2026-11-26 二轮）」节。

## 摘要

企微（gateway）/ 桌面（serve）/ CLI 三端会话目前完全独立——`build_session_key` 的 platform 段隔离（`agent:main:wecom:dm:{chat_id}` / `agent:main:serve:dm:{uuid conv_id}` / `agent:main:cli:dm:{会话名}`）。目标形态：**hub-and-spoke**——serve 是唯一 hub（agent 核心/会话/回合队列/单例资源），企微/飞书做成**独立桥进程**（平台 WS ↔ serve WS 翻译器），桌面/CLI 作为 localhost WS 客户端；（⚠️ 已实施修正：CLI 无嵌入式回退，缺 serve 即拉起）。已确认前提：gateway 与 serve 同机同 AGENT_HOME（共用 sessions.db），打通无数据同置障碍。

## 决策内容

**架构：薄客户端 + 重 serve，平台接入走独立桥进程**

```
┌─ serve（hub）────────────────────┐     ┌─ wecom 桥进程 ───┐
│ agent 核心 / 会话 / 回合队列       │◄─WS─►│ 企微 WSS ◄──► 企微云端│
│ 单例资源（浏览器/OCR/MCP）        │     └────────────────┘
│ 事件广播（按 session_key 订阅）    │◄─WS─►┌─ feishu 桥进程 ──┐
└──────┬──────────────┬───────────┘     │ 飞书 WS ◄──► 飞书    │
       │HTTP+WS        │HTTP+WS          └────────────────┘
    ┌──┴──┐        ┌───┴──┐
    │桌面 │        │ CLI  │
    └─────┘        └──────┘
```

**两层打通缺一不可**：
- **运行时层**（hub-and-spoke）：活状态/投递/资源的共享
- **语义层**（session 绑定）：桌面 conv ↔ 企微/CLI session_key 成为同一对话——进程/协议统一不自动消除命名空间隔离，绑定仍需显式做

**核心收益**：
1. serve 重启不掉 bot——桥进程持有平台连接，hub 断开自动重连（serve 是频繁迭代对象，这是刚需）
2. 故障隔离——桥崩溃不伤 hub，反之亦然
3. 协议归一——桌面/CLI/桥全说同一套 serve WS 协议（桌面已用，命令分发现为 commands.py 的注册表 + turn_engine.py 的 /command 壳），不发明新协议；远程服务器网关 = 同一桥进程把 serve 地址换成远程（本期不做，架构留好）
4. 单例资源归一——浏览器登录态（module-global）/ OCR worker(~600MB) / MCP / 工具 schema 只此一份
5. ⚠️ 已实施修正：cron 走单 serve 收敛，`CrossProcessLock`/process_lock.py **全部退役删除**（0078），无安全网残留

## 备选方案对比

| 方案 | 优势 | 劣势 | 结论 |
|-----|------|------|------|
| **桥进程 hub-and-spoke**（选定） | 不掉线/隔离/协议归一/远程统一 | 需桥接协议（出站投递通道） | ✅ 定稿 |
| in-process adapter 注册表（adapter 作为 serve 进程内任务热插拔） | 零协议、共享内存最彻底 | serve 重启即掉 bot；平台库崩溃全灭；远程网关无统一故事 | 否决——事件广播已按 session_key 走 WS 后，"共享内存"的真实需求被协议覆盖 |
| 维持独立进程 + 跨进程协调（DB 轮询 + 锁文件） | 增量改动最小 | 跨端实时/中断只能模拟（秒级延迟/状态漂移）；单例每进程重复付费 | 否决——残缺品 |

## 关键语义设计

**工作空间（会话级亲和）**：现状 cwd 是 turn 级参数（`turn_runner.py:50`；serve 桌面对话每条消息带 workdir，企微/CLI 的 turn cwd=None 落进程 cwd，见 [[0031]]）。打通后同一会话不能两端文件操作散落两处 → session 增加 workspace 绑定（sessions 表元数据）：一旦绑定，**所有入口的 turn 都用该 cwd**（手机发"改下 bug"也在工作空间里干活）；turn_runner 的 cwd 解析顺序：**会话绑定 > turn 参数 > None**。审批记忆已按工作空间分桶（`_ws_approval_key`），天然一致。

**同会话并发回合（排队串行）**：三端现有各自的串行化（serve per-conv asyncio.Lock、wecom adapter 的 `_session_queues`/`_session_tasks`、CLI 同步循环）收敛为 runtime 模块里**一个 per-session 回合队列**，所有入口统一入队：并发消息排队依次执行（IM 直觉：后发的消息是"接着说"）；`turn_runner` 的 LateSteer 决策已存在（"serve drops, gateway re-queries"是入口侧动作），统一后策略归一——默认排下一轮，显式 steer 注入正在跑的 turn。**不做"会话正忙"拒绝**——排队严格更优。

## 企微入口现状（改造基线）

`WeComAdapter`（`wecom.py:229`）一条出站 WS 连 `wss://openws.work.weixin.qq.com`，`aibot_subscribe` 携 `{bot_id, secret}` 注册身份（:1046）；一个 adapter 实例 = 一个 bot；listen/heartbeat/dispatch 三个 asyncio 任务自包含，`start()`/`stop()` 干净，天然可热插拔。协议细节（毒字段/卡片/5 秒窗）见 [[0056]]。

## 分期实施

### Phase 0：会话语义层（1~1.5 天，与进程形态无关、永不吃亏）
- serve `GET /convs` 加 `?scope=all`：透传 `list_sessions(platform=None)`（session.py:1127 已支持），返回带 platform 来源标注
- `POST /convs` 接受可选 `bind_session_key`；conv 元数据存绑定；（旧设计：`_source()` 按绑定重建源——0077 已废弃 source 派生，key-direct 寻址）
- transcript/trace 按 session_key 工作、平台无关（`load_transcript_bubbles` / `get_trace`），直接复用
- CLI 会话切换（cli.py:326 列表、:384 切换）放开 `platform="cli"` 过滤；`--session <key>` 直达

### Phase 1：hub-and-spoke——桥进程 + 回合队列（3~4 天）
- 桥进程从现 adapter 改造：平台 WS 侧不动；消息→serve WS `start`，事件流/审批卡反向转发给平台
- **出站投递**：桥进程向 serve 注册为平台的 delivery channel（复用 cron `register_channel` 的 `async send(target, message) -> bool` 抽象）；cron/主动消息经 channel 出桥
- serve 侧回合枢纽：从 bot.py 抽出 runtime（建议 `gateway/runtime.py`），内含统一 per-session 回合队列 + 会话 workspace 亲和
- ⚠️ 已实施修正：`POST/DELETE /platforms` 热插拔**未做**——platforms_admin.py 仅 `GET /platforms` 回报桥状态，桥进程自持生命周期（`xihe gateway` 起/停）。serve 重启期间桥保持平台连接、自动重连已落地
- ⚠️ 已实施修正：scheduler CrossProcessLock 退役删除（0078 单 serve 收敛）

### Phase 2：CLI 客户端化（2~3 天）
- `xihe chat` 探测本机 serve（HTTP 端口）→ WS/HTTP 客户端模式：发消息=WS `start`，渲染=订阅流式事件，会话切换=REST；复用桌面已在用的协议（重连/乐观气泡/审批卡已磨过）
- ⚠️ 已实施修正：**无嵌入式回退**——CLI 缺 serve 时拉起它（ensure_serve + absence watchdog），`run_hybrid`/`run_fallback` 均为纯客户端 REPL

### Phase 3：跨端实时（1~2 天）
- agent 回调（stream_delta/tool_call/tool_result）广播给订阅了该 session_key 的连接；企微端回合实时出现在绑定的桌面会话
- 中断/steer 跨端：桌面点停止 → 企微正在跑的 turn 中断（回合队列归一后这只是回调路由）

## 风险与缓解

- 单点故障（serve 挂 = 三端全断）：桌面 supervise 自动重启；CLI/桥 absence watchdog 拉起；桥进程独立存活（已实施，无嵌入式回退）
- 企微 adapter WS 长稳需在桥进程内验证重连（bot.py 现有 RECONNECT_BACKOFF 逻辑直接搬）

## 关键复用点

- `bootstrap_process(ctx, adapter)` / `BasePlatformAdapter` 体系（core/context.py）
- serve WS 协议全套（桌面在用：start/interrupt/steer/approve/clarify + 事件流）
- `SessionSource.from_dict` + conv_bindings 表（⚠️ 已实施修正：sessions 删五列，origin_json 不复存在；绑定映射归 conv_bindings）；`load_transcript_bubbles`
- cron `register_channel` 出站通道抽象（⚠️ CrossProcessLock 已退役删除）
- 桌面 supervise 模式（serve.ts ServeSupervisor）

## 验证要点（实施时）

- Phase 0：企微发消息 → 桌面 `?scope=all` 可见 → 绑定续聊上下文衔接 → CLI `--session` 直达
- Phase 1：桥接企微 + 桌面同会话续聊；`POST /platforms` 加 bot 不重启即收发；重启 serve 期间企微消息缓冲恢复后送达
- Phase 2：CLI 连 serve 与桌面同会话互见；杀 serve 由 watchdog 重启拉起
- Phase 3：企微 turn 进行中桌面实时可见、可中断

## 相关页面

- [[0011_gateway-architecture]] — gateway 现行架构（改造基线）
- [[0024_desktop-serve-protocol]] — serve WS 协议（桥/CLI 复用的协议）
- [[0031_workspace-cwd-binding]] — cwd 绑定现状（turn 级 → 会话级亲和的演进起点）
- [[0048_sessions-messages-reset]] — 会话数据模型（绑定存储落点）
- [[0052_three-mode-architecture]] — 三模式调用架构（runtime 抽取的基线）
- [[0056_wecom-aibot-card-protocol]] — 企微长连接协议实测（桥的平台侧）


## 设计定稿（2026-11-26 三轮——推翻二轮绑定设计，会话模型重构）

二轮方案（bind_session_key 字段 / 独立绑定表 / conv_bindings 两表）全部废弃：绑定存进会话行或建关系实体都是把"入口的指认动作"错置为"会话的属性"。三轮由「三端共享缺什么」倒推——**现有 source→key→session_id 体系完备，唯一缺口是入口的 source 构造**。

### 缺口分析（结论：存储层零缺陷）

```
SessionSource(platform, chat_id, ...) ──确定性──▶ session_key ──▶ session_id/轮次
transcript/trace/title/记忆/队列 全按 key 归档（平台无关，现成）
```

缺口仅两个，都在入口：① key 烙死 platform（同一对话各端 key 必不同）；② "这一端对应哪个对话"的指认无载体。**不缺**的：共享历史检索、轮次队列（Phase 1 runtime 归一）、记忆/工作空间（按 key）。

### sessions 表瘦身（用户定调）

删五列：`platform / chat_id / user_id / chat_type / origin`。理由：三端共享后"会话从哪端来"是**入口的事**不是会话属性——投递地址、平台限制在入口映射层解决。sessions 表只回答"有哪些对话、每轮在哪"：session_key（唯一身份）+ session_id + title/model/reset 元数据。origin 的消费者（重建 source）转移：source 只在**入口**构造完再进 get_or_create_session，行内不再存档。

### session_key 策略：去 platform 烙印

key 不再拼 platform 段（`agent:main:{chat_type}:{对话标识}`）。共享语义 = **指认后才归一，自然开不合并**：企微/桌面/CLI 未指认时各落各 key（各自的对话标识空间，防跨端 id 撞车）；任一端显式指认同一对话后，两端入口构造出同一 source → 同一 key → 同一会话。build_session_key 保留"确定性投影"性质，换字母表。

### 入口映射（每端一层，仅企微必须）

| 端 | 映射 | 理由 |
|---|---|---|
| 企微 | **chat_id → session_key（必须，数据表）** | chat_id 是外部标识（不可控）+ /bind 可重指（多对一可变关系） |
| 桌面 | **无映射表** | conv_id 自 mint 即对话标识，key=f(conv_id) 确定性转换（转换函数不是映射）；绑定 = conv 上存指向（仅绑定过的 conv 有） |
| CLI | **无映射** | --session / /resume 直接给 key |

### 多端同收响应：订阅组广播（投递层改造，agent 零改动）

现状 `_conv_sockets: {conv_id: ws}` 单 socket 定向 → 改 **`_subscribers: {session_key: set[conn]}`** 订阅组：

- 事件流循环按 turn 的 session_key 分发，逐个 `_safe_send`，单连接死只摘自己
- 桌面 attach 即订阅（多窗口/重连天然支持）；桥 = 订阅组里的一员（一条 WS 连 hub，代表平台全部会话）
- **端点过滤**：stream_delta 桌面/CLI 逐字流，桥只做企微时间线帧（4000 字/无代码块，按端能力降级——三模式规则落在桥的翻译层）；tool/approval/clarify/complete 三端各渲染；**成文 final 桥投递到 origin chat_id（发起端必达）**，桌面断线重连拉 transcript 补现（现成）
- 多端同发消息：per-**session_key** 回合队列串行（Phase 1 runtime，锁粒度从 per-conv 改 per-key），turn_start 广播全组
- 审批单点裁决：MidturnHub 在 hub，三端卡片都是它的 UI 面，谁先答谁生效

### 桌面/企微/CLI 会话选择

- CLI：/resume 放开 platform 过滤 + 按标签注平台来源 + --session <key> 直达（入口本地，零协议）
- 企微：/bind slash 命令（列表数据源=GET /convs scope=all；bind 写 chat_id→key 映射；切换=重指；仅私聊；锚 chat_id）
- 桌面：绑定=conv 指认（serve 端点），列表 scope=all 可选企微会话"用新 conv 打开"

### 代码包布局（不变，二轮定稿维持）

src/gateway/bridges/（桥进程）+ platforms/（纯协议库）+ serve/（hub，增 platforms_admin/runtime）+ src/cli/client.py；serve 不提级（运行时角色非包层级角色）。

### 实施顺序（全量）

1. **回退**二轮试改的 bind_session_key 三文件痕迹（已确认废弃）
2. **store 层**：sessions DDL 删五列 + SessionEntry/get_entry/_save_entry/list_sessions 瘦身（去 origin 重建路径）
3. **key 策略**：build_session_key 去 platform 段；get_or_create_session 改接受入口构造完的 source/key
4. **serve 投递层**：_conv_sockets → _subscribers 按 key 订阅组广播
5. **CLI**：/resume 放开过滤 + --session 直达
6. **企微**：chat_id→key 映射层（先 hub 侧存储 + bot 消息链查映射；桥化在 Phase 1）
7. 测试：绑定读写/跨端同 key/广播分发/CLI 直达；全量 pytest
