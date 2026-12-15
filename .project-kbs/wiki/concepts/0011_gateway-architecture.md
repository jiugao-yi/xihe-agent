---
type: concept
title: Gateway 架构（桥进程与端点域）
slug: 0011_gateway-architecture
aliases:
  - gateway 架构
  - bridge
  - 桥进程
  - 端点域
tags:
  - architecture
  - gateway
  - concurrency
status: active
created: 2026-07-06
updated: 2026-12-14
related_pages:
  - wiki/entities/0001_xihe-agent.md
  - wiki/concepts/0006_session-design.md
  - wiki/concepts/0002_tool-registry-and-dispatch.md
  - wiki/concepts/0005_mcp-dynamic-registration.md
  - wiki/insights/0060_unified-session-hub-architecture.md
  - wiki/concepts/0024_desktop-serve-protocol.md
---

# Gateway 架构（桥进程与端点域）

## 摘要

**一句话：gateway 已不再是「带 agent 的进程」——它是端点域（`src/gateway/`：桥进程 + 平台适配器 + CLI 终端客户端），agent 回合全部跑在 serve hub（`src/serve/turn_engine.py`）。桥持有平台连接，把平台消息翻译成 serve WS 帧转发；serve 重启不掉平台线。**（2026-11-26 hub-and-spoke 落地，[[0077_unified-session-hub-implementation]]；旧「每消息新建 agent」模型移到 serve 侧，见 [[0024]]。）

| 旧模型（本页 2026-11 前） | 现模型 |
|---|---|
| `gateway/bot.py` 每消息新建 `XiheAgent` | bot.py 已删除；回合在 serve `turn_engine._handle_send` |
| 消息处理线程 + `asyncio.to_thread` join | 桥只做协议翻译，零 agent 线程 |
| `gateway/commands.py` 本地处理 slash | 命令执行在 `serve/commands.py`，桥转发 `POST /command` |
| in-process platform adapter + `SharedContext` | `SharedContext` 只存在于 serve hub 进程 |

## 桥进程（`src/gateway/bridge.py`）

`Bridge` 基类（`WecomBridge`/`FeishuBridge` 子类提供 adapter 实例）双线运行：

- **`_run_platform`**：持有平台 WS 连接（`src/gateway/platforms/` 的 adapter，`WeComAdapter` 走企微 WebSocket）。入站消息 → `_resolve_session_key`（conv_bindings 绑定 + 自然派生）→ 转发 serve。
- **`_run_serve`**：连 serve WS（stream + control 两条），`_attach_stream` 按会话订阅事件、`_on_serve_event` → `_deliver` 翻译成平台消息（含企微中继卡/时间线帧协议，[[0066_wecom-stream-timeline-redesign]]）。
- **serve 缺位自愈**：启动时 serve 不可达则拉起（detached）并持续重试；`run.py` 的 absence watchdog 30s 探活失败升级 `ensure_serve`。serve 重启期间桥持平台线自动重连。

桥不知道 agent/工具/会话存储——**hub 从不看见平台语义，桥从不看见 agent**。cron 卡回复、审批批复经 serve 侧 `_steer` 折批复（`turn_engine.py`），桥无本地 steer handler。

## CLI = 纯客户端（`src/gateway/cli/`）

`client.py` 是桥的终端孪生（同一链路层模式：stream + control 双 WS、reconnect_loop、常驻 pump 跨端事件实时渲染）；`cli.py` 只管终端渲染。**CLI 无嵌入式 agent 回退**（"The CLI owns no kernel"）——serve 缺位同样拉起。斜杠命令转发 `POST /command`，`/resume`/`/clear`/`/quit`/`/plan` CLI 本地。

## Slash 命令（serve 侧，`src/serve/commands.py`）

`handle_command(text, ctx)` 返回**结构化 dict**（非旧字符串哨兵）：`{handled, reply, action, reset}`——`handled:false` 时原文流入 agent 回合。命令集含 `/bind` `/unbind`（桥转发时带 chat_id/platform，绑定语义归桥）。`/help` 从注册表渲染。

## SharedContext 只在 serve hub

`core/context.py:SharedContext`（serve 进程启动建一次）持有跨回合复用的重对象：`aux`（AuxiliaryClient）、`compressor`、共享 OpenAI client、`main_toolsets`/`main_skills`。DB 走 `get_db()` 进程单例（`core/session/_base.py`，[[0073_db-store-layer-consolidation]]）——`db` 字段仅为类型注解。进程级编排仍在 `bootstrap_process()`（MCP 发现、专家注册、调度器）。

## 模块级全局共享状态（serve 进程内）

- **浏览器**：`tools/browser_tool.py` 的模块全局 page/context（CDP 托管系统 Chrome，登录态跨消息保留，[[0003_browser-tools]]）
- **MCP 连接**：`tools/mcp_tool.py` 的 `_servers`（每 server 一个长生命周期 task，[[0005_mcp-dynamic-registration]]）
- **cron 调度器**：`core/services/scheduler.py` daemon 线程——**单 serve 收敛后无跨进程锁**（CrossProcessLock 退役，`xihe cron` 子命令走 admin REST，[[0078]]）。`_agent_factory` 注入机制保留（`bootstrap_process` 注入 `shared_ctx.create_agent`，每个 job 一个新 agent）。

## 「新 agent + 活 registry」特性（serve 侧成立）

每回合的新 agent 实时调 `registry.get_schemas()` → 运行时注册的工具（MCP reload、专家热同步）下条消息自动可见，无缓存刷新。

## 相关页面

- [[0001_xihe-agent]] — 项目总览，三模式
- [[0060_unified-session-hub-architecture]] — hub-and-spoke 设计定调（本页架构的来处）
- [[0077_unified-session-hub-implementation]] — 实施变更页
- [[0024_desktop-serve-protocol]] — serve 协议与回合引擎
- [[0006_session-design]] — session_key / conv_bindings
- [[0002_tool-registry-and-dispatch]] — 工具注册表 + check_fn 门控
