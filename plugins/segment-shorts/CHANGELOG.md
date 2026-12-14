# 更新日志

## 0.2.3

- **首屏与 Hero 选片改新片优先，不再被老片长期占屏**：
  - 针对宿主 `GET /api/v1/reels?modes=clip` 按 TMDB 评分加权随机抽样（不看入库时间与上映年份）的口径，首屏并行拉取跨库近期入库清单（`GET /api/v1/libraries/kinds/{movie,tv}/items?sort=added_at`）并扫描最多 3 页已就绪片段窗口（最多 60 部）；
  - 按四档新鲜度重排（近两年新片且近 30 天新入库 → 近两年新片 → 近期更新的老番/老片 → 纯老片），纯老片不再默认占用 Hero 首位；点击「换一批」仅在新片档内按新 seed 轮换，老片仍排后。
- **新增限流分批「更新片段」入口（按需补切 / 过期核验）**：
  - 在海报轨顶栏新增「更新片段」按钮，优先挑出近期新入库尚未切出的影片，以及入库/更新日期晚于上次观测时间的已切影片，通过宿主 `GET /api/v1/reels/preview/{id}?modes=clip` 逐条触发服务端 `(file_id, start_ms, src_size, src_mtime_ns)` 校验与 `TIER_NOW` 按需补切/重切（宿主自动跳过 `.strm` 网盘文件，不触发全量 9,000+ 部重切）；
  - 严格限流：默认单批最多 `12` 部（硬上限 `20` 部）、并发上限 `2`、请求间隔 `250ms`、批次冷却 `60s`、单条目冷却 `30 分钟`；新就绪的片段会立即并入海报轨并重排。

## 0.2.2

- **桌面端 Hero 右上角控件组改 Apple TV 磨砂胶囊**：
  - 默认隐藏（`opacity: 0`），鼠标移入 Hero 区域或键盘聚焦时以 280ms 淡入，闲置 2.4s 后随其他控件一起 600ms 纯 `opacity` 淡出；
  - 暂停 / 静音 / 全屏共用一块无描边磨砂胶囊底（`rgba(28, 28, 30, 0.68)` + `blur(30px) saturate(180%)`，圆角 `999px`，高度 `38px`，图标 `16px`，组内间距 `2px`，仅悬停单个按钮时提亮）；
  - 手机端内联 Hero 仅保留显式「全屏观看」按钮（≥ 44px 触控热区），不再堆叠暂停/静音按钮组。
- **Hero 与海报轨呼吸间距重排 + 悬停投影零裁切**：
  - 桌面端 Hero 底部标题/按钮区到海报轨顶部留 `32px`，海报轨底边至 Hero 下沿及下方媒体库行各留 `40px` 呼吸间距，且移除 `.ss-hero` 与 `.ss-rail-viewport` 的投影裁切（卡片悬停 `-3px` 抬升与柔影完整呈现）；
  - 手机端 Hero 卡底到海报轨顶留 `18px`，海报轨底外边距留 `24px`。

## 0.2.1

- 全站 Apple TV 视觉生效性审计与深度补齐（严格作用域隔离于 `html[data-theme="segment-shorts"]`，零宿主源码修改）：
  - **修复桌面端侧边栏「新会话」打不开的问题**：因主题同时使用 `layout = "panel"` 与 `slots.libraryHero`，宿主侧栏「新会话」指向 `/` 后会被 `app/(app)/page.tsx` 重定向回 `/library`。在主题激活期间于捕获阶段将桌面侧栏「新会话」桥接至宿主通用路由 `/new`（切回其他主题后自动失效）；
  - **修复搜索浮层（Portal）与 AI 对话输入框的硬白方框缺陷**：全局 `:focus-visible` 改为仅作用于交互控件（`button` / `a` / `[role="tab"]` 等），显式移除 `input` / `textarea` / `[contenteditable]` 的矩形外描边；同时为桌面 Spotlight 浮层升级 `660px` 宽 `22px` 圆角磨砂面板（`blur(40px) saturate(180%)`），并将手机端全屏搜索页圆角清零避免裁切边角；
  - **显著拉开与默认银玻璃的视觉辨识度**：
    - 启用宿主契约全套字号阶梯（桌面 `--text-title: 17px → 22px`、`--text-title-lg: 19px → 28px`、`--text-ui: 13px → 14px`）与大留白（`--page-inset: 1.5rem → 2.5rem`、`--content-inset: 3rem → 3.75rem`）；
    - 隐藏侧栏 WebGL Canvas 底层着色，让纯 CSS 磨砂黑侧栏（`22px` 圆角 + `blur(40px) saturate(180%)`）真正生效，并将导航项与页签全面胶囊化（`999px` 圆角，激活项改为 Apple TV 标志性纯白黑字实心胶囊）；
    - 补齐此前未命中的 `/activity` 与 `/settings` 边框卡片、`/play/[id]` 播放器 `.player-glass` 与顶部圆钮、`PosterCard` 常态 `brightness(0.92)` 到悬停 `brightness(1.04) + translateY(-3px) scale(1.02) + 白色微光晕`、输入框、弹窗/下拉菜单磨砂层及全局 5px 极简悬浮滚动条。

## 0.2.0

- 将 `segment-shorts` 扩展为**全站 Apple TV / tvOS 设计语言主题**（全部规则严格收敛于 `html[data-theme="segment-shorts"]` 作用域，零宿主修改）：
  - **全站语义变量重构**：纯黑画布 `#000000`、大面积磨砂表面（`blur(30px) saturate(180%)`）、SF Pro 字体栈与 `-0.02em` 标题字距、8pt 视觉节奏、Apple 系统状态色与中性白/灰信息色，同时经宿主 `PluginAppFrame` 自动下发 `--mc-*` 变量至 115 网盘、PT 岛等插件网页；
  - **外壳与浮层**：侧边栏、主面板、下拉菜单 `.menu-surface`、弹窗 `.modal-panel`、提示条 `.toast-item` / `.tooltip-bubble`、设置分组卡 `.css-glass`、筛选弹层 `.solid-popover` / `.solid-card` 与移动顶栏 `.mobile-topbar` 全面升级为无硬边磨砂层；
  - **按钮与控件**：全站主按钮 `.btn-accent` / `.media-cta` 统一纯白底黑字胶囊，次按钮 `.btn-glass` 统一磨砂白/12 胶囊，按压 `scale(0.97)`；导航激活态 `.nav-item[data-active="true"]` 去除金属渐变，`.ai-chip` 去除紫青流光，`.lg-button` 开关改 Apple 系统绿 `#30d158`，`.range-glass` 滑块改纯白苹果圆钮；
  - **海报卡与排版**：去掉全站 `ring-white` 硬白描边，卡片圆角统一收敛至 `14px`–`16px`，悬停收敛为 `-3px` 轻柔上浮 + 白色亮晕 + 柔影，中文标题字重统一压至 `500–600` 避免粗体堆叠；
  - **可访问性**：全站 `:focus-visible` 统一 2px 半透明白环（`rgba(255, 255, 255, 0.55)`），深色正文对比度远超 WCAG AA（≥ 4.5:1），手机端保留 ≥ 44px 触控热区与完整 `pointer-events`；
  - **零回退**：完整保留 0.1.3 媒体库顶部预切片段 Hero 的全部已验收交互。

## 0.1.3

- 按 Apple（tvOS / macOS）设计语言重构整套视觉：
  - 移除紫色光晕、渐变发光条与海报饱和度提亮，回归中性黑白与系统留白（8pt 网格：8 / 16 / 24 / 32 / 44）；
  - 底部海报轨承托层、次按钮与提示条采用大面积半透明磨砂材质（`backdrop-filter: blur(30px) saturate(180%)`），去除多余外描边；
  - 按钮收敛为纯白底黑字主按钮 + 磨砂胶囊次按钮（按压 `scale(0.97)`），圆角统一收敛（Hero 16px / 卡片 14px / 按钮 999px）；
  - 标题采用 `-0.02em` 字距与 `600` 字重，副行 `rgba(255, 255, 255, 0.6)`；
  - 卡片选中态仅通过亮度（选中 `brightness(1)` / 未选中 `brightness(0.78)`）、轻阴影与 3px 白色圆点区分，无描边；键盘 `:focus-visible` 改为 2px 半透明白环；
  - 动效统一 `cubic-bezier(0.32, 0.72, 0, 1)`，桌面 hover 上浮收敛为 `-3px` 与极柔和阴影。

## 0.1.2

- 优化海报轨当前播放卡片的选中态视觉：移除生硬的整圈 `1.5px` 亮白外描边，改用对齐宿主 `PosterCard` 的半透明内微边（`rgba(255, 255, 255, 0.28)`）+ 轻微紫调柔光 + 海报微提亮 + 底部居中短发光指示条；区分 `selected` 与键盘 `:focus-visible` 焦点环，并与桌面 hover 上浮/柔影和谐兼容。

## 0.1.1

- 将原「播放正片」（跳 `/play/{media_item_id}`）与「查看详情」合并为单一主按钮「查看详情」，统一以 `target="_top"` 跳转至媒体库详情页 `/library/{library_id}/item/{media_item_id}`，消除重复入口并保持文案与行为一致。

## 0.1.0

- 首次发布：基于 MovieClaw 主题插件 `slots.libraryHero` 扩展点，将宿主「片段预切」产出的 1080p MP4 片段以沉浸式播放器与单行海报轨嵌入媒体库首页（`/library`）顶部。
- 复用 `top50-trailers` 0.1.25 视觉与交互基线：零位移视频舞台、点击卡片原地切播、桌面端闲置纯 opacity 淡化（600ms 淡出 / 280ms 回升）、宿主 PosterCard 对齐的 hover 动效（16px 圆角 / -6px 上浮 / 阴影 / 海报 1.06 缩放）、手机端 16:9 不裁切舞台 + 显式全屏按钮。
- 同源调用 `GET /api/v1/reels?modes=clip`，并兼容 `GET /api/v1/reels/clips/policy`（404 优雅降级为单级开关，有两级开关时按 `effective` 控制并提供成员偏好入口）。
- 支持播放正片、查看详情与收藏（`POST /api/v1/playback/marks`）。
