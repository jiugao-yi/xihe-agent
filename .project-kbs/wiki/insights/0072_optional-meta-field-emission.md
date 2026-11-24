---
type: insight
title: 可选 meta 字段的模型遵从——提示词教学是承重的，剥离历史导致行为漂移
slug: 0072_optional-meta-field-emission
tags:
  - prompt-engineering
  - tool-calling
  - schema-injection
status: active
created: 2026-11-24
updated: 2026-11-24
confidence: high
derived_from:
  - wiki/changes/0071_timing-trace-feature.md
  - wiki/changes/0054_session-data-model-refactor.md
related_stories:
  - wiki/changes/0071_timing-trace-feature.md
supersedes: []
superseded_by: []
---

# 可选 meta 字段的模型遵从——提示词教学是承重的，剥离历史导致行为漂移

## 摘要

给模型注入一个可选的 meta 字段（如每次工具调用的意图说明 tool_goal），**schema 声明（含 required）只是入场券；提示词教学段才是让模型稳定输出的承重件；而把该字段从回放历史中剥离，会让模型在几轮迭代内停止输出**。三条证据均来自本轮 goal 字段的真库数据 A/B，修复后数据回归。

## 证据链（同一字段的三次状态切换）

| 状态 | schema 注入 | 提示词教学段 | 回放历史含该字段 | 模型输出 |
|---|---|---|---|---|
| meta 时代 | ✓（required 未加） | ✓ | ✓（存 meta） | **有值** ✓ |
| 教学段删除 + 双视图改造 | ✓ | ✗ 删除 | ✗（被剥离） | **全 NULL** ✗ |
| 教学段恢复 + 回放保留 | ✓ | ✓ | ✓ | **有值** ✓ |

关键干扰项：删除教学段落地于代码，但**长驻 serve 进程的 prompts 模块是启动时加载的**——老进程继续用旧提示词（含教学段），数据持续出现，A/B 信号被进程生命周期掩盖了一轮。判定必须以"重启后的新进程产生的数据"为准。

## 结论

1. **schema 声明参数的存在与合法；提示词教模型"每次都写"的习惯。** 对可选的 meta/展示类字段（非功能必需），模型按上下文模式匹配决定是否输出——提示词里的教学段（含正例「查Java架构文档」与反例「不要只写『查询』」）是主要驱动力。
2. **回放历史是行为强化的主通道。** 模型模仿自己最近的调用形态——若历史里的参数被剥离，几轮内习惯消失。要让模型持续输出某字段，该字段必须留在回放给模型的参数里。
3. **required 只是兜底**。非严格解码网关下 required 不强制；且强制只保证"存在"，不保证内容质量（语义完整性靠描述引导 + 允许足量长度，截断会产生语义残缺片段）。

## 操作守则

- 加可选 meta 字段：schema 声明（required + maxLength + 反例引导的 description）**和**提示词教学段**同时**上，缺一不可
- 删提示词段前先 A/B：长驻进程下代码删除与行为变化隔一次重启——判定必须用重启后新进程产生的数据
- 字段要从回放历史剥离时（如展示意图不想污染模型上下文）：预期"模型几轮内停止输出"是正常结果而非 bug——若还要输出，需另找通道（如本次的 delegation 桥转发）
- 改名/重构扫（正则批量替换）后：全库 grep 被改符号的**调用点**（keyword 传参的 TypeError 会被回调兜底吞掉，静默失败）+ 必须跑行为测试（py_compile 不报结构截断——本轮 _chat_turn 被方法插入拦腰截断,py_compile 通过、运行全坏）

## 适用边界

- 适用于：OpenAI 兼容函数调用、可选 meta/展示字段、非严格解码网关、glm 系模型
- 严格解码网关（structured outputs）下 required 可强制输出,教学段的边际价值下降
- 字段若升级为功能必需（handler 读取），应提升为正式参数/列——不再属于"可选 meta"范畴（参见 0071 的 tool_goal 归属决策）

## 相关页面

- [[0071_timing-trace-feature]] — 承载本教训的功能变更
- [[0054_session-data-model-refactor]] — meta 分界规则（"模型上下文缺失与否"）
