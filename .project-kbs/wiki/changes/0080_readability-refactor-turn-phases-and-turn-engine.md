---
type: change
title: 可读性重构——agent 回合分相 + serve mixin 三角环收编
slug: 0080_readability-refactor-turn-phases-and-turn-engine
change_type: refactor
risk_level: high
status: completed
created: 2026-12-07
updated: 2026-12-07
affected_modules:
  - core/agent/agent.py（_chat_turn 417行 拆 run_turn + _prepare_turn/_tool_loop/_model_turn/_apply_budget_pressure/_maybe_compress_midloop/_handle_empty_response/_finish_turn；新增 TurnState 每轮状态对象 + active_turn_state() 公开句柄；_active_*_cb 四寄生字段删除）
  - core/services/delegation.py、tools/external_agent_tool.py（getattr 偷父回调 → active_turn_state() 显式句柄）
  - serve/turn_engine.py（新：回合全生命周期——conversations 的回合族 + control.py 全部 + commands 的壳收编；conversations.py 只剩历史/CRUD + 模块级助手；control.py 删除；commands.py 撤 mixin 只剩纯函数）
  - serve/server.py（ServeApp 组装：7 mixin → 5；死状态 _sub_fails 删除）
  - pyproject.toml（ruff E,F,B,C901 守门 + per-file 白名单）
  - tests/test_architecture.py（新：AST 断言 core 无模块级 import tools）
related_concepts:
  - wiki/concepts/0079_conversation-code-walk.md
  - wiki/concepts/0052_three-mode-architecture.md
related_changes:
  - wiki/changes/0077_unified-session-hub-implementation.md
---

# 可读性重构——agent 回合分相 + serve mixin 三角环收编

## 摘要

目标一句话：**让人能从入口顺着函数名读完一次完整对话的处理流程**。两刀：agent 侧
`_chat_turn`(417行) 按生命周期分相 + 轮内状态从实例字段外提为 `TurnState`；serve 侧
conversations/control/commands 三个互相摸私有方法的 mixin 三角环收编为一个
`turn_engine.py`（回合全生命周期一模块），conversations.py 退化为纯历史/CRUD 视图。
顺带立 ruff 守门 + 架构测试，防回弹。

## 实现要点

1. **agent 分相**（切函数不搬类）：`run_turn` 本体 ~20 行，调用
   `_prepare_turn`（载入/修复/auto-title/system/轮前压缩）→ `_tool_loop`
   （循环体：取消/中断/steer → `_model_turn` → 工具派发 → 预算/压缩）→
   `_finish_turn`。命名对齐 [[0052]] 文档的阶段描述。
2. **TurnState**：每轮新建（callbacks/usage/exit_reason/memory_inject），
   `agent.active_turn_state()` 是唯一公开句柄——delegation/external_agent 的
   4 个 `_active_*_cb` getattr 摸私有字段归零（12 处摸 self 的病灶收口）。
3. **serve 三角环收编**：原 control→conversations（_handle_send/_safe_send/
   _approve）、conversations→control（_bridge_backlog_add 反调）、commands→
   conversations（借 4 私有件）全部进 turn_engine.py；`_handle_send` 的 3 个
   调用点与定义同文件，IDEA Find Usages 无需 trick 工作。commands.py 的
   `handle_command` 16 elif 改注册表 + `cmd_xxx` 纯函数，/help 从注册表渲染。
4. **守门**：ruff（E,F,B,C901；tools 层 + agent/conversations/turn_engine
   复杂度豁免——行为不动约束下循环天然分支多）；test_architecture.py AST
   断言 core 无模块级 import tools；死状态 `_sub_fails` 删除。

## Review 修复（复核确认的行为回归，均压缩路径）

- `_maybe_compress_midloop` 成功压缩后未重置 `_compress_noop_count`——两次
  早 noop 后门永久关闭，长回合上下文持续膨胀。已补（agent.py）。
- `_handle_empty_response` 第二级压缩路径未重置 `turn_base`——预算窗口基于
  压缩前索引。已改为返回 `(empty_retries, turn_base)` 元组，压缩路径归 0。
  首版返 `(None, 0)` 曾把 settle 误判为 continue（11 个测试失败暴露），
  settle 改回裸 None。

## 已知边界

- `reset_session`（conversations）仍调 `turn_engine._fanout` 发 session_reset
  事件——发事件非摸状态，MRO 可达，接受。
- ruff 全仓存量 ~211（E402/F401 为主，集中在未重构文件），白名单只减不增。
- xdist 并行偶发 sqlite 时序 flaky（与本次无关，单进程全绿）。

验证：745 passed / 20 skipped（新增 test_architecture）+ 三个重构文件
ruff 零问题。需重启 serve/gateway。
