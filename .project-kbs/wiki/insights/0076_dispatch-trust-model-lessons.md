---
type: insight
title: 派发信任模型定调——威胁模型修正、假设必须核实、跨会话盘点方法
slug: 0076_dispatch-trust-model-lessons
status: active
created: 2026-11-25
updated: 2026-11-25
tags:
  - architecture
  - concurrency
  - dispatch
  - lessons
related_pages:
  - wiki/changes/0075_tool-dispatch-wave-and-cross-session-resources.md
  - wiki/concepts/0052_three-mode-architecture.md
---

# 派发信任模型定调——威胁模型修正、假设必须核实、跨会话盘点方法

## 摘要

工具串并行策略三轮演进(只读并行→kind 分组→全并行 Wave)沉淀的核心不是某个实现,而是
**职责边界的划分方法**:每一类"可能的坏结果"先问归谁管,派发器只留机械约束。

## 1. 威胁模型修正——内容检查防的是伪威胁

`cat a && rm b` 这条命令,**串行派发时本来就照样执行**。命令内部危不危险与它是否与兄弟调用
并行完全无关——那是审批门的职责。并行派发真正新增的风险只有一种:**同批兄弟调用互相竞态**
(同文件写写、批内写后读),而这不是命令内容能判定的,是模型纪律问题。据此:按命令内容建
允许清单/结构解析,防错了轴——枚举防不住(ipconfig /release、sort -o、git branch 逐个漏),
解析面越铺越宽(引号感知、管道分段、scriptblock 否决),而模型的 powershell 包裹习惯让覆盖率
趋近 0。**教训:为并行派发做内容白名单 = 伪安全 + 真降速。**

## 2. 机械约束必须经代码核实,不能靠假设

两轮设计里三个"硬阻塞"假设被读码推翻:

- browser 线程亲和:以为池线程会 crash → 实际早有**单 worker 线程 + queue 汇聚**
  (browser_tool `_run_on_browser_thread`),亲和已解耦;
- delegate 必须内联传亲和 → 子 agent 本就跑在池线程,经队列天然安全;
- 并发审批卡会冲突 → MidturnHub 审批是 id-keyed 共存设计,clarify 才是单槽。

**教训:为并发安全设门槛之前,先把既有防护面盘清;门槛建在被解耦的旧约束上 = 纯损耗。**

## 3. 跨会话并发面盘点方法(可复用)

两个探查维度定式:①**入口并发模型**(serve=executor 线程池/gateway=per-session worker/
cron=每 job 线程;per-conv 锁只管会话内排队,无全局上限)→ 得出"真实并发面 = N 会话 ×
批内 ≤4 工具线程 + cron";②**全局可变状态三列表**(状态 | 作用域 session/process |
保护机制 | 并发后果)→ 大部分已有防护(browser 队列、OCR 锁+Pipe、MCP 复用、SQLite RLock、
file-tracker/ssh/local_tap 会话键、interrupt contextvar),真问题收敛为两类:
**无会话键的共享队列**(媒体错投)与**单实例语义资源**(浏览器互踩)。

## 4. 全并行 Wave 的代价与兜底

批内一切执行顺序放弃(写后读观察序、browser 提交序)——兜底是提示词契约
(TOOL_DISPATCH_GUIDANCE 承重,[[0072]] 的"schema 声明 ≠ 模型遵从"教训直接适用:契约必须
进提示词层,不能只写工具描述)+ 失败自愈(响亮错误或下轮重做)。顺序敏感的调用方(模型)
必须拆轮;派发器保证的只剩:结果按 tool_call_id 回填、消息行模型顺序、逐调用失败隔离。

## 5. 租约设计的活动性表达

跨会话互斥用"空闲 TTL"时,**长操作会绕过它**:60s 慢导航期间时间戳停更,t=30s 被第二个会话
偷租,t=60s 持有者反收 busy。活动性必须用**在飞标志**(worker 执行中)表达,时间戳只覆盖
空闲判定。同理,限时获取(5s)+诚实 busy 错误优于无限阻塞——阻塞会静默饿死并发池。

## 6. 投递键 ≠ 会话键

媒体桶最初按 session_key 分桶,review 抓出:delegate/specialist 子会话排队媒体永远不被
drain(子键 ≠ 父会话键)→ 静默丢失。**分桶键必须是"消费方实际持有的标识"**(end-of-turn
drain 只认 chat_id),不是"生产方自带的标识"。会话隔离与投递归属是两个维度。
