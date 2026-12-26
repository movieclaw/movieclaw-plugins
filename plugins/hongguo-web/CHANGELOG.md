# Changelog

## 0.2.6 - 2026-12-27

- 修复无 TMDB 收录的短剧在 MovieClaw 剧集库中标题被污染（如显示「剧名 - 第99集」）且海报墙回落为 16:9 视频截帧的问题：
  - 分集 `.nfo` 改用 `<localtitle>剧名</localtitle>`（不再写入带集号的 `<title>`），避免 MovieClaw 本地识别链 `read_local_sidecar` 将单集标题误读为整部剧名，同时不覆盖 TMDB 分集标题。
  - 下载整理首集时在 `Season NN/` 目录同步生成 `<剧名> - SxxE01-poster.jpg` sidecar，使 MovieClaw `thumbs.py` 为无 TMDB 身份的本地/临时剧集直接渲染竖版真实海报（2:3）而非 16:9 视频抓帧。
- 新增管理员接口 `POST /admin/repair-metadata`，支持按 `series_id` 原地重生成指定已下载剧集的海报、`tvshow.nfo`、首集海报 sidecar 与全部分集 `.nfo`，不改视频文件也不影响其他剧集。

## 0.2.5 - 2026-12-27

- 修复后台下载进行中若用户在 MovieClaw 重建/修改媒体库导致目标目录出现短暂失权空窗时，`sync_download_task` 沿用失效缓存而使后续分集持续整理失败的问题：新增自动重新探测与权限自愈恢复，权限恢复后暂存分集会自动补齐整理到 `剧名 (年份)/Season NN/` 目录结构中，不丢集、不平铺。
- 在目录校验接口 `GET /download/dir/check` 与目录选择器 `/apps/hongguo-web/settings.html` 中新增友好提示：当所选目录归属 MovieClaw「其他（video）」类型媒体库时，明确告知插件仍按标准 `剧名 (年份)/Season NN/` 目录结构落盘海报与 NFO，但 MovieClaw「其他」库按单文件平铺展示，若需按剧聚合选集建议建为「剧集」类型媒体库。

## 0.2.4 - 2026-12-27

- 重构下载目录选择为纯粹的「目录浏览选择器」：
  - 移除多余的目录策略档位与自动匹配逻辑，宿主插件设置页保留单一清晰的「下载保存目录」（`download_dir`）配置项，并直接指向目录选择器 `/apps/hongguo-web/settings.html`。
  - 全新目录选择器（`/apps/hongguo-web/settings.html`）直接调用 MovieClaw 官方只读目录浏览接口 `/api/v1/fs/browse`，支持面包屑逐级浏览服务器目录与任意子目录、一键跳转已授权可写目录、实时写权限校验（`GET /download/dir/check`），确认保存后即时生效并自动同步写回 MovieClaw 插件设置页的 `download_dir`。
  - 在插件网页的「下载剧集」与「下载进度」弹层中提供「浏览目录…」直达入口。

## 0.2.2 - 2026-12-27

- 修复隔离模式下自定义下载目录（`download_dir`）不生效并静默回落插件私有目录的问题：
  - 新增 `library:rw`、`staging:rw` 路径授权与只读操作 `library.list`，在 Docker 隔离模式（`uid 65534`）下经 `PLUGIN_FILES` 宿主代理安全写入用户指定的媒体库根目录（如 `/media/manju`）。
  - 自定义目录若未获授权或不可写时，明确返回中文错误并上报 `download_dir` 降级健康状态，不再静默落回插件私有 `downloads/`。
- 新增「下载保存目录」下拉选择器：
  - 新增 `GET /download/dirs` 与 `PUT /download/dir` 接口，自动枚举插件私有目录及全部已授权可写的 MovieClaw 媒体库根目录（剧集库优先），选中即持久化生效无需重启插件。
  - 在插件网页的「下载剧集」弹层与「下载进度」弹层中提供下拉列表直接选择，免去手填路径。

## 0.2.1 - 2026-12-26

- 修复下载与播放画质模糊问题：
  - 上游单集接口内联流携带移动端省流标签 `encode_user_tag=only_roi_vcube_improve_1`（1080p 码率被压至 380～1000 kbps）。引擎现自动通过 `fallback_api` 去除该标签拉取未压码高码率轨道并合并竞选（实测 1080p H.264 可达 1.7～3.5 Mbps，清晰度与码率提升 3～4.7 倍，且无须 CENC 解密与转码；上游异常时自动回落内联轨道）。
  - 修复 `AppSource` 选流排序逻辑：改为分辨率优先（1080p 永远高于 720p/540p，避免低清 H.264 压过高清 HEVC），同分辨率下按等效码率与文件体积降序竞选；显式指定清晰度高于本集上限时平滑回落至最高可用档。
  - 下载任务增加 `sourceOriginal: true` 缓存隔离，避免误复用浏览器端 BVC2 转码产物，始终保持最高可用画质原流直通落盘。
  - 提升浏览器端 BVC2 转码质量：软编由 `-preset fast -crf 24` 调整为 `-preset medium -crf 18`，硬编码率系数由 `0.95×` 调整为 `2.2×`（1500～12000 kbps）。
  - 明确设置页「默认在线播放清晰度」与「ByteVC2 浏览器播放转码」文案说明，并在 `/video_url` 返回中补充 `bitrate`、`width`、`height` 字段。

## 0.2.0 - 2026-12-26

- 新增下载任务自动生成海报与 NFO 能力，支持 MovieClaw / Kodi 媒体库直接扫描刮削与展示：
  - 下载发起时自动汇总剧集元数据（剧名、季号、年份/首播日、简介、分类标签、制作方、演职员、分集信息与封面），并被动吸收 `/rank`、`/latest`、`/browse`、`/search`、`/episodes`、`/seasons`、`/share/resolve` 返回的剧集元信息。
  - 下载完成的视频自动整理为标准电视剧目录结构：`剧名 (年份)/Season 01/剧名 - S01E01.mp4`，同时生成 `tvshow.nfo` 与分集 `.nfo`（Kodi / MovieClaw 兼容 XML 格式）。
  - 通过内置 `/img` 代理抓取真实海报并按图片魔数校验落盘为 `poster.jpg` 与 `season01-poster.jpg`；图片获取失败时不写空文件也不留空 `<thumb>` 引用。
  - 兼容直写与 Docker 隔离模式（`PLUGIN_FILES`），内置后台任务监视器自动整理并清理暂存原始文件，不把海报/NFO 当普通下载文件重复入库。
  - 在插件设置中新增「下载自动生成海报与 NFO（媒体库刮削）」开关（`generate_media_metadata`，默认开启）。

## 0.1.1 - 2026-12-26

- 全面重构插件网页 UI，对齐 MovieClaw 宿主视觉语言（银玻璃 / Apple TV / Netflix 主题自适应）。
- 接入宿主 `--mc-*` 设计变量与 `color-scheme` / `data-mc-theme`，插件画布背景透明化以透出宿主液态玻璃与氛围蒙版，同时完善浅色模式对比度与配色。
- 统一采用 MovieClaw 语义字号阶梯、16px 圆角悬浮海报卡、分段玻璃胶囊导航、圆形玻璃图标按钮（全套 SVG 图标）与磨砂弹层，移除独立站红橙渐变与冗余文案。

## 0.1.0 - 2026-12-26

- 初始版本：将 `sunnysky123/hongguo-web`（v1.5.0）集成封装为 MovieClaw `runtime = "process"` 独立进程插件。
- Python 插件后端托管内置零依赖 Node.js 引擎（绑定本地回环随机端口），自动完成链路密钥管理、`device_id` 持久化（`PLUGIN_DATA`）与隔离模式下载回落同步（`PLUGIN_FILES`）。
- 完整暴露 MovieClaw 插件路由（`/api/v1/plugins/hongguo-web/*`）：支持推荐/榜单/最新/筛选/搜索/分享解析/剧集/关联季/图片代理/Range 视频串流/预热/BVC2 转码/批量下载及管理员状态与缓存管理。
- 提供 MovieClaw 侧边栏插件网页（`/apps/hongguo-web/`），免手动配置链路密钥，自动适配 MovieClaw 主题与 iframe 嵌入。
