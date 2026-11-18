---
type: insight
title: 网络抓包能力——设计结论与回退复盘
slug: 0069_network-capture-capability-design
tags:
  - capture
  - mitmproxy
  - networking
  - windows
status: active
created: 2026-11-17
updated: 2026-11-17
confidence: high
related_stories: []
supersedes: []
superseded_by: []
---

# 网络抓包能力——设计结论与回退复盘

## 摘要

2026-11-13 ~ 11-17 实现了网络抓包 capability（HTTP/HTTPS/WebSocket 出入参；proxy / local / reverse 三模式，嵌入 mitmproxy 12.3.1），端到端验证通过后，因需求错位（用户需要**传输层连接 + 全量报文内容**，HTTP 面实现不足以覆盖）于 2026-11-17 **整体回退**。本页保留架构蓝图、模式矩阵、踩坑清单与重启路径——重启时按此页重写，量级 1~2 天。

## 为什么回退

- 已实现的是 **HTTP 语义面**：request/response 出入参、WS 帧、进程归属。实测可用（chrome.exe scope 抓内网测试站点 128 条 200；proxy 模式 17 条完整报文）。
- 用户真实需求是 **传输层连接观测 + 报文内容**（"我是想从传输层抓包"）。TCP 元数据版（连接/字节/生命周期）被否——payload 才是需求核心；而 payload 抓取（SSH/TLS 密文 vs 明文协议的存储与脱敏策略）当时未定义清楚。
- 结论：功能搁置，代码回退（副本存于仓库外临时归档目录，非永久保留），设计结论入本页。

## 架构蓝图（重启时照此重写）

### supervisor/worker 子进程模型

- **根因**：mitmproxy 的路由上下文是进程级全局（`mitmproxy.ctx.master` 由 `Master.__init__` 写入），**一个 Python 进程只能有一个 DumpMaster**——第二个会抢走第一个的全部 hook。因此每实例一个 worker 子进程（`python -m capture_worker`），父进程（supervisor）完全不 import mitmproxy。
- worker 生命周期：daemon 线程 + 自持 asyncio loop + `DumpMaster(opts, with_termlog=False, with_dumper=False)`。**ctor 必须在有 running loop 的协程内**（内部 `get_running_loop()`）；v11+ 仅关键字参数；mitmproxy API 非 semver 稳定 → 精确 pin。
- **协调协议全走会话目录文件**（跨进程、跨提权）：
  - worker 写 `proxy.json`（就绪信号：mode/port/proxy_url 或 spec/pid）、`stats.json`（节流心跳：flow_count/captured_clients）、`flows.jsonl`（逐行 flush，硬杀不丢）、`bodies/` sidecar
  - 父写 `stop.flag`（存在即优雅关停，terminate 兜底）、`session.json`（meta）、`instances.json`（跨进程状态，浏览器联动读）
- 生命周期防护：worker 内置**父进程看门狗**（psutil 2s 轮询，父死→自写 stop.flag 优雅关停）；supervisor 每次 start **孤儿清扫**（worker 活着但父已死 → 补 stop.flag；校验 cmdline 防 pid 复用）。
- 存储 schema：entry 信封字段全量兼容（id/ts/proto/client/client_pid/client_process/scheme/host/port/url/status/error/duration_ms/req_*/resp_*/ws/tcp），list/detail/export 单查询面复用；脱敏边界 = **输出掩码（Authorization/Cookie 头）+ 磁盘原文**。

### 模式矩阵

| 模式 | 语法 | 权限 | 适用 | 注意 |
|---|---|---|---|---|
| proxy（默认） | 目标指代理 URL | 无 | 配合代理的任意目标，可并行 | DNS 由客户端自己解析，无 DNS 问题 |
| **reverse** | 客户端 base_url 指本地监听口 → 固定上游 | 无 | 只盯一个 API 域名/服务 | 无 DNS/UAC；https 上游需 CA；明文上游连 CA 都不用 |
| local | 进程匹配 spec | **UAC 一次**（WinDivert 驱动），单实例 | 不认代理的本机进程 | 全机影响面；抓浏览器是下策（DNS 被截） |
| wireguard / tun / transparent | — | — | 设备/网关场景 | defer |

- **开源调研结论**：开源主流 = 应用层代理；桌面级透明拦截开源界只有 mitmproxy local（WinDivert）一家；免证书路线（eBPF uprobe hook SSL_read/write）是 Linux 专属；绕 pinning 的开源做法只有进程注入（Frida，仅安卓成熟）。Windows 上 WinDivert 就是天花板。
- local 模式事故教训：**全机拦截会把远程桌面、内网访问一起卷进去**（实测远程桌面反复掉线、内网站点打不开）——浏览器场景一律用 proxy，local 只用于"不认代理的本机进程"且 scope 必须指明目标进程。

## 踩坑清单（全部实证）

1. **mitmproxy ctx 全局单例**：`Master.__init__` 写 `mitmproxy_ctx.master = self`（模块级对象），后建的 master 抢走先建的 hook → 一进程一 master → 子进程模型。
2. **DumpMaster 嵌入**：v11+ 仅关键字参数（`loop=`）；ctor 须在 running loop 内；`with_termlog=False` 否则污染 stdout；API 非 semver 稳定 → `mitmproxy==12.3.1` 精确 pin，升级前读安装版源码。
3. **local spec 语法 = 进程匹配**（官方 experimental）：进程名**后缀**（`chrome.exe`）、pid（纯数字）、正则（`/^re$/`）、`!` 排除、`wait:` 等待、逗号组合、空 = 全部。**没有协议/端口/host 过滤**——`tcp/8113`、`host x` 这类 token 是"进程名匹配器"，静默匹配不到任何东西 → 0 流量。
4. **mode 串的 `@` 后缀 = 监听地址覆盖**：拼 DNS 服务器进去会 `invalid port: <IP>` 崩在 `setup_servers`，异常"never retrieved"直到关停才浮出 → 表现为"armed 但 0 流量"。
5. **dns_name_servers 不能在 Options ctor 期传**：该选项由 dns_resolver addon 装载后才注册，ctor 期传 → `KeyError: Unknown options`。留空即可——addon 经 `mitmproxy_rs.dns.get_system_dns_servers()` 自动探测系统解析器（实测本机无警告、探测成功）。
6. **Chrome 内置 resolver 被截**：Chrome 自己发 UDP:53（不走系统 DNS 服务），local 模式必截 → 中继不可靠 → 域名解析超时。缓解：xihe 自起浏览器自动加 `--disable-async-dns --disable-features=AsyncDns`（解析推给系统 DNS 服务，在 scope 外）；其它浏览器用 IP/hosts。
7. **CA 信任**：`certutil -user -addstore Root` 装进 CurrentUser\Root 即可，Chrome/Schannel 都信任（"需要 LocalMachine"是误判）；须核对库里证书指纹与当前 CA 文件一致（confdir 重生成会造成陈旧信任）。
8. **flow.type 在 WebSocket 全程 = "http"**（v12：握手是 101 HTTPFlow，WS 数据挂 `flow.websocket`）→ proto 判定用 `websocket_start` 钩子 + `response` 钩子跳过 101 去重；TLS 失败主机名用 `tls_clienthello` 钩子抓 SNI（local 模式 `server_conn.address` 为 None，`client_conn.peername` 即原始目的地——官方文档）。
9. **SSH/裸 TCP**：local 模式按 TCP 透传，会话不断但内容端到端加密不可见；TLS 内容同为密文。明文自定义协议可读（需 payload 开关）。
10. **孤儿防护双保险**：worker 看门狗 + 孤儿清扫（上文），stop.flag 是统一优雅关停通道（排空 + 清拦截）。

## 重启路径

1. **先定需求**：HTTP 面（已验证可用，重启后基本原样恢复）还是"传输层 + payload"（TCP 观测入口 TcpStart/Message/End 钩子已验证可行；payload 的存储/脱敏策略需先定义）。
2. 代码副本在仓库外临时归档目录（一次性，可能已清理）——重启基本等于按本页蓝图重写。
3. CA 已在 CurrentUser\Root 且与 confdir 匹配，可复用；mitmproxy==12.3.1 仍在环境（回退未卸载）。
4. 本地真实链路曾端到端验证通过，重启后的验收基线：内网测试站点（<内网测试站点>:8113，明文 HTTP）出入参 + 进程归属 + 停止/重启后可查。

## 相关页面

- [[0003_browser-tools]] — 浏览器工具（local 模式 DNS 缓解的 --disable-async-dns 联动曾加在浏览器启动参数处）
- [[0022_testing-strategy]] — 测试分层惯例（本功能的 L0/L1/smoke 测试结构可参照）
- [[0049_capability-store]] — 能力形态参考
