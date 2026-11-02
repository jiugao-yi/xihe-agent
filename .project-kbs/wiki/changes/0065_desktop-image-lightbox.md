---
type: change
title: 桌面全屏看图(lightbox)与 mermaid svg 进 img 的 XML 严格解析坑
slug: 0065_desktop-image-lightbox
change_type: feature
risk_level: low
status: completed
created: 2026-11-02
updated: 2026-11-02
affected_modules:
  - desktop/src/renderer/src/components/ImageLightbox.tsx (新增)
  - desktop/src/renderer/src/components/Mermaid.tsx
  - desktop/src/renderer/src/components/Markdown.tsx
  - desktop/src/renderer/src/components/ChatPanel.tsx
  - desktop/src/renderer/src/components/App.tsx
  - desktop/src/renderer/src/appStore.ts
related_changes:
  - wiki/changes/0051_visualization-image-render.md
---

# 桌面全屏看图(lightbox)与 mermaid svg 进 img 的 XML 严格解析坑

## 摘要

桌面聊天里 agent 画的图(image_render 渲染图、mermaid 图、markdown 内嵌图、用户附件图)在气泡里太小看不清,新增全局 lightbox:点击任意聊天气泡内的图 → 全屏查看(滚轮缩放 1–8×、放大后拖拽平移、双击 1×/2.5×、Esc/✕/点空白关闭)。落地后首版 mermaid 全屏**部分图黑屏**——根因是 mermaid 直出的 svg 字符串含 HTML void 标签(`<br>`),内联走 HTML 宽松解析没事,进 `<img>` 按 XML 严格解析直接拒载。修复 = 不复用原始字符串,用 `XMLSerializer` 重序列化气泡里已渲染的 DOM 节点。本页核心是踩坑存档第 1 条。

## 变更内容

### 1. ImageLightbox 组件(新增)+ zustand 状态

- `appStore` 加 `lightbox: {src, name?} | null` + `openLightbox/closeLightbox`——组件挂 App 顶层(z-[60],高于 FileOverlay 的 z-50),任何地方 `useStore.getState().openLightbox(url, name)` 即开。
- 交互:默认适配窗口(object-contain, 92vh/vw);滚轮缩放(**原生非 passive 监听**,React 的 onWheel 是 passive 的,preventDefault 拦不住滚轮穿透滚聊天区);缩放以图心为锚(transform 里 scale 围绕元素自身中心,offset 保持屏幕像素,**无需按比例补偿位移**);拖拽平移仅放大后启用(1× 拖拽会把图拖离中心且无处复位);双击 1×/2.5×;缩回 1× 时 offset 清零。

### 2. 四类图源接入

- ChatPanel:assistant 渲染图(正文路径提取的附件条)+ 用户图片附件;
- Markdown `img` 覆盖(components 是模块级对象,用 `useStore.getState()` 逃逸);
- Mermaid:svg 容器点击 + 悬停全屏按钮(与代码块复制按钮上下错位)。

### 3. mermaid 全屏管线(修复后)

点击时对气泡里**已渲染的 svg DOM 节点**做 `XMLSerializer` 重序列化 → 剥根节点 `max-width`(不剥则固有尺寸钉死在气泡宽度)→ 按 viewBox 钉死宽高(全屏显示真实尺寸)→ data URL 进 lightbox `<img>`。矢量,缩放不糊。

## 踩坑存档

1. **mermaid svg 进 `<img>` 被 XML 严格解析拒载(本页核心坑)**:
   - **症状**:全屏打开后黑屏/空白;且"有的图可以有的不行"——规律是**标签里带 `<br/>` 换行的 mermaid 图全挂,单行标签的图和 PNG 都正常**。
   - **根因**:mermaid htmlLabels 把标签里的 `<br/>` 输出成 HTML 写法的 **`<br>`(未自闭合)**,包在 `<foreignObject>` 里。svg 内联在页面时走 **HTML 宽松解析**,void 标签合法;塞进 `<img>` 后浏览器按 **XML 严格解析**,`<br>` 必须自闭合 → `mismatched tag` → 整张图拒载。同一份输出、两个解析器,一个宽容一个严格——"气泡好好的全屏黑的"由此而来。
   - **修复原则**:**不要拿 mermaid 直出的字符串做 `<img>` 输入,也不要用正则补 `<br/>`**(打地鼠,还有 `<hr>`/`<img>` 等 void 标签)。正确做法是对**已渲染的 DOM 节点** `new XMLSerializer().serializeToString(el)`——浏览器自己的序列化器结构性地保证输出合法 XML(void 标签自闭合、属性补引号、实体正确转义),之后再做尺寸处理。
   - **复现/验证方法(值得复用)**:桌面自带 mermaid UMD dist + Python Playwright(系统 Chrome)起本地 file:// 页——页面内 `mermaid.render` 用户原图 → 复刻生产变换 → `<img>` 加载 → `naturalWidth` 判加载成败(natural=0x0 即拒载)+ 截图看视觉。全程无需起 Electron。首测就抓到 data URL 与 blob URL 双双 natural=0x0,二分定位到 XML 解析层。
   - **尺寸两个坑**:mermaid svg 根带 `width="100%"` + `style="max-width: Npx"`——不处理则 `<img>` 里固有尺寸钉死在气泡宽度;剥 max-width 后按 viewBox 钉死 width/height(正则替换注意 viewBox min-x/min-y 可非零,取第 3/4 捕获组)。
   - **已知残余边界**:svg-as-image 不加载外部资源(浏览器对所有 `<img>` 内 SVG 的安全模型,不可绕过)。标签里嵌外链图片时气泡能显示、全屏该块为空;mermaid 常规内容(文字/换行/emoji/内嵌主题样式)全部自包含不受影响。真有此需求出路是 iframe 承载而非 `<img>`。
2. **React onWheel 是 passive**——全屏层要拦滚轮(不拦则滚轮缩放的同时聊天区在背后滚动),必须 `addEventListener('wheel', fn, {passive: false})`。
3. **1× 下别放开拖拽**:适配模式图不超视口,拖了会把图拖离中心,且位移只在"缩放变化"时才复位——拖拽门禁在 scale>1。

## 三模式说明

纯桌面 UI 交互:CLI 终端不可点击、网关(企微/飞书)无此渲染面,能力按模式天然不适用,无降级路径需要显式处理(与 [[0051_visualization-image-render]] 的三模式路由互补:网关走 image_render+send_image,本页只管桌面原生渲染面的"看不清"问题)。

## 验证

- 真实浏览器复现管线三用例全绿:用户原图 flowchart LR(带 `<br/>`,2095×166)/ 简单单行图(410×70)/ 纵向 TD 带 `<br/>`(140×326),截图确认视觉完整;tsc 0 错 + electron-vite build 绿。
- 未覆盖:html renderer(` ```html type="renderer" `)块不做全屏——带固定高度的交互式 iframe,机制不同(echarts 自带缩放),需要时单独立项。

## 回滚

单批次 git revert(全部改动在 desktop/src/renderer 六个文件)。
