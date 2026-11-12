---
type: change
title: R3 重构——tool↔tool import 归零，共享机制下沉 core
slug: 0068_tool-import-zero-refactor
tags:
  - architecture
  - refactor
status: active
created: 2026-11-11
updated: 2026-11-11
related_pages:
  - wiki/changes/0042_package-restructuring.md
  - wiki/concepts/0037_approval-permission-system.md
  - wiki/concepts/0046_shared-session-terminal.md
---

# R3 重构——tool↔tool import 归零，共享机制下沉 core

## 摘要

CLAUDE.md 不变量「tool 模块零互 import（共享机制下沉 core）」结构上成立：10 条 tool↔tool 边全部消除。原则 = **按语义域整搬不拆散**（搬"域"不是"碎片"），每个新模块单一变化原因；消费方以调用点别名保持零改动；无兼容 shim（开发阶段约定）。

## 迁移地图

| 新落点 | 内容 | 消灭的边 |
|---|---|---|
| `core/services/term_tap.py` | _ssh_tap 整体（Ring/pump/订阅/输入归属）+ `is_session_alive`（自 ssh_tool 并入——纯 paramiko 探测无注册表依赖） | _local_tap→Ring、process_tool→strip_ansi、ssh_tool→_is_alive/_ssh_tap |
| `core/services/local_tap.py` | _local_tap 迁入（Ring 改从 term_tap 导入） | tools/terminal.py、process_tool、serve |
| `core/services/delegation.py` | MAX_DEPTH / child_cwd_hint（自 paths 衍生，驻 paths 侧）/ extract_tool_trace / run_single_child / unregister_child 整搬 | specialist_agent_tool→delegate_tool ×2 |
| `core/agent/vision.py` | aux 接线 + check_vision + mime 解析 + 模型回退 + 错误分类 + analyze_image（两层迁移：support→agent——**core/support 是 stdlib-only DAG 底，vision 依赖 httpx+registry 不合格**） | browser_tool→vision_tools ×2、vision_tools→ocr_tool |
| `core/support/browser_env.py` | PLAYWRIGHT_OK（guarded import，合格）+ find_system_chrome + _CHROME_CANDIDATES | web_record_tool→browser_tool ×2 |
| `core/support/url_guard.py` | 元数据端点守卫（字面 + DNS 解析级，http_tool/web_tools 共用；stdlib-only 合格） | web_tools 重复守卫 |
| `core/support/interaction.py`（扩展） | `ask_clarify` + `try_resolve_clarify`（机制体自 clarify_tool） | ssh_tool→clarify_tool、cli/bot |

## 工具面变薄

clarify_tool / vision_tools 只剩 schema + 委托 handler；delegate_tool 切 ~230 行机制（保留 `_build_child_agent` 等专属件）；`_resolve_workspace_hint` → `paths.child_cwd_hint`（语义归位：cwd 策略驻 paths）。

## 坑与教训

- **批量脚本按 def 边界切除函数时，`str.index` 找重复 def 名的 FIRST 出现会切错块**——切出了重复定义（全量测试没抓到，第二轮专审才抓）。大规模切除脚本必须断言唯一性或事后 grep 计数。
- 消费方以别名（`run_single_child as _run_single_child`）保持调用点零改动——测试 monkeypatch 目标需同步（`delegation._extract_tool_trace`）。
- 老测试对迁移符号的引用（_ssh_tap/_local_tap/vision_tools 路径）同步更新，5 个测试文件。
