"""TMDB 即将上映电影榜单及按需预告片缓存。"""

import asyncio
import re
import shutil
import tempfile
import time
from functools import partial
from io import BytesIO
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from top50_cache import CacheQuotaError, OutsideRankingError, RingLog, TrailerCache
from top50_precache import Precache, TrailerUnavailable
from top50_sources import CHANNELS, TrailerError, TrailerSources, search_match
from top50_upcoming import SOURCE, UpcomingError, fetch_upcoming

from movieclaw_api.plugins.keys import PLUGIN_FILES, PLUGIN_ROUTES
from movieclaw_media.tmdb import TmdbError
from movieclaw_sdk import Context, plugin
from movieclaw_sdk.events import SUBSCRIPTION_CREATED
from movieclaw_sdk.events.subscription import SubscriptionChanged
from movieclaw_sdk.ops import HOST_OPS, OpsError

ID = "top50-trailers"
API = f"/api/v1/plugins/{ID}"
DISCOVERY_OPS = (
    "discover.filter-options",
    "discover.get-title-details",
)
FRAGMENT_CONCURRENCY = 4


class Settings(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    cache_max_mb: int = Field(default=4096, ge=16, le=32768, title="预告片缓存上限（MB）")
    precache_enabled: bool = Field(default=True, title="启用后台预缓存")
    precache_concurrency: int = Field(default=4, ge=1, le=8, title="预缓存并发数")
    precache_interval_minutes: int = Field(
        default=30,
        ge=0,
        le=1440,
        title="预缓存间隔（分钟）",
        description="设为 0 时关闭后台预缓存。",
    )
    cache_window: Literal["全天", "夜间"] = Field(
        default="全天",
        title="缓存时段",
        description="夜间为北京时间 00:00 至 06:00。",
    )
    download_proxy: str = Field(
        default="",
        repr=False,
        title="下载代理",
        description="预告片下载使用的 HTTP 或 SOCKS5 代理，留空直连。",
    )
    upcoming_region: Literal["CN", "US", "HK", "TW", "JP", "KR", "GB", "ALL"] = Field(
        default="US",
        title="榜单地区",
        description="不限会合并七个地区，并按上映日期排序。",
    )
    tmdb_api_key: SecretStr = Field(
        default=SecretStr(""),
        title="TMDB API Key（可选）",
        description="用于读取 TMDB 完整视频元数据；留空使用公开视频页。",
    )
    trailer_channel_priority: str = Field(
        default=",".join(CHANNELS),
        title="预告片渠道优先级",
        description="用逗号分隔：tmdb_official、tmdb_teaser、youtube_search、homepage。",
    )
    trailer_youtube_search: bool = Field(default=True, title="启用 YouTube 预告片搜索")
    log_level: Literal["INFO", "WARNING", "ERROR"] = Field(default="INFO", title="日志级别")
    log_max_entries: int = Field(default=500, ge=10, le=5000, title="最多保留日志条数")

    @field_validator("trailer_channel_priority")
    @classmethod
    def validate_channel_priority(cls, value):
        channels = [channel.strip() for channel in value.replace("，", ",").split(",")]
        if len(channels) != len(CHANNELS) or set(channels) != set(CHANNELS):
            raise ValueError("每个预告片渠道必须出现一次")
        return ",".join(channels)

    @field_validator("download_proxy")
    @classmethod
    def validate_download_proxy(cls, value: str) -> str:
        url = value.strip()
        if not url:
            return ""
        try:
            parsed = urlsplit(url)
            valid = (
                parsed.scheme in {"http", "socks5"}
                and parsed.hostname
                and parsed.port
                and not (parsed.path or parsed.query or parsed.fragment)
                and not any(char.isspace() for char in url)
            )
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("请输入 http://host:port 或 socks5://host:port")
        return url


def extract_video(url, proxy, *, search=False, match=None):
    from yt_dlp import YoutubeDL
    from yt_dlp.utils import DownloadError

    class QuietLogger:
        def debug(self, message):
            pass

        warning = error = debug

    # Sort by height first so a small progressive MP4 cannot beat a split HD stream.
    options = {
        "quiet": True,
        "logger": QuietLogger(),
        "noplaylist": True,
        "cachedir": False,
        "socket_timeout": 12,
        "extractor_retries": 1,
        "check_formats": True,
        "concurrent_fragment_downloads": FRAGMENT_CONCURRENCY,
        "proxy": proxy,
        "js_runtimes": {"deno": {}, "node": {}},
        "format": (
            "bv*[height<=1080][protocol=https]+ba[protocol=https]/b[height<=1080][protocol=https]"
        ),
        "format_sort": ["height", "vcodec:h264", "acodec:aac"],
        "format_sort_force": True,
    }
    if search:
        options.update(extract_flat="in_playlist", playlistend=12, check_formats=False)
    elif not shutil.which("ffmpeg"):
        options["format"] = "b[height<=1080][protocol=https][ext=mp4][vcodec^=avc1][acodec^=mp4a]"
    try:
        with YoutubeDL(options) as downloader:
            info = downloader.extract_info(url, download=False)
    except (DownloadError, RuntimeError, ValueError) as exc:
        message = "视频平台暂无可缓存的 MP4，或服务器无法访问该预告片"
        if not shutil.which("ffmpeg"):
            message += "。宿主缺少 FFmpeg，仅支持单文件 H.264/AAC MP4"
        raise TrailerError(message) from exc
    if search:
        return [row for row in (info or {}).get("entries", []) if row]
    if match and not search_match(info, match, full=True):
        raise TrailerError("搜索候选与影片不符")
    return info.get("requested_formats") or [info]


async def mux_video(formats, stream, limit, proxy):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise TrailerError("宿主缺少 FFmpeg，无法合并或转换预告片")
    video = formats[0]
    audio = formats[-1]
    with tempfile.TemporaryDirectory(prefix="top50-mux-") as scratch:
        inputs = []
        remaining = limit
        for index, media in enumerate(formats):
            path = Path(scratch) / f"input-{index}"
            with path.open("wb") as output:
                remaining -= await stream_video(media, output, remaining, proxy)
            inputs.extend(("-i", str(path)))
        merged = Path(scratch) / "trailer.mp4"
        video_codec = (
            ["-c:v", "copy"]
            if video["vcodec"].startswith("avc1")
            else ["-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p"]
        )
        audio_codec = "copy" if audio["acodec"].startswith("mp4a") else "aac"
        process = await asyncio.create_subprocess_exec(
            ffmpeg,
            "-nostdin",
            "-v",
            "error",
            *inputs,
            "-map",
            "0:v:0",
            "-map",
            f"{len(formats) - 1}:a:0",
            *video_codec,
            "-c:a",
            audio_codec,
            "-movflags",
            "+faststart",
            str(merged),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(180):
                exit_code = await process.wait()
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        if exit_code:
            raise TrailerError("FFmpeg 合并或转换预告片失败")
        size = merged.stat().st_size
        if size > limit:
            raise CacheQuotaError("预告片超过缓存上限")
        if not size:
            raise TrailerError("FFmpeg 未生成可缓存的视频")
        with merged.open("rb") as source:
            shutil.copyfileobj(source, stream, 256 * 1024)
        return size


async def download_video(url, stream, limit, *, proxy, match=None):
    for attempt in range(2):
        formats = await asyncio.to_thread(extract_video, url, proxy, match=match)
        first = formats[0]
        try:
            if (
                len(formats) == 1
                and first["ext"] == "mp4"
                and first["vcodec"].startswith("avc1")
                and first["acodec"].startswith("mp4a")
            ):
                return await stream_video(first, stream, limit, proxy)
            return await mux_video(formats, stream, limit, proxy)
        except httpx.HTTPStatusError as exc:
            if attempt or exc.response.status_code not in (403, 410):
                raise
            stream.seek(0)
            stream.truncate()
        except TimeoutError as exc:
            raise TrailerError("下载或合并预告片超时，请重试") from exc


async def stream_video(media, stream, limit, proxy):
    # The selected formats are HTTPS streams, so split them into bounded byte ranges here.
    chunk_size = 5_000_000
    headers = {**media.get("http_headers", {}), "Accept-Encoding": "identity"}

    async def read(client, start, output, total=None):
        end = start + chunk_size - 1
        async with client.stream(
            "GET", media["url"], headers={**headers, "Range": f"bytes={start}-{end}"}
        ) as response:
            response.raise_for_status()
            content_type = response.headers.get("content-type", "").split(";")[0]
            if not (
                content_type.startswith(("video/", "audio/"))
                or content_type == "application/octet-stream"
            ):
                raise TrailerError("视频源未返回音视频数据")
            if response.status_code == 206:
                match = re.fullmatch(
                    r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("content-range", "")
                )
                if not match:
                    raise TrailerError("视频源返回了无效分段")
                first, last, length = map(int, match.groups())
                if (
                    first != start
                    or last != min(end, length - 1)
                    or last < first
                    or (total is not None and total != length)
                ):
                    raise TrailerError("视频源返回了错误的分段范围")
                total = length
                expected = last - first + 1
            elif start:
                raise TrailerError("视频源中途停止支持分段读取")
            else:
                expected = int(response.headers.get("content-length", 0))
            if (total or expected) > limit:
                raise CacheQuotaError("预告片超过缓存上限")
            size = 0
            async for chunk in response.aiter_bytes(256 * 1024):
                size += len(chunk)
                if size > limit:
                    raise CacheQuotaError("预告片超过缓存上限")
                if expected and size > expected:
                    raise TrailerError("视频源返回的数据超过声明大小")
                output.write(chunk)
            if expected and size != expected:
                raise TrailerError("视频源分段不完整")
            return size, total

    async with (
        asyncio.timeout(240),
        httpx.AsyncClient(
            follow_redirects=True,
            timeout=15,
            proxy=proxy or None,
            trust_env=False,
        ) as client,
    ):
        size, total = await read(client, 0, stream)
        batch_size = chunk_size * FRAGMENT_CONCURRENCY
        for first in range(size, total or size, batch_size):
            offsets = range(first, min(total, first + batch_size), chunk_size)
            buffers = [BytesIO() for _ in offsets]
            results = await asyncio.gather(
                *(
                    read(client, offset, buffer, total)
                    for offset, buffer in zip(offsets, buffers, strict=True)
                ),
                return_exceptions=True,
            )
            for result, buffer in zip(results, buffers, strict=True):
                if isinstance(result, BaseException):
                    raise result
                stream.write(buffer.getbuffer())
                size += result[0]
    if not size:
        raise TrailerError("视频源返回了空文件")
    return size


@plugin(
    ID,
    title="Top50 预告片",
    inject=(HOST_OPS, PLUGIN_FILES, PLUGIN_ROUTES),
    permissions=DISCOVERY_OPS,
    config=Settings,
)
async def apply(ctx: Context):
    settings = Settings.model_validate(ctx.config or {})
    files = ctx.use(PLUGIN_FILES).scoped(ctx)
    ops = await ctx.use(HOST_OPS).client(ctx)
    log = RingLog(files, settings, ctx.logger)
    proxy = settings.download_proxy

    async def search(title):
        async with asyncio.timeout(30):
            return await asyncio.to_thread(
                extract_video, f"ytsearch12:{title} official trailer", proxy, search=True
            )

    sources = TrailerSources(
        files,
        files.path("plugin", "trailer-search-v4.json"),
        ops,
        settings,
        log,
        partial(download_video, proxy=proxy),
        search,
    )
    await sources.load()
    cache = TrailerCache(
        files, settings.cache_max_mb * 1024**2, log, sources.save, settings.precache_concurrency
    )
    await log.load()
    await log.write("cache_downloader_ready", ffmpeg_available=bool(shutil.which("ffmpeg")))
    await cache.load()
    precache = Precache(cache, settings, log)
    await precache.load()
    catalog_lock = asyncio.Lock()
    titles = {}
    region_counts = {}
    expires = 0.0
    member = APIRouter()
    admin = APIRouter()

    async def refresh(*, force=False):
        nonlocal titles, region_counts, expires
        async with catalog_lock:
            if not force and time.monotonic() < expires:
                return titles
            found, counts = await fetch_upcoming(settings.upcoming_region, ops)
            fingerprint = cache.fingerprint
            await cache.sync_ranking(found)
            titles, region_counts = found, counts
            expires = time.monotonic() + 1800
            if not force and fingerprint != cache.fingerprint:
                precache.wake.set()
            await log.write(
                "ranking_fetched", source=SOURCE, count=len(titles), regions=region_counts
            )
            return titles

    @member.get("/ranking", operation_id=f"plugins.{ID}.ranking")
    async def ranking() -> dict:
        stale = False
        try:
            await refresh()
        except (OpsError, TmdbError, httpx.HTTPError, UpcomingError) as exc:
            await log.write("ranking_failed", level="WARNING", error=type(exc).__name__)
            if not titles:
                message = str(exc) if isinstance(exc, UpcomingError) else "无法获取即将上映榜单"
                raise HTTPException(502, message) from exc
            stale = True
        return {
            "titles": list(titles.values()),
            "regions": region_counts,
            "region": settings.upcoming_region,
            "stale": stale,
        }

    @member.get("/cache/status", operation_id=f"plugins.{ID}.cache-status")
    async def cache_status() -> dict:
        return precache.status()

    async def find_key(movie_id, title):
        return movie_id, title

    @member.post("/prepare/{movie_id}", operation_id=f"plugins.{ID}.prepare")
    async def prepare(movie_id: int) -> dict:
        if movie_id not in titles:
            raise HTTPException(404, "影片不在当前榜单，请返回并刷新")
        try:
            await cache.prepare(movie_id, partial(find_key, movie_id, titles[movie_id]))
        except TrailerUnavailable as exc:
            raise HTTPException(404, str(exc)) from exc
        except OutsideRankingError as exc:
            raise HTTPException(404, "影片不在当前榜单，请返回并刷新") from exc
        except (
            TrailerError,
            CacheQuotaError,
            OpsError,
            httpx.HTTPError,
            OSError,
            RuntimeError,
            ValueError,
        ) as exc:
            await log.write(
                "cache_failed",
                level="WARNING",
                tmdb_id=movie_id,
                error=type(exc).__name__,
                proxy_used=bool(proxy),
            )
            detail = (
                str(exc)
                if isinstance(exc, (TrailerError, CacheQuotaError))
                else "缓存预告片失败，请稍后重试"
            )
            raise HTTPException(502, detail) from exc
        return {"url": f"{API}/video/{movie_id}"}

    @member.get("/video/{movie_id}", operation_id=f"plugins.{ID}.video")
    async def video(movie_id: int):
        await cache.watched(movie_id)
        return files.response(cache.path(movie_id))

    @admin.delete("/cache", operation_id=f"plugins.{ID}.clear-cache")
    async def clear_cache() -> dict:
        result = await cache.clear()
        precache.retries.clear()
        await precache.save_retries()
        return result

    async def subscription_created(event: SubscriptionChanged):
        media = event.media
        if media and media.kind == "movie" and media.tmdb_id in titles:
            await log.write(
                "subscription_created",
                tmdb_id=media.tmdb_id,
                subscription_id=event.subscription_id,
            )

    ctx.on(SUBSCRIPTION_CREATED, subscription_created, id="log-ranked-subscription")
    routes = ctx.use(PLUGIN_ROUTES)
    routes.mount(ctx, member, zone="member")
    routes.mount(ctx, admin)

    if precache.interval:
        ctx.task(precache.run(partial(refresh, force=True), find_key), name="precache")
