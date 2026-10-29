---
name: 0063
description: FTS 删除 O(N²) 修复 + 气泡视图加载瘦身
metadata:
  type: change
  date: 2026-10-16
---

# 会话 FTS 删除性能修复 + 气泡视图加载瘦身

## 问题 1：FTS 删除 O(N²)

`messages_fts` 触发器依赖 `UNINDEXED message_id` 列扫描，删除会话时全表扫描。

**根因**：delete 触发器按 `message_id` 匹配，但 `message_id` 列在 messages_fts 表未建索引。

**修复**：触发器改为按 `rowid` 匹配（O(1)）而非 message_id 扫描。

存量损坏行（rowid ≠ messages.rowid 的遗留数据）触发现有 rebuild 逻辑修复。

## 问题 2：气泡视图加载过重

`load_transcript_bubbles` 加载历史消息气泡，但：
- 气泡**从不显示** tool 行 content
- 只需"是否有 reasoning"

**修复**：SQL 查询直接截断 content 和 reasoning 字段。

**效果**：每次历史加载不再解析数十 MB 无关数据（"加载历史需 12 秒"报告的根因之一）。

trace 视图继续用 `load_transcript`（全量数据）。

## 变更文件

- `src/core/session.py` — +42/-9 行
- `src/gateway/serve/conversations.py` — +1/-1 行（bubble 端点改用 slim 查询）

## 验证

pytest 相关用例全绿；历史加载延迟从 ~12s 降至秒级（实测）。

## 生效

需重启 serve。
