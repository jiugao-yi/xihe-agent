---
type: change
title: 工具派发全并行 Wave——kind 系统拆除、信任模式契约、跨会话资源修复
slug: 0075_tool-dispatch-wave-and-cross-session-resources
change_type: refactor
risk_level: high
status: completed
created: 2026-11-25
updated: 2026-11-25
affected_modules:
  - core/registry.py（parallel_ok 字段与 kind 系统删除，58 处注册标注清扫）
  - core/agent/agent.py（_dispatch_tools 单池 Wave 重写；审批/澄清等待 span fork 化）
  - core/agent/prompts.py（TOOL_DISPATCH_GUIDANCE 全局并发契约）
  - core/support/session_ctx.py（新：会话键 contextvar）
  - core/support/interaction.py（clarify busy → not_delivered 语义）
  - tools/browser_tool.py（跨会话租约 + 录制 gate + worker in-flight 标志）
  - tools/web_record_tool.py（进程锁限时获取）
  - tools/send_message_tool.py + gateway/bot.py（媒体桶 chat_id 化）
  - core/session/_base.py（transaction 异常回滚）
  - core/session/memory_store.py + gateway/serve/knowledge.py（rename 单事务）
  - tools/file_tools.py（原子写保持目标权限）
  - gateway/commands.py（/resume 死分支清理）
related_concepts:
  - wiki/concepts/0052_three-mode-architecture.md
related_changes:
  - wiki/changes/0071_timing-trace-feature.md
  - wiki/changes/0073_db-store-layer-consolidation.md
related_insights:
  - wiki/insights/0076_dispatch-trust-model-lessons.md
---

# 工具派发全并行 Wave——kind 系统拆除、信任模式契约、跨会话资源修复

## 摘要

用户三轮质询驱动的设计收敛:原 kind 分组(只读并行/写独占)在真实对话里覆盖率≈0(模型的
`cd X && powershell "...| Select-Object"` 命令习惯三重触发内容否决),且其防御对象被论证为
伪威胁——**命令内部危险性与并行无关**(串行时代照样执行,归审批门);并行真正新增的风险只有
同批兄弟竞态,归模型纪律契约。最终形态:

```
职责一:调用内容危险性        → 审批门(不变)
职责二:同批调用独立性        → 提示词契约(TOOL_DISPATCH_GUIDANCE,全局层)
职责三:机械约束             → 下沉工具自身(browser 队列/桌面锁/媒体桶/SQLite RLock/OCR 串行)
派发器:_dispatch_tools       → 单池 Wave,零门槛零分组
```

## 实现

1. **registry**:删 `parallel_ok` 字段与 `coalesce_kind`/`is_coalescable`(58 处注册标注脚本清扫,
   保留混合 CRLF/LF);`read_only` 保留为注册元数据(用户明确指示不删);`_BLOCKING_SLOT_TOOLS` 删除。
2. **`_dispatch_tools` 单池 Wave**:一批全部并发。**进程级常驻派发池**(`core/support/pools.py`
   统一归属池创建策略:`DISPATCH_POOL_SIZE=8` 惰性双检锁创建、跨批次复用——快批次不再付线程
   创建/销毁开销,CPython 退出时 join;嵌套/委派波次走 `new_marked_pool` 一次性带标记池);
   **delegate 保持独立拓扑**——children executor 线程经 pools 标记,子回合派发检测标记后用
   一次性池,绝不回流共享池(否则 delegate 处理器占满池 + 子回合工具排队等同一池 = 结构性
   死锁);结果按 tool_call_id 回填、模型顺序追加(持久化/replay 不变);逐调用 try/except 失败
   隔离。**children-sink 逐调用浅拷贝**(`ctx = dict(tool_context)` + fresh sink)——池 worker
   共享 tool_context,不拷贝会跨调用污染。
3. **TOOL_DISPATCH_GUIDANCE**(prompts.py 全局层):同批并发、完成顺序不定、依赖调用拆轮、
   状态交互工具同样适用(顺序不保证,先导航后截图必须拆轮)。
4. **browser 跨会话租约**(用户三选一拍板:租约+busy 拒绝):per-session holder + 30s 空闲 TTL +
   **worker in-flight 标志**(长操作期间不许被偷租约——纯时间戳外推会被 60s 慢导航绕过,review 抓出);
   会话键经 `core/support/session_ctx` contextvar(`_dispatch_one` 绑定,免改 17 个调用点);
   异会话调用 → `BrowserBusyError` → error 行。
5. **录制 gate**:`_br_record_begin/end` 单录制进程级互斥(`_BR_HOLDER/_BR_ACTIVE` 单槽全局);
   `web_record` 进程锁限时获取(5s,超时诚实 busy 错误,不再静默阻塞数分钟饿死池)。
6. **媒体桶 chat_id 化**:`_pending_media` 按 **chat_id(投递目标)** 而非 session_key 分桶——
   delegate/specialist 子会话键不同但投递进父会话聊天,end-of-turn drain 只认 chat_id;
   异会话 chat_id 不同,隔离保持。

## code review 10 项闭环(3 important + 7 nit)

① 双 clarify 同批竞抢 MidturnHub 单槽 → busy 语义改 `not_delivered`(不再伪装"unanswered"误导模型);
② 租约 mid-flight 偷租(见 4);③ 提示词"按调用顺序串行执行"与 Wave 现实相悖 → 改写为"顺序不保证必须拆轮";
④ 审批/澄清等待 span `begin/end` 在并发等待下互相 pop 共享栈 → 改 `fork/close_span`(无栈副作用);
⑤ 子会话媒体静默丢失(见 6);⑥ `transaction()` 异常不回滚,半截语句被下一次无关 commit 冲掉 → rollback+raise;
⑦ knowledge 重命名 delete+upsert 跨两事务,中间崩溃丢值 → `memory_store.rename_memory` 单事务;
⑧ write_file 原子写 mkstemp 0600 收窄 POSIX 目标权限 → os.chmod 还原目标 mode;
⑨ web_record 无限时阻塞(见 5);⑩ commands.py /resume 死分支(会话切换代码在 store 重构中丢失,
唯一调用方必带 adapter 走早退)→ 收敛为诚实 "仅在 CLI 可用"(CLI 自有 `cli_resume`,cli.py:405 拦截)。

## 明示放弃(信任模式推论,用户定调)

- 批内一切执行顺序:含写后读观察序(`[write_file A, read_file A]` 同批并发,读可能 stale)、
  browser navigate→snapshot 提交序(乱序 = 偶发浪费一轮或响亮错误,自愈)
- 双 clarify 同批:busy 槽位兜底 → not_delivered 错误行,模型下轮恢复

## 测试与验证

L2 Wave 用例(barrier 证明同批读写全并发 / children-sink 每调用独立 / 模型顺序回填)+
browser 租约 3 用例(同会话续租/异会话拒绝/空闲过期)+ 媒体桶 3 用例(会话隔离/子会话共享父桶/默认桶);
全量 pytest 绿(exit=0;`test_process_lock`/`test_diagnostics::..._401` 为已知 xdist 环境 flake,
单跑全过)。**需重启 serve/gateway 生效。**

## 已知边界(未修,明示接受)

computer `_last_shot` diff 基准跨会话串档;skill 目录写 TOCTOU;`_specialist_tools` 等次级无锁项;
file staleness check→replace 微小窗口(last-wins)。多会话盘点结论:除本轮 4 项外无错投/崩溃级风险,
详见 insight 0076 §3。
