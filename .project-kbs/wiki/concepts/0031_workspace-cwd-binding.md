---
type: concept
title: 工作空间 cwd 绑定（单一真相：绑定是 cwd 唯一来源）
slug: 0031_workspace-cwd-binding
aliases:
  - 工作空间绑定
  - workspace cwd
  - cwd 单一真相
tags:
  - desktop
  - workspace
  - serve
  - cli
status: active
created: 2026-08-16
updated: 2026-12-14
related_pages:
  - wiki/concepts/0024_desktop-serve-protocol.md
  - wiki/insights/0026_desktop-agent-model-built-in-xihe.md
  - wiki/concepts/0025_desktop-control-plane.md
  - wiki/changes/0021_cli-hybrid-tui.md
---

# 工作空间 cwd 绑定（单一真相：绑定是 cwd 唯一来源）

## 摘要

**一句话：会话的工作空间绑定是 cwd 的唯一真相——服务端持有（`POST /convs/{key}/workspace`）、serve 每轮按绑定解析 cwd；未绑定回退 `AGENT_HOME/default_workspace`；轮次协议与 POST /convs 已无 cwd 字段（2026-12-10 cwd 单一真相改造，f1881a2）。**

| 入口 | agent 的 cwd |
|------|--------------|
| 桌面 · 任意视图 | 会话的工作空间绑定（服务端） |
| 网关（企微/飞书） | 媒体相对路径统一落 default_workspace |
| CLI（`xihe chat`） | 首条消息惰性绑定启动目录（按路径复用/新建工作空间）；存量会话维持原绑定 |

## 绑定机制（改造后单层：服务端真相）

- **存储**：绑定住 sessions 行（`workspace_id`），由 `POST /convs/{key}/workspace`（`serve/conversations.py` `set_conv_workspace`）与 `POST /convs` body 的 `workspace_id` 写入；绑定动作 upsert 会话行（unbind 不产生幽灵行）。桌面旧私有 map `~/.xihe-desktop/workspaces.json` 的 `convWorkspace` 仅为本地展示投影。
- **发送层**：`sendTurn` 无 cwd 参数——serve 侧 `turn_engine.py:_send_resolve_cwd` 每轮从会话绑定解 cwd，`is_dir()` 不过则丢弃 + warning。
- **回退**：`core/support/paths.py:default_workspace_dir()`（进程级 memoize，含失败兜底）——未绑定会话 cwd=None → `agent_base_dir` 回 `AGENT_HOME/default_workspace`，废除 serve 进程 cwd 兜底与 `TERMINAL_CWD` 死候选；registry 审批匹配删 `Path.cwd()` 镜像回退。
- **审批桶**：绑定工作空间的对话把审批记忆换到 `ws:{目录}` 桶（`_send_build_runner`）。

## 桌面端交互（2026-12-10）

- 输入栏最左侧工作空间 chip（绑定/换绑/解绑，换绑下一条消息生效）；已绑定对话可换绑。
- 普通模式新对话继承当前会话的工作空间绑定（create body 走 server-side 绑定）。
- `syncConversations` 发现未知 `workspace_id` 时重拉工作空间注册表（CLI 建的空间正确分组）。

## CLI：同语义接入（不再是独立一套）

- CLI 新会话**首条消息惰性绑定启动目录**：按路径复用既有工作空间（同目录去重），否则新建（name=目录末段）；存量会话维持原绑定；绑定失败终端可见提示。
- 旧「会话不可见 / map 私有 / cwd 不落库」三段已随 CLI 客户端化（[[0077]]）与本次改造作废——CLI 与 serve 共用工作空间注册表。

## 失效边界

1. **解绑/删工作空间**：对话回 default_workspace。
2. **workdir 磁盘不存在**：serve `is_dir()` 丢弃 cwd + warning → default_workspace。
3. **未绑定新对话**：default_workspace（测试 conftest 已隔离该目录，不再写真实 home）。

## 历史消息 ≠ 运行时 cwd

消息内容持久在库里；cwd 随绑定走（绑定现在也是持久的服务端真相，跨轮/跨端一致）。旧版「cwd 不落库、只活在轮次字段」的表述已随改造作废——旧页的「打通方向」备忘（把 cwd 持久化到 session meta）正是本次改造的实现。

## 相关页面

- [[0024_desktop-serve-protocol]] —— serve 协议（send 帧无 cwd，绑定是唯一来源）。
- [[0026_desktop-agent-model-built-in-xihe]] —— Workspace = 项目文件夹/用户资产，与 agent 正交的一等公民。
- [[0025_desktop-control-plane]] —— 桌面控制面（workspace 概念的来处）。
- [[0021_cli-hybrid-tui]] —— CLI 侧（旧 cwd 注入语义已被惰性绑定取代）。
