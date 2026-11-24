---
type: change
title: 时序追踪功能——turn 级时间账本、owned 归因与 goal 展示
slug: 0071_timing-trace-feature
change_type: feature
risk_level: medium
status: completed
created: 2026-11-24
updated: 2026-11-24
affected_modules:
  - core/agent/trace.py
  - core/agent/agent.py
  - core/session.py
  - core/registry.py
  - core/agent/prompts.py
  - core/services/delegation.py
  - tools/delegate_tool.py
  - tools/specialist_agent_tool.py
  - gateway/serve/emitter.py
  - gateway/serve/conversations.py
  - gateway/serve/timing.py
  - gateway/stream_consumer.py
  - cli/cli.py
  - app/main.py
  - desktop（TimingTrace/turn_traces 消费）
related_concepts:
  - wiki/concepts/0052_three-mode-architecture.md
related_changes:
  - wiki/changes/0057_context-compression-v32.md
  - wiki/changes/0054_session-data-model-refactor.md
sources:
  - path: 链路追踪设计方案.md（仓库根，用户维护，现已移出——快照缺，内容要点已完整入页）
    date: 2026-11-24
---

# 时序追踪功能——turn 级时间账本、owned 归因与 goal 展示

## 摘要

为 xihe-agent 增加 turn 级时间账本：TraceCollector（agent loop 内部）采集 span 树（模型调用/工具调用/审批等待/澄清等待/压缩/子代理），写入单一事件表 `turn_traces`（kind 判别 + 稀疏 tool_call_id 关联键），双口径呈现（duration_ms 瀑布 / owned_ms deepest-wins 归因）。live 侧 span_frames 批帧实时生长时间线，goal（每次调用的 ≤20 字意图）由模型经 schema 注入参数声明、剥离后落 `messages.tool_goal` 列（单一归宿），trace/耗时卡双卡展示。

设计文档（用户维护于仓库根的 `链路追踪设计方案.md`，经三轮评审定稿）在功能落地后由用户移出仓库，raw 快照缺——本页即完整设计记录。

## 功能面

### 时间账本（turn_traces 单事件表，15 列）

- **轮行**（kind='turn'，seq 0）：turn_id/status/duration_ms/owned_ms(=gap)，轮开始即落行（被杀轮以 NULL duration 留痕）
- **事件行**：每次调用一行，`kind` 判别（model|tool|dispatch|approval|clarify|compress|subturn），`tool_call_id` 稀疏列关联 messages 调用行
- **双时间口径**：`duration_ms` inclusive（瀑布真相，允许重叠）/ `owned_ms` deepest-wins 归因（轮末 sweep 写入，严格切分时间线，Σ 全表行 = 轮 total，恒 ≤100%）
- **attrs_json**：每行异构附加（ttft/retries/tokens/error/incomplete）——goal 不在此（单一归宿在 messages）
- 并行组：连续 read-only 调用 fork 进同一 dispatch 容器行（owned 重叠裁决：先开始者赢）

### goal 展示字段（模型声明的调用意图）

- registry.get_schemas 统一注入 `tool_goal` 参数（string, maxLength 20, **required**, 描述含反例引导「不要只写『查询』『获取』」）
- 提取与双视图：`_strip_tool_goals` 拆 `tc["arguments"]`（原样,回放给模型维持意图习惯）与 `tc["clean_arguments"]`（剥 tool_goal,派发+展示）
- 存储：**messages.tool_goal 列**（role='tool' 行,1:1 调用）——时序表零冗余，get_turn_trace 经 tool_call_id JOIN 组装
- 展示：trace 工具行内联（名称后,无符号）、耗时卡 span 行内联、瀑布 lane 标签意图优先
- 子代理：delegate 子代理 prompt 补教学段（整体覆盖 prompt 原缺）+ delegation 桥转发 span 事件（`subagent-N/` 归属）；specialist 走完整分层 prompt 自带

### 实时与呈现

- `span_frames` 批帧（与 delta 同节奏合帧,一次 set 应用整批）——时间线随轮生长,运行中行 `RunningMs` 本地跳秒（锚 started_at epoch）
- 轮末 `turn_trace` 事件结算归因;历史懒加载 GET /convs/{conv_id}/timing/{turn_id}
- 耗时卡双视图：树形（层级+时长+goal）/ 瀑布（started_at 定位,条长=duration,意图为标签）
- CLI：轮末摘要表（阈值门控 `trace.timing_threshold_ms`）+ `xihe trace <turn_id>` / `--summary`
- gateway：轮末回复尾部一行摘要（≤200 字）

## 数据模型要点（评审三轮定稿）

1. **goal 单一归宿**：`messages.tool_goal` 列（1:1 调用）——时序表不存（tool_call_id JOIN 组装）、attrs 不存、meta 不存（meta 时代的 `tool_goals` JSON 列已废弃并 DROP）
2. **owned_ms 归属契约**：每毫秒归最深活跃 span,重叠裁决先开始者赢;Σ 全表行（含轮行 gap）= 轮 total
3. **双视图参数**：`tc["arguments"]` 原样（回放给模型——**意图历史不剥离,习惯靠自我强化延续**）与 `tc["clean_arguments"]`（派发+展示）
4. **稀疏列模式**：turn_traces.tool_call_id / messages.goal / messages.tool_call_id 均为 kind 条件稀疏列——树要求统一行,不可按 kind 拆表

## 关键修复记录（实施期事故,均有测试锁定）

1. **_chat_turn 结构截断**：批量重构时三个方法插进函数体中间拦腰截断——py_compile 通过、运行时 chat 返回 None。修复=结构手术归位 414 行;教训入 CLAUDE.md 代码风格段（大段重构必须行为测试）
2. **改名扫 keyword 失配**：delegate 并行路径 `executor.submit(goal=...)` 未随 `run_single_child(tool_goal)` 改名同步 → TypeError。修复+教训：**改名扫后必须全库 grep 被改符号的调用点**
3. **Windows 时钟粒度**：time.monotonic（GetTickCount64,15.6ms 跳）致 span 零宽/时间戳撞车 → perf_counter（QPC）
4. **end 帧补发**：强闭 span 与 goal 属性在收口期才产生——`_fire_end` 单一发射点携带最终完整 attrs,`_end_fired` 去重

## 验证方案

- `tests/test_trace.py` 13 项：owned 精确切分（Σ=total）、并行重叠裁决、审批嵌套分解、finish 兜底幂等、live 帧发射、子代理桥（live 转发+对账）、子代理零行抑制、strip 双视图、registry 注入（required/maxLength）、sessiondb 三阶段持久化、e2e 全链路（回放含 tool_goal 契约）
- 全量 pytest 绿;桌面 tsc 零错误
- 真库验证：messages.tool_goal 列数据回填确认、turn_traces 迁移（tool_call_id 列）

## 相关页面

- [[0054_session-data-model-refactor]] — meta 分界规则（goal 据此定位）
- [[0057_context-compression-v32]] — 上下文增长是模型耗时主变量（压缩阈值评估）
- [[0052_three-mode-architecture]] — 三模式呈现契约
