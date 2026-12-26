# 红果短剧（hongguo-web）MovieClaw 插件

将开源项目 [sunnysky123/hongguo-web](https://github.com/sunnysky123/hongguo-web)（果壳剧场 · 红果短剧网页版）集成封装为 MovieClaw `runtime = "process"` 独立进程插件，开箱即用。

## 功能

- **MovieClaw 风格侧边栏网页**（`/apps/hongguo-web/`）：
  - 接入宿主 `--mc-*` 设计变量与明暗主题（银玻璃 / Apple TV / Netflix 自适应）；
  - 浏览推荐、榜单（热播 / 推荐 / 新剧）、最新（短剧 / 漫剧 / AI 漫剧）、组合筛选与关键词搜索；
  - 粘贴「红果短剧 App」整段分享文案或短链，一键解析并定位到分享所在集数起播；
  - 内置纯离线 CENC 解密与 MP4 信令减壳，支持 HTTP Range 拖动、自动连播与下一集预热；
  - 支持制作方、简介、关联其他季切换、本地播放历史与收藏；
  - 支持单集 / 批量后台下载与失败集手动重试；
  - 免手动配置链路密钥（由 MovieClaw 登录态鉴权 + 插件后端自动注入内部密钥）。
- **高画质原流选档与下载**：
  - 自动跳过上游移动端 ROI 压码标签（`encode_user_tag`），拉取并竞选未压码高码率 1080p 原流（支持回落至内联加密 HEVC 最高档）；
  - 选流按「分辨率优先 → 同分辨率按等效码率与体积降序」排序；下载任务开启原流缓存隔离（`sourceOriginal: true`），始终无损直通落盘，不经降质转码。
- **自动生成海报与 NFO（媒体库刮削）**：
  - 设置项 `generate_media_metadata` 默认开启（可按需关闭）；
  - 下载完成后自动按 MovieClaw / Kodi 电视剧目录结构落盘：`剧名 (年份)/Season 01/剧名 - S01E01.mp4`；
  - 自动通过内置 `/img` 代理下载并魔数校验 `poster.jpg` / `season01-poster.jpg`（取不到时不写空文件也不留空引用），生成 Kodi / MovieClaw 兼容的 `tvshow.nfo` 与分集 `.nfo`，可直接挂载为 MovieClaw 剧集库扫描展示。
- **下载保存位置选择与隔离模式兼容**：
  - MovieClaw 插件设置页直接提供「下载保存位置」（`download_target`）原生下拉选择：支持「自动匹配短剧媒体库（红果 / 短剧 / 漫剧）」「跟随插件页动态目录选择（可任选全部媒体库）」「插件私有目录（downloads/）」「使用下方手动填写的绝对路径」4 种模式；
  - 提供独立目录设置页 `/apps/hongguo-web/settings.html`（及下载弹层内选择器），经 `GET /download/dirs` / `PUT /download/dir` 动态枚举全部已授权可写的 MovieClaw 媒体库根目录，一键切换即时生效；
  - 不可用目录或未命中短剧库时明确报错并上报 `download_dir` 降级健康，绝不静默落回插件私有目录。
- **插件后端 API & 管理员接口**（`/api/v1/plugins/hongguo-web/*`）：
  - 成员区：`/health`、`/rank`、`/latest`、`/filters`、`/browse`、`/search`、`/episodes`、`/seasons`、`/play`、`/video_url`、`/stream`、`/prewarm`、`/img`、`/share/resolve`、`/download/dirs`、`/download/dir`、`/download/task`、`/download/task/retry`、`/transcode/start`、`/transcode/status`；
  - 管理员区：`/admin/status`、`/admin/restart`、`/admin/cache`。

## 架构、权限与环境要求

- **运行时**：MovieClaw 独立进程 Python 插件（`runtime = "process"`），进程内托管内置零第三方依赖的 `hongguo-web` Node.js 引擎（仅监听 `127.0.0.1` 随机空闲端口）。
- **契约与权限**：
  - `requires`：`plugin-routes`、`plugin-data`、`plugin-files`、`plugin-health`、`host-ops`（均 `^1.0`）；
  - `permissions`：`operations = ["library.list"]`、`paths = [{ path = "library", mode = "rw" }, { path = "staging", mode = "rw" }]`、`network = true`（用于枚举可选媒体库目录并在隔离模式下将下载成品、海报与 NFO 写入用户选定的媒体库目录）。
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
