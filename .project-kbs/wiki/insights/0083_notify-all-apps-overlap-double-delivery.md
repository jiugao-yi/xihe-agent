---
type: insight
title: 通知面与订阅面的重叠双投——注释断言的守卫必须核实其路径
slug: 0083_notify-all-apps-overlap-double-delivery
status: active
created: 2026-12-16
updated: 2026-12-16
tags:
  - serve
  - delivery
  - lessons
  - regression
related_pages:
  - wiki/changes/0082_session-artifacts-delivery-inbound-sink.md
  - wiki/insights/0076_dispatch-trust-model-lessons.md
---

# 通知面与订阅面的重叠双投——注释断言的守卫必须核实其路径

## 摘要

5b55682（0082 review 收尾）给 `assistant_push`/`cron_result` 恢复"app 级通知面"（`_notify_all_apps` 发给全部 `_app_sockets`）修"未订阅会话收不到通知"时，**没有排除已是订阅者的 socket**——注释声称"桌面的 replay 守卫会去重 subscriber+app 重叠"，但 replay 守卫**只覆盖重连重放路径**（重放事件带 `replay:true`，桌面跳过），live 路径两份副本都无标志 → 正在看该会话的桌面端对同一 `assistant_push` 执行两次 `patchPending`，**同一张图挂两次**；对话结束 refetch 读库（meta.deliveries fold 只有一份）替换后恢复正常。症状即"对话中重复、刷新后正常"。

## 根因结构

桌面 `/stream` socket **同时属于两个投递面**：连接即入 `_app_sockets`（turn_engine `stream()`），attach 会话后又入 `_subscribers[key]`。双通道设计（fanout 精确流 + app 级通知）对**未订阅**客户端是唯一投递，对**已订阅**客户端是双投——修复漏掉的就是这半句。

## 修法与选型

发送侧排除（方案 A，已采纳）：`_notify_all_apps` 接收 `session_key`，跳过已在 `app._subscribers[key]` 里的 socket——通知面的本意就是覆盖"没订阅"的客户端，订阅者已从 fanout 精确收到。一处改、无状态、语义正确。

备选对比（为什么不是它们）：
- **接收侧按 path 幂等去重**：去重掩盖双投而非消除；同轮两次 send_image 同路径的真重复会被误杀；要么全局去重（误杀）要么带 turn 边界（状态复杂化）。[[0076]] 的定调直接适用：结构问题在发送侧修，不在接收侧打补丁。
- **事件带 via 标志选路**：事件契约膨胀，所有消费者要理解，收益零。
- **砍掉通知面**：回到 5b55682 要修的原 bug（sidebar 未打开会话收不到通知）。

## 教训

1. **注释断言的不变量必须核实其覆盖路径**。5b55682 的注释把 replay 路径的守卫误当成 live 路径的守卫——"某守卫会去重"这类声明要问：哪条路径？什么标志？live 事件上有吗？这正是 CLAUDE.md 注释规范防的"注释声明不存在的不变量"；修复时注释已改为如实陈述（live 双投因果 + 为什么 replay 去重不够）。
2. **双通道投递问一句"两集合的交集"**。fanout（订阅组）+ broadcast（全体）的组合，交集成员必然双收；要么发送侧差集，要么事件带通道标志。serve 的事件面同类组合还有 cron_result（本次同步修）——新增通知通道时先画两个集合的交。
3. **live/持久双形态不一致是这类 bug 的指纹**。对话中重复、刷新后正常 = 本地 live 态被双事件污染、持久态单源干净。反过来（live 正常、刷新重复）指向持久层。先分诊再动刀。
