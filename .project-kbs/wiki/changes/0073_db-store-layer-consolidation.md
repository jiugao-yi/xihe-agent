---
type: change
title: DB 访问分层重构——tool→store→db 链、数据文件迁 SQLite、get_db 进程单例
slug: 0073_db-store-layer-consolidation
change_type: refactor
risk_level: high
status: completed
created: 2026-11-25
updated: 2026-11-25
affected_modules:
  - core/session/（包化：_base 执行器 + 7 个 store 模块 + _types）
  - core/services/memory.py（memory_store 改名 + 瘦身为纯领域服务）
  - core/services/memory_extract.py
  - core/agent/agent.py
  - core/agent/compressor.py
  - core/agent/title_generator.py
  - core/agent/trace.py（分类函数下沉）
  - core/context.py
  - core/services/delegation.py
  - tools/todo_tool.py
  - tools/memory_tool.py
  - tools/session_search_tool.py
  - tools/delegate_tool.py
  - tools/specialist_agent_tool.py
  - gateway/serve/knowledge.py
  - gateway/serve/conversations.py
  - gateway/serve/timing.py
  - gateway/bot.py
  - cli/cli.py
  - app/main.py
  - desktop（KnowledgePage corrupt 协议剥离）
related_concepts:
  - wiki/concepts/0052_three-mode-architecture.md
related_changes:
  - wiki/changes/0054_session-data-model-refactor.md
  - wiki/changes/0071_timing-trace-feature.md
related_insights:
  - wiki/insights/0074_db-access-singleton-and-sweep-lessons.md
---

# DB 访问分层重构——tool→store→db 链、数据文件迁 SQLite、get_db 进程单例

## 摘要

两个叠加动因：① memories.json / todos.json / usage.json 三个数据文件为多用户做 SQLite 归宿；② session.py 神类（1758 行 / 58 方法 / 105 调用点）与 set_db 注入面碎片化（3 处隐藏句柄 + 门面守卫样板）被用户定性为可读性问题。最终形态由用户两轮定调收敛为一条依赖链：

```
tool / agent / serve / cli   ← 零 SQL、零 db 引用
   ↓
store 模块（core/session/*_store.py，普通函数持域 SQL）    ← 唯一 SQL 归宿
   ↓ get_db() 进程单例（懒创建，config 来自 load_config，双检锁）
SessionDB 执行器（_base.py：一个连接、一把 RLock、execute/commit/transaction、全部 DDL）
   ↓
sqlite3（WAL + synchronous=NORMAL + busy_timeout=5000）
```

## 数据文件 → SQLite

三张新表（CREATE 即全量 schema，开发阶段无迁移代码）：

- `memories (subject_id, key, value, created_at)` —— 用户资产；build_memory_prompt 按 subject 过滤注入
- `todos (session_key, todo_id, seq, ...)` —— 会话任务清单；`todo_id` 主键化（身份与 seq 顺序解耦），seq/id 由 `INSERT...SELECT MAX(seq)+1` 单语句计算（跨进程防撞，见 insight）；`delete_session` 清扫
- `usage_daily (day, subject_id, model, ...)` —— 日聚合分账；UPSERT 累计

数据迁移按用户指示只做 memories（19 条 → subject 'local'，原文件改名 `.imported` 存档）；todos/usage 写路径切表、历史不迁（scratch 语义）。文件迁移完成后全部删除。

## 神类拆解

session.py 拆为 `core/session/` 包：`_types.py`（SessionSource/SessionEntry/ResetPolicy）、`_base.py`（执行器 + get_db）、7 个 store 模块（session_store / message_store / trace_store / memory_store / todo_store / usage_store / fts）。**store = 模块级普通函数持域 SQL，内部 get_db()**——不是实例方法（一轮返工：首版 store 函数放在 SessionDB mixin 上，用户指正依赖链应为 tool→store→db，方法全部下沉为函数）。

- SessionDB 执行器公开 `execute` / `commit` / `transaction()`（contextmanager：锁 span + 出口 commit）/ `config` property；`_entries` 内存缓存废弃改直查（sessions 表千行级、索引直达，缓存是不必要的复杂度）
- message_meta 收拢 `delete_meta`（3 处同形 DELETE）
- trace 分类函数（bucket_for / COUNT_KEY_BY_KIND / _BUCKETS）从 core/agent/trace.py **下沉 trace_store**——修 store→agent 反向依赖；collector 正向 import

## 门面与注入的拆除（用户两轮定调）

演进：tool 经 parent_agent.db（否决：耦合 agent）→ 各模块 set_db 注入（落地一轮后否决：门面守卫样板 + 注入面碎片化）→ **get_db() 单例**。todo_store / memory.py 的模块门面函数全删；bootstrap 的 3 处数据装配删除；session_search_tool 的 check_fn 门删除。`shared_db` 参数保留仅为测试注入通道（conftest.isolate_db 重置单例 + _DB_PATH）。

## 不引 ORM 的判决

与三个核心架构决策正面冲突：①单连接 + RLock + 子代理共享连接的并发纪律（ORM engine/session-per-thread 语义要求重做）；②messages 整列表重写的崩溃安全持久化（change tracking 无增益）；③JSON 列 + 域变换（_turn_id 盖章 / goal 双视图）不是 mappable 字段。ORM 收益面（多后端/关系图/迁移/动态查询）全部不占；未来若 Postgres 化，届时引 SQLAlchemy Core——store 层正是那时的插入点。

## 附带

- todo 工具 schema 删 `list` 参数（83% 落 default、named 清单从不跨轮回访）；频率收敛写进工具描述（只在真实状态变化时更新，每调用=一次模型迭代）
- knowledge.py serve 端点改键级 upsert/delete（消整表替换竞态）；桌面 KnowledgePage 的 corrupt/force 协议与 memories.json.bak 文案剥离（三模式同步规则）
- 事故记录见 [[0074_db-access-singleton-and-sweep-lessons]]：sweep 吞函数体 ×4 文件、get_db 懒创建竞态、usage 参数序错位静默写坏——全部由 /code-review 实测抓出

## 验证

pytest 全量绿（多轮）；desktop tsc 0 错；真库副本开库冒烟（六表行数一致 + 带名访问抽查）；分层机械化检查全净（store 无反向依赖 / tool 与应用层无 get_db / SessionDB 构造点唯一）。需重启 serve/gateway。
