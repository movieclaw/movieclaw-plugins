# 更新日志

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
