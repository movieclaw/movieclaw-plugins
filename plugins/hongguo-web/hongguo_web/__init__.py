"""红果短剧（hongguo-web）MovieClaw 插件入口（runtime = process）。

在 MovieClaw 独立插件进程内托管内置的零依赖 Node.js 红果短剧引擎：
- 经 PLUGIN_ROUTES 暴露成员区 API（/api/v1/plugins/hongguo-web/*）与管理员区维护接口；
- 自动注入内部链路密钥，免除用户手动配置 api_key；
- 完整透传视频 Range 串流（206 Partial Content）、图片代理、搜索/榜单/最新/筛选、
  红果分享文案解析、自动连播预热、BVC2 转码与后台批量下载；
- 配合 web/ 目录作为 MovieClaw 侧边栏插件网页（/apps/hongguo-web/）提供完整交互体验。
"""

import asyncio
import contextlib
import json
from typing import Any
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel
from starlette.background import BackgroundTask

from movieclaw_api.plugins.keys import (
    HOST_OPS,
    PLUGIN_DATA,
    PLUGIN_FILES,
    PLUGIN_HEALTH,
    PLUGIN_ROUTES,
)
from movieclaw_sdk import Context, plugin

from .config import Settings
from .engine_runner import EngineManager, EngineUnavailableError

PLUGIN_ID = "hongguo-web"

_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "host",
    }
)


_METADATA_ROUTES = frozenset(
    {
        "/rank",
        "/latest",
        "/browse",
        "/search",
        "/search/page",
        "/episodes",
        "/seasons",
        "/share/resolve",
    }
)


class ShareResolveBody(BaseModel):
    text: str = ""
    url: str = ""
    link: str = ""


class DownloadStartBody(BaseModel):
    series_id: str
    start: int | None = None
    end: int | None = None
    metadata: dict[str, Any] | None = None


class DownloadSeasonItemBody(BaseModel):
    series_id: str
    season: int | None = None
    title: str = ""
    start: int | None = None
    end: int | None = None
    metadata: dict[str, Any] | None = None


class DownloadSeasonsBody(BaseModel):
    base_title: str = ""
    year: int | None = None
    items: list[DownloadSeasonItemBody]


class DownloadRetryBody(BaseModel):
    id: str
    indexes: list[int] | None = None


class DownloadDirBody(BaseModel):
    path: str = ""


class RepairMetadataBody(BaseModel):
    series_id: str
    show_dir: str | None = None


class RepairMultiseasonBody(BaseModel):
    show_dir: str | None = None
    merge_split_dirs: bool = True
    trigger_scan: bool = True


class TranscodeStartBody(BaseModel):
    vid: str


class MetricsBatchBody(BaseModel):
    series_ids: list[str] | str | None = None
    series_id: list[str] | str | None = None


class ClientEventBody(BaseModel):
    name: str
    data: Any = None


def _filter_headers(headers: httpx.Headers) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in headers.items():
        if k.lower() in _HOP_BY_HOP:
            continue
        out[k] = v
    return out


async def _proxy_request(
    engine: EngineManager,
    method: str,
    upstream_path: str,
    *,
    query_items: list[tuple[str, str]] | None = None,
    json_body: dict[str, Any] | None = None,
    extra_headers: dict[str, str] | None = None,
    use_admin_token: bool = False,
    stream: bool = False,
    timeout: float | None = None,
) -> Response:
    try:
        await engine.ensure_ready()
    except EngineUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    params = [(k, v) for k, v in (query_items or []) if k not in {"api_key", "admin_token"}]
    url = f"{engine.base_url}{upstream_path}"
    if params:
        url = f"{url}?{urlencode(params)}"

    headers: dict[str, str] = {}
    if engine.api_key:
        headers["x-api-key"] = engine.api_key
    if use_admin_token and engine.admin_token:
        headers["x-admin-token"] = engine.admin_token
    if extra_headers:
        headers.update(extra_headers)

    client = engine.client()
    req_timeout = timeout if timeout is not None else (None if stream else 60.0)

    if stream:
        req = client.build_request(method, url, headers=headers, timeout=req_timeout)
        try:
            upstream = await client.send(req, stream=True)
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"连接红果短剧引擎失败：{exc}") from exc

        async def _close() -> None:
            await upstream.aclose()

        return StreamingResponse(
            upstream.aiter_raw(),
            status_code=upstream.status_code,
            headers=_filter_headers(upstream.headers),
            background=BackgroundTask(_close),
        )

    try:
        upstream = await client.request(
            method,
            url,
            headers=headers,
            json=json_body,
            timeout=req_timeout,
        )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"连接红果短剧引擎失败：{exc}") from exc

    # 设备 ID 轮换等运行时变更顺手同步回 PLUGIN_DATA
    await engine.sync_keystore()

    # 被动记录榜单/搜索/分享解析/剧集接口的剧集元数据，供下载任务生成海报与 NFO
    if upstream.status_code == 200 and upstream_path in _METADATA_ROUTES and upstream.content:
        with contextlib.suppress(ValueError, TypeError):
            engine.metadata_collector.ingest_response(upstream_path, json.loads(upstream.content))

    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        headers=_filter_headers(upstream.headers),
    )


def build_routers(
    engine: EngineManager,
    settings: Settings,
) -> tuple[APIRouter, APIRouter]:
    """构造 member 与 admin 两套路由，方便插件入口与单测复用。"""
    member = APIRouter()
    admin = APIRouter()

    @member.get(
        "/health",
        operation_id=f"plugins.{PLUGIN_ID}.health",
        summary="红果短剧引擎健康检查",
    )
    async def health() -> dict[str, Any]:
        try:
            await engine.ensure_ready()
        except EngineUnavailableError as exc:
            return {
                "ok": False,
                "managed": True,
                "plugin": PLUGIN_ID,
                "detail": str(exc),
                "engine": engine.status_snapshot(),
            }
        client = engine.client()
        try:
            resp = await client.get(f"{engine.base_url}/health", timeout=5.0)
            data = resp.json() if resp.status_code == 200 else {"ok": False}
        except (httpx.HTTPError, ValueError) as exc:
            return {
                "ok": False,
                "managed": True,
                "plugin": PLUGIN_ID,
                "detail": str(exc),
                "engine": engine.status_snapshot(),
            }
        data["managed"] = True
        data["plugin"] = PLUGIN_ID
        data["default_quality"] = settings.default_quality
        return data

    @member.get(
        "/api-key",
        operation_id=f"plugins.{PLUGIN_ID}.api-key",
        summary="获取插件托管会话令牌占位",
    )
    async def api_key() -> dict[str, Any]:
        # 实际与引擎交互的 x-api-key 由插件后端自动注入，不向浏览器暴露
        try:
            await engine.ensure_ready()
        except EngineUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return {
            "api_key": "movieclaw-managed",
            "note": "managed by MovieClaw plugin",
            "managed": True,
        }

    @member.get(
        "/rank",
        operation_id=f"plugins.{PLUGIN_ID}.rank",
        summary="获取红果短剧榜单（推荐/热播/新剧）",
    )
    async def rank(
        request: Request,
        board: str = Query(default="recommend", description="榜单类型：recommend | hot | new"),
        limit: int = Query(default=30, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        refresh: bool = Query(default=False),
    ) -> Response:
        return await _proxy_request(
            engine,
            "GET",
            "/rank",
            query_items=list(request.query_params.multi_items()),
        )

    @member.get(
        "/latest",
        operation_id=f"plugins.{PLUGIN_ID}.latest",
        summary="获取红果短剧最新上架列表",
    )
    async def latest(
        request: Request,
        genre: str = Query(default="short_play", description="频道：short_play | comic_series | ai_series"),
        only_today: bool = Query(default=True),
        limit: int = Query(default=120, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        seen: str | None = Query(default=None),
        refresh: bool = Query(default=False),
    ) -> Response:
        return await _proxy_request(
            engine,
            "GET",
            "/latest",
            query_items=list(request.query_params.multi_items()),
        )

    @member.get(
        "/filters",
        operation_id=f"plugins.{PLUGIN_ID}.filters",
        summary="获取红果短剧分类筛选维度",
    )
    async def filters(
        request: Request,
        genre: str = Query(default="short_play", description="频道：short_play | comic_series | ai_series"),
    ) -> Response:
        return await _proxy_request(
            engine,
            "GET",
            "/filters",
            query_items=list(request.query_params.multi_items()),
        )

    @member.get(
        "/browse",
        operation_id=f"plugins.{PLUGIN_ID}.browse",
        summary="按题材/排序/状态组合浏览红果短剧",
    )
    async def browse(
        request: Request,
        genre: str = Query(default="short_play"),
        theme: str | None = Query(default=None),
        setting: str | None = Query(default=None),
        background: str | None = Query(default=None),
        sort: str | None = Query(default=None),
        gender: str | None = Query(default=None),
        days: str | None = Query(default=None),
        status: str | None = Query(default=None),
        limit: int | None = Query(default=None),
        offset: int = Query(default=0, ge=0),
        seen: str | None = Query(default=None),
    ) -> Response:
        return await _proxy_request(
            engine,
            "GET",
            "/browse",
            query_items=list(request.query_params.multi_items()),
        )

    @member.get(
        "/search",
        operation_id=f"plugins.{PLUGIN_ID}.search",
        summary="按关键词搜索红果短剧",
    )
    async def search(
        request: Request,
        q: str = Query(..., min_length=1, description="搜索关键词"),
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=20, ge=0, le=40),
    ) -> Response:
        return await _proxy_request(
            engine,
            "GET",
            "/search",
            query_items=list(request.query_params.multi_items()),
        )

    @member.get(
        "/search/page",
        operation_id=f"plugins.{PLUGIN_ID}.search-page",
        summary="分页搜索红果短剧（/search 别名）",
    )
    async def search_page(
        request: Request,
        q: str = Query(..., min_length=1, description="搜索关键词"),
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=20, ge=0, le=40),
    ) -> Response:
        return await _proxy_request(
            engine,
            "GET",
            "/search/page",
            query_items=list(request.query_params.multi_items()),
        )

    @member.get(
        "/episodes",
        operation_id=f"plugins.{PLUGIN_ID}.episodes",
        summary="获取红果短剧分集列表与元信息",
    )
    async def episodes(
        request: Request,
        series_id: str = Query(..., min_length=1, description="剧集 series_id"),
    ) -> Response:
        return await _proxy_request(
            engine,
            "GET",
            "/episodes",
            query_items=list(request.query_params.multi_items()),
        )

    @member.get(
        "/seasons",
        operation_id=f"plugins.{PLUGIN_ID}.seasons",
        summary="查找红果短剧关联的其他季",
    )
    async def seasons(
        request: Request,
        series_id: str = Query(..., min_length=1),
        title: str | None = Query(default=None),
        copyright: str | None = Query(default=None),
        any: str | None = Query(default=None),
    ) -> Response:
        return await _proxy_request(
            engine,
            "GET",
            "/seasons",
            query_items=list(request.query_params.multi_items()),
        )

    @member.post(
        "/metrics/batch",
        operation_id=f"plugins.{PLUGIN_ID}.metrics-batch",
        summary="批量查询剧集分集与元信息",
    )
    async def metrics_batch(body: MetricsBatchBody) -> Response:
        return await _proxy_request(
            engine,
            "POST",
            "/metrics/batch",
            json_body=body.model_dump(exclude_none=True),
        )

    @member.get(
        "/play",
        operation_id=f"plugins.{PLUGIN_ID}.play",
        summary="查询剧集各集直链与播放状态",
    )
    async def play(
        request: Request,
        series_id: str = Query(..., min_length=1),
        ep: str = Query(default="all", description="集号或范围，如 1、1-10、all"),
    ) -> Response:
        return await _proxy_request(
            engine,
            "GET",
            "/play",
            query_items=list(request.query_params.multi_items()),
        )

    @member.get(
        "/video_url",
        operation_id=f"plugins.{PLUGIN_ID}.video-url",
        summary="查询单集直链、编码与浏览器可播性",
    )
    async def video_url(
        request: Request,
        vid: str = Query(..., min_length=1),
    ) -> Response:
        return await _proxy_request(
            engine,
            "GET",
            "/video_url",
            query_items=list(request.query_params.multi_items()),
        )

    @member.get(
        "/stream",
        operation_id=f"plugins.{PLUGIN_ID}.stream",
        summary="流式播放已离线解密的红果短剧视频（支持 HTTP Range）",
    )
    async def stream(
        request: Request,
        vid: str | None = Query(default=None),
        series_id: str | None = Query(default=None),
        ep: str | None = Query(default=None),
        quality: str | None = Query(default=None),
    ) -> Response:
        items = list(request.query_params.multi_items())
        if not any(k == "quality" and v for k, v in items):
            items.append(("quality", settings.default_quality))
        extra: dict[str, str] = {}
        range_header = request.headers.get("range")
        if range_header:
            extra["Range"] = range_header
        return await _proxy_request(
            engine,
            "GET",
            "/stream",
            query_items=items,
            extra_headers=extra,
            stream=True,
        )

    @member.get(
        "/prewarm",
        operation_id=f"plugins.{PLUGIN_ID}.prewarm",
        summary="后台预热解密下一集视频",
    )
    async def prewarm(
        request: Request,
        vid: str = Query(..., min_length=1),
        quality: str | None = Query(default=None),
    ) -> Response:
        items = list(request.query_params.multi_items())
        if not any(k == "quality" and v for k, v in items):
            items.append(("quality", settings.default_quality))
        return await _proxy_request(
            engine,
            "GET",
            "/prewarm",
            query_items=items,
        )

    @member.post(
        "/transcode/start",
        operation_id=f"plugins.{PLUGIN_ID}.transcode-start",
        summary="启动 ByteVC2(VVC) 分集后台转码任务",
    )
    async def transcode_start(body: TranscodeStartBody) -> Response:
        return await _proxy_request(
            engine,
            "POST",
            "/transcode/start",
            json_body=body.model_dump(),
        )

    @member.get(
        "/transcode/status",
        operation_id=f"plugins.{PLUGIN_ID}.transcode-status",
        summary="查询 ByteVC2(VVC) 分集转码进度",
    )
    async def transcode_status(
        request: Request,
        vid: str = Query(..., min_length=1),
    ) -> Response:
        return await _proxy_request(
            engine,
            "GET",
            "/transcode/status",
            query_items=list(request.query_params.multi_items()),
        )

    @member.get(
        "/img",
        operation_id=f"plugins.{PLUGIN_ID}.img",
        summary="代理加载红果短剧封面图片",
    )
    async def img(
        request: Request,
        url: str | None = Query(default=None),
        u: str | None = Query(default=None),
    ) -> Response:
        items = list(request.query_params.multi_items())
        # 兼容文档里的 ?u= 与前端的 ?url=
        if u and not url:
            items.append(("url", u))
        return await _proxy_request(
            engine,
            "GET",
            "/img",
            query_items=items,
            timeout=30.0,
        )

    @member.get(
        "/share/resolve",
        operation_id=f"plugins.{PLUGIN_ID}.share-resolve-get",
        summary="解析红果 App 分享文案或短链（GET）",
    )
    async def share_resolve_get(
        request: Request,
        text: str | None = Query(default=None),
        url: str | None = Query(default=None),
        link: str | None = Query(default=None),
    ) -> Response:
        return await _proxy_request(
            engine,
            "GET",
            "/share/resolve",
            query_items=list(request.query_params.multi_items()),
        )

    @member.post(
        "/share/resolve",
        operation_id=f"plugins.{PLUGIN_ID}.share-resolve",
        summary="解析红果 App 分享文案或短链（POST）",
    )
    async def share_resolve_post(body: ShareResolveBody) -> Response:
        return await _proxy_request(
            engine,
            "POST",
            "/share/resolve",
            json_body=body.model_dump(),
        )

    @member.get(
        "/download/dirs",
        operation_id=f"plugins.{PLUGIN_ID}.download-dirs",
        summary="列出可用的红果短剧下载目录候选与当前选中目录",
    )
    async def download_dirs() -> dict[str, Any]:
        return await engine.list_download_dir_options()

    @member.get(
        "/download/dir/check",
        operation_id=f"plugins.{PLUGIN_ID}.download-dir-check",
        summary="校验指定目录是否具有下载写入权限（只读探针）",
    )
    async def download_dir_check(
        path: str = Query(default="", description="待校验的绝对目录路径，留空代表插件私有目录"),
    ) -> dict[str, Any]:
        return await engine.check_download_dir(path)

    @member.put(
        "/download/dir",
        operation_id=f"plugins.{PLUGIN_ID}.download-dir-set",
        summary="切换并保存红果短剧下载目录（立即生效）",
    )
    async def download_dir_set(body: DownloadDirBody) -> dict[str, Any]:
        try:
            return await engine.set_download_dir(body.path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @member.get(
        "/download/local",
        operation_id=f"plugins.{PLUGIN_ID}.download-local",
        summary="查询本地下载目录中已下载的剧集与分季集数",
    )
    async def download_local(
        refresh: bool = Query(default=False, description="是否绕过短暂缓存重新扫描下载目录"),
    ) -> dict[str, Any]:
        return await engine.scan_local_downloads(refresh=refresh)

    @member.post(
        "/download/task",
        operation_id=f"plugins.{PLUGIN_ID}.download-start",
        summary="发起红果短剧单集或批量后台下载任务",
    )
    async def download_start(body: DownloadStartBody) -> Response:
        try:
            await engine.ensure_ready()
        except EngineUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

        _, dl_err = await engine.ensure_output_download_ready()
        if dl_err is not None:
            raise HTTPException(status_code=400, detail=dl_err)

        meta = None
        if settings.generate_media_metadata:
            with contextlib.suppress(Exception):
                meta = await engine.prepare_download_metadata(
                    body.series_id,
                    extra_hints=body.metadata,
                )

        upstream_body = body.model_dump(exclude={"metadata"}, exclude_none=True)
        resp = await _proxy_request(
            engine,
            "POST",
            "/download/task",
            json_body=upstream_body,
        )
        if resp.status_code == 200 and resp.body:
            with contextlib.suppress(ValueError, TypeError):
                payload = json.loads(resp.body)
                task = payload.get("task") if isinstance(payload, dict) else None
                if isinstance(task, dict) and task.get("id"):
                    tid = str(task["id"])
                    if meta is not None:
                        engine.register_download_task(tid, meta)
                    payload = await engine.sync_download_task(payload)
                    engine.watch_download_task(tid)
                    return JSONResponse(content=payload, status_code=resp.status_code)
        return resp

    @member.post(
        "/download/seasons",
        operation_id=f"plugins.{PLUGIN_ID}.download-seasons",
        summary="一次性下载多季红果短剧（整部所有季全部集，统一按 Season 01/02 落盘）",
    )
    async def download_seasons(body: DownloadSeasonsBody) -> dict[str, Any]:
        try:
            await engine.ensure_ready()
        except EngineUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        try:
            return await engine.start_seasons_download(
                [item.model_dump(exclude_none=True) for item in body.items],
                base_title=body.base_title,
                year=body.year,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @member.get(
        "/download/task",
        operation_id=f"plugins.{PLUGIN_ID}.download-status",
        summary="查询红果短剧后台下载任务进度",
    )
    async def download_status(
        request: Request,
        id: str = Query(..., min_length=1, description="下载任务 id"),
    ) -> Response:
        resp = await _proxy_request(
            engine,
            "GET",
            "/download/task",
            query_items=list(request.query_params.multi_items()),
        )
        if resp.status_code == 200 and resp.body:
            with contextlib.suppress(ValueError, TypeError):
                payload = json.loads(resp.body)
                payload = await engine.sync_download_task(payload)
                return JSONResponse(content=payload, status_code=resp.status_code)
        return resp

    @member.post(
        "/download/task/retry",
        operation_id=f"plugins.{PLUGIN_ID}.download-retry",
        summary="重试下载任务中失败的分集",
    )
    async def download_retry(body: DownloadRetryBody) -> Response:
        resp = await _proxy_request(
            engine,
            "POST",
            "/download/task/retry",
            json_body=body.model_dump(exclude_none=True),
        )
        if resp.status_code == 200 and resp.body:
            with contextlib.suppress(ValueError, TypeError):
                payload = json.loads(resp.body)
                task = payload.get("task") if isinstance(payload, dict) else None
                if isinstance(task, dict) and task.get("id"):
                    payload = await engine.sync_download_task(payload)
                    engine.watch_download_task(str(task["id"]))
                    return JSONResponse(content=payload, status_code=resp.status_code)
        return resp

    @member.post(
        "/client-event",
        operation_id=f"plugins.{PLUGIN_ID}.client-event",
        summary="上报播放器诊断事件",
    )
    async def client_event(body: ClientEventBody) -> Response:
        return await _proxy_request(
            engine,
            "POST",
            "/client-event",
            json_body=body.model_dump(),
        )

    # ---------------- 管理员维护接口 ----------------

    @admin.get(
        "/admin/status",
        operation_id=f"plugins.{PLUGIN_ID}.admin-status",
        summary="查看红果短剧引擎详细运行状态与缓存占用",
    )
    async def admin_status() -> dict[str, Any]:
        snapshot = engine.status_snapshot()
        stats = None
        if engine.running and engine.admin_token:
            with contextlib.suppress(Exception):
                r = await engine.client().get(
                    f"{engine.base_url}/stats",
                    headers={"x-admin-token": engine.admin_token},
                    timeout=3.0,
                )
                if r.status_code == 200:
                    stats = r.json()
        return {
            "plugin": PLUGIN_ID,
            "engine": snapshot,
            "stats": stats,
        }

    @admin.post(
        "/admin/restart",
        operation_id=f"plugins.{PLUGIN_ID}.admin-restart",
        summary="重启内置红果短剧 Node.js 引擎",
    )
    async def admin_restart() -> dict[str, Any]:
        try:
            snapshot = await engine.restart()
        except EngineUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return {"ok": True, "engine": snapshot}

    @admin.delete(
        "/admin/cache",
        operation_id=f"plugins.{PLUGIN_ID}.admin-clear-cache",
        summary="清理已解密的红果短剧视频缓存文件",
    )
    async def admin_clear_cache() -> dict[str, Any]:
        result = engine.clear_cache()
        return {"ok": True, **result}

    @admin.post(
        "/admin/repair-metadata",
        operation_id=f"plugins.{PLUGIN_ID}.admin-repair-metadata",
        summary="原地重生成指定已下载剧集的海报、tvshow.nfo 与分集 NFO",
    )
    async def admin_repair_metadata(body: RepairMetadataBody) -> dict[str, Any]:
        try:
            await engine.ensure_ready()
        except EngineUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        try:
            return await engine.repair_show_metadata(
                body.series_id,
                show_dir_name=body.show_dir,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @admin.post(
        "/admin/repair-multiseason",
        operation_id=f"plugins.{PLUGIN_ID}.admin-repair-multiseason",
        summary="合并旧版拆散的多季目录并为 tvshow.nfo 补齐 TMDB ID，触发媒体库重扫",
    )
    async def admin_repair_multiseason(
        body: RepairMultiseasonBody | None = None,
    ) -> dict[str, Any]:
        req = body or RepairMultiseasonBody()
        try:
            return await engine.repair_multiseason_library(
                show_dir_name=req.show_dir,
                merge_split_dirs=req.merge_split_dirs,
                trigger_scan=req.trigger_scan,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return member, admin


@plugin(
    PLUGIN_ID,
    title="红果短剧",
    inject=(PLUGIN_ROUTES, PLUGIN_DATA, PLUGIN_FILES, PLUGIN_HEALTH, HOST_OPS),
    permissions=("library.list", "search.titles", "library.scan.start"),
    config=Settings,
)
async def apply(ctx: Context) -> None:
    settings = (
        ctx.config
        if isinstance(ctx.config, Settings)
        else Settings.model_validate(ctx.config or {})
    )
    store = ctx.use(PLUGIN_DATA).scoped(ctx)
    files = ctx.use(PLUGIN_FILES).scoped(ctx)
    health = ctx.use(PLUGIN_HEALTH).reporter(ctx)
    routes = ctx.use(PLUGIN_ROUTES)
    host_ops = None
    with contextlib.suppress(Exception):
        host_ops = await ctx.use(HOST_OPS).client(ctx)

    engine = EngineManager(
        settings,
        store=store,
        files=files,
        health=health,
        logger=ctx.logger,
        host_ops=host_ops,
    )

    member_router, admin_router = build_routers(engine, settings)
    routes.mount(ctx, member_router, zone="member")
    routes.mount(ctx, admin_router, zone="admin")

    async def _boot_engine() -> None:
        try:
            await engine.ensure_ready()
        except EngineUnavailableError as exc:
            ctx.logger.warning("红果短剧引擎后台启动未就绪：%s", exc)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            ctx.logger.exception("红果短剧引擎后台启动出现异常")

    # 后台预热引擎：不阻塞 apply() 30 秒上限，同时首屏访问即可秒开
    ctx.task(_boot_engine(), name="hongguo-engine-boot")
    ctx.effect(engine.stop, label="stop-hongguo-engine")
