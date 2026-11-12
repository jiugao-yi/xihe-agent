---
type: change
title: 全项目审查加固——39 项发现闭环（6 角角 review × 10 轮复核收敛）
slug: 0067_full-project-review-hardening
tags:
  - security
  - hardening
  - review
status: active
created: 2026-11-11
updated: 2026-11-11
related_pages:
  - wiki/concepts/0037_approval-permission-system.md
  - wiki/concepts/0009_cron-jobs.md
  - wiki/concepts/0048_sessions-messages-reset.md
  - wiki/changes/0066_wecom-stream-timeline-redesign.md
---

# 全项目审查加固——39 项发现闭环

## 摘要

6 角角全项目 review（终审 + 10 轮增量复核收敛）→ 39 项确认发现全部闭环。每轮只审上一轮 delta，第 10 轮零发现收敛。按子系统分节记录关键契约与坑（细节见代码内注释与测试）。

## 沙箱安全（最高危，实测驱动）

- **`run_sandbox_code` 属性链逃逸**：`json.encoder.re.enum.sys.modules['os'].popen(...)` 实测可达真实 os——RP `safer_getattr` 只拦下划线名。修复：`_SafeModule` 门面（只放行叶子值，子模块属性 AttributeError；被拦属性经 `safer_getattr(obj, name, default=None)` 退化为 None，链在首个下标处 TypeError——os 不可达）。**坑：RP 8.5 的 safer_getattr 带 `default=None`，拦截不抛错而是静默退化**。
- **execute_code 双缺陷**：①头部预导入 os/glob/pathlib + 白名单 open（`os.system` 可用而审批只拦 terminal）→ 头部收紧 + 文档改真话（语言级白名单只是防误用，真边界 = 进程隔离 + env 过滤）；②RPC dispatch 无 parent_agent → 审批门与路径重写被跳过 → 透传 parent_agent。
- **沙箱审批 = 确定性拒绝 stub**：透传 parent_agent 后 ask 会弹卡，但卡等不过脚本预算且挂死会话单槽 → `_deny_ask` SimpleNamespace stub（deny 规则仍按父 config 生效、路径重写保持工作区、拒绝消息指引主会话工具）。

## 审批系统

- **cwd 双候选匹配**：dispatch 先 resolve_path 再 evaluate（原顺序让 `src/**` 类 allow/deny 匹配原始文本、解析出界路径逃逸）；`_match_texts` 产出 RESOLVED 绝对 + cwd 相对双候选（全部派生自 RESOLVED 位置，fail-closed）。**坑：`remember_rule` 必须同候选集，否则"不再问"记不上**；**裸工具名规则靠空串候选**（rule_text 为 "" 的工具仍参与匹配）。
- **审批卡 args 用 resolved JSON**（桌面卡渲染实际写入路径）。

## config allowlist（5 节静默丢失）

- `web/browser/cli/redact/prefill` 缺席两循环 → web 工具对按模板配置的用户永久隐形、cdp_port 多实例互串、redact 无法关闭。修复 + 测试钉住；**prefill 功能整体移除**（用户裁定不需要）。

## skills（功能整体不可用级）

- `skills_tool._EXCLUDED_DIRS`/`_USER_SKILLS_DIR`、`skill_manager_tool._USER_SKILLS_DIR` 等**重构残留未定义名** → NameError/下游 ImportError 全链修复。

## agent loop

- 预算催促改**顶层 `_budget_warning` 临时键**（API 视图折叠、永不落库——JSON 内嵌曾永久毒化后续轮次）；加载时 strip 兼容旧格式。
- 三条早退路径补 `_persist_messages`（首轮失败不再丢用户消息）。
- 压缩 no-op 计数门（`_compress_noop_count < 2`）——len 门无效（循环内 len 恒增长）；per-session 模型配 `_compressor_for` 缓存。

## gateway / cron

- `scheduler.set_main_loop`：gateway `_run` / serve `on_startup` 捕获循环——cron 线程投递跨 loop futures 不再 15s 假成功。**坑：曾只加定义漏接线，靠终审自查抓回**。
- `chat()` 扁平 approval kwarg 已死 → scheduler 改 `TurnCallbacks`；CLI `cron run` **内联执行**（daemon 线程被进程退出杀死）+ `set_scheduler_allowed` 哨兵（防 check_fn 自动重启复活循环）+ `(ok, error)` 返回 surfaced 到 CLI。
- feishu 补 steer/interrupt 带外钩子；`_active_agents` 锁后注册 + finally 按 agent 身份弹出；cron 取消旗标尾段匹配。

## tools / session / desktop

- `file_tools`：tracker 按 session_key 分桶 + LRU 64 上限（**坑：`_require_prior_read` 曾漏跟分桶，真实会话写文件全被拒**）；terminal 截断 `output[-15000:]` 补冒号；`_read_tracker` LRU touch 防"创建早但活跃"的会话被 FIFO 误逐出。
- delegate：`with_default_model` 克隆（共享 aux 突变曾把父压缩/标题/记忆指向委派模型）；child 补 cwd=。
- session：`_entries` 三处读写入锁（delete_session 曾漏）；`_require_prior_read` 跟随分桶（漏跟曾致真实会话写全拒——**修复引入期二过**）。
- 桌面：supervisor 双重守卫（tick 头 + await 后，防单槽定时器互踩/熔断计数被洗）；gitLsFiles `-z`；termClipboard disposed 守卫；loadActiveHistory 用 `stream.isOpen()`（truthy 恒真）。
- 企微时间线重设计独立成页：[[0066_wecom-stream-timeline-redesign]]。

## 验证

pytest 652→660（新增 sandbox escape / config sections / budget warning / crash repair / execute_code deny stub / cron script encoding / oversize stream / approvals cwd 共 ~15 用例）；tsc + desktop build 绿。**教训：修复引入期两次自引入 bug（守卫键位漏跟、脚本切错边界）均靠全量测试 + 专项用例抓回——大规模修复必须每批全量回归。**
