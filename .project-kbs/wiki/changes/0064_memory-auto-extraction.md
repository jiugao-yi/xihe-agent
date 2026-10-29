---
name: 0064
description: 持久化记忆自动提炼——语义层多轮窗口 + DB 派生计数 + 全异步后台管道
metadata:
  type: change
  date: 2026-10-29
---

# 持久化记忆自动提炼

对话收尾自动把用户偏好/习惯/约定/工具怪癖/环境事实提炼进 memories.json（下轮注入系统提示 `## Memory` 段）。默认开启（`memory.extraction.enabled`，显式 `false` 才关）。

## 管道（五步）

1. **触发**（`agent.py _maybe_extract_memory`，turn 线程仅两条索引查询）：`count_user_turns`（COUNT）+ `last_user_text`（LIMIT 1）。`count % interval_turns == 0` 或最后一条用户消息含显式关键词（记住/记下来/收录/存到记忆/写入记忆）即触发；仅 `completed` 退出且非子代理。
2. **组装**（daemon 线程）：`load_context_messages` → `semantic_turns` 语义窗口——只保留 user/assistant 文本行，**tool 行全弃**（执行痕迹 + 文件内容/业务数据不进通道，缩小 memories.json 暴露面），`[系统提示]` 内部行排除，steer 并入同轮用户侧，尾窗 ≤32k 字符丢最旧。
3. **LLM**：`aux.call_llm(task="memory_extraction", json_object=True)`（`auxiliary.memory_extraction.model` 可换模型，缺省回退主模型）；输出 `[{key,value,category,confidence,reason}]`，category 五值枚举。
4. **过滤**：置信度 ≥0.8（**无待确认档**——用户定案直接丢弃）→ 注入扫描（复用 store 的 `_scan_memory_content`）→ 内容闸（key/value 非空、value ≥5 字）。
5. **写入**：`memory_store.upsert_key`——单一锁站点（threading.Lock + CrossProcessLock 包 load-modify-save，tmp+os.replace 原子替换）；core 抛 `TimeoutError`，tool face 映射 `tool_error`、提炼映射 warning+跳过。每条落 key/category/confidence/reason 日志可审计。

## 关键设计决策

| 决策 | 理由 |
|------|------|
| **多轮窗口而非当前轮** | 第 2 轮说的偏好到第 5 轮触发时必须看得到。E2E 实证：触发轮只是"1+1"，提取出的两条记忆全部来自更早轮次 |
| **计数从 DB 派生（无内存状态）** | gateway/serve 每消息新建 agent，实例字段计数永远到不了 interval（首版实现真踩）；CLI/网关/桌面语义一致，重启不丢。**轮 = 会话轮内真实用户消息行**（"继续"也算——用户定案保持现状；`[系统提示]` 行经 `INTERNAL_USER_PREFIX` 统一常量排除） |
| **全异步** | turn 线程只付两条毫秒级 SQL；历史读+窗口+LLM+写盘全在 daemon。SessionDB 本就线程安全（`_execute` 持 RLock + `check_same_thread=False`） |
| **默认开启** | 用户定案（行为变更不静默开启的原约定被显式推翻） |
| **one-shot join** | `xihe chat -q` 原本 chat() 返回即退进程，daemon 提炼中途被杀——`wait_for_memory_extraction()` join；普通轮不触发零等待，"记住 X"轮多等数秒 |
| **mid-round 生效的首触偏移** | 计数含生效前的历史行，首次触发 = 生效后第一个 5 的倍数（实测 turn=20 触发，用户体感"不止 5 轮"即此）；稳态每 N 条一次 |

## 分层

- `core/services/memory_store.py` — 存储底座：文件/双层锁/注入扫描/`build_memory_prompt`/事务原语 `upsert_key`/`delete_key`（tool save/delete 与提炼共用的 load-modify-save 收敛单点）
- `core/services/memory_extract.py` — 提炼流程：`semantic_turns` 窗口/LLM/过滤/写入
- `tools/memory_tool.py` — 瘦身为纯 tool face（schema + 薄 handler），存储全权委托 store；serve `knowledge.py` 同步改走 store（跨层摸 `_save_memories` 等私有名的旧账清掉，函数转正为公共名）
- `agent.py` — 触发器 + 完成态门控；`_EMPTY_NUDGE` 改用 `INTERNAL_USER_PREFIX` 常量（与 SQL 过滤、语义过滤三处同源防漂移）

## 配置

```yaml
memory:
  extraction:
    enabled: true          # 默认开；false 关
    interval_turns: 5      # 每 N 条真实用户消息触发
    # model: ""            # auxiliary.memory_extraction.model 可换
```

## 变更文件

- 新增 `core/services/memory_store.py`、`core/services/memory_extract.py`、`tests/test_memory_extract.py`（10 项契约）
- `core/config.py`（memory section allowlist）、`core/session.py`（常量 + 两个计数查询）、`core/agent/agent.py`（触发器 + wait）、`core/agent/auxiliary_client.py`（memory_extraction 任务 + json_object 参数）、`tools/memory_tool.py`（瘦身）、`src/cli/cli.py`（one-shot join）、`src/gateway/serve/knowledge.py`（改走 store）、`config.example.yaml`、`CLAUDE.md`（Logging 约定节）

## 验证

冒烟 12 项 + `test_memory_extract.py` 10 项契约 + 全量 pytest 绿（633+）。真实 E2E（桌面 serve）：turn=20 触发、2 条提取自早前轮次（confidence 0.99/0.94）、任务干扰项未提取、注入文本被闸拦截。

## 观察点

内网网关若不支持 `response_format: json_object`，日志会出现 `memory extraction JSON parse failed`——修法为解析前剥围栏或对不兼容网关去参。

## 生效

需重启 serve/gateway（模块级缓存，老进程无提炼代码）。
