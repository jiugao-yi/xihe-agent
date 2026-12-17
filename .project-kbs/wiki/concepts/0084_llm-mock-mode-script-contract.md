---
type: concept
title: LLM mock 模式——运行时假模型与剧本契约
slug: 0084_llm-mock-mode-script-contract
aliases:
  - mock 模式
  - MockChatClient
  - mock 剧本
tags:
  - testing
  - mock
  - serve
status: active
created: 2026-12-16
updated: 2026-12-16
related_pages:
  - wiki/concepts/0022_testing-strategy.md
  - wiki/changes/0078_approval-grouping-claim-mode-single-serve.md
  - wiki/insights/0083_notify-all-apps-overlap-double-delivery.md
---

# LLM mock 模式——运行时假模型与剧本契约

## 摘要

`mock.enabled: true` 让真实入口（chat/serve/gateway）端到端跑通而模型应答按剧本回放：工具真执行、会话真落库、WS 帧真推送，只有 LLM 输出是假的。与 [[0022]] 的 `FakeChatClient`（测试注入）是**两个东西**：MockChatClient 走 `llm_client` 双缝（`SharedContext.__init__` + `XiheAgent` fallback，覆盖 delegate/specialist 子代理），aux 侧通道（标题/压缩/vision/TTS）自动降级。

## 剧本单一来源（2026-12-16 定）

- **scenarios 只在剧本文件**——config 内联 `scenarios` 键已删除（用户拍板统一走文件）。`mock.script_file` 相对路径基于 agent_home，mtime 热加载（serve 运行中改剧本免重启）。
- **参考剧本 = 仓库 `src/mock/mock-script.yaml`**（含场景示范：并行多工具/顺序多步/委派/专家代理/澄清/审批/表格/画图+投递链/OCR，`mock_ocr.png` 同目录）。部署时拷到 agent_home 或 config 直接指仓库路径。

## 剧本语义（契约要点）

- `match` 对每轮**最后一条用户消息**子串匹配（`regex: true` 正则）；空 match = catch-all，仅当其他全未命中。
- turns 逐消费步进：游标 = 最后一条 user 之后追加的 assistant 行数（**从消息列表推导、永不存实例上**——一个 client 实例服务所有并发会话，实例态会串轮）。耗尽/未命中 → 自动兜底（工具结果摘要 / echo）。
- 占位符：`{tool_result}`（全量解析：JSON 的 text/answer 原样含换行、其余字段摘要行、单条 4000 硬顶——对齐企微 `[:4000]` 静默丢尾边界）、`{user_message}`、`{tool_result.field}`（**字段引用**：引用最后一条工具结果的 JSON 字段，dict 型 arguments 值级递归解析——把工具输出接龙进下一工具入参，如 send_image 引用 image_render 的时间戳路径；序列化 JSON 整串替换会展开转义破坏 Windows 路径，必须值级）。
- `{tool_result.field}` 只认**最后一条**工具结果——工具间接龙必须"渲染→投递成对紧跟"，两次渲染连续发生后前一次的路径不可达。
- reasoning-only 步会触发空响应 nudge 死循环（nudge 是 user 消息、游标归零、同一步无限重发）——think 与 answer 必须合并一步。
- arguments 可写 dict（自动转 JSON）或预序列化字符串（故意截断可验证参数自愈路径）。

## 三模式注意

- gateway 实例须独立端口 + 显式先起 serve（否则桥接管默认端口上的真 serve，mock 静默失效）；desktop 从默认配置 spawn serve——mock 要开在默认 config.yaml。
- 剧本调 ask 规则工具时 CLI/桌面会等审批卡（headless 自动拒绝）——这正是审批流验证路径。

## 配套坑存档

- YAML 双引号标量里的**字面换行**会被折叠成空格（mermaid 源单行化 → 解析失败）——多行内容写 `\n` 转义或 `|` 块标量。
- mermaid 渲染错误的 JS catch 对象拼接输出 `[object Object]`（已修：取 `e.message` / JSON.stringify 兜底）。
