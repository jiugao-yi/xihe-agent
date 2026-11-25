---
type: insight
title: 进程级资源的访问器形态、机械 sweep 的吞行事故与签名变更的参数序盲区
slug: 0074_db-access-singleton-and-sweep-lessons
tags:
  - architecture
  - refactoring
  - concurrency
  - mechanical-sweep
status: active
created: 2026-11-25
updated: 2026-11-25
confidence: high
derived_from:
  - wiki/changes/0073_db-store-layer-consolidation.md
related_stories:
  - wiki/changes/0073_db-store-layer-consolidation.md
supersedes: []
superseded_by: []
---

# 进程级资源的访问器形态、机械 sweep 的吞行事故与签名变更的参数序盲区

## 摘要

DB 分层重构（0073）三轮迭代沉淀的四条可复用纪律：进程级资源的访问器形态选择、依赖链 tool→store→db 的定调与 ORM 判决、机械 sweep 吞函数体的事故模式、懒单例竞态与签名重排的参数序盲区。

## 1. 进程级资源的访问器：注入模式在模块数增长时劣化，单例是归宿

三个数据模块各自 `set_db(db)` 注入（bootstrap 三处装配 + 每处未接线守卫 + 门面转发）——模块数从 1 涨到 3 时，装配/守卫/门面的维护成本线性增长，而进程里事实只需要**一个**实例（AGENT_HOME 是进程级的）。终态：`get_db()` 懒创建单例（双检锁），零装配、零守卫、调用方一行。

**判据**：资源是进程级唯一 → 访问器是模块级函数（get_xxx）；只有资源需要多实例/多配置并存时才用注入。注入参数（shared_db）保留仅为测试通道——测试隔离用 monkeypatch 重置单例 + patch 路径即可，不需要注入参数。

**依赖链同时定调（用户两轮修正）**：`tool/agent/serve/cli → store 模块（域 SQL）→ get_db() → 执行器`。tool 不认识 db；store 不放在执行器上当方法（首版把 store 函数挂成 SessionDB mixin，用户指正后下沉为模块函数）。ORM 不引入——与单连接锁纪律、整列表重写持久化、JSON 列域变换三决策正面冲突；store 层是未来换库/引 Core 的插入点。

## 2. 机械 sweep 的吞行事故：import 删除正则带 continuation 会吃掉整个函数体

跨文件 sweep 用 `re.sub(r'from core\.session import [^\n]+(\n    [^\n]+)*\n', '', src)` 删除旧导入——continuation 组 `\n    [^\n]+` 会把**函数级导入后面紧邻的缩进行**（经常是完整函数体）一并吞掉。四处消费文件（cli.py 的 cli_source 构造与 /resume 切换块、bot.py 的 _handle_steer/_handle_stop_intent 整个控制面函数体、conversations.py 的方法体）被静默吃掉，注册仍在、docstring 仍在——py_compile 全过、全量 pytest 却报 NameError/功能缺失，且部分损伤（gateway 控制面）只有 E2E 才能暴露。

**纪律**：①机械 sweep 的删除正则**禁止带 continuation 组**，只匹配单行；②sweep 后必须 `grep -rn "被删除的名字"` 全库清点残余引用——编译器查不出 NameError；③py_compile 通过 ≠ 行为正确，sweep 类改动跑行为测试是底线（[[0072]] 教训③的姊妹条）；④用 /code-review 类实测代理做独立复核——本轮 6 个 important 里 5 个是 sweep 残留，静态自查全部漏过。

## 3. 懒单例的创建必须双检锁

`get_db()` 首版无锁：两个线程同时首次调用 → 双双看到 `_instance is None` → 建两个连接 → 败者撞胜者未提交的 DDL 写锁，`sqlite3.OperationalError: database is locked`。delegate 并发测试抓出（一个子代理 error 一个 completed 的非对称失败）。修法 = 双检锁（fast path 无锁 + `with _instance_lock:` 内复检）。**懒创建的单例，创建路径本身就是共享可变状态**——与实例方法的并发纪律同等对待。

## 4. 签名重排后，映射式 sweep 保留旧实参列表 = 静默写坏数据

`upsert_usage_daily` 签名从 `(day, subject_id, model, ...)` 重排为 `(day, model, ..., subject_id=默认)`，而映射式 sweep 只替换**调用目标**、原样保留**实参列表**——每个调用点把 subject_id 写进 model 位、模型名写进 prompt_tokens（TEXT 进 INTEGER 列），静默落库无异常（外层 try/except 吞掉）。upsert_memory/set_memories 同类。**签名变更（参数增删/重排）必须逐一核对调用点实参**，映射式替换只解决"找得到调用点"，不解决"参数对不对"。empirical 验证：/code-review 代理用真实数据查落库行发现错位。

## 应用边界

以上纪律适用于任何"跨文件机械重构 + 签名变更 + 进程级资源"组合的改造；单文件小改不受影响。
