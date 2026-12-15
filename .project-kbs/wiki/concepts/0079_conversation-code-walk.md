---
type: concept
title: 一次对话的代码走读——send 帧到 WS 回帧的完整调用链
slug: 0079_conversation-code-walk
aliases:
  - 对话走读
  - 调用链
  - conversation code walk
tags:
  - architecture
  - serve
  - readability
  - refactor
status: active
created: 2026-12-07
updated: 2026-12-15
related_pages:
  - wiki/concepts/0024_desktop-serve-protocol.md
  - wiki/concepts/0052_three-mode-architecture.md
  - wiki/changes/0077_unified-session-hub-implementation.md
---

# 一次对话的代码走读——send 帧到 WS 回帧的完整调用链

## 摘要

回答"我想跟着代码读一遍一次对话是怎么处理的，从哪里开始读"：桌面端发
一条消息到收到回复，代码路径串联如下（2026-12 分相重构 + turn_engine
收编后的形态；行号会漂，函数名是稳定路标）。收发走**两条 WS**：命令从
`/control` 进，事件从 `/stream` 出（CQRS）——两个入口现在同在
`turn_engine.py`（回合生命周期一模块，IDEA Find Usages 全链路可追）。

```
turn_engine.py  TurnEngineMixin._dispatch_control      # /control 帧
  └─ asyncio.create_task(_handle_send)          # 后台任务，读循环不等待
      turn_engine.py  _handle_send  # 本体 = 流程索引（顺序调用五个阶段）
        ├ _send_parse_frame        # 校验帧 → _SendFrame（缺 key/空文本即报错返回）
        ├ _send_wait_subscriber    # 等 /stream 侧 attach 落地（≤3s）
        ├ _send_publish_start      # 发 turn_start 事件（_fanout）
        ├ _send_resolve_cwd / _send_fold_mentions   # 工作空间绑定 → cwd → @引用折叠
        ├ _send_build_runner       # AgentTurnRunner + Emitter（回调绑定见
        │                          #   emitter_callbacks() —— 9 对名字集中一处）
        └─ _send_run_turn          # 线程跑回合 + 事件排空（见下）
      [换线程] loop.run_in_executor(None, _run_turn_worker)
        turn_runner.py  AgentTurnRunner.run → agent.chat
        agent.py  XiheAgent.chat（薄入口：plan 模式换 roster）
          └─ run_turn              # 回合体 = 三阶段
              ├ _prepare_turn      # 载入/修复历史、auto-title、system 组装、轮前压缩
              ├ _tool_loop         # 循环体：取消/中断/steer 检查 → _model_turn
              │     │                 → _dispatch_tools → 预算注入 → 中途压缩
              │     └ _model_turn / _handle_empty_response / _maybe_compress_midloop
              └ _finish_turn       # 持久化 + usage 记账
          registry.py  registry.dispatch          # 工具实际执行（审批门在里头）
      [回事件循环] Emitter.on_* → _NotifyQueue.put → _send_wake_drain
        （call_soon_threadsafe 唤醒）→ _send_run_turn 的排空循环 → _fanout
        → 各订阅 socket（/stream）→ 桌面/CLI/桥
      └ _send_cleanup             # steer 清算、退订、grace 计时
```

## 模块地图（serve）

- **turn_engine.py**：回合全生命周期——`/stream` `/control` 两个 WS、
  send 管线、fanout/replay、桥协议、审批/澄清/中断/steer、slash 命令壳、
  上传。原 conversations/control/commands 三 mixin 的三角私有耦合环
  收编于此（0080 重构）。
- **conversations.py**：历史/CRUD 视图（GET /convs/*、/sessions、
  workspaces、trace 折叠 `_reshape_history`）。模块级助手
  （`_SendFrame`/`_NotifyQueue`/`emitter_callbacks`/`_ws_approval_key`/
  `_mention_metadata`）也在此，turn_engine 导入。
- **commands.py**：纯函数的 slash 命令执行器（`handle_command` 注册表
  派发），无 mixin。
- admin/browser/system/platforms_admin/timing/knowledge/terminal：业务
  面板，与回合引擎无私有互访。

## 跟读要点（机制性跳转，每处有路标）

1. **双 WS**：send 走 `/control`，事件走 `/stream`（两个 handler 都在
   turn_engine.py）。CQRS 分面，同模块。
2. **线程切换**：回合是同步内核，`run_in_executor` 换线程跑；事件经
   `_NotifyQueue` + `_send_wake_drain`（具名函数，非 λ）回流事件循环。
3. **回调三实现**：`TurnCallbacks` 的 13 个字段（agent.py 定义，2026-12-15 订正——含 span_event/title_done 等）在 serve
   由 `emitter_callbacks(emitter)` 一处绑定；CLI 用 `_CliEmitter`，gateway
   用闭包。内核只见 `TurnCallbacks`。
4. **轮内状态**：`TurnState`（agent.py）每轮新建，挂在
   `agent.active_turn_state()`——delegation/external_agent 需要回调时走
   这个公开句柄，不再 getattr 摸私有字段。
5. **侧面流程**（不在主干上）：审批/澄清（`_approval_shared` /
   MidturnHub）、late-steer（`agent.steer()`）、断线宽限
   （`_schedule_grace`）。

## CLI 对照

CLI 不本地建 agent：`cli/cli.py` 的 REPL 把 send 帧写进同一条 `/control`
WS，本地排事件，复用整条 serve 链——所以上面的走读对 CLI 同样成立，
只是"桌面"换成"终端渲染"。

## 检索锚点

函数名是主键：`_handle_send`（回合编排）、`_send_run_turn`（排空循环）、
`run_turn`（回合体）、`_dispatch_tools`（工具批调度）、`_fanout`
（事件扇出+replay 记账）、`emitter_callbacks`（回调绑定）。
