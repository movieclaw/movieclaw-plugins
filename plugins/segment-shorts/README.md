# segment-shorts（Apple TV 沉浸全站主题 + 片段首屏）

以 Apple TV / tvOS 设计语言重构 MovieClaw 全站视觉（纯黑画布 `#000`、大面积磨砂玻璃 `blur(30px) saturate(180%)`、SF Pro 字体栈与克制字重、中性白黑胶囊按钮、无框亮度聚焦与 `cubic-bezier(0.32, 0.72, 0, 1)` 缓动），同时在媒体库首页（`/library`）顶部通过 `slots.libraryHero` 展示宿主「片段预切」产出的 1080p 精彩片段。

## 功能特性

- **全站 Apple TV 视觉覆盖（纯 CSS 作用域隔离）**：
  - 全部规则严格限定在 `html[data-theme="segment-shorts"]` 下，覆盖宿主公开变量与 70 个公开样式部位（侧边栏/顶栏外壳、媒体库行与海报卡、详情页、订阅、发现、活动、设置、弹出层/菜单/弹窗、移动端顶栏与触控目标 ≥ 44px）；
  - 零硬白框线、零彩色霓虹光晕，统一 2px 半透明白色 `:focus-visible` 聚焦环。
- **媒体库首页片段沉浸首屏**：
  - 通过 `slots.libraryHero` 挂载在 `/library` 顶部，保持液态玻璃底栏（`layout = "panel"`, `glass = true`），向下滚动时 Hero 随页面自然滚出并自动暂停，下方原有媒体库各行正常展示；
  - 零位移视频舞台，底部磨砂托盘承载单行海报轨（滚轮横滚 + 左右翻页），点击卡片原地切换视频、不跳转离开；
  - 桌面端播放中闲置 2.4 秒后仅通过 `opacity` 平滑淡出控件与海报轨（600ms 淡出 / 280ms 回升）；
  - 手机端 16:9 不裁切播放舞台 + 显式「全屏观看」按钮（支持原生全屏与伪全屏兜底）。
- **两级开关兼容**：自动探测 `GET /api/v1/reels/clips/policy`；老版本宿主返回 404 时按管理员单级开关优雅降级，新版本宿主按 `{allowed, preferred, effective}` 决策并提供成员开关快捷入口。
- **快捷动作**：主按钮「查看详情」（`/library/{library_id}/item/{media_item_id}`）与「收藏」（`POST /api/v1/playback/marks`）。

## 已知边界（方案 2 主题插件机制）

1. **主题互斥**：作为主题插件，在「设置 → 外观」启用「Apple TV 沉浸」后会替换当前默认银玻璃或 Netflix 主题。
2. **根路径跳转**：MovieClaw 宿主约定凡实现 `slots.libraryHero` 的主题，访问 `/` 时会自动重定向到 `/library`（AI 新任务入口仍可通过侧边栏「新会话」或 `/new` 访问）。

## 本地构建

```bash
node plugins/segment-shorts/scripts/build.mjs
```
