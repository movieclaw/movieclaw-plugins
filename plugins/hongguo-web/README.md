# 红果短剧（hongguo-web）MovieClaw 插件

将开源项目 [sunnysky123/hongguo-web](https://github.com/sunnysky123/hongguo-web)（果壳剧场 · 红果短剧网页版）集成封装为 MovieClaw `runtime = "process"` 独立进程插件，开箱即用。

## 功能

- **MovieClaw 风格侧边栏网页**（`/apps/hongguo-web/`）：
  - 接入宿主 `--mc-*` 设计变量与明暗主题（银玻璃 / Apple TV / Netflix 自适应）；
  - 浏览推荐、榜单（热播 / 推荐 / 新剧）、最新（短剧 / 漫剧 / AI 漫剧）、组合筛选与关键词搜索；
  - 粘贴「红果短剧 App」整段分享文案或短链，一键解析并定位到分享所在集数起播；
  - 内置纯离线 CENC 解密与 MP4 信令减壳，支持 HTTP Range 拖动、自动连播与下一集预热；
  - 支持制作方、简介、关联其他季切换、本地播放历史与收藏；
  - 支持卡片右上角直接点击「下载」（无需先点开播放页），打开独立下载弹层后自动检测关联多季，支持「整部全季」一键下载全部季（统一落盘到同一 `剧名 (年份)/Season 01..NN/` 目录）或切回单季范围下载、失败集手动重试；
  - 完整适配手机端竖屏与触屏交互（双列大海报、非遮挡式顶栏、底部抽屉式下载与选集表单、右下角下载进度悬浮胶囊）；
  - 免手动配置链路密钥（由 MovieClaw 登录态鉴权 + 插件后端自动注入内部密钥）。
- **高画质原流选档与下载**：
  - 自动跳过上游移动端 ROI 压码标签（`encode_user_tag`），拉取并竞选未压码高码率 1080p 原流（支持回落至内联加密 HEVC 最高档）；
  - 选流按「分辨率优先 → 同分辨率按等效码率与体积降序」排序；下载任务开启原流缓存隔离（`sourceOriginal: true`），始终无损直通落盘，不经降质转码。
- **自动生成海报与 NFO（媒体库刮削）**：
  - 设置项 `generate_media_metadata` 默认开启（可按需关闭）；
  - 下载完成后自动按 MovieClaw / Kodi 电视剧目录结构落盘：`剧名 (年份)/Season 01/剧名 - S01E01.mp4`；
  - 自动通过内置 `/img` 代理下载并魔数校验 `poster.jpg` / `season01-poster.jpg`（取不到时不写空文件也不留空引用），生成 Kodi / MovieClaw 兼容的 `tvshow.nfo` 与分集 `.nfo`，可直接挂载为 MovieClaw 剧集库扫描展示。
- **下载目录选择与隔离模式兼容**：
  - 提供纯目录浏览器 `/apps/hongguo-web/settings.html`（接入 MovieClaw `/api/v1/fs/browse` 逐级浏览服务器目录与子目录，配合 `GET /download/dir/check` 实时校验写权限），无需手填路径，选中保存后即时生效并同步写回 MovieClaw 插件设置页的 `download_dir`；
  - 下载目录不可写或未获授权时明确返回错误并上报 `download_dir` 降级健康，绝不静默落回插件私有目录。
- **插件后端 API & 管理员接口**（`/api/v1/plugins/hongguo-web/*`）：
  - 成员区：`/health`、`/rank`、`/latest`、`/filters`、`/browse`、`/search`、`/episodes`、`/seasons`、`/play`、`/video_url`、`/stream`、`/prewarm`、`/img`、`/share/resolve`、`/download/dirs`、`/download/dir/check`、`/download/dir`、`/download/task`、`/download/seasons`、`/download/task/retry`、`/transcode/start`、`/transcode/status`；
  - 管理员区：`/admin/status`、`/admin/restart`、`/admin/cache`、`/admin/repair-metadata`、`/admin/repair-multiseason`。

## 架构、权限与环境要求

- **运行时**：MovieClaw 独立进程 Python 插件（`runtime = "process"`），进程内托管内置零第三方依赖的 `hongguo-web` Node.js 引擎（仅监听 `127.0.0.1` 随机空闲端口）。
- **契约与权限**：
  - `requires`：`plugin-routes`、`plugin-data`、`plugin-files`、`plugin-health`、`host-ops`（均 `^1.0`）；
  - `permissions`：`operations = ["library.list", "search.titles", "library.scan.start"]`、`paths = [{ path = "library", mode = "rw" }, { path = "staging", mode = "rw" }]`、`network = true`（用于枚举可选媒体库目录、为 `tvshow.nfo` 精确补齐 TMDB 剧集 ID 以避免多季季数反证、在修复后触发增量扫描，并在隔离模式下写入下载成品、海报与 NFO）。
- **运行环境**：需要 **Node.js >= 18**（MovieClaw 官方镜像已内置 `/usr/local/bin/node` v22）；无额外 PyPI 或 npm 第三方依赖。可选 FFmpeg 7.0+ 用于网页端播放极少数仅提供 ByteVC2 (VVC) 片源的高画质转码（CRF 18）。
- **隔离模式兼容**：
  - 非隔离环境直写 `PLUGIN_FILES` 私有目录；
  - Docker root 降权隔离环境（`uid 65534`）下自动使用插件专属 `TMPDIR` 运行，同时将 `apikeys.json`（含 `device_id`）加密持久化至 `PLUGIN_DATA`，并将下载成品、海报与 NFO 同步至 `PLUGIN_FILES` 私有 `downloads/` 目录。

## 致谢与许可

- 核心短剧接口、纯离线 CENC 解密与前端交互基于开源项目 [sunnysky123/hongguo-web](https://github.com/sunnysky123/hongguo-web)（MIT License）。
- 完整许可协议见 [LICENSE](LICENSE)。

## 校验与测试

```bash
# 1. 内置 Node 引擎 237 项算法自检
node hongguo_web/engine/server/src/main.js --selftest

# 2. 插件单元测试与端到端测试
pytest -c pytest.ini tests -v
```
