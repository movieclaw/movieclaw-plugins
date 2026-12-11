"""YouTube 电影预告榜单及本地预告片缓存。"""

import asyncio
import json
import re
import shutil
import tempfile
import time
from contextlib import suppress
from functools import partial
from io import BytesIO
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from top50_cache import CacheQuotaError, OutsideRankingError, RingLog, TrailerCache, atomic_write
from top50_precache import Precache, TrailerUnavailable
from top50_recent import SOURCE as RECENT_SOURCE
from top50_recent import fetch_recent
from top50_sources import TrailerError, probe

from movieclaw_api.plugins.keys import PLUGIN_FILES, PLUGIN_ROUTES
from movieclaw_sdk import Context, plugin
from movieclaw_sdk.events import SUBSCRIPTION_CREATED
from movieclaw_sdk.events.subscription import SubscriptionChanged
from movieclaw_sdk.ops import HOST_OPS, OpsError

ID = "top50-trailers"
API = f"/api/v1/plugins/{ID}"
DISCOVERY_OPS = (
    "discover.get-title-details",
    "search.titles",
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
    download_egress: Literal["直连", "自定义代理"] = Field(
        default="直连",
        title="YouTube 下载出口",
        description="默认直连；启用自定义代理后，失败会尝试一次直连。",
    )
    download_proxy: SecretStr = Field(
        default=SecretStr(""),
        title="自定义 YouTube 代理",
        description="支持 http、https、socks5、socks5h，填写主机和端口，可带认证。",
    )
    youtube_channel_allowlist: str = Field(
        default="",
        title="YouTube 频道白名单",
        description="频道名、ID 或 @账号，逗号分隔。留空时不限制。",
    )
    youtube_channel_denylist: str = Field(
        default="",
        title="YouTube 频道黑名单",
        description="频道名、ID 或 @账号，逗号分隔。黑名单优先。",
    )
    log_level: Literal["INFO", "WARNING", "ERROR"] = Field(default="INFO", title="日志级别")
    log_max_entries: int = Field(default=500, ge=10, le=5000, title="最多保留日志条数")

    @field_validator("download_proxy", mode="before")
    @classmethod
    def validate_download_proxy(cls, value: str) -> str:
        url = value.strip()
        if not url:
            return ""
        try:
            parsed = urlsplit(url)
            valid = (
                parsed.scheme in {"http", "https", "socks5", "socks5h"}
                and parsed.hostname
                and parsed.port
                and parsed.path in ("", "/")
                and not (parsed.query or parsed.fragment)
                and not any(char.isspace() for char in url)
            )
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("请输入 http、https、socks5 或 socks5h 的主机与端口")
        return url.removesuffix("/")


class YoutubeAccessError(TrailerError):
    pass


YOUTUBE_PAUSE_SECONDS = 15 * 60
YOUTUBE_UNAVAILABLE = "YouTube 暂时限制此出口的新下载，已缓存预告片仍可播放。"


def youtube_access_limited(message):
    normalized = str(message).casefold()
    return "sign in to confirm" in normalized or "http error 429" in normalized


class YoutubeResolver:
    def __init__(self, proxy, log=None):
        self.proxy = proxy
        self.log = log
        self.resume_at = 0.0
        self.next_request = 0.0
        self.lock = asyncio.Lock()
        self.reported = set()

    def remaining(self):
        return max(0, round(self.resume_at - time.monotonic()))

    @staticmethod
    def reason(exc):
        if isinstance(exc, YoutubeAccessError):
            return "登录验证或 HTTP 429"
        if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
            return "请求超时"
        if isinstance(exc, httpx.HTTPStatusError):
            return f"HTTP {exc.response.status_code}"
        if isinstance(exc, httpx.TransportError):
            return "网络连接失败"
        return "未取得可用媒体流"

    async def record(self, event, *, operation, route, reason, probe=False):
        key = event, operation, route, reason
        if self.log and (probe or key not in self.reported):
            self.reported.add(key)
            await self.log.write(event, operation=operation, egress=route, reason=reason)

    async def run(self, operation, action, *, probe=False):
        # The explicit test bypasses a pre-existing cooldown for one sample only.
        if self.remaining() and not probe:
            raise YoutubeAccessError(YOUTUBE_UNAVAILABLE)
        restricted = False
        for egress in (self.proxy, "") if self.proxy else ("",):
            route = "代理" if egress else "直连"
            why = (
                "用户配置了自定义代理" if egress else "代理失败后回退" if self.proxy else "默认直连"
            )
            async with self.lock:
                delay = self.next_request - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
                if self.remaining() and not probe:
                    raise YoutubeAccessError(YOUTUBE_UNAVAILABLE)
                self.next_request = time.monotonic() + 0.5
            await self.record(
                "youtube_egress_attempt", operation=operation, route=route, reason=why, probe=probe
            )
            try:
                result = await action(egress)
            except (TrailerError, httpx.HTTPError, TimeoutError) as exc:
                restricted |= isinstance(exc, YoutubeAccessError)
                reason = self.reason(exc)
                await self.record(
                    "youtube_egress_failed",
                    operation=operation,
                    route=route,
                    reason=reason,
                    probe=probe,
                )
                if egress:
                    continue
                pause = YOUTUBE_PAUSE_SECONDS if restricted else 60
                self.resume_at = time.monotonic() + pause
                await self.record(
                    "youtube_egress_paused",
                    operation=operation,
                    route=route,
                    reason=f"所有出口失败，暂停 {pause} 秒",
                    probe=probe,
                )
                if restricted:
                    raise YoutubeAccessError(YOUTUBE_UNAVAILABLE) from exc
                raise TrailerError(f"YouTube 取流失败：{reason}，已暂缓重试。") from exc
            if probe:
                self.resume_at = 0.0
            await self.record(
                "youtube_egress_ready", operation=operation, route=route, reason=why, probe=probe
            )
            return result, egress
        raise AssertionError("download egress list is empty")

    async def resolve(self, url, **kwargs):
        async def resolve_on(egress):
            result = await asyncio.to_thread(extract_video, url, egress, **kwargs)
            if kwargs.get("metadata") and not result.get("formats"):
                raise TrailerError("YouTube 暂未返回可用的媒体流")
            return result

        result, _ = await self.run("取流" if not kwargs.get("search") else "搜索", resolve_on)
        return result


def extract_video(url, proxy, *, search=False, metadata=False, search_limit=48):
    from yt_dlp import YoutubeDL
    from yt_dlp.utils import DownloadError

    class QuietLogger:
        access_limited = False

        def debug(self, message):
            pass

        def warning(self, message):
            self.access_limited |= youtube_access_limited(message)

        error = warning

    logger = QuietLogger()

    # Sort by height first so a small progressive MP4 cannot beat a split HD stream.
    options = {
        "quiet": True,
        "logger": logger,
        "noplaylist": True,
        "cachedir": False,
        "socket_timeout": 12,
        "extractor_retries": 1,
        "check_formats": True,
        "concurrent_fragment_downloads": FRAGMENT_CONCURRENCY,
        "proxy": proxy,
        "js_runtimes": {"deno": {}, "node": {}},
        "format": (
            "bv*[height>=480][height<=1080][protocol=https]+ba[protocol=https]/"
            "b[height>=480][height<=1080][protocol=https]"
        ),
        "format_sort": ["height", "vcodec:h264", "acodec:aac"],
        "format_sort_force": True,
    }
    if search:
        options.update(
            extract_flat="in_playlist",
            playlistend=search_limit,
            check_formats=False,
            noplaylist=False,
        )
    elif metadata:
        options.update(check_formats=False, ignore_no_formats_error=True)
    elif not shutil.which("ffmpeg"):
        options["format"] = (
            "b[height>=480][height<=1080][protocol=https][ext=mp4][vcodec^=avc1][acodec^=mp4a]"
        )
    try:
        with YoutubeDL(options) as downloader:
            info = downloader.extract_info(url, download=False)
    except (DownloadError, RuntimeError, ValueError) as exc:
        if youtube_access_limited(exc):
            raise YoutubeAccessError(YOUTUBE_UNAVAILABLE) from exc
        message = "视频平台暂无可缓存的 MP4，或服务器无法访问该预告片"
        if not shutil.which("ffmpeg"):
            message += "。宿主缺少 FFmpeg，仅支持单文件 H.264/AAC MP4"
        raise TrailerError(message) from exc
    if search:
        return [row for row in (info or {}).get("entries", []) if row]
    if metadata:
        if logger.access_limited and not (info or {}).get("formats"):
            raise YoutubeAccessError(YOUTUBE_UNAVAILABLE)
        return info or {}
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


async def download_video(
    url, stream, limit, *, proxy, formats_hint=None, fallback_hint=None, resolver=None
):
    async def transfer(egress):
        if resolver:
            stream.seek(0)
            stream.truncate()
        hint = formats_hint if egress == proxy else fallback_hint
        for attempt in range(2):
            formats = (
                hint
                if attempt == 0 and hint
                else await asyncio.to_thread(extract_video, url, egress)
            )
            first = formats[0]
            try:
                if (
                    len(formats) == 1
                    and first["ext"] == "mp4"
                    and first["vcodec"].startswith("avc1")
                    and first["acodec"].startswith("mp4a")
                ):
                    return await stream_video(first, stream, limit, egress)
                return await mux_video(formats, stream, limit, egress)
            except httpx.HTTPStatusError as exc:
                if attempt or exc.response.status_code not in (403, 410):
                    raise
                stream.seek(0)
                stream.truncate()
            except TimeoutError as exc:
                raise TrailerError("下载或合并预告片超时，请重试") from exc
        raise TrailerError("下载预告片失败")

    if resolver:
        size, _ = await resolver.run("下载", transfer)
        return size
    return await transfer(proxy)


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


async def save_video(movie, stream, limit, *, proxy, log, formats_cache=None, resolver=None):
    movie_id, title = movie
    await log.write("download_started", cache_id=movie_id, proxy_used=bool(proxy))
    key = title.get("youtube_id")
    if not key:
        raise TrailerUnavailable("预告片暂不可播放")
    with tempfile.TemporaryDirectory(prefix="top50-check-") as scratch:
        path = Path(scratch) / "trailer.mp4"
        with path.open("wb") as output:
            size = await download_video(
                f"https://www.youtube.com/watch?v={key}",
                output,
                limit,
                proxy=proxy,
                formats_hint=(formats_cache or {}).get((key, proxy)),
                fallback_hint=(formats_cache or {}).get((key, "")),
                resolver=resolver,
            )
        width, height = await probe(path)
        if width < height:
            raise TrailerError("已排除竖屏视频")
        with path.open("rb") as source:
            shutil.copyfileobj(source, stream, 256 * 1024)
    await log.write("trailer_validated", cache_id=movie_id, width=width, height=height, bytes=size)
    return size


async def inspect_recent_video(key, *, proxy, formats_cache, resolver=None):
    url = f"https://www.youtube.com/watch?v={key}"

    async def resolve_on(egress):
        info = await asyncio.to_thread(extract_video, url, egress, metadata=True)
        if not info.get("formats"):
            raise TrailerError("YouTube 暂未返回可用的媒体流")
        return info

    async with asyncio.timeout(30):
        info, route = (
            await resolver.run("取流", resolve_on) if resolver else (await resolve_on(proxy), proxy)
        )

    if not info.get("formats"):
        raise TrailerError("YouTube 暂未返回可用的媒体流")
    formats = info.get("requested_formats") or [info]
    if all(
        row.get("url", "").startswith("https://")
        and row.get("ext")
        and row.get("vcodec")
        and row.get("acodec")
        for row in formats
    ):
        formats_cache[(key, route)] = [
            {
                field: row[field]
                for field in ("url", "ext", "vcodec", "acodec", "http_headers")
                if field in row
            }
            for row in formats
        ]
    return info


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
    proxy = (
        settings.download_proxy.get_secret_value()
        if settings.download_egress == "自定义代理"
        else ""
    )
    resolver = YoutubeResolver(proxy, log)

    on_demand_failed = set()

    async def recent_search(url, limit):
        async with asyncio.timeout(80):
            return await resolver.resolve(url, search=True, search_limit=limit)

    formats_cache = {}

    def channels(value):
        return {part.strip().casefold() for part in value.replace("，", ",").split(",")} - {""}

    cache = TrailerCache(
        files,
        settings.cache_max_mb * 1024**2,
        log,
        partial(save_video, proxy=proxy, log=log, formats_cache=formats_cache, resolver=resolver),
        settings.precache_concurrency,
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
    refresh_task = None
    recovered = False
    allow = channels(settings.youtube_channel_allowlist)
    deny = channels(settings.youtube_channel_denylist)
    filters = [sorted(allow), sorted(deny)]
    snapshot = files.path("plugin", "youtube-ranked-v1.json")
    if await files.stat(snapshot):
        with await files.open(snapshot, "rb") as stream, suppress(ValueError, TypeError, KeyError):
            saved = json.load(stream)
            rows = saved["titles"]
            refs = [row["title_ref"] for row in rows]
            if (
                0 < len(rows) <= 50
                and len(set(refs)) == len(refs)
                and all(ref.startswith(("tmdb:movie:", "tmdb:tv:")) for ref in refs if ref)
                and all(refs)
                and saved["filters"] == filters
                and 0 <= time.time() - saved["saved_at"] < 21600
            ):
                titles = {int(row["cache_id"]): row for row in rows}
                region_counts = saved["discovery"]
                recovered = True
        if recovered:
            await cache.sync_ranking(titles)
            await log.write("ranking_snapshot_loaded", count=len(titles))
    member = APIRouter()
    admin = APIRouter()

    async def refresh(*, force=False):
        nonlocal titles, region_counts, expires, recovered
        began = time.monotonic()
        async with catalog_lock:
            if expires - 1800 >= began or (not force and time.monotonic() < expires):
                return titles
            inspected_formats = {}
            found, counts = await fetch_recent(
                recent_search,
                partial(
                    inspect_recent_video,
                    proxy=proxy,
                    formats_cache=inspected_formats,
                    resolver=resolver,
                ),
                ops,
                files,
                allow,
                deny,
            )
            await atomic_write(
                files,
                snapshot,
                json.dumps(
                    {
                        "titles": list(found.values()),
                        "discovery": counts,
                        "filters": filters,
                        "saved_at": time.time(),
                    },
                    ensure_ascii=False,
                ).encode(),
            )
            fingerprint = cache.fingerprint
            await cache.sync_ranking(found)
            formats_cache.clear()
            listed_ids = {row["youtube_id"] for row in found.values()}
            formats_cache.update(
                {key: value for key, value in inspected_formats.items() if key[0] in listed_ids}
            )
            on_demand_failed.intersection_update(found)
            titles, region_counts = found, counts
            recovered = False
            expires = time.monotonic() + 1800
            if not force and fingerprint != cache.fingerprint:
                precache.wake.set()
            await log.write(
                "ranking_fetched", source=RECENT_SOURCE, count=len(titles), counts=region_counts
            )
            return titles

    async def refresh_for_page():
        try:
            await refresh()
        except (OpsError, httpx.HTTPError, TrailerError) as exc:
            await log.write("ranking_failed", level="WARNING", error=type(exc).__name__)
            return str(exc) if isinstance(exc, TrailerError) else "无法获取榜单"
        return None

    @member.get("/ranking", operation_id=f"plugins.{ID}.ranking")
    async def ranking() -> dict:
        nonlocal refresh_task
        pending = False
        error = None
        if time.monotonic() >= expires:
            if refresh_task is None:
                refresh_task = ctx.task(refresh_for_page(), name="ranking-refresh")
            try:
                error = await asyncio.wait_for(asyncio.shield(refresh_task), timeout=3)
            except TimeoutError:
                pending = True
            else:
                refresh_task = None
        if error and not titles:
            raise HTTPException(502, error)
        return {
            "titles": list(titles.values()),
            "source": RECENT_SOURCE,
            "discovery": region_counts,
            "stale": recovered or bool(error),
            "pending": pending,
        }

    @member.get("/cache/status", operation_id=f"plugins.{ID}.cache-status")
    async def cache_status() -> dict:
        status = precache.status()
        failed = on_demand_failed | {
            movie_id for movie_id in cache.ranking_ids if str(movie_id) in precache.retries
        }
        status["failed_ids"] = sorted((failed & cache.ranking_ids) - cache.entries.keys())
        status["youtube_retry_after"] = resolver.remaining()
        return status

    async def find_key(movie_id, title):
        return movie_id, title

    @member.post("/prepare/{movie_id}", operation_id=f"plugins.{ID}.prepare")
    async def prepare(movie_id: int) -> dict:
        if movie_id not in titles:
            raise HTTPException(404, "影片不在当前榜单，请返回并刷新")
        try:
            await cache.prepare(movie_id, partial(find_key, movie_id, titles[movie_id]))
        except TrailerUnavailable as exc:
            on_demand_failed.add(movie_id)
            raise HTTPException(404, str(exc)) from exc
        except YoutubeAccessError as exc:
            on_demand_failed.add(movie_id)
            await log.write(
                "youtube_access_paused", level="WARNING", retry_after=resolver.remaining()
            )
            raise HTTPException(503, str(exc)) from exc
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
            on_demand_failed.add(movie_id)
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
        on_demand_failed.discard(movie_id)
        return {"url": f"{API}/video/{movie_id}"}

    @member.get("/video/{movie_id}", operation_id=f"plugins.{ID}.video")
    async def video(movie_id: int):
        await cache.watched(movie_id)
        return files.response(cache.path(movie_id))

    @admin.post("/egress-test", operation_id=f"plugins.{ID}.egress-test")
    async def test_egress() -> dict:
        started = time.monotonic()
        existing = next(iter(titles.values()), None)

        async def sample(egress):
            async with asyncio.timeout(20):
                if existing:
                    key = existing["youtube_id"]
                else:
                    candidates = await asyncio.to_thread(
                        extract_video,
                        "ytsearch1:official movie trailer",
                        egress,
                        search=True,
                        search_limit=1,
                    )
                    key = candidates[0].get("id") if candidates else None
                if not key:
                    raise TrailerError("未找到测试样片")
                streams = await asyncio.to_thread(
                    extract_video,
                    f"https://www.youtube.com/watch?v={key}",
                    egress,
                )
                async with (
                    httpx.AsyncClient(
                        proxy=egress or None, trust_env=False, follow_redirects=True, timeout=8
                    ) as client,
                    client.stream(
                        "GET",
                        streams[0]["url"],
                        headers={
                            **streams[0].get("http_headers", {}),
                            "Range": "bytes=0-1023",
                        },
                    ) as response,
                ):
                    response.raise_for_status()
                    if not response.headers.get("content-type", "").startswith(
                        (
                            "video/",
                            "audio/",
                            "application/octet-stream",
                        )
                    ):
                        raise TrailerError("测试未取得媒体响应")
                return key

        try:
            _, route = await resolver.run("测试出口", sample, probe=True)
        except TrailerError as exc:
            return {
                "ok": False,
                "message": str(exc),
                "elapsed_ms": round((time.monotonic() - started) * 1000),
            }
        return {
            "ok": True,
            "egress": "代理" if route else "直连",
            "fallback": bool(proxy and not route),
            "elapsed_ms": round((time.monotonic() - started) * 1000),
        }

    @admin.delete("/cache", operation_id=f"plugins.{ID}.clear-cache")
    async def clear_cache() -> dict:
        result = await cache.clear()
        precache.retries.clear()
        await precache.save_retries()
        return result

    async def subscription_created(event: SubscriptionChanged):
        media = event.media
        if (
            media
            and media.kind == "movie"
            and (
                media.tmdb_id in titles
                or any(row.get("external_id") == str(media.tmdb_id) for row in titles.values())
            )
        ):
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
