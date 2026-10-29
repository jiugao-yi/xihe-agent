---
name: 0062
description: Electron 29 升级到 44 + 原生 CF_HDROP 剪贴板支持
metadata:
  type: change
  date: 2026-10-16
---

# Electron 29 → 44 升级 + CF_HDROP 剪贴板

## 变更点

### Electron 44 升级

- Electron 44 将 `text/uri-list` 映射为 OS 复制的文件格式（Windows CF_HDROP）
- `text/plain` 仍然对应文件路径文本
- node-pty 1.1.0 在 Electron 44（N-API）下无需重建即可加载

### 文件树剪贴板桥接重写

旧方案（Electron 29）：
```typescript
// 已废弃：readBuffer/writeBuffer('FileNameW')
const paths = clipboard.readBuffer('FileNameW').toString('utf16le')
```

新方案（Electron 44）：
```typescript
const items = clipboard.read().get('text/uri-list')
const files = parseUriList(items)  // CF_HDROP 格式
```

**效果**：
- Tree Ctrl+C → 可粘贴到 Explorer / 桌面 / 企微（之前无效）
- Explorer 复制的文件 → 可粘贴到 Tree（保持）

### serve.ts shell 模式修复

```typescript
// 修复：Node 24 DEP0190 警告（args 数组 + shell 触发）
child = spawn(cmd, [], { shell: true })  // 单字符串参数
```

### npm 镜像注意

内网 registry 的 @electron/get 是 ESM-only，安装需：
```bash
node --experimental-require-module node_modules/electron/install.js
ELECTRON_MIRROR=<内部镜像>/-/
```
二进制安装后缓存，后续不再需要。

## 变更文件

- `desktop/package.json` — Electron 29→44 + node-pty 1.1.0
- `desktop/src/main/index.ts` — +42/-32 行（剪贴板桥接重写 + serve.ts）
- `desktop/src/main/serve.ts` — shell spawn 修复

## 生效

需要完整重启（main + preload 都变了）。
