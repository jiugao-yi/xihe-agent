---
type: concept
title: 三模式调用架构——SharedContext / AgentTurnRunner / XiheAgent 分层
slug: 0052_three-mode-architecture
aliases:
  - turn runner
  - 三模式架构
  - 入口收敛
tags:
  - architecture
  - cli
  - gateway
  - serve
  - refactor
status: active
created: 2026-09-17
updated: 2026-12-14
related_pages:
  - wiki/changes/0053_architecture-refactor.md
  - wiki/changes/0070_plan-mode-contract-redesign.md
  - wiki/concepts/0046_shared-session-terminal.md
  - wiki/concepts/0025_desktop-control-plane.md
---

# 三模式调用架构——SharedContext / AgentTurnRunner / XiheAgent 分层

## 摘要

三种运行模式（CLI / gateway / serve）共享同一个 agent 核心，但 2026-09 之前各入口**自己实现** turn 编排：agent 构造、回调装配、plan 批准交接、late-steer 处理散落三处且质量不一（serve 最完整，gateway 夹生，CLI 最简）。本轮收敛为四层，每层职责单一、依赖单向：

```
入口层（协议 + 串行化 + 投递）
   │  serve 独有：解析出 AgentTurnParams + TurnCallbacks
   ▼
AgentTurnRunner（core/agent/turn_runner.py，123 行）——现仅 serve 消费
   ▼
XiheAgent（core/agent/agent.py）
   │  chat() 门面 → run_turn() 分相（_prepare_turn/_tool_loop/_finish_turn）→ _dispatch_tools()
   ▼
SharedContext（core/context.py）
   （重状态持有 + create_agent 工厂；bootstrap_process 进程组合根）
```

> **2026-12-14 订正**：hub-and-spoke 落地（[[0077]]）后此四层**只剩 serve 一个进程在跑**——CLI 已纯客户端（`run_hybrid`/`run_fallback` 均 REPL 客户端，"The CLI owns no kernel"），gateway 是桥进程（协议翻译，无 agent）。`AgentTurnRunner` 的唯一消费方是 serve `turn_engine._send_build_runner`；`agent=` 复用参数已无调用方（CLI 长生命周期 agent 模型随之消失）。分层图仍准确，但「三入口各自装配」已收敛为「serve 单点装配」。

## 各层职责

### SharedContext（core/context.py）——应用装配零件

- 持有进程级重状态：`db`（SQLite）/ `aux`（辅助模型：压缩/标题/视觉）/ `compressor` / `llm_client`（主模型共享 OpenAI 客户端，httpx 连接池复用）。
- `create_agent()`：**唯一的 XiheAgent 构造实现**——把四样共享对象接线到新实例。是工厂+原材料仓库的合一（类比 SessionFactory.session()）；现消费方：serve 的 `runner.build_agent()`（每轮）与 cron 的 agent factory（bootstrap_process 注册）。（CLI `_build_cli_agent` 已随客户端化删除。）
- `bootstrap_process(ctx)`：进程组合根（工具加载 → MCP 发现 → 专家注册 → cron 接线），serve 入口显式调用一次；SharedContext 构造本身无副作用（测试可裸建）。
- **不认识任何模式**。

### XiheAgent（core/agent/agent.py）——一轮的执行机器

- `chat()`：25 行门面——plan 轮物理切换 roster 至 base 只读面（try/finally 恢复）+ 转发。
- `run_turn()`（0080 后由 `_chat_turn` 分相而来）：`_prepare_turn`（载入/修复悬空调用/auto-title/system 组装/轮前压缩）→ `_tool_loop`（cron 取消检查/中断检查/steer 注入/`_model_turn` 调用/工具派发/空响应三级升级/中途压缩）→ `_finish_turn`（usage 记账/持久化）。**每条 return 路径自行持久化**。轮内状态（callbacks/usage/memory_inject）由每轮新建的 `TurnState` 承载，`agent.active_turn_state()` 是公开句柄。
- `_dispatch_tools()`：批次调度——连续只读调用并组并行，写调用单跑（读写顺序保证）。
- `_apply_api_transforms()`：**API 边界注入**——turn 层（plan layer/regenerate hint）与 memory 快照在发往 LLM 前拼进 system 副本，`messages[0]` 原件不动。不变式：**messages 列表是账本（落库），API 形态是快照（用完即弃）**；轮中途压缩重建 messages[0] 后，边界注入自动补回 turn 层。
- 回调经 `TurnCallbacks` dataclass（13 可选字段：stream_delta/tool_call/tool_call_start/tool_result/approval_request/approval_result/clarify_request/clarify_result/turn_complete/span_event/title_done 等）传入，`chat` 签名 11 参数。

### AgentTurnRunner（core/agent/turn_runner.py）——轮的装配与调度

- `AgentTurnParams`：入口解析产出的统一输入（source/text/cwd/plan/regenerate/approval_key）。
- `__init__(ctx, params, callbacks, agent=None)`：**构造即就绪**——传入 agent 则复用（CLI 长生命周期实例交接）；未传则**立即**经 `ctx.create_agent` 构造（构造错误即刻暴露，serve 据此发 onboarding WS 事件）。构造好的 Runner 恒处可 run 状态，无"未就绪"中间态。
- `run() -> TurnResult`：调 `agent.chat`，结果归一（text/exit_reason/usage/error）。
- plan 轮无批准后编排（2026-11-19 契约，[[0070_plan-mode-contract-redesign]]；旧 `plan_outcome()`/`PlanOutcome` 已删除）：**方案=轮最终回复直接给用户**，不落盘、不自动启动执行轮；落盘/执行由用户后续消息驱动。
- Runner **不实现任何 turn 内逻辑**——它把 params/callbacks 接到 agent 上跑一轮，归一结果。

### 入口层——协议翻译与投递（现全部指向 serve）

| | serve hub | CLI（客户端） | gateway（桥进程） |
|---|---|---|---|
| 入口文件 | serve/turn_engine.py（`_handle_send`，0080 收编） | gateway/cli/cli.py（`run_hybrid` REPL 客户端） | gateway/bridge.py（`_on_platform_message`） |
| 回调载体 | Emitter（→队列→WS 帧） | 消费 serve WS 事件 | turn_feed 两阶段渲染翻译到平台 |
| turn 串行化 | `_turn_lock`（per-conv） | serve 侧锁 | serve 侧锁 |
| 流式 | Emitter→WS 帧 | WS 帧→终端渲染 | WS 帧→企微时间线帧协议 |
| 特有 | attach/grace/断线宽限 | 双 WS（stream+control）+ reconnect | 平台线独立存活/中继卡 |

## 关键决策与理由

1. **构造即就绪（不在 Runner 上留 build_agent 两步仪式）**：serve 需要构造错误提前发 WS onboarding 事件——从 `__init__` 抛与从 `prepare()` 抛对 try/catch 无区别，两步仪式纯增噪音。CLI 复用长实例走 `agent=` 参数，构造器单一形态。
2. **turn 层 API 边界注入而非改 messages[0]**：messages[0] 会被持久化——曾因 plan layer 借道 messages[0] 而泄漏进历史（后续普通轮把轮级指令当常驻指令读）。与 memory 快照同机制后，崩溃/中断也不泄漏。
3. **plan 批准机制两代均废弃（2026-11-19 终态）**：第一代文本标记（`PLAN_APPROVED` 行 + 入口正则）有模型服从性依赖；第二代结构化 clarify（点「批准执行」置位 `plan_approved`，零文本解析）消灭了服从性问题，却引入新事故面——**批准与迭代上限相撞**时兜底文案被当计划落盘并自动执行（2026-11-18 实际发生）。终态：无批准环节，方案=轮最终回复直接给用户（[[0070_plan-mode-contract-redesign]]）。
4. **CLI 长生命周期 agent 已随客户端化消失**（2026-12-14 订正，[[0077]]）：曾论证 REPL 需要实例态（request_tools 扩权/todo 内存/steer 队列），hub-and-spoke 后这些状态全部服务端化，CLI 退化为纯 WS 客户端——原决策的前提不复存在，记录留档。
5. **gateway late-steer 重排队 vs serve 丢弃**：消息渠道的 late steer 是真实用户输入必须回答；桌面的 late steer 多为多余（用户已转向）。政策不同是业务事实。
6. **gateway 两条发起新轮路径（send/steer 重排）不强制合并**：各自清理语义不同（steer 重排队无 pending 清理），合并需旗标参数反而劣化。（原三条含 plan-exec，2026-11-19 随 plan 契约重设计删除，[[0070_plan-mode-contract-redesign]]；gateway 侧路径现均在 serve turn_engine 内）

## 排查指引

- **plan 轮没有批准环节**（2026-11-19 起）：方案=轮最终回复直接给用户；要执行/落盘需用户在会话里明确说（普通轮，方案在会话历史里）。方案没产出（迭代上限/中断）时重新发消息让模型出稿即可，无残留状态。
- **重新生成答"我刚答过"**：确认走的是 `runner` 带 `regenerate=True`（桌面按钮两段确认后触发），REGENERATE_HINT 在 system 尾部。

## 相关

- 变更记录：[[0053_architecture-refactor]] / [[0070_plan-mode-contract-redesign]]
- 轮级层细节：core/agent/turn_layers.py（PLAN_MODE_LAYER/REGENERATE_HINT）
- 终端面板（agent 侧通道）：[[0046_shared-session-terminal]]
