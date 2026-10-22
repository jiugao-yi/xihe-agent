---
type: insight
title: 三端会话打通——hub-and-spoke 架构定调（未实施）
slug: 0060_unified-session-hub-architecture
tags:
  - architecture
  - sessions
  - gateway
  - serve
  - cli
status: active
created: 2026-10-22
updated: 2026-10-22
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

# 三端会话打通——hub-and-spoke 架构定调（未实施）

> **状态：方案定调，未实施。** 2026-10-22 会话内多轮锤炼定稿（用户连续质询驱动：统一进程 → bot 免重启热插拔 → 桥进程分离 → workspace/并发语义 → 通信方式）。动手改造前以本页为准，实施后转为 change 页 + 本页订正。

## 摘要

企微（gateway）/ 桌面（serve）/ CLI 三端会话目前完全独立——`build_session_key` 的 platform 段隔离（`agent:main:wecom:dm:{chat_id}` / `agent:main:serve:dm:{uuid conv_id}` / `agent:main:cli:dm:{会话名}`）。目标形态：**hub-and-spoke**——serve 是唯一 hub（agent 核心/会话/回合队列/单例资源），企微/飞书做成**独立桥进程**（平台 WS ↔ serve WS 翻译器），桌面/CLI 作为 localhost WS 客户端；CLI 保留嵌入式回退。已确认前提：gateway 与 serve 同机同 AGENT_HOME（共用 sessions.db），打通无数据同置障碍。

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
3. 协议归一——桌面/CLI/桥全说同一套 serve WS 协议（桌面已用，`conversations.py:328-364` 命令分发），不发明新协议；远程服务器网关 = 同一桥进程把 serve 地址换成远程（本期不做，架构留好）
4. 单例资源归一——浏览器登录态（module-global）/ OCR worker(~600MB) / MCP / 工具 schema 只此一份
5. cron 跨进程防双跑锁（scheduler CrossProcessLock）从日常防御退化为安全网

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
- `POST /convs` 接受可选 `bind_session_key`；conv 元数据存绑定；`_source()`（conversations.py:219）有绑定时用 `SessionSource.from_dict` 从该 session 的 origin_json 重建源
- transcript/trace 按 session_key 工作、平台无关（`load_transcript_bubbles` / `get_trace`），直接复用
- CLI 会话切换（cli.py:326 列表、:384 切换）放开 `platform="cli"` 过滤；`--session <key>` 直达

### Phase 1：hub-and-spoke——桥进程 + 回合队列（3~4 天）
- 桥进程从现 adapter 改造：平台 WS 侧不动；消息→serve WS `start`，事件流/审批卡反向转发给平台
- **出站投递**：桥进程向 serve 注册为平台的 delivery channel（复用 cron `register_channel` 的 `async send(target, message) -> bool` 抽象）；cron/主动消息经 channel 出桥
- serve 侧回合枢纽：从 bot.py 抽出 runtime（建议 `gateway/runtime.py`），内含统一 per-session 回合队列 + 会话 workspace 亲和
- **bot 热插拔**：`POST/DELETE /platforms` 起/停桥进程（serve spawn+supervise，复用桌面 supervise 模式），不重启 serve；改动落盘 config.yaml（唯一事实源）；`GET /platforms` 回报桥状态；多 bot = 多桥进程（`platforms.wecom` 支持列表形态）
- serve 重启期间桥进程保持平台连接、hub 恢复后自动重连
- 远程服务器 `xihe gateway` 独立入口保留；scheduler CrossProcessLock 保留为安全网

### Phase 2：CLI 客户端化（2~3 天）
- `xihe chat` 探测本机 serve（HTTP 端口）→ WS/HTTP 客户端模式：发消息=WS `start`，渲染=订阅流式事件，会话切换=REST；复用桌面已在用的协议（重连/乐观气泡/审批卡已磨过）
- serve 不在时回退嵌入式模式（离线可用、单测不依赖网络）；run_hybrid/run_fallback 保持为嵌入式实现

### Phase 3：跨端实时（1~2 天）
- agent 回调（stream_delta/tool_call/tool_result）广播给订阅了该 session_key 的连接；企微端回合实时出现在绑定的桌面会话
- 中断/steer 跨端：桌面点停止 → 企微正在跑的 turn 中断（回合队列归一后这只是回调路由）

## 风险与缓解

- 单点故障（serve 挂 = 三端全断）：桌面 supervise 自动重启；CLI 嵌入式回退；桥进程独立存活
- CLI 客户端化是最大工作量块：独立成 Phase 2，嵌入式回退保底
- 企微 adapter WS 长稳需在桥进程内验证重连（bot.py 现有 RECONNECT_BACKOFF 逻辑直接搬）

## 关键复用点

- `bootstrap_process(ctx, adapter)` / `BasePlatformAdapter` 体系（core/context.py）
- serve WS 协议全套（桌面在用：start/interrupt/steer/approve/clarify + 事件流）
- `SessionSource.from_dict` + sessions 表 origin_json（session.py:486-498）；`list_sessions(platform=...)`；`load_transcript_bubbles`
- cron `register_channel` 出站通道抽象；`CrossProcessLock`（core/support/process_lock.py）防双跑
- 桌面 supervise 模式（serve.ts ServeSupervisor）

## 验证要点（实施时）

- Phase 0：企微发消息 → 桌面 `?scope=all` 可见 → 绑定续聊上下文衔接 → CLI `--session` 直达
- Phase 1：桥接企微 + 桌面同会话续聊；`POST /platforms` 加 bot 不重启即收发；重启 serve 期间企微消息缓冲恢复后送达
- Phase 2：CLI 连 serve 与桌面同会话互见；杀 serve 回退嵌入式
- Phase 3：企微 turn 进行中桌面实时可见、可中断

## 相关页面

- [[0011_gateway-architecture]] — gateway 现行架构（改造基线）
- [[0024_desktop-serve-protocol]] — serve WS 协议（桥/CLI 复用的协议）
- [[0031_workspace-cwd-binding]] — cwd 绑定现状（turn 级 → 会话级亲和的演进起点）
- [[0048_sessions-messages-reset]] — 会话数据模型（绑定存储落点）
- [[0052_three-mode-architecture]] — 三模式调用架构（runtime 抽取的基线）
- [[0056_wecom-aibot-card-protocol]] — 企微长连接协议实测（桥的平台侧）
