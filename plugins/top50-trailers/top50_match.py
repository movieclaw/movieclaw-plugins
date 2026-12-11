"""Resolve YouTube trailers against host metadata after ranking."""

import asyncio
import hashlib
import json
import math
import re
import time
import unicodedata
from contextlib import suppress
from datetime import date

from top50_cache import atomic_write
from top50_sources import tokens

from movieclaw_sdk.ops import OpsError

ROMAN = dict(
    zip(("ii", "iii", "iv", "v", "vi", "vii", "viii", "ix", "x"), range(2, 11), strict=True)
)
NOISE = re.compile(
    r"\b(?:official|final|exclusive|first look|teaser|trailer|reaction|"
    r"4k|uhd|hd|hindi(?: dubbed)?|tamil|telugu|english(?: subbed)?|"
    r"movie trailer|in theaters.*)\b|官方|正式預告|正式预告|預告片|预告片|预告|預告",
    re.I,
)
STUDIO_WORDS = {"studios", "studio", "films", "film", "pictures", "entertainment", "trailers"}
YEAR = re.compile(r"\b(20[0-3]\d)\b")


def title_key(value):
    words = tokens(value.replace("’", "").replace("'", "").replace("&", " and ")).split()
    result = []
    for word in words:
        if word.isdecimal():
            word = str(int(word))
        word = str(ROMAN.get(word, word))
        if word not in {"part", "chapter", "volume"}:
            result.append(word)
    return "".join(result)


def clean_title(text):
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"#\w+", " ", text)
    text = NOISE.sub(" ", text)
    text = re.sub(r"\(\s*\)|\[\s*\]|\b(?:19\d{2}|20[0-3]\d)(?:\s+movie)?\b", " ", text)
    return " ".join(text.split()).strip("[]()「」《》『』“”\"'‘’ -–—:|")


def title_variants(raw, fallback):
    variants = []
    parts = re.split(r"\s*[|–—]\s*|\s+-\s+", raw)
    for part in [*parts[:2], fallback]:
        if not part.strip():
            continue
        variants.extend(re.findall(r"[《「『“\"]([^》」』”\"]+)[》」』”\"]", part))
        variants.extend(re.findall(r"\(([A-Za-z][A-Za-z\d :&’'!-]{3,})\)", part))
        variants.append(re.sub(r"\([^)]*\)|\[[^]]*\]", " ", part))
    result = {}
    for value in variants:
        value = clean_title(value)
        if 2 <= len(value) <= 100:
            result.setdefault(title_key(value), value)
    return list(result.values())


def parsed_date(value):
    try:
        return date.fromisoformat(value or "")
    except ValueError:
        return None


def subtitle_keys(names):
    return {title_key(name.split(":", 1)[0]) for name in names if ":" in name}


def score_match(info, names, row, detail, release, year):
    metadata = detail.get("metadata", {})
    title = detail.get("title", {})
    if any(
        video.get("key") == info.get("id") for video in detail.get("videos", []) if video.get("key")
    ):
        return 100.0
    aliases = [
        value
        for value in (
            row.get("title"),
            row.get("original_title"),
            title.get("title"),
            title.get("original_title"),
            metadata.get("english_title"),
            metadata.get("chinese_title"),
            *(metadata.get("aliases") or []),
        )
        if value
    ]
    keys = {title_key(name) for name in names}
    alias_keys = {title_key(alias) for alias in aliases}
    exact = bool(keys & alias_keys)
    # Distributors sometimes add a sequel number before an otherwise identical subtitle.
    sequel_names = [
        re.sub(r"\b(?:part\s+)?(?:\d+|[IVX]+)(?=\s*:)", "", name, flags=re.I)
        for name in names
        if ":" in name
    ]
    same_subtitle = any(title_key(name) in alias_keys for name in sequel_names)
    if same_subtitle:
        exact = True
    # Only tolerate a missing subtitle or one side omitting the sequel number.
    subtitle = bool((subtitle_keys(names) & alias_keys) or (subtitle_keys(aliases) & keys))
    if not exact and not subtitle:
        return None
    query_numbers = {part for name in names for part in tokens(name).split() if part.isdecimal()}
    alias_numbers = {part for name in aliases for part in tokens(name).split() if part.isdecimal()}
    if not exact and query_numbers and alias_numbers and not query_numbers & alias_numbers:
        return None
    released = parsed_date(metadata.get("released"))
    uploaded = parsed_date(info.get("upload_day") or info.get("upload_date"))
    movie_year = released.year if released else row.get("release_year")
    if year and movie_year and abs(movie_year - year) > 1:
        return None
    gap = (released - uploaded).days if released and uploaded else None
    if gap is not None and not -365 <= gap <= 1100:
        return None
    if (
        gap is None
        and uploaded
        and movie_year
        and not uploaded.year - 1 <= movie_year <= uploaded.year + 3
    ):
        return None
    channel = set(tokens(info.get("channel") or "").split()) - STUDIO_WORDS
    network = set(tokens(metadata.get("network") or "").split()) - STUDIO_WORDS
    studio = bool(channel & network)
    description = tokens(info.get("description") or "")
    credits = [
        *(metadata.get("directors") or []),
        *(credit["name"] for credit in (metadata.get("cast") or [])[:8] if credit.get("name")),
    ]
    credit = any(f" {tokens(name)} " in f" {description} " for name in credits if len(name) > 2)
    date_score = 0.0
    if release and released:
        date_score = max(0, 4 - abs((release - released).days) / 30)
    elif gap is not None:
        date_score = max(0, 3 - abs(gap - 75) / 180)
    if not exact and not (studio or credit or date_score >= 3.5):
        return None
    # Popularity is a tie-breaker only; the host returns relevance order, not raw popularity.
    relevance = 0.25 / (1 + row["_search_rank"])
    rating = 0.1 * math.log1p(row.get("provider_rating") or 0)
    return (7 if exact else 4) + date_score + 2 * studio + 2 * credit + relevance + rating


class Matcher:
    def __init__(self, ops, files):
        self.ops = ops
        self.files = files
        self.path = files.path("plugin", "youtube-tmdb-v1.json")
        self.cached = {}
        self.searches = {}
        self.details = {}
        self.cache_hits = 0
        self.calls = 0
        self.now = time.time()
        self.request_gate = asyncio.Lock()
        self.backoff_until = 0.0

    async def load(self):
        if await self.files.stat(self.path):
            with (
                await self.files.open(self.path, "rb") as stream,
                suppress(ValueError, TypeError, KeyError),
            ):
                self.cached = {
                    k: v for k, v in json.load(stream).items() if v["expires"] > self.now
                }

    async def save(self):
        await atomic_write(self.files, self.path, json.dumps(self.cached).encode())

    async def lookup(self, store, key, operation, params):
        if key not in store:

            async def request():
                for attempt in range(3):
                    async with self.request_gate:
                        await asyncio.sleep(max(0.12, self.backoff_until - time.monotonic()))
                        self.calls += 1
                    try:
                        return await self.ops.call(operation, params)
                    except OpsError as exc:
                        if attempt == 2 or exc.status not in {429, 502, 503, 504}:
                            raise
                        self.backoff_until = max(self.backoff_until, time.monotonic() + 2**attempt)
                raise AssertionError("exhausted retry loop")

            store[key] = asyncio.create_task(request())
        return await asyncio.shield(store[key])

    async def match(self, info, name, release):
        names = title_variants(info["title"], name)
        channel = info.get("channel") or info.get("uploader") or ""
        cache_key = hashlib.sha256(
            f"{title_key(names[0] if names else name)}\n{tokens(channel)}".encode()
        ).hexdigest()
        hit = self.cached.get(cache_key)
        if hit:
            self.cache_hits += 1
            return hit["movie"], hit["metadata"], hit["reason"]
        try:
            async with asyncio.timeout(40):
                movie, metadata, reason = await self.resolve(info, names, channel, release)
        except (OpsError, TimeoutError):
            return None, {}, "宿主搜索超时或不可用"
        self.cached[cache_key] = {
            "movie": movie,
            "metadata": metadata,
            "reason": reason,
            "expires": self.now + (14 * 86400 if movie else 12 * 3600),
        }
        return movie, metadata, reason

    async def resolve(self, info, names, channel, release):
        text = info.get("description") or ""
        match = YEAR.search(info["title"])
        year = release.year if release else int(match[1]) if match else None
        if not names:
            return None, {}, "未能提取片名"
        credit = re.search(r"(?:starring|主演)\s*[:：]?\s*([^,，\n.!]{3,45})", text, re.I)
        head = names[0]
        variants = [head, *names[1:3]]
        sequel = re.sub(r"\b(?:Part|Chapter)\s+([IVX]+)\b", r"\1", head, flags=re.I)
        variants.append(
            re.sub(
                r"\b(?:II|III|IV|V|VI|VII|VIII|IX|X)\b",
                lambda part: str(ROMAN[part[0].casefold()]),
                sequel,
                flags=re.I,
            )
        )
        variants += [
            f"{head} {credit[1]}" if credit else "",
            f"{head} {channel}" if channel else "",
        ]
        variants += [head.split(":", 1)[0], re.sub(r"\s+\d+$", "", head)]
        hits = {}
        evaluated = set()
        for query in dict.fromkeys(filter(None, variants)):
            search = await self.lookup(
                self.searches,
                query,
                "search.titles",
                {
                    "query": query,
                    "provider": "tmdb",
                    "save_history": False,
                },
            )
            options = []
            for index, row in enumerate(search.get("titles") or []):
                ref = row.get("title_ref") or ""
                candidate_year = row.get("release_year")
                uploaded = parsed_date(info.get("upload_day"))
                if ref in evaluated or not ref.startswith(("tmdb:movie:", "tmdb:tv:")):
                    continue
                if candidate_year and (
                    (year and abs(candidate_year - year) > 1)
                    or (uploaded and not uploaded.year - 1 <= candidate_year <= uploaded.year + 3)
                ):
                    continue
                options.append((index, row, ref))
            for index, row, ref in options[:5]:
                evaluated.add(ref)
                detail = await self.lookup(
                    self.details, ref, "discover.get-title-details", {"title_ref": ref}
                )
                row = {**row, "_search_rank": index}
                score = score_match(info, names, row, detail, release, year)
                if score is not None:
                    hits[ref] = (
                        score,
                        {**row, **(detail.get("title") or {})},
                        detail.get("metadata") or {},
                    )
            ranked = sorted(hits.values(), key=lambda hit: -hit[0])
            if ranked and (
                ranked[0][0] >= 100
                or (ranked[0][0] >= 8 and (len(ranked) == 1 or ranked[0][0] - ranked[1][0] >= 0.9))
            ):
                _, movie, metadata = ranked[0]
                movie.pop("_search_rank", None)
                return movie, metadata, None
        return (
            None,
            {},
            "候选重名或证据不足"
            if hits
            else ("片名、年份或类型未通过校验" if evaluated else "TMDB 未返回符合年份的候选"),
        )
