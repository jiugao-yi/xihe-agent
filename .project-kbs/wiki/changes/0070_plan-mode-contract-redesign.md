---
type: change
title: plan mode 契约重设计——方案直接回复用户，删除批准/落盘/自动执行链
slug: 0070_plan-mode-contract-redesign
change_type: refactor
risk_level: medium
status: completed
created: 2026-11-19
updated: 2026-11-19
affected_modules:
  - src/core/agent/turn_layers.py
  - src/core/agent/agent.py
  - src/core/agent/turn_runner.py
  - src/gateway/serve/conversations.py
  - src/cli/cli.py
  - src/gateway/bot.py
  - tests/test_plan_mode.py
related_changes:
  - wiki/changes/0053_architecture-refactor.md
related_concepts:
  - wiki/concepts/0052_three-mode-architecture.md
---

# plan mode 契约重设计——方案直接回复用户，删除批准/落盘/自动执行链

## 摘要

2026-11-18 桌面端 plan 轮实测暴露批准链断裂事故，据此重设计 plan mode 契约：**方案=轮最终回复直接给用户**——不自动落盘、不自动启动执行轮、无 clarify 提交门；落盘/执行只在用户后续消息明确要求时发生。内容密度定为**大方案**（方向+关键决策+取舍，不深挖文件/行级细节）。roster 保持 `base`（曾实现 `plan_base` 派生面，按用户定调撤销）。

## 事故复盘（2026-11-18，本变更起点）

时间线（agent-serve.log）：

1. plan 轮评估「对话埋点记录」功能：探索 + 两次 clarify（第一次自由文本回答=修订反馈）耗尽 30 迭代。
2. 17:11:13 用户点「批准执行」——此刻迭代恰好耗尽。`clarify` 返回后模型还需要**最后一次模型调用**输出计划正文，被迭代上限吞掉，轮以 `max_iterations` 退出。
3. 最终回复 = 迭代上限兜底文案「已达到单轮处理上限…」。`turn_runner.plan_outcome()` **不加校验**地把最终回复当计划正文 `save_plan`——`scratch/plans/` 里落了名为「已达到单轮处理上限-….md」的假计划（slug 取自正文首行，事故在文件名上直接可见）。
4. `execution_message` 自动启动执行轮；执行轮读回假计划发现是废话，靠同会话历史自愈，自行重建 9 条 todo 开工（执行轮自己也打满 30 迭代 / 1.1M tokens，产物被用户整体回滚）。

用户全程没见过完整计划文档，批准的计划 ≠ 执行的内容。[[0053]] 的「已知边界」（plan_outcome 依赖 chat 返回文本即计划正文）预言了这条链，但权重定错了——「低危文案兜底」实际是**结构性断裂**：cap/中断与批准相撞时计划正文必然丢失。

## 新契约

1. **方案直接返回**：plan 轮产出=最终回复文本，作为普通 assistant 消息给用户。没有批准卡、没有落盘（`scratch/plans/` 机制整体删除）、没有自动执行轮。
2. **用户后续驱动**：要执行（「按这个方案做」）或落盘（「把方案存到 docs/x.md」）都在会话里说一声——普通 unrestricted 轮，方案就在会话历史里，无需专门机制。
3. **大方案密度**：`PLAN_MODE_LAYER` 重写——只要 Goal / Approach（+否决的备选）/ Trade-offs；探索「少量定向读确认方向即可」，明确不做 per-file/行级细节；用户有疑问会追问。
4. **clarify 保留为需求疑问面**：不再是提交门；plan 轮遇到真实需求歧义仍可 clarify。

## 删除清单

| 机制 | 位置 |
|---|---|
| `PLAN_SUBMIT_OPTIONS`/`PLAN_APPROVED_ANSWER`/`save_plan`/`execution_message` | core/agent/turn_layers.py |
| `plan_approved`/`_plan_mode_live` 状态 + `resolve_clarification` 审批钩子 | core/agent/agent.py |
| `PlanOutcome`/`plan_outcome()`/`plan_approved` property | core/agent/turn_runner.py |
| 批准→落盘→自动启动执行轮段（serve `create_task` 重入 / CLI `message_queue.append` / gateway 合成 MessageEvent 重入） | 三入口 |

## roster 决定与沙箱绕过洞（知情接受）

- **roster 保持 `base`，不建 `plan_base`**：曾实现 `plan_base`（base − `todo` − `run_sandbox_code`，从 TOOLSETS 派生防漂移），用户定调「base 里面全都是只读的」后撤销。`todo` 落盘 `todos.json` 视为 scratch 状态可接受。
- **沙箱 roster 绕过洞——存档，知情接受（非遗漏）**：`run_sandbox_code` 在 base，其沙箱 RPC 可用面 = `SANDBOX_ALLOWED_TOOLS` ∩ **模型传参** `enabled_tools`（传空回退全量白名单），**agent roster 不参与裁剪**；白名单含 `write_file`/`patch`。唯一闸门是审批：manual 且无放行时写调用落 ask → 沙箱内确定性拒绝桩；但 `approvals.mode: auto` / `allow` 规则 / 审批记忆命中时**写调用放行**。即 plan 轮（及一切受限 roster——`["base"]` 专家、delegate 子代理）在这些审批配置下可经沙箱改文件。用户定调：**靠审批配置兜底，不改 execute_code**。

## 附带确认（同日已修）

`search_files` 对**文件路径**静默 0 结果：content 分支对传入 path 直接 `root.rglob("*")`，path 是文件时 rglob 返回空迭代器，且 schema 文档写 "Root directory" 却不校验——模型在单文件上反复搜「方法定义/CREATE TABLE」会拿到可信的假阴性（本轮烧掉执行轮 6 次迭代才退化用 findstr）。**同日修复**：四种模式（content/files_only/count/filename）对 `root.is_file()` 直接搜该文件——显式指名文件绕过 skip-dir/include 过滤（意图明确），binary/1MB 守卫保留；schema 与沙箱 stub 描述同步。L1 用例 6 项锁契约（tests/test_search_files.py）。

## 三模式说明

三入口行为一致（同走 AgentTurnRunner）：plan 轮（桌面 📋 开关 / CLI /plan / 网关 /plan）→ 只读 base 面 + 大方案作为回复 → 结束。无桌面 UI 改动（方案就是普通消息）。CLI/网关原「批准后自动续跑」删除后，plan 轮结束即停，无遗留状态。

## 验证

`tests/test_plan_mode.py` 按新契约重写 4 项（roster 限制/恢复、层注入、正常轮不受影响、层文本不入历史）；全量 pytest **656 passed / 20 skipped**。**需重启 serve/gateway 生效**。

## 回滚

单批次 revert（7 文件，全部围绕 plan mode 机制删除，无连带改动）。
