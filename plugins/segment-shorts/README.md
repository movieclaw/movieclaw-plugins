# segment-shorts（片段沉浸首屏）

将 MovieClaw 宿主「片段预切」功能产出的 1080p 精彩片段，以沉浸式视频舞台 + 单行海报轨的形态直接展示在媒体库首页（`/library`）顶部，下方紧跟原有媒体库行。

## 功能特性

- **媒体库首页直出**：通过主题插件 `slots.libraryHero` 挂载在 `/library` 顶部，保持银玻璃侧栏与液态玻璃底栏（`layout = "panel"`, `glass = true`），向下滚动时 Hero 随页面自然滚出并自动暂停，下方原有媒体库各行正常展示。
- **沉浸式播放与交互**（对齐 `top50-trailers` 0.1.25 基线）：
  - 零位移视频舞台，有声优先并兼容浏览器自动播放策略（被拦截时自动静音并高亮「点击开启声音」）；
  - 底部单行海报轨支持鼠标滚轮横滚与左右翻页，点击卡片原地切换视频、不跳转离开；
  - 桌面端播放中闲置 2.4 秒后仅通过 `opacity` 平滑淡出控件与海报轨（600ms 淡出 / 280ms 回升，零位移）；
  - 桌面 hover 卡片圆角 16px、上浮 `-6px`、阴影 `0 22px 50px rgba(0,0,0,0.6)`、海报 `scale(1.06)`；
  - 手机端 16:9 不裁切播放舞台 + 显式「全屏观看」按钮（支持原生全屏与伪全屏兜底）。
- **两级开关兼容**：自动探测 `GET /api/v1/reels/clips/policy`；老版本宿主返回 404 时按管理员单级开关优雅降级，新版本宿主按 `{allowed, preferred, effective}` 决策并提供成员开关快捷入口。
- **快捷动作**：支持「播放正片」（`/play/{media_item_id}`）、「查看详情」（`/library/{library_id}/item/{media_item_id}`）与「收藏」（`POST /api/v1/playback/marks`）。

## 已知边界（方案 2 主题插件机制）

1. **主题互斥**：作为主题插件，在「设置 → 外观」启用「片段沉浸」后会替换当前默认银玻璃或 Netflix 主题。
2. **根路径跳转**：MovieClaw 宿主约定凡实现 `slots.libraryHero` 的主题，访问 `/` 时会自动重定向到 `/library`（AI 新任务入口仍可通过侧边栏「新会话」或 `/new` 访问）。

## 本地构建

```bash
node plugins/segment-shorts/scripts/build.mjs
```
