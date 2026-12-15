---
type: concept
title: 定时任务（cron）设计
slug: 0009_cron-jobs
aliases:
  - cron
  - 定时任务
  - scheduled jobs
tags:
  - tools
  - cron
  - scheduler
status: active
created: 2026-07-03
updated: 2026-12-14
related_pages:
  - wiki/concepts/0002_tool-registry-and-dispatch.md
  - wiki/changes/0010_cdp-default-and-cron-job-forms.md
sources: []
---

# 定时任务（cron）设计

## 摘要

调度子系统本体在 **`core/services/scheduler.py`**（循环/存储/锁/执行/投递），`tools/cronjob_tools.py` 只是工具面。daemon 线程每 60s tick，由 `bootstrap_process()` 在**每个模式**启动（gateway / serve / CLI chat 都有，不只 gateway）。**2026-11-11 加注三条新机制**：① `scheduler.set_main_loop()`——gateway/serve 捕获事件循环，cron 线程投递跨 loop futures（CLI 无 loop 走 asyncio.run 兜底）；② `set_scheduler_allowed(False)` 哨兵——`xihe cron run` 进程显式退出循环，且 cronjob 工具 check_fn 的自动重启也尊重哨兵（防止垂死进程重发到期 job）；③ `_execute_job` 返回 `(ok, error)`，CLI `cron run` 改**内联执行**并回传 output tail（daemon 线程方案会被进程退出杀死）；跨进程用 `cron/jobs.lock` 文件锁保证同一 agent_home 只有一个进程真正派发 job。每个 job 到点在一个**全新无状态 agent 会话**里执行。在此基线上叠加 **job 多形态 + 显式跨次状态**模型：job 不再只是 prompt，还可以是脚本驱动，从而支持「循环任务的增量推进 + 去重 + 零 token 静默」。

## 调度基线

- daemon 线程 60s tick（`_scheduler_loop`），`start_scheduler` 由 `bootstrap_process` 接线（`_agent_factory` 注入 `shared_ctx.create_agent`——cron job 的 agent **无名单裁剪**（全量工具），cronjob 工具本身 `subagent_blocked` 但 cron 回合不是子代理，无递归问题）。
- 每次 `_execute_job` 新建会话（`SessionSource(platform="cron", ...)`），**无记忆**：不能问澄清问题、不被上次会话污染。
- 因此 **prompt 必须自包含**；跨次进度要 job 自己用文件持久化（读 → 处理 → 写回）。
- job 状态存 `${AGENT_HOME}/cron/jobs.json`（xihe 自动管理，勿手编）；输出存 `${AGENT_HOME}/cron/output/<job_id>/`（保留最新 20 份）。
- job 在**独立线程并行执行**，单 job 超时 `JOB_TIMEOUT=300`s；`scheduler_health()` 暴露给 `/status`。

## 投递（deliver / channels）

job 的 `deliver` 字段决定结果发到哪：`origin`（创建会话）/ `local`（仅落盘）/ `platform:chat_id`，**支持逗号分隔或列表多目标**（部分失败只记日志不整体失败）。出站走 **channels**（`register_channel(name, sender)`，契约 `async send(target, message) -> bool`，按目标平台名路由）；gateway 的平台 adapter 是旧回落。serve 注册 `DesktopChannel`（同时挂 `desktop` 和 `serve` 两个名）——桌面创建的 job `deliver: origin` 会把 `cron_result` WS 事件推回创建它的对话。agent 输出含 `[SILENT]` 标记则完全不投递。CLI 创建可带 `--deliver` 旗标。

**多端投递（2026-12-09 起）**：投递目标按 session_key **实时解析**——每次执行把结果发给该会话的**全部绑定端点**（`conv_bindings` 全量）+ serve 面，不再冻结创建时的 origin 地址（企微 `/bind` 后即可收到任务结果）。**投递失败上浮**：`deliver_result` 返回失败目标，job 行标 `last_status="error"` + `last_error` 带原因；`deliver` 冒号前平台名固定格式校验（unknown → 明确报错），错误标记不再被目标过滤器静默吞掉。

**cron 审批卡**：危险命令审批的记忆桶按任务名（`cron_job:{任务名}`）；有投递通道的任务把审批卡发到目标聊天，回复整词 y/n/a 折批复（"a" 落任务名桶后静默放行）；发卡失败维持无人值守即拒。见 [[0037_approval-permission-system]] / [[0039_ask-rules-approval-dimensions]]。

**其它工具动作**：`pause` / `resume`（暂停/恢复时 interrupt 在跑实例）；`repeat.times` 到次数自动删任务。

## job 的三种形态（`_execute_job` 执行流）

按任务逻辑选择，不默认偏向：

| 形态 | 字段 | 何时用 |
|---|---|---|
| **纯 prompt** | `prompt` | 需要对新鲜/变化内容做推理（每日 briefing、摘要、决策建议） |
| **纯脚本** | `script` + `no_agent=true` | 确定性/机械任务（清理、数据同步、看门狗）；**0 token**，脚本 stdout 即投递结果 |
| **脚本喂 prompt** | `script`（不带 no_agent） | 脚本先跑产出数据，注入 `## Script Output` 后再让 agent 处理 |

## wake gate（静默跳过 agent）

脚本最后一行输出恰好 `{"wakeAgent": false}` → 本轮跳过 agent、静默、0 token。用于「只有新东西才打扰我」的循环任务：脚本自己做 diff（对比自管状态文件），没新内容就 `wakeAgent:false`，有才唤醒 agent。解析在 `_run_job_script`。

## context_from（链式管道）

`context_from=<other_job_id>` → 把那个 job 最近一次 output（`output/<id>/*.md`）截断到 8K 注入本次 prompt 前。用于 A→B→C 串联。

## 脚本约定

- 可复用脚本放 `${AGENT_HOME}/cron/scripts/`（用户级）或项目 `scripts/`（版本管理）；`script` 字段填纯文件名，`_resolve_script` 按绝对路径 → CWD 相对 → `${AGENT_HOME}/cron/scripts/<name>` → `<cwd>/scripts/<name>` 解析。
- 扩展名决定执行方式：`.py` → 当前解释器；`.ps1` → powershell；其余 shell（`_run_job_script` 按扩展名派发，避免 Windows 下 `shell=True` 跑 `.py` 失败）。
- **一次性产物**（数据缓存、调试 dump）放 `scratch/<任务名>/`，不堆项目根目录（见 `BEHAVIOR_RULES` 第 6 条）。

## 提示词引导

`core/agent/prompts.py` 的 `CRON_GUIDANCE`（`cronjob` 工具加载时注入）指导 agent 按任务逻辑选形态、自建脚本、用 wake gate、链式编排。要点：判定该用脚本时 agent **自己 write_file 到 `${AGENT_HOME}/cron/scripts/`** 并自测，不让用户手写。

## 原「不在当前实现内」清单的订正（2026-09-14）

- ~~at-most-once（执行前 advance_next_run）~~ — **已实现**：循环在锁内先推进 `next_run_at` 再派发线程，不会因执行慢而重复触发。
- ~~跨进程文件锁~~ — **已实现**：每次 jobs.json 事务都在 `CrossProcessLock(cron/jobs.lock)` 下（注意：锁护的是事务不是循环独占——两个循环可同时 poll 但不可能双派发）。
- per-job 覆盖 model/provider/workdir/profile、prompt-injection 扫描 — 仍未做。

## 相关页面

- [[0002_tool-registry-and-dispatch]] — cronjob 工具的注册与 check_fn 门控
- [[0010_cdp-default-and-cron-job-forms]] — 本次落地的代码变更记录
