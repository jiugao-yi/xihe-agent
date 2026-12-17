# 当前活跃工作

> 当前进行中的需求、变更、待决问题。会话开始时优先查阅。


## 已完成：OCR 换 RapidOCR + 依赖门控清除 + 双投回归修复 + mock 增强（2026-12-16，pytest 756）

四件：①**OCR 后端 PaddleOCR→RapidOCR**（`rapidocr-onnxruntime` 进主依赖 + build-cli collect，桌面包开箱即用 OCR；EDR 拦 onnxruntime 的旧结论已实测推翻）；②**pip 依赖 check_fn 门控全清**（httpx/paramiko/RestrictedPython/playwright/rapidocr 等 gate 删除——依赖均在主列表，正常安装不可缺失；配置/平台/外部二进制/通道门保留）；③**双投回归修复**（[[0083]]：5b55682 的 `_notify_all_apps` 未排除订阅者 → live `assistant_push` 双投同图重复，发送侧差集修复）；④**mock 增强**（`_tool_digest` 全量解析 + `{tool_result.field}` 字段引用占位符 + 表格/画图/OCR 三剧本 + mermaid 错误对象字符串化修复）。需重启 serve。

## 已完成：会话产物目录化 + 投递归口 inbound + 多端投递（2026-12-14 晚，pytest 750）

[[0082_session-artifacts-delivery-inbound-sink]] 承载实现。**四件套**：①`paths.session_artifacts_dir`——产物从全局平铺改会话绑定（`AGENT_HOME/<family>/<conv尾段>/`；cdp-profile 登录态不绑）；②方案 A——DesktopChannel 退化纯路由，persist+broadcast 收 `serve/inbound.py`，新增 `DeliveryChannel` 基类，turn_id 注入下沉 delivery 层；③`deliver_to_conversation` 多端化（全部绑定端点，对齐轮事件 fanout）；④折叠透传 attachments（修复桌面历史不显示图）。配套：`image_render` 删 output 参数（路径工具自有）、send_message_tool→media_send_tool 改名、scratch 教学段注入实际路径、emitter 删换行规范化（逐字透传）、Mermaid hooks 违规修黑屏 + mermaid 混合边语法进 skill 教学段。事故链与修法详见 change 页。需重启 serve。


## 已完成：误删会话恢复 + cwd 单一真相大核查订正（2026-12-14，pytest 753）

数据侧：12-11 cleanup 误删的 134 个历史会话已恢复（化石行=列错位可修复数据，restore 脚本三件套入 scripts/；根因复盘见 commit 36cf9e1——**错位数据应先修复再判空**）。wiki 侧：本轮按代码逐页核对——[[0031]] 重写为 cwd 单一真相契约（绑定上收服务端、send 帧无 cwd、default_workspace 回退、CLI 惰性绑定）；[[0024]] 协议表对齐（service/channel 更名、title_updated/activity_at 帧、regenerate/workspace 端点、serve 迁 `src/serve/`）；[[0009]] cron 多端投递+失败上浮；全库 `gateway/serve/` 旧路径订正。覆盖 12-07~12-14 间未入 wiki 的批次：cwd 改造+深审四批（f1881a2..ce54a76）、文件树 Explorer 语义、docx/pdf/xlsx 预览与浅色主题、标题重生成/`serve -stop`/dev:restart、桌面会话状态重构四批+终审复审（aa6c7f7..a251491，细节见 git log，多数为桌面端实现修复未单开 wiki 页）。


## 已完成：可读性重构——回合分相 + turn_engine 收编（2026-12-07，pytest 全量绿）

[[0080_readability-refactor-turn-phases-and-turn-engine]] 承载实现，走读图见
[[0079_conversation-code-walk]]。**两刀**：agent 侧 `_chat_turn`(417行) 分相为
`run_turn → _prepare_turn/_tool_loop/_finish_turn` + 轮内状态外提 `TurnState`
（`active_turn_state()` 公开句柄，delegation/external_agent 的 getattr 偷回调归零）；
serve 侧 conversations/control/commands 三 mixin 私有三角环收编为
`turn_engine.py`（回合全生命周期一模块，`_handle_send` 定义与调用同文件，
IDEA 可追），conversations.py 退化为历史/CRUD 视图，control.py 删除，commands.py
撤 mixin。顺带：ruff 守门（E,F,B,C901）+ test_architecture（core 禁模块级
import tools）+ 死状态 `_sub_fails` 删除。review 修回两处压缩路径行为回归
（noop 计数重置 / empty 二级 turn_base）。需重启 serve/gateway。


## 已完成：审批聚组 + 多端 serve 认领协调 + 单 serve 收敛（2026-12-04，pytest 全量绿 + tsc 0 错）

[[0078_approval-grouping-claim-mode-single-serve]] 承载整批实现（mock 模式逼出四个真实缺陷驱动的收敛）。**五条主线**：①审批聚组（同批同规则并发 ask 聚一张组卡，组裁决整组生效/桌面逐成员覆盖，修并行 Wave×ask 规则的卡片洪水）；②多端 serve 认领协调（桌面 always-fresh→认领制+boot 单飞，gateway/CLI 缺位 watchdog，`-restart` 统一）；③单 serve 收敛（`xihe cron` 子命令走 admin REST，CrossProcessLock 全部退役、process_lock.py 删除，`xihe cron run` 内联内核冷启动删除）；④CLI 端点统一（常驻 pump+reconnect_loop、主提示符直答、行状态模型、会话 key 本地派生修空会话堆积）；⑤协议快照契约（tests/protocol_snapshots.json 权威帧样例，Python/TS 双端对齐）+ 截断契约入档。**已知边界**：桥直连 conv_bindings 维持（绑定语义归桥，部署形态变化时再改造）；review 高/中危遗留 9 项未排期（approvals 记忆桶并发竞态、TurnFeed CancelledError 逃逸、feishu 无审批通道等——见 review 报告）。需重启 serve/gateway/CLI + 桌面重开。


## 已完成：三端会话打通——0060 hub-and-spoke 全量实施（2026-11-26，全量 pytest 绿）

[[0077_unified-session-hub-implementation]] 承载实现（设计见 [[0060]]，三轮定稿：sessions 删五列 / conv_bindings 映射 / 指认后归一）。**核心**：企微消息经 conv_bindings 路由到任意会话跑轮（跨端收敛同历史）；serve 事件订阅组广播（多端同看）；桥进程独立存活（serve 重启不掉平台线，POST/DELETE /platforms 热插拔）；CLI 客户端模式（探测 serve 优先，回退嵌入式）；企微 /bind 命令（仅私聊）。**已知边界**：审批卡桥翻译/桌面 UI 适配/交互式 REPL 客户端化为余项；sessions.db 结构变更需重建旧库。需重启 serve。

## 已完成：工具派发全并行 Wave + 跨会话资源修复（2026-11-25，pytest 全量绿）

[[0075_tool-dispatch-wave-and-cross-session-resources]] 承载实现与 [[0076_dispatch-trust-model-lessons]] 沉淀定调。**两层职责**:调用内容危险性归审批门、同批独立性归提示词契约(TOOL_DISPATCH_GUIDANCE 全局层,信任模式);派发器零门槛——`_dispatch_tools` 单池 Wave,registry 删 parallel_ok 与 kind 系统(58 处标注清扫),children-sink 逐调用浅拷贝(delegate 进池)。机械约束下沉工具自身:browser 跨会话租约(30s TTL + worker in-flight 保护,异会话 busy 拒绝)、录制 gate、web_record 限时锁、媒体桶按 chat_id 分桶(修子会话静默丢失)。code review 10 项闭环(clarify busy→not_delivered / 审批等待 span fork 化 / transaction 回滚 / rename 单事务 / write_file 权限保持 / /resume 死代码)。**明示放弃批内一切执行顺序**(写后读观察序、browser 提交序——契约管,自愈)。多会话盘点:除本轮 4 项外无错投/崩溃级风险;未修边界=computer _last_shot 串档、skill TOCTOU。需重启 serve/gateway。

## 已完成：DB 访问分层重构——tool→store→db + 数据文件迁 SQLite（2026-11-25，pytest 全量绿 + tsc 0 错）

[[0073_db-store-layer-consolidation]] 承载实现与判决。依赖链定调：tool/agent/serve/cli → store 模块函数（唯一 SQL 归宿）→ get_db() 进程单例 → 执行器（_base：连接/锁/execute/commit/transaction/DDL）；不引 ORM（与三核心架构决策冲突，判决存档）。数据文件 memories/todos/usage 迁入 sessions.db 三表（subject 分区就绪、值先 'local'，迁移只做 memories）；session.py 神类拆包。[[0074_db-access-singleton-and-sweep-lessons]] 沉淀四条纪律（注入模式劣化判据 / sweep 删除正则禁 continuation 组 + grep 被删名残余 / 懒单例双检锁 / 签名重排必核调用点实参——usage 参数序错位静默写坏实测）。需重启 serve/gateway。

## 已完成：时序追踪功能 + goal 展示字段（2026-11-24，pytest 全量绿 + tsc 0 错）

[[0071_timing-trace-feature]] 承载实现与数据模型（turn_traces 单事件表：kind 判别 + 稀疏 tool_call_id 关联键 + 双口径 duration/owned；goal 单一归宿 messages.tool_goal，时序表零冗余）。功能：live span_frames 实时时间线（子代理经 delegation 桥转发,`subagent-N/` 归属）、归因占比、瀑布/树形双视图、goal 全链路（schema required 注入 + 教学段 + messages 列 + JOIN 组装）、CLI 摘要与 `xihe trace`。[[0072_optional-meta-field-emission]] 沉淀三条教训（提示词教学承重/回放剥离致行为漂移/改名扫 keyword 失配——delegate 并行路径 TypeError 事故）。基线数据：最新一轮 378s=模型 304.7s(80.6%,26 调用)+工具 72.8s(单条 pytest 47.8s)+gap 0.45s——系统侧零浪费。需重启 serve/gateway。

## 已完成：plan mode 契约重设计（2026-11-19，pytest 656 绿）

[[0070_plan-mode-contract-redesign]] 承载事故复盘与新契约。**plan 轮产出=方案文本直接回复用户**：不自动落盘（scratch/plans 机制删除）、不自动启动执行轮（三入口自动执行段删除）、无 clarify 提交门（plan_approved 机制删除）；落盘/执行由用户后续消息驱动。内容密度=大方案（PLAN_MODE_LAYER 重写：方向+关键决策+取舍，少量定向读）。roster 保持 base；**沙箱 roster 绕过洞知情接受**（approvals mode:auto/allow 规则下 plan 轮可经沙箱写文件，波及所有受限 roster，靠审批配置兜底——用户定调）。需重启 serve/gateway。

## 已搁置：网络抓包 capability（2026-11-17 整体回退，需求错位）

[[0069_network-capture-capability-design]] 承载全部设计结论、踩坑清单与重启蓝图（supervisor/worker 子进程模型修 mitmproxy ctx 单例；proxy/local/reverse 三模式；local spec 进程匹配语法真相；DNS/CA/全机拦截事故）。回退原因：用户真实需求是**传输层连接 + 全量报文内容**，已实现的 HTTP 语义面不覆盖；TCP 观测的 payload 策略（SSH/TLS 密文 vs 明文协议）未定义。CA 已装（CurrentUser\Root）且 mitmproxy 12.3.1 仍在环境；代码副本在仓库外临时归档（非永久）。重启前必须先定需求边界（HTTP 面 vs 传输层+payload）。

## 已完成：全项目审查加固 38 项 + R3 tool↔tool 归零 + 企微时间线重设计（2026-11-11，pytest 660 绿 + tsc/build 绿）

[[0066]] [[0067]] [[0068]] 三页沉淀。**企微时间线契约**：帧旋转（相位切换/审批定格时旧帧 finish=True + 新段新 stream_id，任何正文不再被改写）、终态过程帧（🧠 执行过程，💭 去除、工具行保留）、收尾帧携带全量体（WeCom 尾窗/edit 全量）；**MidturnHub 双存储**（clarify 单槽 + 审批 id 共存——并行读组/子代理不再互答 busy）；**审批 cwd 双候选**（RESOLVED 绝对 + cwd 相对，fail-closed）。**加固要点**：sandbox _SafeModule（RP safer_getattr default=None 静默退化陷阱）、execute_code deny-stub、config allowlist 补 web/browser/cli/redact、agent 早退持久化/压缩计数门、cron set_main_loop + TurnCallbacks + CLI 内联 + set_scheduler_allowed 哨兵、desktop supervisor 守卫/剪贴板/git -z。**R3**：tool↔tool import 归零（term_tap/local_tap/delegation/vision/browser_env/url_guard 迁 core）。**已知边界**：企微气泡无原生折叠（单行摘要为等价形态）；/reset 不清长期记忆（memories.json）。

## 已定调未实施：三端会话打通——hub-and-spoke 架构（2026-10-22）

[[0060_unified-session-hub-architecture]] 承载完整定调（用户多轮质询锤炼：统一进程 → bot 免重启热插拔 → 桥进程分离 → workspace/并发/通信语义）。**目标形态**：serve 唯一 hub，企微/飞书=独立桥进程（平台 WS ↔ serve WS 翻译器），桌面/CLI=localhost WS 客户端（CLI 带嵌入式回退）。**两层缺一不可**：session 绑定语义层（scope=all + bind_session_key + CLI 放开 platform 过滤）+ 运行时层（桥进程/回合队列/workspace 亲和）。分期 Phase 0（会话语义层 1~1.5 天）→ Phase 1（桥进程+热插拔 3~4 天）→ Phase 2（CLI 客户端化 2~3 天）→ Phase 3（跨端实时 1~2 天）。**用户明确：方案先记录，确认改造时再动手。**

## 已完成：上下文压缩 v3.2 + 桌面滚动竞态修复 + 连通性探针改对话（2026-09-23，全量 pytest 绿 + tsc 0 错 + build 绿）

[[0057]] [[0058]] [[0059]] 三页沉淀本批。核心：**压缩架构从"物理覆盖 DB"改为 append-only + compactions 视图**——messages 行零删改（rewrite_messages 改只增，hash 前缀缓存删除），压缩写 compactions 记录（head/tail message-id 锚点），模型看 `load_context_messages` 视图、桌面照常查 raw 全量历史（"压缩吞掉桌面历史"实测质询驱动的架构反转）；CJK tail 口径统一（修压缩震荡）、_align_head 语义回合保护、闭环校验、七段通用摘要+事实枚举（零元数据推导）、usage 校准触发跨实例化、微压缩入 API 边界、阈值 0.75、**零新增配置项**（4 个开关与归档表/后台压缩/L0.5/msg_type 全否决，决策链存档页内）。另：桌面流式滚动竞态（用户上滑被程序化 scrollIntoView 洗掉——意图事件立即解除 + programmaticScroll 一次性标记）、连通性探针弃 GET /models 改最小对话（POST /chat/completions，ok/error/note 分离）。存量损坏测试 test_stream_attribution 顺手修（TurnCallbacks 收敛漏改）。**注意：sessions 表加列 + compactions 新表，旧库不兼容（开发阶段约定）；serve/gateway/桌面需重启。桌面压缩折叠卡片 UI 待做（serve 数据已先行）。**

## 已完成：企微中继卡体系——审批/clarify 交互卡 + 协议实测（2026-09-21，pytest 593 全量绿）

[[0055]] 沉淀实现、[[0056]] 沉淀协议实测。功能面：**审批按钮卡**（批准/拒绝/总是允许，点击即裁决 + 5 秒窗卡面终态 + desc 回填 summary）、**clarify 选择卡**（vote 官方 schema，单选/多选由模型 multi_select 声明，选项原文随卡登记、oN 序号折回原文作答）、**通用中继卡路由表**（approvals.py，按 (kind,id) 精确命中）、**健康探测持久化**（wecom_cards.json，2 张 0 事件自动停用回落文本）、cron 后台审批卡。文本 y/n/a 通道并存。**协议实测七轮 spike**（insight 0056）：毒字段静默丢弃（task_id 冒号/source/错 schema）、卡型可用性真相、5 秒更新窗、单连接互顶。**自检工具**：scripts/wecom_card_spike.py（审批）/ wecom_clarify_spike.py（clarify）。**注意：gateway 需重启生效；企微幻觉文件 scripts/wecom_longconn_card.py 建议删除（未删，待定）。**

## 已完成：会话数据模型重构——uuid 主键 + message_meta 拆分 + 附件/审批持久化（2026-09-20，pytest 594 绿 + tsc 0 错）

[[0054]] 沉淀本批（[[0048]] 大订正）。核心：**分类标准「没有它 LLM 上下文是否缺失」**——messages 纯模型面向（uuid4 主键 + `ord` 会话序锚），message_meta 收四样应用附属（reasoning/usage/attachments/approval）。功能面：**附件气泡不变形**（content 恒为用户原文，提示块 API 边界注入；桌面 Ctrl+V 粘贴上传图片/文件）、**审批决议持久化**（meta.approval 列，trace 徽章刷新可见）、**system 不再持久化 + 孤儿清理**（86.6→47.5MB）。坑存档：FTS external-content 的 rowid 别名限制（TEXT 主键必须内容表模式）/ ord 按会话不按轮（跨轮 transcript 排序）/ `max(x) or -1` 吞 0 / 注入索引对位错（测试数据缺 system 前缀漏抓）。**表结构变更与迁移不进项目代码**——历史库走独立脚本 `scripts/migrate_messages_v2.py`（幂等可恢复）。**注意：serve 需重启；桌面 id 全部 string 化（不透明令牌，逻辑零变）。**

## 已完成：三模式调用架构收敛 + plan mode + 技能/工具整备（2026-09-16/17，pytest 584 绿 + tsc 0 错 + 桌面 build 绿）

[[0052]] [[0053]] 两页沉淀本批。核心：**四层架构**——SharedContext（应用装配：重状态持有 + `create_agent` 唯一工厂 + bootstrap_process 组合根；`init_agent` 移出 core 回 CLI 模式层）/ XiheAgent（一轮执行机器：chat 门面 + _chat_turn 轮体 + _dispatch_tools 调度 + TurnCallbacks 7 参数签名）/ **AgentTurnRunner**（轮装配调度：Params+Callbacks 进、TurnResult+PlanOutcome 出，**构造即就绪**传 agent 复用未传自建）+ 入口只剩协议/串行化/投递。功能面：**plan mode**（roster 物理只读 + clarify 结构化批准零文本解析 + 批准后自动执行轮，桌面 📋 开关 / CLI /plan / 网关 /plan）、**regenerate 遗忘语义**（REGENERATE_HINT 独立重答 + 两段式删除确认）、**office 工具集**（excel/word 四动作 + send_file 投递）。**生效：重启 serve/gateway + 桌面；新依赖 matplotlib/openpyxl/python-docx/markdown。**

## 已完成：可视化体系——skill + 桌面 html renderer + image_render + xfile 图片链（2026-09-16，pytest 568 绿 + tsc 0 错 + 桌面 build 绿）

[[0051]] 三模式可视化补全（同日 CLAUDE.md Gotchas 立硬规则"三模式同步考虑"）：**visualization skill**（调研 doubao-visualization 借鉴白名单/数据真实性/输出结构，通道=mermaid 原生 / `html type="renderer"` 沙箱块 / image_render，三模式路由写死 description）+ **桌面 html renderer**（沙箱 iframe allow-scripts + 高度上报）+ **image_render 统一工具**（data/mermaid/html/markdown 四源；matplotlib + 独立无头 Playwright；vendor mermaid.min.js 3.5MB；落 `AGENT_HOME/charts`；两个候选工具按"少且精"合并）+ **xfile:// 本地图片链**（特权协议仅图片、占位 host+整段编码、附件条**正文单源**——live 与刷新一致）。坑：自定义协议 host 陷阱 / markdown 反斜杠吃路径（禁模型嵌图）/ hint 与 description 信号必须一致 / mermaid 无 hbar。**注意：serve 与桌面均需重启；新增依赖 matplotlib、markdown。**冒烟四话术：网关图表（企微收图）/ 桌面 mermaid 题 / hbar 题（正文路径+附件条）/ 刷新持久性。

## 已完成：终端体系整备——agent 终端收敛 + 本地终端独立（2026-09-15，pytest 558 绿 + tsc 0 错 + 桌面 build 绿）

[[0050]] 用户报「terminal 自动打开很吵、Agent 标签打印乱」起的三段改造 + 两轮减法：**agent 终端自动打开收敛**（仅 ssh_connect/process start 立即弹；terminal 5s 延时打开且卡审批时挂起；静音改会话粘性；selOwnerRef 不抢用户 tab）+ **conv 通道打印治乱**（一行头 `—— $ cmd`、cwd 变化才显；LineTap 行纪律防双流截断；StreamDecoder GBK 回退——**`locale.getpreferredencoding` 在 UTF-8 模式下说谎，必须 `getencoding`**）+ **快速连接与本地 tab 整链删除**（连接统一交给 agent，origin 全拔）+ **tab 可见性 = 当前对话 ∨ 活跃运行** + **viewer 永不创建频道**（修"开着面板切对话孵化空 Agent tab"）+ **Run 面板重做为 ShellPanel 通用本地终端**（多 tab 交互式、不绑 workspace、窗口级全宽 dock；`main/terminals.ts` 多会话 ConPTY + 游标回放；run.ts 一次性执行/历史删除）。顶栏按钮定名 agent终端/本地终端；README「Why xihe」补终端条目。0046（三源→双源大订正）/0025/0043 同步。**注意：serve 侧（terminal.py/_local_tap.py/ssh_tool.py 等）需重启 serve 生效；桌面 main IPC 改动需整体重启 `npm run dev`。**手动冒烟建议：秒级命令不弹/>5s 命令到点弹/关面板后本会话不再弹/process 轮询不扰/切对话不孵化 tab/本地终端多开与交互/Play 入口在新 tab 可交互执行。

## 已完成：桌面端单 agent 收敛——多 agent 骨架清除（2026-09-14，pytest 542 绿 + tsc 0 错 + 桌面 build 绿）

[[0026]] 终态落地：桌面唯一 agent = xihe（main 托管 serve）；claude/codex 经 xihe 的 `external_agent` 工具访问。**store 扁平化**（`agents[]`/`selectedAgentId`/`Agent` 描述符/`serveBacked` 全删 → `conversations`+`activeConvId`+`serveModel`，action 全去 `agentId` 首参，持久化零迁移）+ **serve 删 `GET /agents`**（model/capabilities 从 `/health` 取）+ 删死文件 common.tsx + cron_result/complete 列表刷新有意放宽（cron 新会话即时出现）。wiki 同步：新增 [[0047_desktop-single-agent-collapse]]，[[0028]]/[[0029]] 加已过时注记（**ClaudeRunner 双引擎已删除，不再反映当前代码**），[[0025]]/[[0024]]/[[0026]] 订正。变更详见 [[0047_desktop-single-agent-collapse]]。**注意：`.py` 改动需重启 serve 生效（桌面端点「重启 xihe」）；桌面 renderer 改动 `npm run dev` 重启或 Ctrl+R。** 手动冒烟建议：首启自动选会话 / 重启恢复 / cron 推送 / 重连 attach / 删活动会话回退 / 工作空间行操作。

## 已完成：桌面端开发工作台 Phase 1 + 头部交互重构 + git 行标记（2026-09-02，桌面 build 绿 + serve pytest 绿）

面向 IT 开发者的工作台补全：**Monaco 编辑器**（气隙引入方式：ESM + ?worker + React.lazy，无 CDN loader）+ **chat/workbench 双模式布局** + **编辑器 tab/外部变更协调**（fsVersion + dirty 横幅）+ **diff 可视化**（serve write_file 结果内嵌 unified diff + DiffBlock + 审批卡「查看变更」Monaco 对比）+ **文件树 git 装饰** + **IDEA 紧凑树**（单链目录合并）+ **运行面板**（每 workdir 一槽 + 历史）+ **共享终端三源**（本地/agent 本地命令/SSH 共写一通道）。后续交互定稿：头部按钮与工作空间绑定关联规则 + `inWorkbench` 生效布局推导（防"无绑定困在工作台"死角）+ 品牌资产管线（banner→`docs/_make_icons.py`→logo/icon）。编辑器加 **IDEA 式 git 行标记**（`git:headFile` + lineDiff + Monaco gutter 装饰，编辑实时刷新）。变更详见 [[0043_desktop-workbench-phase1]] / [[0044_desktop-header-workspace-ux]] / [[0045_desktop-git-gutter-marks]]。**注意：serve 侧改动需重启（桌面端点「重启 xihe」）；桌面 main 进程 IPC 改动需整体重启 `npm run dev`（Ctrl+R 只刷 renderer）。**

## 已完成：包结构重构（四步，2026-09-01，pytest 466 绿 + serve 冒烟 200）

按三原则（高内聚低耦合 / 单向 DAG 无循环 / 按变化原因分组）重构 `src/`：① `serve_resources/` 并入 `gateway/serve/` 按业务分模块（app/chat/admin/browser/terminal/knowledge + server 组装，各持 `add_routes`）；② 启动器独立 `src/app/main.py`（cli/app.py + `__main__.py` 抽出，argparse 分发三模式）、`platforms/` → `gateway/platforms/`、`cli/` 回归纯 CLI（chat + doctor）；③ registry 契约（`ToolRegistry`/`registry`/`tool_result`/`tool_error`）下沉 `core/registry.py`，`tools/__init__` 只留 re-export + `load_all_tools` 生命周期，40 个 tool 模块 import 零改动，core→tools 模块级依赖清零；④ core 子包化 `agent/`（引擎）/`services/`（特性域）/`support/`（零依赖 DAG 底）+ 基础设施对流（`_approvals.py`/`_paths.py`/`tool_result_storage.py` → `core/support/`，tools 40→35 文件）。验证：pytest 466 绿、全量 py_compile、分层 import 冒烟 91 工具、serve 冒烟全 200。变更详见 [[0042_package-restructuring]]。**注意：gateway/serve 长驻进程需重启；桌面端点「重启 xihe」。**

## 已完成：审批系统三步扩展——ask 规则 + 记忆落盘与维度 + cron 审批卡（2026-08-25，pytest 全绿）

- **ask 规则**：`approvals.ask: [write_file, patch]` 一行圈定任意工具需确认（置于 allow 之后可 carve-out）；本部署 config 已配。
- **审批记忆落盘**：`agent_home/approvals/` 按桶分文件，30 天 TTL（`memory_days` 非法值回落 30），重启/跨进程不丢。
- **记忆三维度**：普通对话按会话、定时任务按 `cron_job:{任务名}`、serve 工作空间按 `ws:{目录}`（`chat(approval_key=)` 换桶）。
- **cron 审批卡闭环（gateway）**：有 deliver 通道的任务审批卡发到目标聊天，回复整词 y/n/a 折批复（后台路由表，按实际适配器名登记；活动 turn 审批优先于 cron 挂卡）；批 "a" 落任务名桶后以后静默放行；发卡失败/无通道维持无人值守即拒；删/暂停任务直接 interrupt 解除等待。

架构订正见 [[0037_approval-permission-system]]，变更见 [[0039_ask-rules-approval-dimensions]]。**注意：`.py` 改动需重启 serve/gateway 生效；全部改动尚未 commit。**已知边界：飞书适配器不消费 steer（cron 卡回复等超时拒，企微全链路可用）；桌面 serve 的 cron 审批卡属二期。

## 已完成：危险操作审批系统（2026-08-20，pytest 全绿 + 桌面 build 绿）

terminal 死代码审批分支补全为完整系统：**三值决策管线**（`evaluate() → allow/ask/deny`，借鉴 Claude Code——deny/allow 配置规则 + 会话记忆 + always 通道）+ dispatch 单汇聚点门 + XiheAgent 阻塞等待协调（五结局保守失败）+ CLI/gateway/serve-desktop 三模式审批交互 + 桌面审批卡（批准 / **批准，不再询问** / 拒绝）。架构见 [[0037_approval-permission-system]]，变更见 [[0038_dangerous-operation-approvals]]。**注意：`.py` 改动需重启 serve/gateway 生效；cron 场景已升级为审批卡闭环（见上），仅 deliver=local/无通道的任务维持无人值守即拒（要自动跑危险命令设 `mode: auto`）。**

## 已完成：prompt 装载整改 + 系统提示词瘦身（2026-08-19，pytest 131 绿）

三轮整改：① `core/agent/prompts.py` 从 11 个 if 链重构为声明式 `LAYERS` 表（PromptCtx + `_tool_guard`/`_passthrough` 工厂，表序=节序）+ 修 CODING_GUIDANCE 条件（读工具移入 base 后按写/执行面 `CODING_TOOLS` 判定）+ item7 delegate 半句条件化 + Memory 双节合单节；② `core/agent/prompt_context.py` 修双头包裹 bug + 标题层级统一 + 路由指令去重（roster 阶梯为唯一仲裁点）；③ KBS 协议文本瘦身：`kbs_protocol.md` 2965→2294、`kbs_templates/AGENT.md` 20782→5510（-73%，删与 preamble 重复 9 节，收录 11 步/决议账本/领域专项检查逐条保留，49/49 语义不变量核验，实例 `.biz_kbs` 已同步）。prompt 装载逻辑与三层 agent 差异沉淀为 [[0036_system-prompt-assembly]]。**注意：`prompts.py`/`prompt_context.py` 为 .py 改动，运行中的 serve/gateway 需重启生效；两份 .md 即时生效。**

## 已完成：三层 agent 名单统一 + specialists.enabled 闸门（2026-08-17，全验证绿）

主/专家/delegate 三层名单收口：主 agent 从 **config.yaml 顶层 `toolsets`/`skills`** 实例化，与专家共用一个 `resolve_roster`（删全部 main 专属逻辑）；统一三态语义（不写/`[]`=不加载、`["*"]`=全量、名单=白名单）；`specialists.enabled` 总闸默认关；agent.py `is not None` 修复（`[]` 曾被 truthiness 翻成全量）；serve `_capabilities` 按主名单收敛；桌面能力开关卡新增专家委派 Toggle + SpecialistsCard「未开启」横幅。架构见 [[0034_three-layer-agent-roster]]，变更见 [[0035_three-layer-roster-unification]]。验证：pytest 41 + 三层 walkthrough + `_capabilities` 三态实测 + 桌面 build 绿。**破坏性提醒：存量部署不写 `toolsets` = 主 agent 无工具、不写 `specialists.enabled` = run_*_agent 消失；运行中 serve/gateway 需重启。**

## 已完成：专家 agent 落地 + 工具集目录重构（2026-08-16，全验证绿）

配置声明的常驻专家系统完成：`agents/<slug>.yaml` 每专家一文件（连接键留空继承主配置）+ serve CRUD（api_key 永不回显）+ 桌面 SpecialistsCard 编辑器（工具集/MCP 按服务器/技能白名单 chips、待重启徽标）+ skills「不选=不注入任何技能」空集语义 + `mcp-<server>` 按需授权。**工具集目录重构**为 14 个带中文标签的平铺组（删组合预设/includes/browser_scripts、core 四拆、agent 拆出 skills）。架构见 [[0032_specialist-agents]]，变更记录见 [[0033_specialist-toolset-overhaul]]。验证：e2e 28 项 + pytest 12 + 桌面 build 全绿；用户机 itsm.yaml 已迁移。**注意：运行中的 serve/gateway 需重启才切到新组名。**

## 已完成：xihe-desktop 桌面端做完整（F1，2026-08-11 定调 → 已交付）

定调见 [[0026_desktop-agent-model-built-in-xihe]]：**Agent = 类型**——xihe 桌面**内置**（main 进程托管 `xihe serve` 生命周期）、claude **可添加**（connector 占位）；**非多实例 / 非 persona**。Workspace = 项目文件夹 / 用户资产（与 agent 正交，一等公民）。F1 三步（serve 托管 + 单一内置 xihe + 去 "serve" 措辞）均已落地；后续桌面工作见顶部 [[0043_desktop-workbench-phase1]] 工作台条目。

## 已完成：F2 升级 — ClaudeRunner 长驻 stream-json 重写（2026-08-12，双路径实测通过）

F2（claude 接入 + 统一 LLM 配置）的性能/复用升级：`ClaudeRunner` 从「每轮新进程 + `--resume`」→「一会话一长驻进程，stdin 跨轮喂 NDJSON」。**代码完成 + tsc/build 绿 + 热/冷双路径实测通过**。详见正式 Change [[0027_desktop-claude-longlived-rewrite]]。

**生命周期健壮性（2026-08-12，已落地，tsc/build 绿）**：长驻重写后实测暴露 **stdin-boot 死锁**（claude `--input-format stream-json` 须先收 stdin 首行才 boot；旧 `send` 把首轮 buffer 到 `pendingSend` → 双向死等 → 45s 超时 → 停止按钮 no-op，**非瞬态**）。修：① send 冷启直接 `writeTurn` ② interrupt 无条件 teardown（覆盖 boot 窗口）③ 45s 就绪超时 `READY_TIMEOUT_MS` ④ 10min 空闲回收 `IDLE_TTL_MS` ⑤ PID 文件 + `sweepClaudeOrphans()` 异常关闭孤儿清扫（wmic 指纹校验防 pid 复用误杀）。详见 [[0028_desktop-claude-transport-architecture]] 生命周期表 + [[0029_desktop-dual-engine-architecture]] 硬化节。残余：协议级 interrupt / 权限审批 UI / app 内端到端 happy-path（建议 `npm run dev` 走一遍）。

**架构总览沉淀（2026-08-12）**：新增 [[0029_desktop-dual-engine-architecture]] —— 桌面端整体架构 hub（双引擎并列、统一 `ServeEvent` 归约、main 总编排、两路传输对照、凭据与真理归属），串联 0024/0025/0026/0027/0028。

> 中途插曲：claude 自动升 2.1.228 postinstall 损坏（bin/claude.exe 变 500 字节桩），阻塞了冷 resume 验证；用户更新到可工作版本后完成验证。已记入自动记忆。

[[0025_desktop-control-plane]] 的 Agent 层建模（persona / 3 种子 agent / serve 显式暴露）已据 [[0026]] 就地订正；该页其余（控制面定位 / 能力驱动 UI / 三段式 / store / 协议引用）仍有效。

## 知识库现状（2026-09-14）

- 已收录 53 个正式页面（1 entity / 29 concept / 18 change / 4 insight）+ 10 个原始快照。（2026-09-20：新增 change 0054 会话数据模型重构——含附件不变形/审批持久化/垃圾清理/uuid+meta 拆分四批次；大订正 0048 表结构、0037 审批决议记录节、0024 协议帧类型；顺带盘存 sources 7→10 对齐磁盘实数。）（2026-09-17：新增 concept 0052 三模式调用架构 + change 0053 架构重构批次——含 2026-09-15/16 的 0050/0051。）（2026-09-15：0030 打包策略与 0041 server tool 由 concepts 归类订正至 insights——均为调研/方案对比/设计参考；新增 0049 能力商店。）（2026-09-14 盘存订正：会话数据模型页收录时误编号 0030 与打包策略页撞号且漏登记，已重编号 0048 并补 frontmatter/index，计数对齐磁盘实数。）
- [[0049_capability-store]] —— **能力商店**（2026-09-15）：薄目录+安装器+挂载台账；挂载 main 需重启 / specialist 热生效。
- [[0047_desktop-single-agent-collapse]] —— **桌面端单 agent 收敛**（2026-09-14）：store 扁平化 + serve 删 /agents + 死代码清理；0028/0029 过时注记。
- [[0046_shared-session-terminal]] —— **共享会话终端**（2026-09-02）：桌面终端面板三源通道架构（本地 ConPTY / serve conv·proc 通道 / SSH tap），Ring offset 寻址 + 断线续传 + agentTermTarget 聚焦链；0043 终端小节的展开。
- [[0043_desktop-workbench-phase1]] / [[0044_desktop-header-workspace-ux]] / [[0045_desktop-git-gutter-marks]] —— **桌面端开发工作台 Phase 1 + 头部交互 + git 行标记**（2026-09-02）：Monaco 编辑器 + 双模式布局 + diff 卡 + git 装饰 + 紧凑树 + 运行/终端面板；按钮绑定关联规则与 inWorkbench 推导；编辑器 IDEA 式行标记。
- [[0042_package-restructuring]] —— **包结构重构**（2026-09-01）：serve 业务分模块 / `app/` 启动器 / registry 契约下沉 `core/registry.py` / core 三子包（`agent/`+`services/`+`support/`）+ tools 基础设施对流；三原则 + DAG 证明 + pytest 466 绿。
- [[0041_server-tool-support]] —— **Server Tool 调研与支持路径**（2026-08-31，设计参考/未实施）：内部网关实测矩阵（glm-5.2-zp 组 Anthropic 通道真执行 + 信息性 tool_call；-openai 组静默空转）+ 透传方案（合成 result 保不变式）+ 两车道方向判断。
- [[0040_external-agent-adapter-protocol]] —— **外部 agent 适配器协议**（2026-08-26，候选提升）：claude/codex 双引擎驱动（WARM 长驻 / ONE-SHOT）+ 协议对照 + 平台硬坑 + IPC 决策；与 [[0028]] 组双页。
- [[0037_approval-permission-system]] + [[0038]] + [[0039]] —— **审批与权限系统**（2026-08-20 首版 + 08-25 扩展）：三值决策管线（ask 规则 + 记忆落盘三维度 + cron 审批卡闭环）+ dispatch 单门 + 三模式审批交互；启发式非安全边界。
- [[0034_three-layer-agent-roster]] + [[0035_three-layer-roster-unification]] —— **三层 agent 名单模型**（2026-08-17）：主=顶层键/专家=agents/*.yaml+总闸/delegate=运行时三态，主/专家共用 `resolve_roster`；`[]` vs `None` 不变式；`_capabilities` 收敛。
- [[0032_specialist-agents]] + [[0033_specialist-toolset-overhaul]] —— **专家 agent 系统**（2026-08-16）：配置声明常驻专家 + serve CRUD + 桌面编辑器 + 工具集 14 平铺组重构；[[0017]] 角色化的后继（机制对照）。
- [[0026_desktop-agent-model-built-in-xihe]] —— **桌面端 Agent 模型定调**（insight/ADR）：Agent = 类型（内置 xihe + 可添加 claude），非多实例 / 非 persona；推翻 [[0025]] 的 Agent 层建模，驱动 F1。
- [[0024_desktop-serve-protocol]] + [[0025_desktop-control-plane]] 记录了 xihe 的**第三运行模式 `xihe serve`**（HTTP+WS 服务）与**桌面控制面**（独立仓 xihe desktop，经协议驱动 serve）。桌面端 P0（serve 接入 `xihe-ops` 槽）已落地；**P1 persona 已废弃**、P2 claude 重构为「可添加 agent 类型」、P3 管理 UI 的 MCP/skills/cron 已只读接入、P4 CodeBuddy 仍是枚举值（roadmap 在 [[0025]]，按 [[0026]] 订正）。
- [[0027_desktop-claude-longlived-rewrite]] + [[0028_desktop-claude-transport-architecture]] 记录了 **claude 长驻 stream-json 重写**（一会话一长驻子进程 + stdin 跨轮喂 NDJSON；冷/热双路径实测通过）。[[0029_desktop-dual-engine-architecture]] 是**整体架构 hub**——双引擎并列（serve WS + claude STDIO）、统一 `ServeEvent` 归约、main 总编排、两路传输对照、凭据与真理归属；含 ClaudeRunner 生命周期健壮性 5 项（stdin-boot 死锁修复 + interrupt 无条件 teardown + 45s 就绪超时 + 10min 空闲回收 + PID 孤儿清扫）。⚠️ **2026-09-14 起这三页描述的 ClaudeRunner/双引擎已删除**（桌面单 agent 收敛，[[0047]]）；[[0040]] 的 external_agent 工具是 claude/codex 的现行通道，其「与 [[0028]] 组双页」表述失效。

## 后续方向

- **角色化已回退**（2026-07-22，见 [[0017]]/[[0018]]）：方案设计问题（主 agent 路由负担/隔离副作用/绑定注入 token/边界模糊），回归单 agent + request_tools + skill_view + ad-hoc delegate。**2026-08-16 后继**：专家 agent（[[0032]]）以不同机制（配置声明派生工具 + 白名单收口）重新落地常驻专家。
- 待推进：A2A 对外暴露（Phase 2 server / Phase 3 client，复用 a2a-sdk）—— 独立于角色化，仍可做。
- **【待办/设计参考】server tool（服务端内置工具）支持**（2026-08-31，见 [[0041_server-tool-support]]）：调研+内部网关探针完成，方案已设计未实施。**前置决策**：模型组二选一——切 `glm-5.2-zp` 组（chat.completions 上 Anthropic 形状 `web_search_20250305` 已实测真执行，顺带可能解锁 thinking 通道，见下方 thought_delta 待办）或推动网关给现配 `-openai` 组接搜索（现为声明层认识、执行层静默空转）。实施前还需确认：server 搜索出公网的数据边界、流式行为补测。方案要点：config `server_tools` 透传 + 命中名单的 tool_call 不 dispatch 直合成 result（零不变式改动）。
- **【已落地】外部 agent 接入（claude/codex 作能力补充）**（2026-08-12 立项 → 2026-08-26 实测+落地，正式参考页 [[0040_external-agent-adapter-protocol]]，与 [[0028]] 组双页）：codex headless 协议与 claude 同构（NDJSON + 冷 resume + cwd + env），**通用 external-agent adapter 成立并落地内核**（`core/services/external_agent.py` 共享机制层 + ClaudeDriver(WARM)/CodexDriver(ONE-SHOT)；接入模式已定 IPC 不走 MCP；网关 Responses API 直连可用，代价 = `--disable multi_agent` 必带；Windows sandbox 用 unelevated；测试 344 绿 + E2E 两轮含 resume 记忆）。剩余开放（见 0040 开放点节）：能力共享边界（外部引擎用 xihe skill/MCP）、app-server 长驻优化（无痛点不动）。是产品目标「CLI+桌面双模式 agent，自研能力不足时接入 claude/codex」（[[0026]] 「可添加 agent」的延伸）的传输层。
- **【待办】桌面思考块（thought_delta）对 glm-5.2-zp 休眠**（2026-08-10，见 [[0025_desktop-control-plane]]）：直连 GLM 网关（`<内部网关IP>/public/v1`）原始 SSE 探针确认——glm-5.2-zp **默认调用不发** `reasoning_content`/`reasoning`/`thinking` 任一字段（204 chunk 的 delta 只有 `content`+`role`），推理写在 `content` 里。非 agent 读错字段名、非网关剥离。桌面已实现的 `thought_delta` 渲染（`store.handleEvent` + `TurnTrace` 组件）逻辑正确但**无数据可渲染**。→ 解法二选一：① 换带独立 reasoning 通道的模型（thinking 变体 / DeepSeek-R1 类）；② 验证 glm-5.2-zp 加 `thinking` 参数是否支持（未测，内部 `-zp` 变体大概率不支持）。`core/agent/agent.py:1008` 的 `reasoning_content` 读取代码保留，换模型即自动生效。**2026-08-31 补充**：server tool 探针（非流式 chat.completions）观察到 `glm-5.2-zp` 桥接返回 `thinking_blocks` + `reasoning_content`（见 [[0041]]）——与 08-10 流式探针结论不同，可能是流式/非流式差异或网关侧近期变化，换组前值得重测一次流式。

- **【待办/设计参考】xihe+desktop 打包发行**（2026-08-13，见 [[0030_packaging-distribution-strategy]]）：桌面端已迁入 `xihe-agent/desktop/`。**Windows** 可行（Electron + 冻结 `xihe serve` 子进程，electron-builder 出 NSIS；卡点=本地 bundle Python(PyInstaller/嵌入式) + paddle 重原生 + 首跑数据目录/ConfigPanel 引导 + Authenticode）；**macOS** 同框架但需 mac 构建机（不能交叉构建）+ 签名/公证（气隙做不了完整 notarization → ad-hoc + quarantine 或 MDM）+ ⚠️ 验证 paddle mac arm64 wheel + deep-sign python 树；**iOS/手机不能同款**（Electron/Python 子进程都不上 iOS）→ 唯一形态=瘦客户端连远程 serve/gateway（复用 WS 协议），App Store 政策禁工具调用 agent。**手机用 xihe 的现成路径 = gateway 模式**（在企微/飞书里跟 bot 说话，server 跑 agent），无需新打包。打包本质=决定 Python 大脑跑哪（本地 bundle vs 远程），serve 协议是 enabler。建议顺序：先 Windows → macOS → iOS/移动另立项。

## 待决问题

_暂无_

---

最近更新见 [recent.md](recent.md)；页面索引见 [index.md](index.md)。
