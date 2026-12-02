---
type: change
title: 三端会话打通——0060 hub-and-spoke 全量实施
slug: 0077_unified-session-hub-implementation
change_type: refactor
risk_level: high
status: completed
created: 2026-11-26
updated: 2026-11-26
affected_modules:
  - core/session/（_base DDL：sessions 删五列 + conv_bindings 新表；_types SessionEntry 瘦身；session_store get_entry/_save_entry/list_sessions 去列 + source_from_key + reset_session(source)；conv_bindings.py 新 store；fts platform 改 key 前缀推导）
  - gateway/serve/（conversations：_subscribers 订阅组扇出/bridge 协议分支/_source 平台参数/跨端 key 级回合锁；server：PlatformsMixin 接入 + boot 拉桥；platforms_admin.py 新：POST/DELETE /platforms spawn/supervise）
  - gateway/bridges/（新包：__init__ 桥骨架 + wecom.py/feishu.py 桥，复用 StreamConsumer）
  - gateway/bot.py（_resolve_conv_source/_resolve_session_key 绑定感知派生；cmd_ctx 补 chat_id/platform）
  - gateway/commands.py（/bind /unbind 命令；/sessions 全端列表）
  - cli/（cli.py resume/pick 放开端过滤按 key 直达 + one-shot 客户端模式优先；client.py 新：serve WS 客户端）
related_concepts:
  - wiki/concepts/0052_three-mode-architecture.md
related_changes:
  - wiki/insights/0060_unified-session-hub-architecture.md
---

# 三端会话打通——0060 hub-and-spoke 全量实施

## 摘要

[[0060]] 三轮定稿的完整落地:存储层(sessions 瘦身 + conv_bindings)→ serve 投递层(订阅组广播 +
bridge 协议 + 跨端回合锁)→ 桥进程(bridges 包 + platforms_admin 管理)→ CLI 客户端模式 → 企微
/bind。共享语义 = **指认后归一**(conv_bindings 重指 chat→会话),自然开不合并;入口各持
映射(桌面 conv_id 即标识、CLI 直选 key、企微 chat_id→key 数据表)。

## 实现要点

1. **存储**:[[0060]] 三轮定稿。sessions 只答"有哪些对话、每轮在哪";reset 从调用方 source 重建
   (origin 不存档);list_sessions 平台过滤走 key LIKE。
2. **serve 订阅组广播**:`_subscribers: {session_key: set}`;attach 可带 subscribe 列表;事件
   (turn_start/stream/tool/complete/error)除主 socket 外全扇出,断连摘除。桥 = 订阅者之一。
3. **bridge 协议**(serve WS 新帧):`bridge_attach`(桥自报身份)/`bridge_send`(入站消息,
   chat_id 经 conv_bindings 路由到会话,media 并入文本)/`bridge_interrupt`/`bridge_steer`
   (无活跃轮回落为新 send)。**跨端回合锁**:`_conv_turn_lock` 对 bridge 流量按
   "key:"+session_key 加锁——桌面 conv 与绑定的企微 chat 同一会话共享锁,回合排队串行。
4. **桥进程**:Bridge 基类(serve WS 客户端循环/重连退避/平台 adapter 持有),wecom/feishu 桥
   复用 StreamConsumer 做流式时间线(4000 字/无代码块降级契约)。serve 侧 platforms_admin
   spawn+supervise(崩溃退避重启),boot 按 config.enabled 自动拉起;`POST/DELETE /platforms`
   热插拔。桥独立进程:serve 重启期间持平台连接,恢复重连。
5. **CLI 客户端模式**:one-shot 探测本机 serve(1s)→ WS 客户端回合(渲染事件流),失败回退
   嵌入式;`/resume` 全端列表按 key 直达。
6. **企微 /bind**:/bind(列表=全端会话)/bind <序号|key 尾段>(锚定,写 conv_bindings)/
   /unbind;仅 DM(群聊绑定语义未定);cmd_ctx 补 chat_id/platform。

## 测试

test_conv_bindings.py 8 用例(绑定路由/平台隔离/持久化/瘦身表 reset 存活/key 反解/
bot 绑定解析/列表过滤/历史经绑定收敛);旧 reset 签名 3 文件适配。全量 pytest 绿
(xdist 偶发 flake 单跑全过,与 test_diagnostics 同模式非本轮引入)。

## 架构方案对照吸收（2026-11-26 同轮）

对照《xihe-接入层与serve解耦架构方案.md》（豆包生成）三处吸收（token 鉴权与群聊每人绑定按用户决定不做）：

1. **external_ref 黑盒化**：bridge_send 帧只带 session_key（桥侧解析——绑定查询+自然派生下沉到桥），serve 删 platform 语义分支（`_source` 回归无 platform 参数、`_conv_turn_lock` 纯 key 级、`_bridge_session_key` 直取帧值）。内核不再理解平台身份。
2. **桥离线积压**：turn 结算时订阅组空 → terminal（complete/error）入 `_bridge_backlog`（每 key 一条，新事件顶旧）；桥重连 bridge_attach 时补投。企微成文必达不再依赖桥在线。
3. **共享 client SDK**：`gateway/serve_client.py`（encode/send_frame/probe/connect/reconnect_loop）——CLI client.py 与桥共用一个 wire codec，帧 schema 不再两端漂移。

同轮完成：**主路投递模型删除**（`_conv_sockets` 全库归零）——发起端在 turn_start 注册进订阅组，attach=订阅（重连同义），grace 判据改"该 key 订阅组空"，fanout 无 exclude；一表（`_subscribers`）承载全部事件投递。attach 测试改订阅语义。

## 方向反转（2026-11-26 五轮——用户定调）

桥生命周期从「serve spawn/supervise」反转为「**独立进程自注册**」：`xihe gateway` 不再装配内核（gateway_bridge.py 桥入口，保留平台连接/配置验证/Ctrl+C 骨架），启动时探测本机 serve，**不可达则 detached 拉起 `xihe serve`**（谁先启动谁拉，无人拥有关闭权），然后 bridge_attach 注册、serve 链路永续重试（serve 重启不掉平台线）。platforms_admin 反转为纯注册表（删 POST/DELETE spawn、删 boot 拉桥——`GET /platforms` 报注册状态）。CLI one-shot 同享 serve 自拉起语义（serve_reachable 探测）。启动拓扑：`xihe serve`（手动/被拉起）+ `xihe gateway`（独立桥进程）+ `xihe chat -q`（探测→客户端→回退嵌入式）+ 桌面（自 supervise serve，不变）。

## 平台无关化收尾（2026-11-26 六轮——用户定调）

serve 侧平台无关核查(六轮收尾全扫):`_bridge_links` 注册表=连接管理(注册键名非业务语义)合法;`_PLATFORM="serve"`=serve 自己的 key namespace 段(入口身份非内核认知)合法;`_source` 构造 source=入口派生 key 原料合法;`_bridge_ws` 死代码已删;实质缺口两条(见已知边界:桥会话 agent 主动消息路由、审批后台路由)。

`source_from_key` 反解散布（六轮）后进一步：**内核彻底平台无关**。①`PLATFORM_PROMPTS` + `_platform_prompt` 层 + `build_system_prompt(platform)` 形参全删——平台差异的实现面本就在接入层（桥的 4000 字截断/翻译/渲染、send_image 的 check_fn adapter gating），提示词注入平台身份是内核重新认识平台的旧世界残留；②cron 分支改 key 前缀判断（`agent:main:cron:`）；③turn 层 source 收敛为 `chat_id`（媒体投递路由）：`AgentTurnParams` 删 source 字段，`chat(user_message, session_key, chat_id)`，`_tool_context` 的 platform/user_id 删除（零下游消费）；④`SessionSource` 退回纯入口侧 key 派生类型（桥/CLI/cron/specialist 构造完 key 即交出，不进 turn 层）。同步六轮：`get_or_create_session_by_key`/`reset_session(key)` key 直入、`load_reset_policy` 删 platform/chat_type（三端统一策略）、fts platform 字段删（零消费）、CLI/commands 展示去 key 切割、`_running_convs` 改 key 键、serve `/sessions` conv_id=session_key。全量 pytest 绿。

## 已知边界

- **桥会话的 agent 主动消息投递**:serve 的 send_message 走 `_ServeSendAdapter`(DesktopChannel——投给 serve 自己的对话);桥会话(key 直入跑在 serve 上)的 send_message/send_image 查不到对话报错。修法 = 桥连接时向 serve 注册出站通道(复用 cron register_channel 抽象,按 key 路由到对应桥),未做
- **审批后台路由**:`_pending_external[(platform, chat_id)]` 是旧 gateway bot 机制,桥场景的审批卡翻译/回复路由未接(与下一条同源)
- 企微审批卡/澄清卡事件未在桥翻译(Phase 1 后续:complete/error 走文本,卡片待事件载荷设计)
- 桌面 UI 未适配 scope=all 列表/绑定操作(桌面端改动)
- CLI 交互 REPL 客户端化只做了 one-shot;交互模式仍嵌入式(Phase 2 余项)
- gateway 独立进程模式(非桥)与 serve 并存仍是旧路径——迁移到桥为后续收敛项
- sessions.db 结构变更:删列+新表,旧库按开发阶段约定重建

## 需重启

serve(gateway 桥化后由 serve spawn);CLI 客户端模式即时生效。
