---
type: change
title: 企微时间线重设计——相位旋转 / cut 完结 / 终态过程帧 / MidturnHub 双存储
slug: 0066_wecom-stream-timeline-redesign
tags:
  - gateway
  - wecom
  - streaming
  - approval
status: active
created: 2026-11-11
updated: 2026-11-11
related_pages:
  - wiki/concepts/0037_approval-permission-system.md
  - wiki/changes/0055_wecom-relay-cards.md
  - wiki/concepts/0046_shared-session-terminal.md
---

# 企微时间线重设计——相位旋转 / cut 完结 / 终态过程帧 / MidturnHub 双存储

## 摘要

用户实测"清理回收站"场景报"消息乱掉"：同一帧消息被**过程帧 ↔ 正文帧来回改写**（叙述被吸收消失）、审批定格帧**永不完结**（永久"生成中"）、审批等待互答 busy（并行子任务被"用户否决"）。本变更确立**帧旋转**契约——相位切换/审批定格时旧帧 finish=True 完结、新段开新 stream_id，任何消息正文不再被改写；`MidturnHub` 改双存储（clarify 单槽 + 审批 id 并发共存）。

## 时间线契约（修复后）

```
[过程帧：🧠 执行过程 + ⌨️✅ 工具行]   ← cut 定格时 finish=True 完结
[审批卡：⚠️ 待确认 → ✅ 已批准]       ← 整卡替换（设计不变）
[正文帧：最终回复]                    ← finish=True 携带全量体
```

## 关键决策与坑

1. **相位旋转（`_PROCESS_BEGIN` 消费点）**：内容→过程切换时若正文帧已开（叙述在流），先 `finish=True` 完结叙述帧再开新过程段。修复前：`_PROCESS_BEGIN` 仅翻 `in_process_phase`，replace-per-frame 过程视图**吸收叙述**——模型"我直接执行"的承诺文本凭空消失，用户读到"批完之后内容变了"。
2. **cut 必须完结**：旧设计"deliberately NOT finished"基于**续段复用同一 stream_id** 的前提；旋转后每段独立 stream_id，前提消失。定格帧不完结 → 企微永久"生成中"。`cut()` 文档同步改契约。
3. **终态过程帧（`_frozen_process_body`）**：定格体 = 终态头「🧠 执行过程」+ 原样 feed（💭 思考摘要 + ⌨️✅ 工具行全保留——**对齐桌面 trace 展示**，用户拍板；曾试过收敛单行摘要/去💭均被否——数据与桌面同源优先）。同帧换终态头的原因：活态文案"处理中（完成后展示回复）"完结后语义失效。
4. **收尾帧携带全量体**：WeCom `send_stream` content 是 REPLACE 语义 + `_safe_limit` 上限 → 超长回复的分块是有损预览，收尾帧须 `_delivered + _accumulated`（WeCom 取尾窗、edit 取全量）；空帧会被网关拒（空白消息）→ 零事件轮次不发。`_split_text` 丢弃分隔换行 → `_delivered` 记**分块前原文**（否则收尾帧丢段落分隔）。
5. **`force` 参数生命周期**：曾为空收尾帧引入 `force` 绕过空守卫—— redesign 后收尾帧恒非空，`force` 删除（MEDIA-only 正文清洗为空时跳过而非发空帧——WeCom 拒空帧）。
6. **取消路径同契约**：`CancelledError` 分过程帧（frozen body）/ 正文帧（full 尾窗或全量）两路关闭。

## 关联

- `MidturnHub` 双存储详见 [[0037]]（clarify 单槽 + 审批 id 共存，`resolve(None)` 优先 clarify）。
- 前置修复：`scheduler.set_main_loop`（cron 线程跨 loop 投递）、`_split_text` 分隔换行。
