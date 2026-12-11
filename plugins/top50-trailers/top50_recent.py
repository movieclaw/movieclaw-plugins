"""A ranked feed of recent YouTube movie trailers."""

import asyncio
import hashlib
import json
import math
import re
import time
from datetime import date, datetime, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from top50_cache import atomic_write
from top50_match import Matcher
from top50_sources import YT_ID, TrailerError, tokens

SOURCE = "youtube-recent"
ZONE = ZoneInfo("Asia/Shanghai")
QUERIES = (
    "movie trailer",
    "official trailer movie",
    "movie teaser",
    "film official trailer",
    "animated movie official trailer",
    "independent film trailer",
    "预告片 电影",
    "電影 正式預告",
    "映画 予告編",
    "영화 공식 예고편",
    "película tráiler oficial",
    "filme trailer oficial",
)
MORE_QUERIES = (
    "film bande annonce officielle",
    "фильм официальный трейлер",
    "film offizieller trailer",
    "hindi movie official trailer",
    "new international movie trailer",
    "cinema official teaser",
)
RANK_LIMIT = 50
STUDIOS = {
    "@universalpictures",
    "@warnerbrospictures",
    "@sonypictures",
    "@20thcenturystudios",
    "@paramountpictures",
    "@lionsgatemovies",
    "@a24",
    "@netflix",
    "@marvel",
}
CHANNELS = (
    "@universalpictures",
    "@warnerbrospictures",
    "@sonypictures",
    "@netflix",
    "@paramountpictures",
    "@lionsgatemovies",
    "@a24",
    "@IGNMovieTrailers",
)

REJECT = re.compile(
    r"\b(review|reaction|explained|breakdown|fan made|fanmade|concept|parody|gameplay|"
    r"video game|videogame|ai generated|honest trailers?|trailer mashup|shorts|tv series|episode)\b"
    r"|\bseason \d+\b"
)
MARKER = re.compile(
    r"\b(?:official |final |first look |movie |teaser ){0,3}(?:trailer|teaser|tráiler)\b"
    r"|\bbande[ -]annonce\b|(?:正式|官方|终极|最終)?(?:預告片?|预告片?|予告編|예고편)",
    re.I,
)
RELEASE = re.compile(
    r"(?:in (?:theaters|theatres|cinemas)|releases?|streaming|premieres?)\s+(?:on\s+)?"
    r"((?:January|February|March|April|May|June|July|August|September|October|November|"
    r"December)\s+\d{1,2},?\s+20\d{2})\b",
    re.I,
)


def film_name(title):
    marker = MARKER.search(title)
    if not marker:
        return ""
    prefix = title[: marker.start()].strip(" -–—:|")
    if not prefix:
        prefix = re.split(r"\s*[|–—:]\s*|\s+-\s+", title[marker.end() :].strip(" -–—:|"))[0]
    return re.sub(r"\s*\(?20\d{2}\)?$", "", prefix).strip(" -–—:|")


def release_hint(description):
    match = RELEASE.search(description)
    if match:
        try:
            return datetime.strptime(match[1].replace(",", ""), "%B %d %Y").date().isoformat()
        except ValueError:
            pass
    return None


def upload_day(info):
    if info.get("timestamp") is not None:
        return datetime.fromtimestamp(info["timestamp"], ZONE).date()
    try:
        return datetime.strptime(info.get("upload_date") or "", "%Y%m%d").date()
    except ValueError:
        return None


def eligible(info, allow, deny, *, full):
    title = info.get("title") or ""
    duration = info.get("duration")
    channel = {
        str(info.get(key) or "").casefold().strip()
        for key in ("channel", "channel_id", "uploader", "uploader_id")
    } - {""}
    if channel & deny:
        return False
    if not film_name(title) or REJECT.search(tokens(title)):
        return False
    if "/shorts/" in str(info.get("webpage_url") or info.get("url") or ""):
        return False
    if duration is not None and not 20 <= duration <= 240:
        return False
    if not full:
        return True
    formats = info.get("formats") or []
    return (
        duration is not None
        and (not allow or bool(channel & allow))
        and not {"gaming"} & {category.casefold() for category in info.get("categories") or []}
        and "store.steampowered.com/app/" not in (info.get("description") or "").casefold()
        and any((item.get("width") or 0) >= (item.get("height") or 0) >= 480 for item in formats)
    )


async def score_candidates(rows, files, today):
    path = files.path("plugin", "youtube-views.json")
    history = {}
    if await files.stat(path):
        with await files.open(path, "rb") as stream:
            try:
                history = json.load(stream)
            except ValueError:
                history = {}
    cutoff = (today - timedelta(days=14)).isoformat()
    base_day = (today - timedelta(days=7)).isoformat()
    history = {
        key: {day: views for day, views in snapshots.items() if day >= cutoff}
        for key, snapshots in history.items()
    }
    for row in rows:
        snapshots = history.setdefault(row["id"], {})
        baseline = max((day for day in snapshots if day <= base_day), default=None)
        views = row.get("view_count") or 0
        gain = 0
        if baseline:
            days = (today - date.fromisoformat(baseline)).days
            gain = max(0, views - snapshots[baseline]) * 7 / days
        snapshots[today.isoformat()] = views
        studio = str(row.get("uploader_id") or "").casefold() in STUDIOS
        row["score"] = (
            math.log10(1 + views)
            + 1.25 * math.log10(1 + gain)
            + (1.5 if studio else 0.75 if row.get("channel_is_verified") else 0)
            + (0.5 if re.search(r"\bofficial trailer\b", row["title"], re.I) else 0)
            + 0.35 * math.log10(1 + (row.get("comment_count") or 0))
        )
    await atomic_write(
        files, path, json.dumps({key: value for key, value in history.items() if value}).encode()
    )


async def fetch_recent(search, inspect, ops, files, allow, deny, *, today=None):
    today = today or datetime.now(ZONE).date()
    first_day = today - timedelta(days=29)
    source_slots = asyncio.Semaphore(6)
    slots = asyncio.Semaphore(12)
    candidates = {}
    cleaned = []
    raw_count = failed_searches = successful_searches = 0
    inspected_count = inspection_failures = 0

    async def source(url, limit):
        async with source_slots:
            return await search(url, limit)

    async def discover(queries, channels=(), *, query_limit=68):
        nonlocal raw_count, failed_searches, successful_searches
        entries = [
            (
                "https://www.youtube.com/results?"
                + urlencode(
                    {
                        "search_query": query,
                        "sp": "EgQIBBAB",
                    }
                ),
                query_limit,
            )
            for query in queries
        ] + [(f"https://www.youtube.com/{channel}/videos", 22) for channel in channels]
        results = await asyncio.gather(
            *(source(url, limit) for url, limit in entries), return_exceptions=True
        )
        new = {}
        for result in results:
            if not isinstance(result, list):
                failed_searches += 1
                continue
            successful_searches += 1
            for row in result:
                if YT_ID.fullmatch(str(row.get("id") or "")):
                    raw_count += 1
                    if row["id"] not in candidates:
                        new[row["id"]] = row
        candidates.update(new)
        inspected = await asyncio.gather(
            *(clean(row) for row in new.values() if eligible(row, allow, deny, full=False))
        )
        cleaned.extend(row for row in inspected if row is not None)

    async def clean(row):
        nonlocal inspected_count, inspection_failures
        inspected_count += 1
        async with slots:
            try:
                info = await inspect(row["id"])
            except (TrailerError, TimeoutError):
                inspection_failures += 1
                return None
        day = upload_day(info)
        if (
            day is None
            or not first_day <= day <= today
            or not eligible(info, allow, deny, full=True)
        ):
            return None
        info.update(id=row["id"], upload_day=day.isoformat())
        return info

    async def ranked():
        await score_candidates(cleaned, files, today)
        films = {}
        for row in sorted(
            cleaned, key=lambda row: (-row["score"], -(row.get("view_count") or 0), row["id"])
        ):
            films.setdefault(tokens(film_name(row["title"])), row)
        return films

    compute_started = time.monotonic()
    search_started = time.monotonic()
    await discover(QUERIES, CHANNELS)
    films = await ranked()
    search_seconds = time.monotonic() - search_started
    match_started = time.monotonic()
    titles, match_stats = await enrich_ranked(list(films.values()), ops, files)
    match_seconds = time.monotonic() - match_started
    extra = len(titles) < RANK_LIMIT or raw_count < 600
    if extra:
        search_started = time.monotonic()
        await discover(MORE_QUERIES, query_limit=64)
        films = await ranked()
        search_seconds += time.monotonic() - search_started
        match_started = time.monotonic()
        titles, next_stats = await enrich_ranked(list(films.values()), ops, files)
        match_seconds += time.monotonic() - match_started
        next_stats["metadata_calls"] += match_stats["metadata_calls"]
        match_stats = next_stats
    if not successful_searches:
        raise TrailerError("YouTube 搜索暂不可用")
    if inspected_count and inspected_count == inspection_failures:
        raise TrailerError("YouTube 暂未返回可用的预告片资料")
    return titles, {
        "raw_candidates": raw_count,
        "candidates": len(candidates),
        "cleaned": len(films),
        "failed_searches": failed_searches,
        "inspection_failures": inspection_failures,
        "extended": extra,
        "search_ms": round(search_seconds * 1000, 1),
        "match_ms": round(match_seconds * 1000, 1),
        "compute_ms": round((time.monotonic() - compute_started) * 1000, 1),
        **match_stats,
    }


async def enrich_ranked(rows, ops, files):
    matcher = Matcher(ops, files)
    await matcher.load()

    async def enrich(info):
        name = film_name(info["title"])
        release = release_hint(info["title"] + "\n" + (info.get("description") or ""))
        movie, metadata, _ = await matcher.match(
            info, name, date.fromisoformat(release) if release else None
        )
        if not movie:
            return None
        key = info["id"]
        cache_id = (1 << 52) | (int.from_bytes(hashlib.sha256(key.encode()).digest()[:7]) >> 4)
        return cache_id, {
            "cache_id": str(cache_id),
            "source": SOURCE,
            "youtube_id": key,
            "title": metadata.get("chinese_title") or movie["title"],
            "external_id": str(movie["external_id"]),
            "title_ref": movie["title_ref"],
            "original_title": name,
            "poster_url": movie.get("poster_url") or f"https://i.ytimg.com/vi/{key}/hqdefault.jpg",
            "backdrop_url": movie.get("backdrop_url")
            or f"https://i.ytimg.com/vi/{key}/hqdefault.jpg",
            "genres": movie.get("genres") or [],
            "overview": movie.get("overview") or "",
            "release_year": movie.get("release_year"),
            "release_date": metadata.get("released") or release,
            "country": metadata.get("country"),
            "view_count": info.get("view_count") or 0,
            "channel": info.get("channel") or info.get("uploader"),
            "upload_date": info["upload_day"],
            "score": round(info["score"], 4),
        }

    titles, seen = {}, set()
    matched = evaluated = 0
    # Four at a time, preserve YouTube score order even if requests finish out of order.
    for offset in range(0, len(rows), 4):
        batch = await asyncio.gather(*(enrich(row) for row in rows[offset : offset + 4]))
        evaluated += len(batch)
        for result in filter(None, batch):
            cache_id, row = result
            matched += 1
            ref = row["title_ref"]
            if ref not in seen and len(titles) < RANK_LIMIT:
                seen.add(ref)
                titles[cache_id] = row
        if len(titles) >= RANK_LIMIT:
            break
    await matcher.save()
    return titles, {
        "matched": matched,
        "evaluated": evaluated,
        "metadata_calls": matcher.calls,
        "metadata_cache_hits": matcher.cache_hits,
    }
