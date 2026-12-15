---
type: change
title: 会话产物目录化 + 投递归口 inbound + 多端投递 + 折叠透传 attachments
slug: 0082_session-artifacts-and-delivery-inbound-sink
change_type: refactor
risk_level: medium
status: completed
created: 2026-12-14
updated: 2026-12-14
affected_modules:
  - core/support/paths.py
  - core/support/session_ctx.py
  - core/agent/prompts.py
  - core/agent/agent.py
  - core/protocols/delivery.py
  - core/session/message_store.py
  - serve/inbound.py
  - serve/channels.py
  - serve/conversations.py
  - tools/image_render_tool.py
  - tools/media_send_tool.py
  - tools/browser_tool.py
  - tools/computer_tool.py
  - gateway/bridge.py
related_concepts:
  - wiki/concepts/0031_workspace-cwd-binding.md
  - wiki/concepts/0011_gateway-architecture.md
  - wiki/concepts/0024_desktop-serve-protocol.md
---

# 会话产物目录化 + 投递归口 inbound + 多端投递 + 折叠透传 attachments

## 摘要

四个互相咬合的改动，源头是用户报"重新生成没反应"+"桌面不显示图表"：

1. **会话产物目录化**（`paths.session_artifacts_dir`）：对话产物（charts/浏览器截图/computer 截图/scratch）从全局平铺改为 `AGENT_HOME/<family>/<session_key 尾段>/`——尾段=conv_id/chat_id（全量 key 的冒号 Windows 非法）。**浏览器 cdp-profile 等登录态明确不绑**（跨会话正是其价值）。
2. **投递归口 `serve/inbound.py`**（方案 A）：DesktopChannel 原来自己落库+广播（行形态/turn 归属泄漏进通道层）；改为统一归口持有"persist + broadcast"，DesktopChannel 退化纯路由。**新增 `DeliveryChannel` 基类**（send/send_image/send_document/send_card + supports_media 契约，turn_id 进签名）。
3. **`deliver_to_conversation` 多端化**：投给会话的**全部绑定端点**（与轮事件 fanout、cron 多目标同语义）——修复"文本回复企微/桌面同看、send_image 图只到一端"的产品缺口。turn_id 注入下沉 delivery 层。
4. **折叠透传 attachments**：投递行带 turn_id 后走主折叠路径，assistant 合并分支此前**丢弃 attachments** → 桌面历史不显示图。修：合并分支累积 attachments，flush 输出。

## 事故链（三连根因）

- **重新生成无反应**：`regenerateMessage` 假设 index-1 是 user 行，但一轮折叠成 1~2 条 assistant 行（过程帧+终帧）→ 落在过程帧上静默 skip。修：向上走查最近 user 行（appStore.ts）。
- **turn_id=None 撕轮**：send_image 投递行（DesktopChannel 落库）无 turn_id → `_reshape_history` 把"无 tool_calls assistant 行"当轮终 → 同一轮撕成两条气泡。修：投递行带调用轮 turn_id（session_ctx.current_turn_id 注入）。
- **桌面不显示图**：turn_id 修复后投递行走主折叠 → assistant 合并分支丢 attachments。修：折叠累积+flush 输出 attachments。

## 关键决策

- **产物路径模型不可给**：`image_render` 的 `output` 参数**整个删除**（用户拍板）——模型曾把 scratch 教学段规则套在给用户的图上（实拍 `scratch/<conv>/task/q1-q4-sales.png`），路径归工具自有后连误放口子都没有。规则 4 补"deliverables 不进 scratch，工具自选投递路径"。
- **BrowserChannel 平台自持久化 / DesktopChannel 经 inbound 持久化**：两通道都是纯协议翻译；hub 原生落库细节（行形态/turn 归属）收在 inbound 一处。上行（control WS 帧）本来就是干净的——用户消息经 agent 循环 `_persist_messages` 统一落库；方案 A 让下行对齐这个形状。
- **cron 推送行保持独立成行**：`_reshape_history` 对 turn_id=None+带 attachments 的行——轮内并入不闭合、轮外独立成行（先 flush settled cur 再落，保顺序）。用 attachments 判定而非 turn_id 缺失本身：turn_id 列 11-24 才有，老数据正常轮行全无 turn_id，不能一刀切。
- **scratch 教学段注入实际路径**（A1）：模型自写脚本落盘无工具可拦，只有提示词能教；build_system_prompt 加 `scratch_dir` 参数（`_scratch_root(session_key)`），rule 4 显示真实目录。

## 踩坑存档

- **ESM bare import 无法在 node 侧 stub**：mermaid.parse 单测尝试 shim dompurify/jsdom 均败（bare specifier 按 importer 解析）；**正解 = Playwright + 系统 Chrome 起 file:// 页用真实 mermaid 测 parse**（曾用同法破 mermaid `<br>` XML 坑，0065）。
- **`session_ctx` 扩展**：`set_current_session(session_key, turn_id="")`，agent dispatch 时双值设置；delivery 层读 `current_turn_id()`。
- **`message_store.append_message` 加 turn_id 参数**（位置参数兼容，cron 文本行也带轮归属）。

## 生效

serve 重启。`send_message_tool.py` → `media_send_tool.py` 改名（git mv；注册名 send_image/send_file 不变）。测试 750 passed（新增产物路径专项测试）。

## 收尾补刀（同日晚）

- **投递目标 = serve 面（恒在）+ 全部绑定端点**：首版多端化漏了 serve face——有 wecom 绑定的会话推图只到企微，桌面 live/历史全无（实拍）。对齐 cron `_conversation_targets` 语义后修复。桌面**不是** binding（bindings=被动端点镜像的持久意图，桌面是会话本体所在端）；"serve 面恒在投递"与"轮事件恒落 serve 库"是同一不变式的两面。
- **推送广播改走 `_fanout`**（原 `_live_sockets` 全盲发）：按会话订阅组定向、带 seq、进 replay ring——断线重连的桌面端能从 ring 重放补到推送。双投风险（库里行 + 重放事件）由桌面 `assistant_push`/`cron_result` 分支加 `replay` 守卫消化（重放行由 refetch 读库）；企微桥不消费这两类事件（图来自 deliver 帧）无双投。
- **遗留边界**（评估过、未动）：`deliver()`（channel_for_chat 路由）与 `deliver_to_chat()`（显式平台寻址）保持单端语义——前者无真实调用方（gateway 时代遗留，待清），后者是 cron 显式 `platform:chat_id` 目标的正路；scheduler `_send_to_chat` 直摸 `delivery._channels` 的旧形态可后续收进 `deliver_to_chat`。`_deliver_card`（审批卡）仍单端——cron 卡投目标聊天即可，无需多端。
- **legacy adapter 链整体退役**（同日第二批清理）：`set_platform_adapter`/`_platform_adapter` 及 scheduler 三处 fallback 分支全删（0077 嵌入模式死后 adapter 恒为 None，fallback 永不触发）；`bootstrap_process(ctx, adapter=None)` 形参删除（唯一调用方 serve 从不传）；cronjob_tools re-export 清理；相关测试改走 delivery registry 注册（卡语义测试同步订正：卡走通道 `send_card`，文本回退由纯文本通道验证）。CLAUDE.md cron delivery 行同步（去 adapter fallback 表述）。
- **废弃投递面全删**（用户"保持项目纯净"）：`deliver()` + `channel_for_chat`（gateway 时代 address-by-chat-id 路由，0077 后零生产调用）、`unregister_channel`/`has_channel`（零调用）、ServeApp `_live_sockets`（inbound 广播改走 `_fanout` 后无读者）；tests/test_send_media.py 重写——pin 现行契约（deliver_to_conversation 多端语义三态：无绑定仅 serve 面 / 多端双达 / 部分失败仍 ok / 全失败报错 + deliver_to_chat 显式寻址 + media 门控）。turn_engine 注释同步（registry membership 非 liveness）。

## 正案二批：投递记录归 meta.deliveries（12-15）

用户质疑"messages 应只存用户/agent 对话记录，投递行为什么写 assistant 行"——LLM 报文级分析确认投递行不在模型消息流里（send_image handler 直落，与模型行相邻纯位置巧合），role=assistant 是渲染端图省事。**废弃 deliveries 表方案**（数据冗余）：投递的 path/caption 本就随 tool 调用记录落库（send_image 是模型行为，assistant+tool 行必在）——"对话流自足"。

**最终形态**：`message_meta` 新列 `deliveries`（JSON 数组 {kind,path,caption}）——与 `approval_record` 同构管线：handler 成功后 result JSON 塞 `_delivery` 内部键 → rewrite_messages 落库时剥离进 meta.deliveries **并回写净 content 到内存 dict**（模型下一轮 API 重放该行不泄漏）；fold 从 tool 行 meta 提取挂轮气泡 attachments（桌面零改动）；inbound 只剩 fanout 广播（cron 文本广播-only，持久真相归 cron/output/）。

**删除**：append_message_with_attachments 整函数、append_message turn_id 参数、折叠三处投递特判、模型上下文投递行过滤、inbound persist_text/persist_attachment。迁移脚本 `scripts/migrate_pushed_rows_to_meta.py`（存量 1 条归位）。

### message_meta 化石列位修复（同批）

用户报"meta 表很多列没对上"——审计发现四族化石（历史写入路径列序错位残留，11-26 起现行路径已无此 bug，纯历史数据）：children=时间戳（2593+行）、attachments=approvalJSON（37行 tool）、approval=children数组（10行三列循环）、created_at=uuid/NULL（206行）。`scripts/repair_meta_fossil_columns.py` 修（备份至 .bak-meta-fossil）+ 残留 6 行 children 清理 + created_at 按 messages 回填。**终态 2852 行全列形态零异常**；现行写入路径 INSERT 列名/参数序程序化验证对齐。

### message_meta 四列化石二次修复（用户指正：turn_id/reasoning/usage/attachments 也有错位）

首轮只修了 children/approval/attachments 三族。逐列形态审计发现另外四族：
- `meta.turn_id`=思考文本（2379 行，08-11 月）：旧写入路径把 reasoning 写进 turn_id 列
- `meta.reasoning`=usage JSON（507 行）：reasoning↔usage 互换
- `meta.usage`=attachments 数组（12 行 user 行）：usage↔attachments 互换
- 399 行三连环（turn_id=思考文本 + reasoning=usageJSON）

修复（链式归位）：reasoning(usageJSON)→usage；turn_id(思考文本)→reasoning（turn_id 清 NULL，
messages.turn_id 为准）；usage(attachments数组)→attachments。**终态 2852 行全 8 列形态谓词零异常**
（turn_id 全 32hex / reasoning 无人形 JSON / usage 全对象 / children·deliveries 全数组 /
attachments 全数组 / approval 全对象 / created_at 全 ISO）。reasoning 非空 671→2543、usage 非空 136→631——
历史思考与用量数据被错位掩埋的部分全部找回。

### 化石成因考证 + 防回归（12-15 终）

**成因**（git 考证）：①08-26~11-24 的行来自 0054 时代 JSON 存储 → 0073 迁移搬运（迁移脚本已删，细节不可考）；②11-24~26 的行 = cc4c303 加列时参数序曾错位、0dd8a22 提交修正——**serve 常驻 + dev 期间旧代码跑了一天多**写入的；③12 月后零新增，现行 INSERT 列名/参数序已程序化验证对齐。

**防回归**：
- 项目已立"结构截断类错误 py_compile 不报、只有行为测试能暴露"纪律（0072 教训③：签名重排必核调用点实参）——meta INSERT 这类【SQL 列名串 ↔ 参数元组】对齐属于同类，重构加列时必须跑行为测试（append→load 往返断言各列落位）。
- 本次新增的形态谓词审计（turn_id 全 32hex / usage 全对象 / children·deliveries·attachments 全数组 / approval 全对象 / created_at 全 ISO）可固化为 L1 测试——已录 0082，未落地（待办）。

### live/持久两形态一致 + 平台 caption 退役（12-15 终）

- **桌面 live 态改挂 pending 气泡**（方案 1）：assistant_push 事件从"追加独立 caption 气泡"改为挂到本轮 pending 气泡的 attachments（appStore.ts）——与持久态（caption 并入轮气泡）同构，turn 结束 refetch 替换无"消息闪现又消失"。cron 推送（无 pending 气泡）不挂、跳过（其持久真相在 cron/output/）。
- **企微/飞书 caption 文本退役**：send_image/send_file 成功后的 caption 跟随文本不再发（wecom.py follow-up 块 / feishu.py document 分支删除）——图/文件本身是交付物，caption 只活在 meta.deliveries（桌面气泡）。**降级路径保留**（URL fallback text：无图可发时文本是唯一载体）。
- **"图表时而出现时而不出"三因定案**：①旧 serve 无 fold 提取（已修）；②rollback 删轮连带删该轮 meta.deliveries（设计内——轮删产物记录删，重新生成后新轮的新图正常入库+显示）；③live/持久形态不一致（方案 1 修）。
- fold 补 name 字段（路径尾段）——桌面气泡渲染文件名需要，与 live 事件载荷同形。测试 754 passed。

### renderImages 正则猜路径机制整体退役（12-15，无兜底——用户定调）

用户 DOM 取证（4 个 xfile img，最新轮同 src ×2）确认重复 = renderImages（content 正则猜路径，0051 旧机制）与新 attachments 块对同一路径各渲染一次。按用户定调**直接删除、不做兜底**：

- 删 `AssistantRow` 的 `renderImages` const（content 正则）+ 渲染块——图片渲染只走 attachments 一条路（结构化 meta.deliveries），正则猜文本彻底退役
- 全场景盘点确认其余文件渲染消费方互不重叠：Markdown img handler（标准 markdown 语法）、EditorArea 预览（用户主动点开）、user 气泡附件（用户上传）、live push 挂 pending 气泡——均与气泡 attachments 无关
- **老历史轮（无 meta.deliveries）的图随此退役消失**——接受（旧数据不再特殊对待；交付面以新链路为准）

tsc 0 / vitest 19 / pytest 754。用户需完整重启桌面（npm run dev 全量）验证。

### 规则沉淀：禁止正则做固定业务逻辑（12-15，用户定调，已入自动记忆）

renderImages 双渲染事故的根因升华——"正则从业务文本里猜数据"这一模式本身被否决。规则：数据有明确来源和结构的，必须走结构化管线（产生时落位、消费端读字段），不许解析侧猜。适用判据：写 `content.match(/正则/)` 提取业务数据前先问"生产者能否直接给结构化记录"。已入项目自动记忆（no-regex-for-business-logic），后续会话自动遵循。
