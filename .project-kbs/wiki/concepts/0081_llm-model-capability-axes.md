---
type: concept
title: LLM 模型能力维度——流式 / 思维链 / 参数开关的判断框架
slug: 0081_llm-model-capability-axes
aliases:
  - CoT 深度思考
  - reasoning 模型选型
  - 流式与思维链
tags:
  - llm
  - model-selection
  - gateway
status: active
created: 2026-12-11
updated: 2026-12-11
related_pages:
  - wiki/active.md
sources:
  - path: scripts/probe_reasoning_fields.py
    date: 2026-12-11
---

# LLM 模型能力维度——流式 / 思维链 / 参数开关的判断框架

## 摘要

选型/排查模型行为时，"流式"与"思维链（CoT）"是两个**相互独立的能力维度**，加上"参数是否被网关透传"构成三个必须分开问的问题。本文沉淀机理（CoT 是什么、差异根源）、国内各家参数控制方式速查、以及本团队内部网关的实证结论（探针脚本 `scripts/probe_reasoning_fields.py`）。

## 两个维度的归属不同

- **流式** 是**服务栈能力**：推理引擎（vLLM/SGLang 均支持 chunked 输出）+ 网关透传决定，与模型权重无关。同一模型换条链路，流式支持就变。
- **CoT** 是**模型/产品能力**：训练决定（hybrid 可开关、纯思考不可关、非思考模型没有）。

两两独立成 2×2 矩阵，四象限都有真实组合。判断"这个模型能不能关思考"：文档标注"思考模式可切换"才有，没有就默认不可。

## 思维链的机理

模型本质是自回归（每次根据已有内容预测下一个 token）。"思考" = 模型在正式答案**之前**先输出一段草稿 token，**草稿同样进入上下文**——答案 token 以"读过自己的推理链"为条件生成。类比：心算 345×67 难，纸笔算简单，**纸笔 = CoT**——把中间计算物化到上下文，用输出长度换有效计算深度（test-time compute）。

训练差异：非思考模型 SFT 直接学"问题→答案"；思考模型在 SFT 上用 **RL（可验证奖励）** 自发长出长推理链（DeepSeek-R1 的核心发现）。

由此解释的现象（全部在本项目实测中出现过）：

| 现象 | 机理 |
|---|---|
| `reasoning_content` 字段 | 服务商把草稿从 content 拆出单独返回（DeepSeek 发起的非官方标准，各家跟随；OpenRouter 用 `reasoning_details`） |
| 首字延迟高 / token 成本高 | 草稿先写（或边写边推），每轮多耗几百上千 reasoning tokens |
| **短输出任务出残片（标题事故）** | 草稿与答案**共享 max_tokens 预算**——CoT 吃掉大部分，content 被截成 1-2 字符残片。实例：标题生成出 "Xi"/"In"/"今日" |
| 混合推理（hybrid）可开关 | 同一底模训练时混两种数据，参数以特殊控制 token 注入；**纯思考模型只学了草稿模式，物理上关不掉** |

## 国内各家参数控制方式速查

| 服务商 | 控制方式 | 坑 |
|---|---|---|
| 智谱 GLM（4.5/5 系列） | `thinking: {"type": "enabled"/"disabled"}` | 默认开 |
| 阿里 Qwen3（百炼） | `enable_thinking: true/false`（extra_body） | 早期仅流式支持关闭 |
| 字节豆包（seed 1.6+） | `thinking: {"type": ...}` | 同智谱形 |
| 百度文心（4.5/X） | `enable_thinking` | |
| DeepSeek | **模型名切换**：deepseek-chat vs deepseek-reasoner | 非参数开关，是两端点 |
| MiniMax / Kimi | 多为独立 thinking 模型变体 | 看型号 |

共性坑：**参数不在 OpenAI 标准 schema，必须走 `extra_body`；中转网关/聚合层会静默吞掉**。"文档说支持" ≠ "你的链路真生效"，必须探针验证（流式与非流式分开测——本项目吃过两次结论不一致的亏，见 [[0072_optional-meta-field-emission]] 与 active.md 的 0041 节）。

## 本团队内部网关实证结论（2026-12-11，探针脚本为准）

- **全部可用模型都带 CoT**：tc 组（glm-5.2-tc 主模型、glm-5.3-flash-tc、deepseek-v4-flash-tc、minimax-m3.1-flash-tc）与 maas 组（deepseek-v4.1-flash-maas、glm-5.4-maas）的响应均含 `reasoning_content`，`usage.reasoning_tokens` 41-64（极小任务下）。
- **`thinking: {"type": "disabled"}` 被网关静默忽略**：各模型 default 与 disabled 双跑 reasoning_tokens 完全相同。CoT 不可关，无参数捷径。
- **团队密钥的模型清单以 403 报错为准**：请求不可访问的组（如 `-zp`）时网关返回完整可访问列表（`team_model_access_denied`）——探针意外成为清单查询手段。`-zp` 组不在清单内。
- CoT 最短的可用模型：`deepseek-v4.1-flash-maas`（41 tokens）——标题等短输出任务选它。

## 选型经验

- 思考模型用于：数学/代码/多步规划/复杂决策/agent 循环——多步推理质量差异巨大。
- 非思考（或 CoT 最短）用于：标题生成、分类、抽取、格式化——草稿是纯浪费且有残片风险。
- **短输出任务的防残片三件套**（本网关 CoT 不可关的现实约束下）：
  1. 选 CoT 最短的模型（`auxiliary.title.model` 已配 deepseek-v4.1-flash-maas）
  2. max_tokens 留足余量（草稿+答案共享预算；标题给 512）
  3. degenerate 结果门槛 + 确定性 fallback（title_generator：4+ CJK 或 4+ 拉丁字母，低于即回落消息首行——2026-12-11 收紧，旧 `<2` 门槛放过 2 字符残片）
- 探针方法：`scripts/probe_reasoning_fields.py`（非流式小预算双跑 default/thinking=disabled，只打印字段名与 reasoning_tokens，不打印内容）。网关或模型清单变化时重跑。

## 相关页面

- [[0052_three-mode-architecture]] - 三模式共享 aux 客户端的架构背景
- [[0072_optional-meta-field-emission]] - 流式/非流式 reasoning 字段结论不一致的首次记录
