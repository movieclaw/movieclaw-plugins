"""A bounded pool keeps the current ranking warm."""

import asyncio
import json
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from top50_cache import CacheQuotaError, OutsideRankingError, atomic_write

ZONE = ZoneInfo("Asia/Shanghai")
FAILURE_COOLDOWN = 24 * 60 * 60


class TrailerUnavailable(Exception):
    pass


class Precache:
    def __init__(self, cache, settings, log):
        self.cache = cache
        self.log = log
        self.interval = settings.precache_interval_minutes * 60 if settings.precache_enabled else 0
        self.concurrency = settings.precache_concurrency
        self.night_only = settings.cache_window == "夜间"
        self.path = f"{cache.root}/precache-retries.json"
        self.wake = asyncio.Event()
        self.retries = {}
        self.retry_lock = asyncio.Lock()
        self.active = set()
        self.progress = {"phase": "ready" if self.interval else "disabled", "position": 0}

    async def load(self):
        if not await self.cache.files.stat(self.path):
            return
        with await self.cache.files.open(self.path, "rb") as stream:
            try:
                self.retries = json.load(stream)
            except ValueError:
                self.retries = {}

    async def save_retries(self):
        async with self.retry_lock:
            await atomic_write(self.cache.files, self.path, json.dumps(self.retries).encode())

    def status(self):
        listed = self.cache.ranking_ids
        return {
            **self.progress,
            "total": len(listed),
            "active": len(self.active),
            "concurrency": self.concurrency,
            "cached_ids": [movie_id for movie_id in self.cache.entries if movie_id in listed],
            "bytes": sum(self.cache.entries.values()),
            "limit_bytes": self.cache.limit,
        }

    def night_delay(self):
        if not self.night_only:
            return 0
        now = datetime.now(ZONE)
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        return (midnight + timedelta(days=1) - now).total_seconds() if now.hour >= 6 else 0

    async def run(self, refresh, find_key):
        if self.interval >= 600:
            await asyncio.sleep(3)
        while True:
            started = time.monotonic()
            self.wake.clear()
            delay = self.night_delay()
            if delay:
                self.progress["phase"] = "waiting"
            else:
                try:
                    await self.round(await refresh(), find_key)
                except Exception as exc:
                    self.progress.update(phase="error", position=0)
                    await self.log.write(
                        "precache_round_failed", level="WARNING", error=type(exc).__name__
                    )
                delay = max(1, self.interval - (time.monotonic() - started))
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=delay)
            except TimeoutError:
                continue

    async def round(self, titles, find_key):
        started = time.monotonic()
        snapshot = self.cache.fingerprint
        progress = {
            "phase": "checking",
            "position": 0,
            "with_trailer": 0,
            "downloaded": 0,
            "downloaded_bytes": 0,
            "peak_active": 0,
            "failed": 0,
            "skipped": 0,
            "unavailable": 0,
            "last_download_seconds": None,
        }
        self.progress = progress
        ids = {str(movie_id) for movie_id in titles}
        self.retries = {key: value for key, value in self.retries.items() if key in ids}
        await self.save_retries()
        await self.log.write("precache_round_started", total=len(titles), fingerprint=snapshot)

        download_seconds = 0.0
        outcome = "complete"
        iterator = iter(enumerate(titles.items(), 1))

        async def worker():
            nonlocal download_seconds, outcome
            for position, (movie_id, title) in iterator:
                if self.cache.fingerprint != snapshot:
                    outcome = "ready"
                    return
                if self.night_delay():
                    outcome = "waiting"
                    return
                if outcome != "complete":
                    return
                progress["position"] = position
                key = str(movie_id)
                if movie_id in self.cache.entries:
                    progress["with_trailer"] += 1
                    if self.retries.pop(key, None) is not None:
                        await self.save_retries()
                    continue
                retry = self.retries.get(key, {})
                if retry.get("until", 0) > time.time():
                    progress["skipped"] += 1
                    await self.log.write(
                        "precache_skipped",
                        tmdb_id=movie_id,
                        reason="failure_cooldown",
                        consecutive=retry["failures"],
                    )
                    continue

                entry_started = time.monotonic()

                async def locate(movie_id=movie_id, title=title):
                    video_key = await find_key(movie_id, title)
                    self.active.add(movie_id)
                    progress.update(
                        phase="downloading",
                        peak_active=max(progress["peak_active"], len(self.active)),
                    )
                    return video_key

                try:
                    size = await self.cache.prepare(movie_id, locate, background=True)
                    progress["with_trailer"] += 1
                    if size:
                        elapsed = time.monotonic() - entry_started
                        download_seconds += elapsed
                        progress["downloaded"] += 1
                        progress["downloaded_bytes"] += size
                        progress["last_download_seconds"] = round(elapsed, 3)
                except TrailerUnavailable:
                    progress["unavailable"] += 1
                except CacheQuotaError:
                    progress["with_trailer"] += movie_id in self.active
                    if outcome == "complete":
                        outcome = "quota"
                        await self.log.write("precache_quota_reached", tmdb_id=movie_id)
                    return
                except OutsideRankingError:
                    outcome = "ready"
                    return
                except Exception as exc:
                    progress["with_trailer"] += movie_id in self.active
                    progress["failed"] += 1
                    count = retry.get("failures", 0) + 1
                    until = time.time() + FAILURE_COOLDOWN if count >= 3 else 0
                    self.retries[key] = {"failures": count, "until": until}
                    await self.save_retries()
                    await self.log.write(
                        "precache_item_failed",
                        level="WARNING",
                        tmdb_id=movie_id,
                        error=type(exc).__name__,
                        consecutive=count,
                        retry_after=until,
                    )
                    continue
                finally:
                    self.active.discard(movie_id)
                    if not self.active:
                        progress["phase"] = "checking"
                if self.retries.pop(key, None) is not None:
                    await self.save_retries()

        async with asyncio.TaskGroup() as group:
            for _ in range(min(self.concurrency, len(titles))):
                group.create_task(worker())
        if progress["downloaded"]:
            progress["average_download_seconds"] = round(
                download_seconds / progress["downloaded"], 3
            )

        progress.update(
            phase=outcome, position=0, elapsed_seconds=round(time.monotonic() - started, 3)
        )
        stats = self.status()
        cached = len(stats.pop("cached_ids"))
        await self.log.write("precache_round_finished", cached=cached, **stats)
