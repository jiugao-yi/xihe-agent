---
type: change
title: 审批聚组 + 多端 serve 认领协调 + 单 serve 收敛（CLI cron REST 化）+ 协议快照契约
slug: 0078_approval-grouping-claim-mode-single-serve
change_type: refactor
risk_level: high
status: completed
created: 2026-12-04
updated: 2026-12-04
affected_modules:
  - core/support/approvals.py（组聚组注册表：组 id→members；evaluate 返回 bucket；request_approval/resolve_approval/pending_approval 组语义）
  - core/registry.py（审批门透传 bucket）
  - core/agent/agent.py（request_approval/resolve_approval 聚组；mark_self_verdict 配套）
  - serve/emitter.py（approval_request 带 members；resolved 带 group）
  - serve/commands.py（/bind /unsubscribe 订阅传播；approve/clarify 帧）
  - serve/admin.py（POST /cron create 路由）
  - serve/control.py（桥状态集中声明；subscribe 帧构造）
  - serve/conversations.py（_NotifyQueue 事件驱动排空；unsubscribe 帧；replay 扫描惰性化；turn_start 截断常量）
  - serve/_common.py（截断硬顶一览表 + 契约注释）
  - gateway/bridge.py（bind_request 形态前置：attach/approve/clarify 帧构造器；_detach_stream；_send_to_serve 30s 超时；卡片点击 warning）
  - gateway/turn_feed.py（live=False 跨端静默降级；_result_gist ❌/✅ 错误感知）
  - gateway/wecom_bridge.py（组卡摘要；resolved 2s 去重；live 判定）
  - gateway/cli/cli.py + client.py（ReplClient 常驻 pump + reconnect_loop + 缺位 watchdog；主提示符直答；跨端输入提示符行化；行状态模型；会话 key 本地派生）
  - gateway/run.py（缺位 watchdog）
  - core/services/scheduler.py + external_agent.py + tools/cronjob_tools.py（CrossProcessLock 全部退役，降级线程锁）
  - core/support/process_lock.py（删除）
  - app/main.py（xihe cron 子命令走 admin REST + runs 子命令；-restart 参数统一）
  - desktop/src/main/serve.ts（认领制 + boot 单飞 + 垂死 child 门）
  - desktop/src/renderer/src/appStore.ts + ChatPanel.tsx + serveClient.ts（组卡列表、气泡竞态三连修、按需请求、帧快照指针）
  - core/agent/mock_client.py（reasoning 占位符、reasoning-only 兜底、{tool_result} 摘要、stream_delay_ms、ttft_delay_ms）
  - tests/（test_approval_group 5 项、test_turn_feed 1 项、test_protocol_snapshots 9 项、test_cli_client 重写 3 项、mock 26 项、cron 锁测试转线程契约）
related_concepts:
  - wiki/concepts/0037_approval-permission-system.md
  - wiki/concepts/0052_three-mode-architecture.md
related_changes:
  - wiki/changes/0077_unified-session-hub-implementation.md
---

# 审批聚组 + 多端 serve 认领协调 + 单 serve 收敛

## 摘要

一轮大改造（mock 模式逼出四个真实缺陷驱动的收敛），五条主线：

1. **审批聚组**：并行 Wave × ask 规则 = 同批 N 张独立审批卡（拒一张其余悬挂到超时）。
   同批同 bucket（evaluate 返回命中策略身份 `ask:{rule}`/`danger:{类}`）的并发 ask 聚成
   **一张组卡**：组 id + 全量成员列表，组裁决整组生效、桌面卡可逐成员覆盖；事件带
   members（整卡重推幂等）；CLI `_self` 过滤自己投的决议回显。
2. **多端 serve 认领协调**（桌面 always-fresh → 认领制）：boot 探活到健康 serve 直接采用
   （owned=false），端口无 serve 才 spawn；自动路径零 kill，唯一 kill 入口 = 显式
   「重启xihe」/`-restart`；boot 单飞令牌杜绝并发双 spawn 绑定赛跑（WS 重连风暴根因，
   日志 14132 次 serve 退出的历史病灶）；gateway/CLI 缺位 watchdog（30s 探活失败升级
   ensure_serve）闭环三端自愈。
3. **单 serve 收敛**（多进程锁时代结束）：`xihe cron` 子命令全部走 admin REST（新增
   POST /cron create 路由 + runs 子命令）；`xihe cron run` 内联内核冷启动删除（REST 触发 +
   runs 查询）；jobs.json / external-agent-pids.json 写者唯一化 → **CrossProcessLock 全部
   退役，core/support/process_lock.py 删除**；bootstrap 去掉 start_scheduler 参数。
4. **CLI 端点统一**：ReplClient 换桥同款 reconnect_loop + 常驻 pump（跨端 turn 实时渲染、
   死链自愈、缺位升级）；主提示符直答（pending 审批 y/n/a、pending 澄清任意文本/编号→
   选项原文）；跨端裁决回显（self 过滤）；跨端输入渲染成同款提示符行；输入/输出行状态
   模型（画提示符前断行/提示符可见期断行/流式不断行）；会话 key 本地派生（修 CLI 重启
   堆积 0 消息空会话）。
5. **协议快照契约**：serve_client 增 8 个共享帧构造器，tests/protocol_snapshots.json =
   权威帧样例（Python 构造器与桌面 TS 帧构造区共同对齐）——防 conv_id 类契约漂移重演。

另含：桌面气泡竞态三连修（replay 过滤/attach 带 last_seq/直答后补换行）+ 重连只 attach
不 refetch（按需请求契约）；/bind /unsubscribe 订阅传播修复（改绑后新会话 turn 推不到
企微的根因）；mock 增强（reasoning 占位符、reasoning-only 兜底修空响应死循环、
{tool_result} 摘要 answer 原样/k=v、stream_delay_ms、ttft_delay_ms 改名）；TurnFeed
跨端静默降级（live=False 修企微逐帧 N 连刷）+ proc 行 ❌/✅ 错误感知；截断契约入档
（CLAUDE.md + serve/_common 硬顶一览表）。

## 关键决策存档

- **组裁决语义**：组 id 整组生效为默认，桌面逐成员覆盖为增强；"总是允许"按成员逐个
  记规则级记忆（与既有 always 语义一致）。
- **TurnFeed live=False**：跨端 turn 的企微 stream 帧无新鲜 req_id 必 40008——静默累积、
  定稿一次发（过程+回复两条），不逐帧降级（逐帧降级=企微 N 连刷实测）。
- **认领制**：桥直连 conv_bindings 维持（绑定语义归桥，用户裁决不翻转）；跨进程锁只
  退役 cron/external-pids 两处（写者唯一化后），WAL/busy_timeout 保留（桥与 serve 仍
  共享 sessions.db 文件——SQLite 锁是库级不是表级，写-写相撞场景真实）。
- **协议快照轻量形态**：桌面无测试基建（气隙无 vitest），TS 侧为文档型约束（帧构造区
  指针注释），Python 侧断言测试。
- **CLI 会话 key 本地派生**：与 -s 同语义（纯字符串推导），放弃"serve 唯一签发者"——
  空会话堆积的根源是启动即签发；首条消息落库时才真实创建。

## 已知边界 / 待办

- 桥直连 conv_bindings/sessions 维持（部署形态变化——serve 与桥分离部署/无共享盘——
  时改造为绑定数据 serve 持有 + bindings_update 推送，登记未排期）。
- spawn 跨进程仲裁锁不做：认领制 + 端口互斥自愈，实测竞态窗口无空转。
- review 高/中危遗留 9 项（approvals 记忆桶并发竞态、TurnFeed CancelledError 逃逸、
  feishu 无审批通道、TurnFeed proc 帧无 idle 退出、_send 丢弃 SendResult、压缩失败
  仍持久化、ssh _ssh_status 迭代崩溃、cron run 消耗 repeat 预算、REST create_cron
  deliver 语义）——见 review 报告，未排期。
- 需重启 serve/gateway/CLI + 桌面重开；mock-script.yaml 热加载。
