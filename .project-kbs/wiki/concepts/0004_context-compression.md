---
type: concept
title: 上下文压缩机制
slug: 0004_context-compression
aliases:
  - ContextCompressor
  - 压缩
tags:
  - architecture
  - context
  - core
status: active
created: 2026-07-01
updated: 2026-12-14
related_pages:
  - wiki/concepts/0057_context-compression-v32.md
  - wiki/entities/0001_xihe-agent.md
---

# 上下文压缩机制

## 核心设计：L1 压缩是只读视图操作

压缩**不删不改 messages 行**，只在 `compactions` 表写一条锚点记录（head 锚点 + tail 锚点 + 摘要文本）。模型的上下文由 `SessionDB.load_context_messages()` 每轮从 raw rows + 最新 compaction 动态重建。

```
messages 表（原始行，从不删除）
  └── [msg1, msg2, ..., msgN]
compactions 表（锚点记录）
  └── compaction { head_end_id=msg3._id, tail_start_id=msg8._id, summary="..." }

load_context_messages(session_id):
  rows = load_messages(session_id)          # 读全部原始行
  comp = latest_compaction(session_id)      # 查锚点
  return rows[:head_end+1] + [summary_msg] + rows[tail_start:]
```

**压缩触发阈值**：token 估算 ≥ `context_length × compression_threshold`。`ContextCompressor` 默认 0.75，`config.yaml` 可覆盖。例：128k × 0.75 = 96k。

## 压缩算法：`ContextCompressor.compress()`

### 1. 入口守卫

```python
min_needed = 3 + 3 + 1
if len(messages) <= min_needed:
    return messages   # 消息太少不压缩
```

### 2. 语义边界对齐

**head** 由 `_align_head` 确定，保护 system + 第一个**语义完整的交换对**（从 system 到该 user 的 assistant 回复及其所有 tool result），不是固定前 N 行：

```python
# 旧版固定切 3 行可能切断 mid-exchange 的 tool call pair
# 新版保护：system → user → assistant → tool → tool → (plain assistant reply)
# 返回 head_end 索引，head = messages[:head_end]
```

**tail** 由 `_find_tail_start` 确定，从后往前贪心累加，直到达到 `trigger × 40%` 的 token 预算（floor 3K，至少保护 3 条消息）：

```python
tail_budget = max(int(trigger * 0.4), min(3000, trigger))
# 128k × 0.75 × 0.4 = 38,400 tokens（不是 ~20k）
```

head + tail 之外的部分为 middle，是要被摘要的内容。

### 3. 防退化循环

如果 middle 全部是上一轮的摘要消息（`_compaction` 标记），说明 tail 预算已包含摘要本身，再压缩没有新信息，跳过：

```python
real = [m for m in turns_to_summarize if not m.get("_compaction")]
if not real:
    return messages  # 摘要无效，跳过
```

### 4. LLM 摘要

通过 `AuxiliaryClient` 生成结构化摘要（目标 4000 max_tokens）。首次压缩用 `SUMMARY_PROMPT`（六节结构：Goal/Intent / User Messages / Progress / Key Decisions / Key Facts & State / Pending Tasks / Next Steps），增量压缩用 `UPDATE_SUMMARY_PROMPT`（把前次摘要 + 新 turns 一起喂回）。

**上一条摘要从哪里取**：`compactions` 表的 `latest_compaction(session_id)`，不是内存缓存（代码里没有 `_summaries` 内存字典）。

### 5. 摘要 role 选择

摘要消息的 role 按"避免与前后消息 role 连续"的原则选择，防止 role 同角色序列：

```python
# 摘要前一条 role + 摘要后第一条 role 都不等于摘要 role
if last_head_role in ("assistant", "tool"):
    summary_role = "user"
else:
    summary_role = "assistant"
if summary_role == first_tail_role:
    summary_role = "assistant" if summary_role == "user" else "user"
```

### 6. 修复孤立 tool 对

`_sanitize_tool_pairs` 扫描压缩后的列表：
- **孤儿 tool result**（tool_call_id 不在 surviving 列表）→ 删除
- **孤儿 tool call**（id 不在 surviving 列表）→ 注入占位 stub：`"[Result from earlier conversation — see summary above]"`

### 7. 持久化锚点

如果构造时传了 `db` 和 `session_id`，写入 `compactions` 表：

```python
head_id = messages[head_end - 1].get("_id")
tail_id = messages[tail_start].get("_id")
self._db.add_compaction(session_id, head_id, tail_id, summary, summary_role)
```

### 8. 自检

压缩后 token 估算如果仍 ≥ threshold，打 warning——说明 tail 预算设置有问题或 system prompt 本身超预算。

## Token 估算

CJK 感知：正则 `[⺁-\U0010FFFF]+` 匹配汉字，每个汉字 ≈ 1 token；其余按 4 字符/token：

```python
cjk = sum(len(m) for m in cls._CJK_RE.findall(text))
return cjk + (len(text) - cjk) // 4
```

每条消息 +10 开销。tool_calls 的 arguments 也计入。

## 轻量剪枝：`lightweight_prune()`

每次 API 请求前（`should_compress` 估算）都做一次只读剪枝，**不写 DB**（下个请求重新从 raw rows 推导）：
- 保护最近 20 条 tool 结果
- 超过 200 字符且非 `<persisted-output>` 的 tool content → 替换为 `[Old tool output cleared to save context space]`

**这是估算前的预处理，不是压缩算法的一步**。

## 触发时机

- `agent.chat()` 入口：`should_compress` 估算触发时调用 `compress()`
- 压缩后以 `reasoning_delta` 通知客户端（`_notify_compressing`）
- 压缩后 system prompt 重建（memory snapshot 更新）

## 涉及文件

- `core/agent/compressor.py` — `ContextCompressor` 全部逻辑
- `core/session/message_store.py`（0073 拆包后）— `compactions` 表读写 / `load_context_messages` 视图重建
- `core/agent/agent.py` — 触发调用入口
- `core/agent/auxiliary_client.py` — 摘要 LLM 调用

## 不变量

1. messages 行从不删改（append-only，压缩只写 compactions 表）
2. `load_context_messages` 是模型的唯一视图入口
3. 压缩记录按 session_id 隔离，不同会话互不干扰
4. tail 预算 ≥ 触发线 × 40%，防止压缩后立即再触发
5. 摘要消息带 `_compaction: True` 标记，与普通消息区分

## 相关页面

- [[0057_context-compression-v32]] — 压缩 v3.2 变更记录（append-only 架构反转）
- [[0001_xihe-agent]] — agent loop 不变量
