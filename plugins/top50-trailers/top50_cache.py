"""持久 LRU 与结构化日志，所有文件访问通过宿主授权的描述符。"""

import asyncio
import hashlib
import json
import re
import time
from collections import deque
from datetime import UTC, datetime
from weakref import WeakValueDictionary

LOG_LEVELS = {"INFO": 20, "WARNING": 30, "ERROR": 40}
CACHE_SUFFIX = ".1080p-v3.mp4"


async def atomic_write(files, path, data):
    pending = f"{path}.tmp"
    with await files.open(pending, "wb") as stream:
        stream.write(data)
    await files.rename(pending, path)


class RingLog:
    def __init__(self, files, settings, logger):
        self.files = files
        self.path = files.path("plugin", "logs", "ring.jsonl")
        self.logger = logger
        self.level = LOG_LEVELS[settings.log_level]
        self.lines = deque(maxlen=settings.log_max_entries)
        self.lock = asyncio.Lock()

    async def load(self):
        await self.files.makedirs(self.files.path("plugin", "logs"))
        if await self.files.stat(self.path):
            total = 0
            with await self.files.open(self.path, "rb") as existing:
                for line in existing:
                    if line.endswith(b"\n"):
                        total += 1
                        self.lines.append(line)
            if total > len(self.lines):
                await atomic_write(self.files, self.path, b"".join(self.lines))

    async def write(self, event, *, level="INFO", **fields):
        severity = LOG_LEVELS[level]
        if severity < self.level:
            return
        record = dict(ts=datetime.now(UTC).isoformat(), level=level, event=event, **fields)
        line = json.dumps(record, ensure_ascii=False).encode() + b"\n"
        async with self.lock:
            full = len(self.lines) == self.lines.maxlen
            self.lines.append(line)
            try:
                if full:
                    await atomic_write(self.files, self.path, b"".join(self.lines))
                else:
                    with await self.files.open(self.path, "ab") as stream:
                        stream.write(line)
            except (OSError, RuntimeError):
                self.logger.warning("Top50 无法写入环形日志")
        self.logger.log(severity, "%s", line.decode().rstrip())


class CacheQuotaError(Exception):
    pass


class OutsideRankingError(Exception):
    pass


class TrailerCache:
    def __init__(self, files, limit, log, download, concurrency=4):
        self.files = files
        self.root = files.path("plugin", "trailers")
        self.index = f"{self.root}/lru.json"
        self.limit = limit
        self.log = log
        self.download = download
        self.lock = asyncio.Lock()
        self.transfers = asyncio.Semaphore(concurrency)
        self.movie_locks = WeakValueDictionary()
        self.generation = 0
        self.entries = {}
        self.last_watched = {}
        self.ranking_ids = set()
        self.fingerprint = None

    def path(self, movie_id):
        return f"{self.root}/{movie_id}{CACHE_SUFFIX}"

    async def load(self):
        await self.files.makedirs(self.root)
        names = await self.files.listdir(self.root)
        found = {}
        candidate_ids = []
        for name in names:
            if re.fullmatch(r"(?:download|[1-9][0-9]*\.download)\.part", name):
                await self.files.remove(f"{self.root}/{name}")
                continue
            stale = re.fullmatch(r"([1-9][0-9]*)(?:\.1080p-v2)?\.mp4", name)
            if stale:
                legacy = f"{self.root}/{name}"
                stat = await self.files.stat(legacy)
                if stat and not stat["is_dir"]:
                    await self.files.remove(legacy)
                    await self.log.write(
                        "cache_eviction",
                        tmdb_id=int(stale[1]),
                        bytes=stat["size"],
                        reason="cache_version",
                    )
            stem = name.removesuffix(CACHE_SUFFIX)
            if stem != name and re.fullmatch(r"[1-9][0-9]*", stem):
                candidate_ids.append(int(stem))
        if candidate_ids:
            stats = await asyncio.gather(
                *(self.files.stat(self.path(movie_id)) for movie_id in candidate_ids)
            )
            for movie_id, stat in zip(candidate_ids, stats, strict=True):
                if stat and not stat["is_dir"]:
                    found[movie_id] = stat
        order = sorted(found, key=lambda movie_id: found[movie_id]["mtime"])
        if "lru.json" in names:
            with await self.files.open(self.index, "rb") as stream:
                try:
                    saved = json.load(stream)
                except ValueError:
                    saved = []
            if isinstance(saved, dict):
                self.ranking_ids = set(saved.get("ranking_ids", []))
                self.fingerprint = saved.get("fingerprint")
                self.last_watched = {
                    movie_id: float(saved.get("last_watched", {}).get(str(movie_id), 0))
                    for movie_id in found
                }
                saved = saved.get("order", [])
            if isinstance(saved, list):
                known = dict.fromkeys(movie_id for movie_id in saved if type(movie_id) is int)
                order = [movie_id for movie_id in known if movie_id in found] + [
                    movie_id for movie_id in order if movie_id not in known
                ]
        self.entries = {movie_id: found[movie_id]["size"] for movie_id in order}
        await self.trim()
        await self.save_order()

    async def save_order(self):
        state = {
            "order": list(self.entries),
            "ranking_ids": sorted(self.ranking_ids),
            "fingerprint": self.fingerprint,
            "last_watched": self.last_watched,
        }
        await atomic_write(self.files, self.index, json.dumps(state).encode())

    async def evict(self, movie_id, reason):
        await self.files.remove(self.path(movie_id))
        size = self.entries.pop(movie_id)
        self.last_watched.pop(movie_id, None)
        await self.log.write("cache_eviction", tmdb_id=movie_id, bytes=size, reason=reason)
        return size

    async def sync_ranking(self, ids):
        ordered = sorted(ids)
        fingerprint = hashlib.sha256(json.dumps([CACHE_SUFFIX, ordered]).encode()).hexdigest()
        async with self.lock:
            if self.fingerprint == fingerprint:
                return
            self.ranking_ids = set(ordered)
            removed = [movie_id for movie_id in self.entries if movie_id not in self.ranking_ids]
            for movie_id in removed:
                await self.evict(movie_id, "ranking_changed")
            self.fingerprint = fingerprint
            await self.save_order()
            await self.log.write(
                "cache_ranking_changed",
                fingerprint=fingerprint,
                total=len(ordered),
                removed=len(removed),
            )

    async def trim(self, incoming=0):
        total = sum(self.entries.values())
        while total + incoming > self.limit:
            movie_id = min(
                self.entries,
                key=lambda key: (key in self.ranking_ids, self.last_watched.get(key, 0)),
            )
            total -= await self.evict(movie_id, "quota")

    async def watched(self, movie_id):
        now = time.time()
        async with self.lock:
            if movie_id in self.entries:
                prev = self.last_watched.get(movie_id, 0.0)
                self.last_watched[movie_id] = now
                if now - prev >= 60.0:
                    await self.save_order()

    async def prepare(self, movie_id, find_key, *, background=False):
        if movie_id in self.entries:
            if not background:
                await self.log.write("cache_hit", tmdb_id=movie_id)
            return False

        movie_lock = self.movie_locks.setdefault(movie_id, asyncio.Lock())
        pending = f"{self.root}/{movie_id}.download.part"
        async with movie_lock, self.transfers:
            async with self.lock:
                if movie_id in self.entries:
                    return False
                if movie_id not in self.ranking_ids:
                    raise OutsideRankingError
                generation = self.generation
                limit = self.limit - sum(self.entries.values()) if background else self.limit
                if limit <= 0:
                    raise CacheQuotaError("预告片缓存已达上限")
            await self.log.write("cache_miss", tmdb_id=movie_id)
            key = await find_key()
            try:
                with await self.files.open(pending, "wb") as stream:
                    size = await self.download(key, stream, limit)
                async with self.lock:
                    if generation != self.generation or movie_id not in self.ranking_ids:
                        raise OutsideRankingError
                    if background and sum(self.entries.values()) + size > self.limit:
                        raise CacheQuotaError("预告片缓存已达上限")
                    await self.trim(incoming=size)
                    await self.files.rename(pending, self.path(movie_id))
                    self.entries[movie_id] = size
                    await self.save_order()
                    await self.log.write("cache_saved", tmdb_id=movie_id, bytes=size)
                return size
            finally:
                if await self.files.stat(pending):
                    await self.files.remove(pending)

    async def clear(self):
        async with self.lock:
            self.generation += 1
            count = len(self.entries)
            size = sum(self.entries.values())
            for movie_id in list(self.entries):
                await self.files.remove(self.path(movie_id))
                del self.entries[movie_id]
            self.last_watched.clear()
            await self.save_order()
            await self.log.write("cache_cleared", count=count, bytes=size)
            return {"count": count, "bytes": size}
