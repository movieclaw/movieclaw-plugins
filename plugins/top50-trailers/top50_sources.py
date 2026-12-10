"""Resolve and verify trailer candidates before admitting them to the MP4 cache."""

import asyncio
import ipaddress
import json
import logging
import re
import shutil
import socket
import tempfile
import time
import unicodedata
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin

import httpx
from parsel import Selector
from top50_cache import CacheQuotaError, atomic_write
from top50_precache import TrailerUnavailable

from movieclaw_sdk.ops import OpsError

TMDB_WEB = "https://www.themoviedb.org"
CHANNELS = ("tmdb_official", "tmdb_teaser", "youtube_search", "homepage")
YT_ID = re.compile(r"[A-Za-z0-9_-]{11}")
KEYS = {
    "youtube": (YT_ID, "https://www.youtube.com/watch?v={}"),
    "vimeo": (re.compile(r"[0-9]+"), "https://vimeo.com/{}"),
    "dailymotion": (re.compile(r"[A-Za-z0-9]+"), "https://www.dailymotion.com/video/{}"),
}


class TrailerError(Exception):
    pass


@dataclass(frozen=True)
class Candidate:
    channel: str
    url: str
    key: str = ""


def tmdb_candidates(rows):
    def priority(row):
        language = row.get("iso_639_1")
        return (not row.get("official"), {"zh": 0, "en": 1}.get(language, 2))

    result = []
    for row in sorted(rows, key=priority):
        site = KEYS.get(str(row.get("site", "")).casefold())
        key = str(row.get("key", ""))
        kind = row.get("type")
        if site and site[0].fullmatch(key) and kind in {"Trailer", "Teaser"}:
            channel = "tmdb_official" if kind == "Trailer" else "tmdb_teaser"
            result.append(Candidate(channel, site[1].format(key)))
    return result


def tokens(title):
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", title).casefold()))


def search_match(row, movie, *, full=False):
    raw_title = row.get("title") or ""
    label = tokens(raw_title)
    segments = [tokens(part) for part in re.split(r"\s*[|:–—]\s*|\s+-\s+", raw_title)]
    description = tokens(row.get("description") or "")
    names = [
        tokens(name)
        for name in (movie.get("english_title"), movie.get("original_title"), movie.get("title"))
        if name
    ]
    matches = [
        name
        for name in names
        if any(
            segment == name
            or segment.startswith(f"{name} ")
            or re.match(
                rf"^(?:official )?(?:trailer|teaser) (?:for )?{re.escape(name)}(?: |$)", segment
            )
            for segment in segments
        )
    ]
    if not matches:
        return False
    year = movie.get("premiere_year") or movie.get("release_year") or 0
    explicit = {int(value) for value in re.findall(r"\b(?:19|20)[0-9]{2}\b", label)}
    if year and explicit and all(abs(value - year) > 1 for value in explicit):
        return False
    uploaded = (row.get("upload_date") or "")[:4]
    if year and uploaded.isdigit() and int(uploaded) < year - 1:
        return False
    if not full:
        return True
    raw_description = (row.get("description") or "").casefold()
    if (
        "Gaming" in (row.get("categories") or [])
        or "store.steampowered.com/app/" in raw_description
        or "nintendo.com/us/store/products/" in raw_description
        or re.search(r"\b(gameplay|video game|videogame|fan made|ai generated)\b", label)
    ):
        return False
    original = tokens(movie.get("original_title") or "")
    credits = [tokens(name) for name in movie.get("credits", []) if name]
    channel = tokens(row.get("channel") or row.get("uploader") or "")
    haystack = f" {label} {description} {channel} "
    if all(len(name.split()) == 1 for name in matches) and credits:
        has_credit = any(f" {name} " in haystack for name in credits)
        has_distinct_original = len(original.split()) > 1 and f" {original} " in haystack
        return has_credit or has_distinct_original
    return True


def search_candidates(entries, movie):
    accepted = []
    for row in entries:
        key = row.get("id", "")
        label = tokens(row.get("title") or "")
        duration = row.get("duration") or 0
        if (
            YT_ID.fullmatch(key)
            and 30 <= duration <= 240
            and search_match(row, movie)
            and re.search(r"\b(trailer|tráiler)\b|예고편|預告|预告", label)
            and (
                row.get("channel_is_verified")
                or re.search(r"\b(official|oficial|officiel|offizielle)\b|공식|官方", label)
            )
            and not re.search(
                r"\b(fan made|concept|reaction|breakdown|review|parody|ai generated)\b", label
            )
        ):
            accepted.append(row)
    accepted.sort(
        key=lambda row: (bool(row.get("channel_is_verified")), row.get("view_count") or 0),
        reverse=True,
    )
    return [
        Candidate("youtube_search", KEYS["youtube"][1].format(row["id"]), row["id"])
        for row in accepted[:3]
    ]


@asynccontextmanager
async def public_response(client, url, **kwargs):
    """Resolve and pin validated public IPs before each direct official-site request."""
    target = httpx.URL(url)
    if target.scheme not in {"https", "http"} or not target.host or target.userinfo:
        raise TrailerError("官网地址无效")
    if target.port not in {None, 80, 443}:
        raise TrailerError("官网端口无效")
    addresses = await asyncio.get_running_loop().getaddrinfo(
        target.host,
        target.port or (443 if target.scheme == "https" else 80),
        type=socket.SOCK_STREAM,
    )
    public = [
        row[4][0]
        for row in addresses
        if ipaddress.ip_address(row[4][0]).is_global
        and not ipaddress.ip_address(row[4][0]).is_multicast
        and "%" not in row[4][0]
    ]
    if not public:
        raise TrailerError("官网地址未解析到可公开访问的主机")
    # A new client is used for each official request, so no cross-host TLS reuse is possible.
    async with client.stream(
        "GET",
        target.copy_with(host=public[0]),
        headers={"Host": target.netloc.decode()},
        extensions={"sni_hostname": target.host},
        **kwargs,
    ) as response:
        response.raise_for_status()
        yield response


async def probe(path, *, searched=False):
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise TrailerError("宿主缺少 FFprobe，无法验证预告片")
    proc = await asyncio.create_subprocess_exec(
        ffprobe,
        "-protocol_whitelist",
        "file",
        "-f",
        "mov",
        "-v",
        "error",
        "-show_entries",
        "format=duration,format_name:stream=codec_type,codec_name,width,height",
        "-of",
        "json",
        str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(15):
            output, _ = await proc.communicate()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode:
        raise TrailerError("FFprobe 无法读取预告片")
    info = json.loads(output)
    fmt = info.get("format", {})
    streams = info.get("streams", [])
    if "mp4" not in fmt.get("format_name", "").split(","):
        raise TrailerError("候选不是浏览器可播放的 MP4")
    video = next((s for s in streams if s["codec_type"] == "video"), {})
    if video.get("codec_name") != "h264" or video.get("height", 0) < 480:
        raise TrailerError("候选没有达到 480p 的 H.264 视频流")
    if any(s["codec_name"] != "aac" for s in streams if s["codec_type"] == "audio"):
        raise TrailerError("候选含有浏览器不支持的音轨")
    if searched and not 30 <= float(fmt.get("duration", 0)) <= 240:
        raise TrailerError("搜索候选时长不符")
    return video["width"], video["height"]


class TrailerSources:
    def __init__(self, files, path, ops, settings, log, download, search):
        self.files = files
        self.path = path
        self.ops = ops
        self.settings = settings
        self.log = log
        self.download = download
        self.search = search
        self.matches = {}
        self.lock = asyncio.Lock()
        self.languages_lock = asyncio.Lock()
        self.languages = None
        self.api_rejected = False

    async def load(self):
        if await self.files.stat(self.path):
            with await self.files.open(self.path, "rb") as stream, suppress(ValueError):
                self.matches = json.load(stream)

    async def remember(self, movie_id, key):
        async with self.lock:
            now = time.time()
            self.matches = {k: v for k, v in self.matches.items() if v["until"] > now}
            self.matches[str(movie_id)] = {
                "key": key,
                "until": now + (30 * 86400 if key else 12 * 3600),
            }
            await atomic_write(self.files, self.path, json.dumps(self.matches).encode())

    async def tmdb(self, client, movie_id, title):
        details = {"videos": []}
        with suppress(OpsError):
            details = await self.ops.call(
                "discover.get-title-details", {"title_ref": title["title_ref"]}
            )
        rows = [
            {
                "type": "Trailer" if row["kind"] in {"Trailer", "预告片"} else "Teaser",
                "key": row["key"],
                "site": "YouTube",
            }
            for row in details["videos"]
            if row["kind"] in {"Trailer", "预告片", "Teaser", "先导预告"}
        ]
        metadata = details.get("metadata", {})
        year = (metadata.get("released") or "")[:4]
        title = {
            **title,
            "english_title": metadata.get("english_title") or title.get("english_title"),
            "premiere_year": int(year) if year.isdigit() else None,
            "credits": metadata.get("directors", [])
            + [person["name"] for person in metadata.get("cast", [])[:5]],
        }
        key = self.settings.tmdb_api_key.get_secret_value().strip()
        homepage = None
        have_api_rows = False
        if key and not self.api_rejected:
            # v3 authenticates in the URL; keep request URLs out of worker logs.
            logging.getLogger("httpx").setLevel(logging.WARNING)
            credentials = {"api_key": key} if len(key) == 32 else {}
            headers = {} if credentials else {"Authorization": f"Bearer {key}"}
            try:
                async with httpx.AsyncClient(
                    timeout=8,
                    trust_env=False,
                    proxy=self.settings.download_proxy or None,
                ) as api:
                    base = "https://api.themoviedb.org/3"
                    async with self.languages_lock:
                        if self.languages is None:
                            config = await api.get(
                                base + "/configuration/languages",
                                params=credentials,
                                headers=headers,
                            )
                            config.raise_for_status()
                            codes = [row["iso_639_1"] for row in config.json()]
                            self.languages = ",".join(dict.fromkeys(("zh", "en", "null", *codes)))
                    detail, all_videos = await asyncio.gather(
                        api.get(f"{base}/movie/{movie_id}", params=credentials, headers=headers),
                        api.get(
                            f"{base}/movie/{movie_id}/videos",
                            params={**credentials, "include_video_language": self.languages},
                            headers=headers,
                        ),
                    )
                if detail.is_success:
                    data = detail.json()
                    homepage = data.get("homepage")
                    if data.get("title"):
                        title = {**title, "english_title": data["title"]}
                all_videos.raise_for_status()
                rows = all_videos.json().get("results", []) + rows
                have_api_rows = True
            except (httpx.HTTPError, ValueError) as exc:
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in {
                    401,
                    403,
                }:
                    self.api_rejected = True
                await self.log.write(
                    "trailer_tmdb_api_unavailable",
                    tmdb_id=movie_id,
                    error=type(exc).__name__,
                )
        if not have_api_rows:

            async def video_page(language, group):
                try:
                    response = await client.get(
                        f"{TMDB_WEB}/movie/{movie_id}/videos",
                        params={"language": language, "active_nav_item": group},
                    )
                    response.raise_for_status()
                except httpx.HTTPError:
                    return []
                return [
                    {
                        "key": node.attrib.get("data-id"),
                        "site": node.attrib.get("data-site"),
                        "type": "Trailer" if group == "Trailers" else "Teaser",
                        "iso_639_1": language[:2],
                        "official": "official" in node.attrib.get("data-title", "").casefold(),
                    }
                    for node in Selector(text=response.text).css("section.video a.play_trailer")
                ]

            languages = list(
                dict.fromkeys(("zh-CN", "en-US", title.get("original_language") or "en-US"))
            )
            results = await asyncio.gather(
                *(
                    video_page(language, group)
                    for language in languages
                    for group in ("Trailers", "Teasers")
                )
            )
            rows = [row for result in results for row in result] + rows
        return tmdb_candidates(rows), homepage, title

    async def official(self, client, movie_id, homepage):
        if not homepage:
            response = await client.get(
                f"{TMDB_WEB}/movie/{movie_id}", params={"language": "en-US"}
            )
            response.raise_for_status()
            homepage = (
                Selector(text=response.text)
                .css(".homepage a[title='Visit Homepage']::attr(href)")
                .get()
            )
        if homepage:
            async with (
                httpx.AsyncClient(timeout=12, trust_env=False) as site,
                public_response(site, homepage) as response,
            ):
                data = bytearray()
                async for chunk in response.aiter_bytes(65536):
                    data.extend(chunk)
                    if len(data) >= 512_000:
                        break
            page = Selector(text=data.decode(errors="replace"))
            urls = page.css(
                'meta[property="og:video"]::attr(content), '
                'meta[property="og:video:url"]::attr(content), '
                'meta[property="og:video:secure_url"]::attr(content), '
                'a[href*="trailer"][href*=".mp4"]::attr(href)'
            ).getall()
            for url in urls:
                yield Candidate("homepage", urljoin(homepage, url))

    async def save(self, movie, stream, limit):
        movie_id, title = movie
        order = self.settings.trailer_channel_priority.split(",")
        seen = set()
        attempted = False
        async with httpx.AsyncClient(timeout=12, follow_redirects=True, trust_env=False) as client:
            tmdb, homepage, title = await self.tmdb(client, movie_id, title)
            for channel in order:
                if channel == "homepage":
                    candidates = self.official(client, movie_id, homepage)
                elif channel == "youtube_search":
                    if not self.settings.trailer_youtube_search:
                        continue
                    candidates = self.youtube(movie_id, title)
                else:
                    candidates = self.by_channel(tmdb, channel)
                before = self.matches.get(str(movie_id))
                try:
                    async for candidate in candidates:
                        if candidate.url in seen:
                            continue
                        seen.add(candidate.url)
                        attempted = True
                        try:
                            return await self.save_candidate(
                                movie_id, title, candidate, stream, limit
                            )
                        except (TrailerError, httpx.HTTPError, OSError, ValueError, TimeoutError):
                            await self.log.write(
                                "trailer_candidate_failed", tmdb_id=movie_id, channel=channel
                            )
                except (httpx.HTTPError, TrailerError, OSError, ValueError, TimeoutError):
                    await self.log.write("trailer_source_failed", tmdb_id=movie_id, channel=channel)
                else:
                    if channel == "youtube_search" and (
                        not before or before.get("key") or before["until"] <= time.time()
                    ):
                        await self.remember(movie_id, "")
        if attempted:
            raise TrailerError("没有通过下载和播放校验的预告片")
        raise TrailerUnavailable("预告片渠道暂无这部影片的视频")

    @staticmethod
    async def by_channel(candidates, channel):
        for candidate in candidates:
            if candidate.channel == channel:
                yield candidate

    async def youtube(self, movie_id, title):
        previous = self.matches.get(str(movie_id), {})
        if previous.get("until", 0) > time.time():
            key = previous.get("key")
            if key and YT_ID.fullmatch(key):
                yield Candidate("youtube_search", KEYS["youtube"][1].format(key), key)
            else:
                return
        aliases = dict.fromkeys(
            (
                title.get("english_title") or title.get("original_title") or title["title"],
                title.get("original_title"),
            )
        )
        for name in filter(None, aliases):
            queries = [name]
            credits = title.get("credits", [])
            if len(tokens(name).split()) == 1 and credits:
                queries.insert(0, f"{name} {credits[0]}")
            for query in queries:
                for candidate in search_candidates(await self.search(query), title):
                    yield candidate

    async def save_candidate(self, movie_id, movie, candidate, stream, limit):
        await self.log.write(
            "download_started",
            tmdb_id=movie_id,
            channel=candidate.channel,
            proxy_used=bool(self.settings.download_proxy) and candidate.channel != "homepage",
        )
        with tempfile.TemporaryDirectory(prefix="top50-check-") as scratch:
            path = Path(scratch) / "trailer.mp4"
            with path.open("wb") as output:
                if candidate.channel == "homepage":
                    async with (
                        asyncio.timeout(240),
                        httpx.AsyncClient(timeout=15, trust_env=False) as site,
                        public_response(site, candidate.url) as response,
                    ):
                        if response.headers.get("content-type", "").split(";")[0] != "video/mp4":
                            raise TrailerError("官网地址没有返回 MP4")
                        size = 0
                        async for chunk in response.aiter_bytes(256 * 1024):
                            size += len(chunk)
                            if size > limit:
                                raise CacheQuotaError("预告片超过缓存上限")
                            output.write(chunk)
                else:
                    size = await self.download(
                        candidate.url,
                        output,
                        limit,
                        match=movie if candidate.channel == "youtube_search" else None,
                    )
            width, height = await probe(path, searched=candidate.channel == "youtube_search")
            with path.open("rb") as source:
                shutil.copyfileobj(source, stream, 256 * 1024)
        if candidate.channel == "youtube_search":
            await self.remember(movie_id, candidate.key)
        await self.log.write(
            "trailer_validated",
            tmdb_id=movie_id,
            channel=candidate.channel,
            width=width,
            height=height,
            bytes=size,
        )
        return size
