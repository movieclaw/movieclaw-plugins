"""播放事件持久化与 Trakt 投递；每个成员独立加密凭据、队列和互斥锁。"""

import asyncio
import copy
import hashlib
import json
import time
import uuid
from collections import defaultdict

from movieclaw_sdk.ops import OpsError

from .activity import ActivityLog, describe
from .client import TraktError
from .policy import (
    history_body,
    identity,
    iso_time,
    matches,
    progress,
    session_key,
    timestamp,
    trakt_minute,
)
from .recovery import LocalStateError, Recovery

# MovieClaw closes a silent player after five minutes; look at its catalog just after that.
REWATCH_SETTLE = 360
REWATCH_RETRY = 1800
REWATCH_WINDOW = 10800
MAX_UNIT = 2**31 - 1


class DeliveryEvicted(Exception):
    """Capacity trimming removed the job before its request was sent."""


class Engine(ActivityLog, Recovery):
    def __init__(
        self,
        store,
        client,
        health,
        logger,
        *,
        enabled=True,
        clock=time.time,
        resolver=None,
        catalog=None,
    ):
        self.store, self.client, self.health, self.log = store, client, health, logger
        self.enabled, self.clock = enabled, clock
        self.resolver, self.catalog = resolver, catalog
        self.locks = defaultdict(asyncio.Lock)
        self.rotated = {}
        self.wake = asyncio.Event()
        self.bootstrap = asyncio.Lock()
        self.delivery_failures = {}
        self.watching_migration_due = None

    @staticmethod
    def scope(member):
        return f"member:{member}"

    async def get(self, member, key, default=None):
        return await self.store.get(key, scope=self.scope(member), default=default)

    async def set(self, member, key, value, secret=False):
        await self.store.set(key, value, scope=self.scope(member), secret=secret)
        if key == "account":
            await self.store.set("linked", True, scope=self.scope(member))

    @staticmethod
    def unwatch_keys(item, media_id=None, prefix="unwatch"):
        unit = item.get("episode")
        kind = "movie" if "movie" in item else "show"
        identities = [(kind, k, v, unit) for k, v in item[kind]["ids"].items()]
        if media_id is not None:
            identities.append(("local", media_id, unit))
        return [
            prefix + "_" + hashlib.sha256(json.dumps(v, sort_keys=True).encode()).hexdigest()
            for v in identities
        ]

    async def superseded_by_unwatch(self, member, generation, item, occurred_at, media_id=None):
        for key in self.unwatch_keys(item, media_id):
            mark = await self.get(member, key)
            if (
                mark
                and mark["generation"] == generation
                and timestamp(occurred_at) <= timestamp(mark["at"])
            ):
                return True
        return False

    async def remember_unwatch(self, member, generation, item, media_id, occurred_at):
        """Called with the member lock, before removal; durable barriers also cover late delivery."""
        keys = set(self.unwatch_keys(item, media_id))
        for key in keys:
            old = await self.get(member, key)
            if (
                not old
                or old["generation"] != generation
                or timestamp(old["at"]) < timestamp(occurred_at)
            ):
                await self.set(member, key, {"generation": generation, "at": occurred_at})
        ledger = await self.ledger(member)
        for name in ("queue", "failed"):
            kept = []
            for job in ledger.get(name, []):
                job_keys = set(
                    self.unwatch_keys(job["item"], job.get("source", {}).get("media_id"))
                )
                if (
                    job["generation"] == generation
                    and keys & job_keys
                    and timestamp(job["occurred_at"]) <= timestamp(occurred_at)
                ):
                    await self.complete_activity(member, job, "manual_unwatched")
                else:
                    kept.append(job)
            ledger[name] = kept
        if not ledger["queue"] and not ledger["failed"]:
            ledger["last_error"] = None
            await self.health.ok(f"member-{member}")
        await self.save_ledger(member, ledger)

    async def remember_watch(self, member, generation, item, media_id, occurred_at):
        for key in self.unwatch_keys(item, media_id, prefix="watch"):
            old = await self.get(member, key)
            if (
                not old
                or old["generation"] != generation
                or timestamp(old["at"]) < timestamp(occurred_at)
            ):
                await self.set(member, key, {"generation": generation, "at": occurred_at})

    @staticmethod
    def source_key(generation, source_id):
        return (
            "watch_source_"
            + hashlib.sha256(json.dumps([generation, source_id]).encode()).hexdigest()
        )

    @staticmethod
    def source_ids(values):
        values = [values] if isinstance(values, str) else values or []
        return tuple(dict.fromkeys(v for v in values if isinstance(v, str) and 0 < len(v) <= 200))

    @staticmethod
    def scrobble_key(account_identity, remote_id):
        return (
            "outbound_scrobble_"
            + hashlib.sha256(json.dumps([account_identity, remote_id]).encode()).hexdigest()
        )

    async def outbound_scrobble(self, member, account, remote_id, item):
        # A scrobble history ID represents one particular viewing, independent of minute
        # boundaries or other rewatches of the same movie or episode.
        identities = {account["generation"], account.get("user_uuid")} - {None}
        for account_identity in identities:
            delivered = await self.get(member, self.scrobble_key(account_identity, remote_id))
            if delivered and matches(item, delivered):
                return True
        return False

    def explicit_history_keys(self, account, item, watched_at):
        owners = dict.fromkeys([account.get("user_uuid"), account["generation"]])
        minute = trakt_minute(watched_at)
        return [
            key
            for owner in owners
            if owner
            for key in self.unwatch_keys(
                item, prefix="explicit_" + self.scrobble_key(owner, minute)
            )
        ]

    async def save_explicit_receipt(self, member, account, item, watched_at, receipt):
        for key in self.explicit_history_keys(account, item, watched_at):
            await self.set(member, key, receipt)

    async def remember_explicit_history(self, member, account, item, watched_at, result):
        kind = "movies" if "movie" in item else "episodes"
        added = result.get("added")
        if not isinstance(added, dict) or type(added.get(kind)) is not int or added[kind] != 1:
            return 0
        # Trakt acknowledges adding one record without returning its history ID.
        # Resolve as soon as possible, before a later delete or backdated watch can
        # change which records occupy this minute.
        receipt = {"item": item}
        await self.save_explicit_receipt(member, account, item, watched_at, receipt)
        try:
            found, remote_id = await self.find_delivered_history(
                member, account, {"item": item, "occurred_at": watched_at}, proof_action="watch"
            )
        except TraktError as exc:
            # A successful write stays complete even if the receipt read is throttled.
            if exc.status != 429:
                return 0
            retry_at = self.clock() + exc.retry_after
            await self.set(
                member,
                "history_receipt_backoff",
                {"generation": account["generation"], "retry_at": retry_at},
            )
            return retry_at
        if found:
            await self.finish_explicit_receipt(member, account, watched_at, receipt, remote_id)
        return 0

    async def finish_explicit_receipt(self, member, account, watched_at, receipt, remote_id):
        item = receipt["item"]
        if remote_id is not None:
            await self.remember_outbound_history(member, account, remote_id, item)
        # Freeze ambiguity too. Deleting one of several records cannot establish ownership.
        await self.save_explicit_receipt(
            member, account, item, watched_at, {"item": item, "remote_id": remote_id}
        )

    async def history_echo(self, member, account, remote_id, item, watched_at, action):
        if await self.outbound_scrobble(member, account, remote_id, item):
            return True
        if action == "checkin":
            return False
        if action not in {"watch", "scrobble"}:
            return None
        return await self.resolve_explicit_history(
            member, account, remote_id, item, watched_at, action
        )

    async def resolve_explicit_history(self, member, account, remote_id, item, watched_at, action):
        for key in self.explicit_history_keys(account, item, watched_at):
            receipt = await self.get(member, key)
            if not receipt or not matches(item, receipt["item"]):
                continue
            if "remote_id" in receipt:
                return receipt["remote_id"] == remote_id
            if action != "watch":
                return False
            found, confirmed_id = await self.find_delivered_history(
                member,
                account,
                {"item": receipt["item"], "occurred_at": watched_at},
                proof_action="watch",
            )
            if not found or confirmed_id not in (None, remote_id):
                # The history view can lag the import scan or change between reads.
                raise TraktError(502)
            await self.finish_explicit_receipt(member, account, watched_at, receipt, confirmed_id)
            return confirmed_id == remote_id
        return None

    async def remember_outbound_history(self, member, account, remote_id, item):
        owner = account.get("user_uuid") or account["generation"]
        await self.set(member, self.scrobble_key(owner, remote_id), item)

    async def preserve_unconfirmed_history(self, member, account, job):
        # A match after a lost write response avoids a repeat POST but does not
        # establish ownership. Preserve those remote views even at the local minute.
        item = job["item"]
        minute = trakt_minute(job.get("history_at", job["occurred_at"]))
        explicit = job.get("history_dispatch")
        native = job.get("scrobble_window")
        if explicit == {"item": item, "minute": minute}:
            start = end = minute
        elif native and native["item"] == item:
            start, end = trakt_minute(native["start"]), trakt_minute(native["end"])
        else:
            return
        for candidate in range(start, end + 1, 60):
            for key in self.explicit_history_keys(account, item, iso_time(candidate)):
                if not await self.get(member, key):
                    await self.set(member, key, {"item": item, "remote_id": None})

    async def source_delivery(self, member, generation, item, source_ids, *, details=False):
        selected = None
        for source_id in self.source_ids(source_ids):
            delivered = await self.get(member, self.source_key(generation, source_id))
            if not delivered:
                continue
            previous = delivered["item"]
            if ("movie" in previous) != ("movie" in item) or not matches(previous, item):
                continue
            old_ids = previous.get("movie", previous.get("show"))["ids"]
            new_ids = item.get("movie", item.get("show"))["ids"]
            if any(old_ids[k] != new_ids[k] for k in old_ids.keys() & new_ids.keys()):
                continue
            priority = {"export_pending": 1, "minute_merged": 2, "sent": 3}
            if not selected or priority[delivered["state"]] > priority[selected["state"]]:
                selected = delivered
        if details:
            return selected
        return selected["state"] if selected else False

    async def remember_source_delivery(
        self, member, generation, item, source_ids, state="sent", *, export=None
    ):
        for source_id in self.source_ids(source_ids):
            key = self.source_key(generation, source_id)
            previous = await self.get(member, key)
            same = previous and previous["item"] == item
            value = {"item": item, "state": state}
            if export:
                value["export"] = export
            elif same and previous.get("export"):
                value["export"] = previous["export"]
            if previous == value or (
                previous
                and previous["item"] == item
                and previous["state"] == "sent"
                and state != "sent"
            ):
                continue
            await self.set(
                member,
                key,
                value,
            )

    async def source_pending(self, member, generation, source_ids, *, finished_only=False):
        source_ids = set(self.source_ids(source_ids))
        if not source_ids:
            return False
        ledger = await self.ledger(member)
        return any(
            j["generation"] == generation
            and (self.finished(j) or not finished_only)
            and source_ids.intersection(j.get("source", {}).get("watch_ids", []))
            for j in [*ledger["queue"], *ledger.get("failed", [])]
        )

    async def has_newer_watch(self, member, generation, item, media_id, occurred_at):
        for key in self.unwatch_keys(item, media_id, prefix="watch"):
            mark = await self.get(member, key)
            if (
                mark
                and mark["generation"] == generation
                and timestamp(mark["at"]) > timestamp(occurred_at)
            ):
                return True
        return False

    async def waiting_unwatch(self, member, job):
        if not (await self.get(member, "profile", {})).get("manual_unwatched"):
            return False
        keys = set(self.unwatch_keys(job["item"], job.get("source", {}).get("media_id")))
        for task in (await self.store.scopes("task", entity="transfer")).values():
            if (
                task["member_id"] != member
                or task["generation"] != job["generation"]
                or task["state"] not in {"running", "paused"}
                or task.get("path") != "/sync/history/remove"
            ):
                continue
            for page in range(task["plan_pages"]):
                for row in await self.store.get(
                    f"plan_{page}", scope=f"transfer:{task['id']}", default=[]
                ):
                    target = identity({"media": row["media"], "unit": row})
                    if (
                        row["state"] == "pending"
                        and target
                        and keys & set(self.unwatch_keys(target, row["media"]["id"]))
                        and timestamp(row["watched_at"]) <= timestamp(job["occurred_at"])
                    ):
                        return True
        return False

    async def ledger(self, member):
        return await self.get(member, "ledger", {"queue": [], "seen": [], "sessions": {}})

    @staticmethod
    def finished(job):
        return job["path"] == "/sync/history" or (
            job["path"] == "/scrobble/stop" and job["body"].get("progress", 0) > 80
        )

    @staticmethod
    def drop_warning(ledger):
        count = max(0, ledger.get("dropped", 0) - ledger.get("acknowledged_dropped", 0))
        return f"队列容量不足，已有 {count} 条记录未同步；请检查 Trakt 连接" if count else None

    async def save_ledger(self, member, ledger):
        # 宿主的可靠消费者跨成员共享。容量不足必须显式降级，不能靠抛错阻塞所有成员。
        queue = ledger["queue"]
        ledger.pop("watching", None)  # Older releases set this before Trakt acknowledged a start.
        queue[:] = [
            j
            for j in queue
            if self.finished(j) or self.clock() - timestamp(j["occurred_at"]) <= 300
        ]
        queued = {job["id"] for job in queue}
        for playback in ledger["sessions"].values():
            if playback.get("inferred_start") not in queued:
                playback.pop("inferred_start", None)
        ledger["seen"] = ledger["seen"][-256:]
        ledger["sessions"] = dict(list(ledger["sessions"].items())[-16:])
        if ledger.get("last_error"):
            ledger["last_error"] = ledger["last_error"][:512]

        def oversized():
            return len(json.dumps(ledger, ensure_ascii=False).encode()) > 60000

        while len(queue) > 64 or oversized():
            if queue:
                at = next(
                    (i for i, j in enumerate(queue) if j["path"] == "/scrobble/start"),
                    None,
                )
                if at is None:
                    at = next((i for i, j in enumerate(queue) if not self.finished(j)), 0)
                job = queue.pop(at)
                if job["path"] != "/scrobble/start":
                    ledger["dropped"] = ledger.get("dropped", 0) + 1
            elif ledger.get("failed"):
                ledger["failed"].pop(0)
                ledger["dropped"] = ledger.get("dropped", 0) + 1
            elif ledger["seen"]:
                ledger["seen"].pop(0)
            elif ledger["sessions"]:
                ledger["sessions"].pop(next(iter(ledger["sessions"])))
            else:
                # 兼容历史数据中的异常大字段；不保留任何请求内容。
                ledger.clear()
                ledger.update(queue=[], seen=[], sessions={}, dropped=1)
        # 排队任务先执行；不能让已到期的失败标记覆盖队首退避时间，造成忙循环。
        deadlines = (
            [queue[0]["next_at"]]
            if queue
            else [j["retry_at"] for j in ledger.get("failed", []) if "retry_at" in j]
        )
        for cleanup in ledger.get("watching_cleanups", {}).values():
            deadlines.append(cleanup["next_at"])
        for check in ledger.get("rewatches", {}).values():
            deadlines.append(check["next_at"])
        if deadlines:
            await self.set(
                member,
                "delivery",
                {"next_at": max(min(deadlines), ledger.get("requests_not_before", 0))},
            )
        await self.set(member, "ledger", ledger)
        if not deadlines:
            await self.store.delete("delivery", scope=self.scope(member))
        self.wake.set()

    async def block_auth(self, member, account, ledger):
        current = await self.get(member, "account", account)
        await self.set(member, "account", {**current, "blocked": True}, secret=True)
        ledger.pop("live_watching", None)
        ledger.pop("unconfirmed_start", None)
        ledger.pop("watching_cleanups", None)
        ledger.pop("rewatches", None)
        ledger.update(
            queue=[],
            failed=[],
            sessions={},
            last_error="Trakt 授权或访问权限失效，请断开后重新连接；旧待发队列已清除，失效期间不记录新活动",
        )
        await self.save_ledger(member, ledger)
        await self.health.degraded(f"member-{member}", ledger["last_error"])

    @staticmethod
    def auth_failed(job):
        return job.get("auth_error", False) or job.get("error_status") in (401, 403)

    async def initialize(self):
        # scopes(account) 会一次解密全部账号。先从明文 ledger/linked 找出成员，再逐个读凭据。
        async with self.bootstrap:
            indexed = await self.store.get("delivery-index-v3", default=False)
            watching_migration = await self.store.get("watching-opt-in-v1", default=False)
            self.watching_migration_due = (
                watching_migration["retry_at"] if isinstance(watching_migration, dict) else None
            )
            migrate_watching = watching_migration is not True and (
                self.watching_migration_due is None or self.watching_migration_due <= self.clock()
            )
            if indexed and not migrate_watching:
                return
            ledgers = (
                await self.store.scopes("ledger", entity="member")
                if not indexed or not watching_migration
                else {}
            )
            if migrate_watching:
                if isinstance(watching_migration, dict):
                    members = watching_migration["members"]
                else:
                    members = [
                        int(scope.split(":", 1)[1])
                        for scope, ledger in ledgers.items()
                        if scope.split(":", 1)[-1].isdigit()
                        and (ledger.get("live_watching") or ledger.get("unconfirmed_start"))
                    ]
                retry = []
                for member in members:
                    try:
                        async with self.locks[member]:
                            if not await self.get(member, "report_watching", False):
                                await self.disable_watching(member)
                    except Exception as exc:
                        retry.append(member)
                        self.log.warning(
                            "Trakt 单个成员的正在观看状态无法清理（%s）", type(exc).__name__
                        )
                self.watching_migration_due = self.clock() + 60 if retry else None
                await self.store.set(
                    "watching-opt-in-v1",
                    {"members": retry, "retry_at": self.watching_migration_due} if retry else True,
                )
            if indexed:
                return
            linked = await self.store.scopes("linked", entity="member")
            scopes = set(ledgers) | set(linked) | {self.scope(0)}
            for scope in scopes:
                value = scope.split(":", 1)[-1]
                if not value.isdigit():
                    continue
                member = int(value)
                try:
                    async with self.locks[member]:
                        # 先建立任务标记，单个损坏凭据不能阻断其他账号的迁移和投递。
                        if ledgers.get(scope, {}).get("queue"):
                            await self.set(member, "delivery", {"next_at": self.clock()})
                        account = await self.get(member, "account", {})
                        if not account:
                            continue
                        await self.set(member, "linked", True)
                        ledger = await self.ledger(member)
                        await self.retire_failed(member, ledger)
                        for j in ledger.get("failed", []):
                            j.setdefault("retry_at", self.clock() + 600)
                            if not j.get("source"):
                                j.setdefault(
                                    "repair_reason",
                                    "旧记录缺少本地文件标识；若季集有误，请修正后核对，或忽略此记录",
                                )
                        if not ledger.get("failed"):
                            ledger["last_error"] = None
                        if account.get("blocked") or any(
                            self.auth_failed(j) for j in ledger["queue"]
                        ):
                            await self.block_auth(member, account, ledger)
                        else:
                            await self.save_ledger(member, ledger)
                        await self.store.delete("storage_error", scope=scope)
                except Exception as exc:
                    self.log.warning("Trakt 单个成员数据暂不可读（%s）", type(exc).__name__)
                    await self.set(member, "linked", True)
                    await self.set(member, "storage_error", True)
            await self.store.set("delivery-index-v3", True)

    async def status(self, member):
        try:
            account = await self.get(member, "account", {})
            ledger = await self.ledger(member)
        except Exception:
            return {
                "enabled": self.enabled,
                "configured": bool(self.client.client_id),
                "has_account": True,
                "connected": False,
                "needs_reconnect": True,
                "username": None,
                "pending": 0,
                "failed": 0,
                "last_success": None,
                "last_error": "该成员的本地连接数据无法读取，请断开本地连接后重新授权；远端授权需在 Trakt 确认",
                "warning": None,
                "dropped": 0,
                "unacknowledged_dropped": 0,
                "member_id": member,
            }
        if account.get("access_token") and not await self.get(member, "linked", False):
            await self.set(member, "linked", True)
        warning = self.drop_warning(ledger)
        error = ledger.get("last_error")
        # 旧版把容量提示写进 last_error；迁移时保留 warning，恢复真实的连接健康状态。
        if error and error.startswith("队列容量不足，已有 "):
            error = None
        tasks = [
            t
            for t in (await self.store.scopes("task", entity="transfer")).values()
            if t["member_id"] == member and t["direction"] == "auto"
        ]
        pending_auto = sum(
            max(0, t["total"] - t["done"] - t["failed"] - t["skipped"])
            for t in tasks
            if t["state"] in {"running", "paused"}
        )
        failed_auto = sum(t["failed"] for t in tasks if t["state"] == "complete_with_errors")
        auto_success = [
            t.get("completed_at")
            for t in tasks
            if t["state"] in {"complete", "complete_with_errors"} and t["done"]
        ]
        last_success = max(
            [v for v in [ledger.get("last_success"), *auto_success] if v], default=None
        )
        auto_errors = [
            t.get("error") for t in tasks if t["state"] in {"running", "paused"} and t.get("error")
        ]
        error = error or (
            auto_errors[0]
            if auto_errors
            else ("有手动同步失败记录，请重试" if failed_auto else None)
        )
        return {
            "enabled": self.enabled,
            "configured": bool(self.client.client_id),
            "has_account": bool(account.get("access_token")),
            "connected": bool(account.get("access_token"))
            and account.get("client_id") == self.client.client_id
            and not account.get("blocked"),
            "needs_reconnect": bool(account.get("blocked"))
            or bool(
                account.get("access_token") and account.get("client_id") != self.client.client_id
            ),
            "username": account.get("username"),
            "pending": len(ledger["queue"]) + pending_auto,
            "failed": len(ledger.get("failed", [])) + failed_auto,
            "last_success": last_success,
            "last_error": error,
            "warning": warning,
            "dropped": ledger.get("dropped", 0),
            "unacknowledged_dropped": max(
                0, ledger.get("dropped", 0) - ledger.get("acknowledged_dropped", 0)
            ),
            "member_id": member,
        }

    async def acknowledge_dropped(self, member):
        async with self.locks[member]:
            ledger = await self.ledger(member)
            ledger["acknowledged_dropped"] = ledger.get("dropped", 0)
            if (ledger.get("last_error") or "").startswith("队列容量不足，已有 "):
                ledger["last_error"] = None
            await self.save_ledger(member, ledger)
            if not ledger.get("last_error") and not ledger.get("failed"):
                await self.health.ok(f"member-{member}")
            return {"acknowledged": ledger["acknowledged_dropped"]}

    async def begin(self, member):
        if not self.client.client_id:
            raise ValueError("Trakt 应用配置不可用，请检查插件设置")
        async with self.locks[member]:
            if (await self.get(member, "account", {})).get("access_token"):
                raise ValueError("该成员已绑定，请先断开连接再更换账号")
            result = await self.client.begin()
            now = self.clock()
            pending = {
                **result,
                "expires_at": now + min(float(result["expires_in"]), 1800),
                "interval": max(5, float(result.get("interval", 5))),
                "next_poll": now,
            }
            await self.set(member, "pending", pending, secret=True)
            return {
                k: pending[k] for k in ("verification_url", "user_code", "expires_at", "interval")
            }

    async def poll(self, member):
        async with self.locks[member]:
            pending = await self.get(member, "pending")
            if not pending:
                return {
                    "state": "connected" if (await self.status(member))["connected"] else "idle"
                }
            now = self.clock()
            if now >= pending["expires_at"]:
                await self.store.delete("pending", scope=self.scope(member))
                return {"state": "expired"}
            if now < pending["next_poll"]:
                return {"state": "pending", "interval": pending["interval"]}
            pending["next_poll"] = now + pending["interval"]
            await self.set(member, "pending", pending, secret=True)
            try:
                result = await self.client.poll(pending["device_code"])
            except TraktError as exc:
                if exc.status in (400, 429):
                    if exc.status == 429:
                        pending["interval"] = min(120, pending["interval"] + 5)
                        pending["next_poll"] = now + max(pending["interval"], exc.retry_after)
                        await self.set(member, "pending", pending, secret=True)
                    return {"state": "pending", "interval": pending["interval"]}
                if exc.status in (404, 409, 410, 418):
                    await self.store.delete("pending", scope=self.scope(member))
                    return {"state": "denied" if exc.status == 418 else "expired"}
                raise
            tokens = self.client.credentials(result, now=now)
            account = {
                **tokens,
                "username": None,
                "identity_version": 1,
                "client_id": self.client.client_id,
                "generation": uuid.uuid4().hex,
            }
            await self.set(member, "account", account, secret=True)
            await self.store.delete("pending", scope=self.scope(member))
            # 设备码只能兑换一次，先保存令牌；资料接口暂时失败不能丢失授权。
            try:
                profile = await self.client.request(
                    "GET", "/users/settings", token=tokens["access_token"]
                )
                user = profile.get("user") if isinstance(profile, dict) else None
                if isinstance(user, dict):
                    account["username"] = user.get("username")
                ids = user.get("ids") if isinstance(user, dict) else None
                user_uuid = ids.get("uuid") if isinstance(ids, dict) else None
                if isinstance(user_uuid, str) and user_uuid.strip():
                    account["user_uuid"] = user_uuid.strip()
                await self.set(member, "account", account, secret=True)
            except TraktError:
                pass
            return {"state": "connected", "username": account["username"]}

    async def import_identity(self, member):
        """Caller holds the member lock; persist UUID and retain legacy source IDs."""
        account = await self.get(member, "account", {})
        if (
            not account.get("access_token")
            or account.get("blocked")
            or account.get("client_id") != self.client.client_id
        ):
            raise ValueError("Trakt 授权不可用，无法核实旧导入账号")
        user_uuid = account.get("user_uuid")
        user = None
        if not isinstance(user_uuid, str) or not user_uuid.strip():
            profile = await self.authorized(member, account, "GET", "/users/settings")
            user = profile.get("user", {}) if isinstance(profile, dict) else {}
            ids = user.get("ids", {}) if isinstance(user, dict) else {}
            user_uuid = ids.get("uuid") if isinstance(ids, dict) else None
            if not isinstance(user_uuid, str) or not user_uuid.strip():
                raise ValueError("无法确认 Trakt 固定账号 ID，请稍后重试；不会导入不明账号的历史")
            # authorized() can rotate credentials; never overwrite its latest tokens.
            account = await self.get(member, "account", {})
        user_uuid = user_uuid.strip()
        key = "import_identity_" + hashlib.sha256(json.dumps(user_uuid).encode()).hexdigest()
        namespace = await self.get(member, key)
        if namespace is None:
            # Pre-fix beta records used username (or generation). Adopt that namespace
            # only after UUID verification, and persist it across future bindings/renames.
            namespace = (
                account.get("username") or account["generation"]
                if not account.get("identity_version")
                else user_uuid
            )
            await self.set(member, key, namespace, secret=True)
        if not isinstance(namespace, str) or not namespace:
            raise ValueError("Trakt 账号去重标识不可用，请检查插件存储")
        if account.get("user_uuid") != user_uuid or not account.get("identity_version"):
            account.update(user_uuid=user_uuid, identity_version=1)
            if isinstance(user, dict) and isinstance(user.get("username"), str):
                account["username"] = user["username"]
            # Save the registry first so an interrupted migration retains the original IDs.
            await self.set(member, "account", account, secret=True)
        return namespace

    async def disconnect(self, member, *, allow_legacy_identity_loss=False):
        async with self.locks[member]:
            readable = True
            try:
                account = await self.get(member, "account", {})
            except Exception:
                account, readable = {}, False
            # 刷新已成功但落盘失败时，撤销最近拿到的令牌，不能再用过期的旧令牌。
            account = self.rotated.get(member, account)
            if (
                account.get("access_token")
                and not account.get("identity_version")
                and not allow_legacy_identity_loss
            ):
                try:
                    stamp = await self.get(member, "import_stamp", {})
                    legacy_import = stamp.get("generation") == account.get("generation") or any(
                        t["member_id"] == member
                        and t["direction"] == "import"
                        and t["generation"] == account.get("generation")
                        and t.get("confirmed_at")
                        and t.get("total", 0)
                        for t in (await self.store.scopes("task", entity="history")).values()
                    )
                    if legacy_import:
                        await self.import_identity(member)
                        account = await self.get(member, "account", {})
                except (TraktError, OSError, ValueError):
                    return {
                        "disconnected": False,
                        "import_identity_pending": True,
                        "error": "旧导入账号身份尚未保存，连接已保留；请稍后重试断开，避免重绑后重复导入",
                    }
            # 先撤销本地状态，之后的事件和排队任务均不能再使用这个账号。
            for key in (
                "account",
                "pending",
                "ledger",
                "activity",
                "import_activity",
                "import_activity_backfill",
                "linked",
                "delivery",
                "storage_error",
                "automatic_import_binding",
                "report_watching",
            ):
                await self.store.delete(key, scope=self.scope(member))
            self.rotated.pop(member, None)
            for scope, task in (await self.store.scopes("task", entity="transfer")).items():
                if task["member_id"] == member and task["state"] not in {"complete", "cancelled"}:
                    task.update(state="cancelled", error="账号已断开，保留任务历史")
                    await self.store.set("task", task, scope=scope)
            self.delivery_failures.pop(member, None)
            self.wake.set()
            revoked = readable
            if account.get("access_token") and account.get("client_id") == self.client.client_id:
                try:
                    await self.client.request(
                        "POST",
                        "/oauth/revoke",
                        {
                            **self.client.application_fields(),
                            "token": account["access_token"],
                        },
                    )
                    revoked = True
                except TraktError:
                    revoked = False
            elif account.get("access_token"):
                revoked = False
            await self.health.ok(f"member-{member}")
            return {"disconnected": True, "remote_revocation_confirmed": revoked}

    async def disable_watching(self, member):
        """The caller holds the member lock and has saved the preference."""
        ledger = await self.ledger(member)
        ledger["queue"][:] = [job for job in ledger["queue"] if job["path"] != "/scrobble/start"]
        now = self.clock()
        cleanups = {
            key: cleanup
            for key, cleanup in ledger.get("watching_cleanups", {}).items()
            if cleanup["expires_at"] >= now
        }
        ledger["watching_cleanups"] = cleanups
        for marker in ("unconfirmed_start", "live_watching"):
            live = ledger.get(marker)
            if not live or any(
                entry["live"]["key"] == live["key"] and entry["live"]["sent_at"] == live["sent_at"]
                for entry in cleanups.values()
            ):
                continue
            cleanups[f"{live['key']}:{live['sent_at']}"] = {
                "live": live,
                "stopped_at": now,
                "next_at": now,
                "expires_at": now + 300,
                "progress": live["progress"],
            }
        await self.save_ledger(member, ledger)

    async def finished_viewings(self, event, *, source_ids=(), since=None):
        """Viewings of this title that MovieClaw's own catalog counts as watched through."""
        media, unit = event["media"], event.get("unit")
        target = (media["id"], unit["season"], unit["episode"]) if unit else (media["id"], 0, 0)
        # The catalog cursor is exclusive, so start right before this one movie or episode.
        cursor = (
            f"{target[0]}:{target[1]}:{target[2] - 1}"
            if unit
            else f"{target[0] - 1}:{MAX_UNIT}:{MAX_UNIT}"
        )
        page = await self.catalog({"member_id": event["member_id"], "cursor": cursor, "limit": 1})
        return [
            watch
            for row in page["items"]
            if (row["media"]["id"], row["season"], row["episode"]) == target
            for watch in row["watches"]
            if watch["basis"] == "playback"
            and (
                set(source_ids) & set(watch["source_ids"])
                if source_ids
                # Without the viewing's own stop, the position must still be cleared.
                else row["played"]
                and row["position_ms"] == 0
                and timestamp(watch["watched_at"]) >= since
            )
        ]

    async def source_known(self, member, generation, item, source_ids):
        return await self.source_delivery(member, generation, item, source_ids) in {
            "sent",
            "minute_merged",
        } or await self.source_pending(member, generation, source_ids, finished_only=True)

    async def finished_rewatch(self, member, generation, item, event, state):
        """MovieClaw announces completion only when a title turns watched, so never on a rewatch.

        Past the member's completion rule it clears the resume position of a watched title. It
        also does so below 5%, so its catalog has to confirm that this viewing was finished.
        """
        source_ids = self.source_ids(event.get("watch_source_ids"))
        if (
            not self.catalog
            or not source_ids
            or event.get("played") is not True
            or event.get("position_ms") != 0
            or await self.source_known(member, generation, item, source_ids)
        ):
            return False
        if (
            state.get("session")
            and not state.get("closed")
            and await self.has_newer_watch(
                member, generation, item, event["media"]["id"], iso_time(state["at"])
            )
        ):
            return False  # Marked watched by hand during this same viewing.
        return bool(await self.finished_viewings(event, source_ids=source_ids))

    def check_rewatch_later(self, ledger, key, event, at):
        media = event["media"]
        source_ids = self.source_ids(event.get("watch_source_ids"))
        checks = ledger.setdefault("rewatches", {})
        # A stop names its viewing; without one, only the playback session is known.
        checks[source_ids[-1] if source_ids else key] = {
            "event": {
                "member_id": event["member_id"],
                "media": {
                    **{k: media.get(k) for k in ("id", "kind", "tmdb_id", "imdb_id")},
                    "title": str(media.get("title") or "")[:80],
                },
                "unit": event.get("unit"),
                "file_id": event.get("file_id"),
                "client": {"device_id": (event.get("client") or {}).get("device_id")},
            },
            "source_ids": source_ids,
            "at": at,
            "next_at": self.clock() + REWATCH_SETTLE,
        }
        ledger["rewatches"] = dict(list(checks.items())[-16:])

    async def check_rewatches(self, member):
        """Finish rewatches whose stop never arrived or could not be confirmed at the time."""
        for key, check in (await self.ledger(member)).get("rewatches", {}).items():
            if check["next_at"] > self.clock():
                continue
            event = check["event"]
            try:
                # The viewing log is stamped moments before its event.
                watches = await self.finished_viewings(
                    event, source_ids=check["source_ids"], since=check["at"] - 5
                )
            except (OpsError, OSError):
                watches = []
            for watch in watches:
                async with self.locks[member]:
                    account = await self.get(member, "account", {})
                    known = await self.source_known(
                        member, account.get("generation"), identity(event), watch["source_ids"]
                    )
                if not known:
                    await self.accept(
                        "completed",
                        {**event, "watch_source_ids": watch["source_ids"]},
                        f"rewatch:{watch['id']}",
                        watch["watched_at"],
                        deferred=(key, check),
                    )
            async with self.locks[member]:
                ledger = await self.ledger(member)
                if ledger.get("rewatches", {}).get(key) != check:
                    continue
                if watches or self.clock() - check["at"] > REWATCH_WINDOW:
                    ledger["rewatches"].pop(key)
                else:
                    ledger["rewatches"][key]["next_at"] = self.clock() + REWATCH_RETRY
                await self.save_ledger(member, ledger)

    async def accept(self, kind, event, event_id, occurred_at, *, deferred=None):
        member = event.get("member_id")
        if not self.enabled or not isinstance(member, int) or member < 0:
            return
        async with self.locks[member]:
            try:
                account = await self.get(member, "account", {})
            except ValueError:
                # 损坏凭据是单成员故障，不能让共享可靠消费者反复重试此成员的事件。
                await self.set(member, "linked", True)
                await self.set(member, "storage_error", True)
                return
            if (
                not account.get("access_token")
                or account.get("client_id") != self.client.client_id
                or account.get("blocked")
            ):
                return  # 从不借用管理员或其他成员的账号。
            if not await self.get(member, "linked", False):
                await self.set(member, "linked", True)
            ledger = await self.ledger(member)
            if any(self.auth_failed(j) for j in ledger["queue"]):
                await self.block_auth(member, account, ledger)
                return
            if event_id in ledger["seen"]:
                return
            if deferred and ledger.get("rewatches", {}).get(deferred[0]) != deferred[1]:
                return  # Playback moved on while the catalog was being read.
            report_watching = await self.get(member, "report_watching", False)
            item, rate = identity(event), progress(event)
            at = timestamp(occurred_at)
            key = session_key(event)
            state = ledger["sessions"].get(key, {})
            completed = kind == "completed" or (
                kind == "stopped" and event.get("completed") is True
            )
            pending = ledger.get("rewatches", {}).get(key)
            if pending and (event.get("position_ms") or 0) > 0 and at >= pending["at"]:
                # Playback moved on, so the cleared position was a seek back to the start.
                pending = None
                ledger["rewatches"].pop(key)
            if kind == "stopped" and item and not completed:
                try:
                    completed = await self.finished_rewatch(
                        member, account["generation"], item, event, state
                    )
                except (OpsError, OSError):
                    # One member's lookup must not hold up the shared durable consumer.
                    self.check_rewatch_later(ledger, key, event, at)
                if completed and at >= state.get("at", 0):
                    # A new viewing, even if its start never arrived after the last finish.
                    state.pop("closed", None)
                    state.pop("terminal_at", None)
            if completed:
                # MovieClaw 看完后清零续播点；完成事件才是事实，不能把它算成 0%。
                rate = 100.0
            elif rate is not None:
                # 看完只由 MovieClaw 按成员设置（百分比或片尾）判定。Trakt 会把 80% 以上的
                # stop 记为已看，所以未完成的进度不能越过这条线。
                rate = min(rate, 79.9)
            if at > self.clock() + 60:
                return
            if item and await self.superseded_by_unwatch(
                member, account["generation"], item, occurred_at, event["media"]["id"]
            ):
                if kind not in {"started", "progress"}:
                    await self.record_activity(
                        member,
                        event_id,
                        **describe(event, kind),
                        occurred_at=occurred_at,
                        state="skipped",
                        reason="较新的手动取消已看已覆盖此播放记录",
                    )
                return
            stale = self.clock() - at > 300
            request = None
            local_completion = bool(event.get("viewing_id")) and completed
            if item and (stale or local_completion or (completed and at < state.get("at", 0))):
                # 离线回传不能伪装成“正在观看”，完成记录保留原观看时间。
                if completed:
                    if abs(at - state.get("terminal_at", -1000)) > 10:
                        request = {
                            "path": "/sync/history",
                            "body": history_body(item, occurred_at),
                        }
                        if local_completion:
                            request["clear_watching"] = not stale and bool(
                                self.watching_for(ledger, key)
                            )
                            state["closed"] = True
                            state["at"] = at
                        state["terminal_at"] = at
            elif item and at >= state.get("at", 0):
                if kind == "started":
                    state = {"session": event_id, "at": at}
                    request = {
                        "path": "/scrobble/start",
                        "body": {**item, "progress": rate or 0},
                    }
                elif kind == "progress" and rate is not None:
                    live = ledger.get("live_watching", {})
                    position = event["position_ms"]
                    elapsed = at - state.get("sample_at", at)
                    traveled = position - state.get("sample_position", position)
                    if elapsed < 0:
                        return
                    if self.catalog and event.get("played") is True and position == 0:
                        if pending:
                            pending["next_at"] = self.clock() + REWATCH_SETTLE
                        elif state.get("sample_position", 0) > 0:
                            self.check_rewatch_later(ledger, key, event, at)
                    state.update(sample_at=at, sample_position=position)
                    if live.get("key") == key:
                        live["progress"] = rate
                    elif not any(
                        job["key"] == key and job["path"] == "/scrobble/start"
                        for job in ledger["queue"]
                    ):
                        # A seek can move the position without playback. Require two
                        # consecutive advances at a plausible rate before inferring a start.
                        moving = 5 <= elapsed <= 150 and 250 * elapsed <= traveled <= 4000 * elapsed
                        state["moving_reports"] = (
                            state.get("moving_reports", 0) + 1 if moving else 0
                        )
                        if state["moving_reports"] >= 2:
                            # Movement reopens local playback even if Trakt has an active
                            # session from another device and we cannot send this start.
                            state.pop("closed", None)
                            state.pop("terminal_at", None)
                            state.pop("session", None)
                            state["inferred_only"] = True
                            if report_watching and at >= state.get("retry_inferred_at", 0):
                                state["inferred_start"] = event_id
                                request = {
                                    "path": "/scrobble/start",
                                    "body": {**item, "progress": rate},
                                    "inferred": True,
                                }
                elif not state.get("closed") or (completed and "terminal_at" not in state):
                    state["at"] = at
                    live = self.watching_for(ledger, key)
                    if kind in ("stopped", "completed"):
                        state["closed"] = True
                        state.pop("sample_at", None)
                        state.pop("sample_position", None)
                        state.pop("moving_reports", None)
                        if completed:
                            state["terminal_at"] = at
                        if (
                            state.get("inferred_only")
                            and ledger.get("live_watching", {}).get("key") != key
                        ):
                            if completed:
                                request = {
                                    "path": "/sync/history",
                                    "body": history_body(item, occurred_at),
                                    "clear_watching": bool(live),
                                }
                            elif live:
                                request = {
                                    "path": "/scrobble/pause",
                                    "body": {
                                        **item,
                                        "progress": rate if rate is not None else live["progress"],
                                    },
                                }
                        elif rate is not None:
                            request = {
                                "path": "/scrobble/stop",
                                "body": {**item, "progress": rate},
                            }
                        elif live:
                            # A real stop with unknown duration can still clear our own start.
                            request = {
                                "path": "/scrobble/pause",
                                "body": {**item, "progress": live["progress"]},
                            }
            if request and not report_watching:
                if request["path"] == "/scrobble/stop" and self.finished(request):
                    request = {"path": "/sync/history", "body": history_body(item, occurred_at)}
                elif request["path"] in {"/scrobble/start", "/scrobble/stop", "/scrobble/pause"}:
                    request = None
            if item and kind in {"stopped", "completed"} and at >= state.get("at", 0):
                state.pop("inferred_start", None)
                ledger["queue"] = [
                    job
                    for job in ledger["queue"]
                    if not (job["key"] == key and job["path"] == "/scrobble/start")
                ]
            if request:
                # 同一播放尚未发出的开始请求只保留最新一条。
                if request["path"] == "/scrobble/start":
                    ledger["queue"] = [
                        j
                        for j in ledger["queue"]
                        if not (j["key"] == key and j["path"] == "/scrobble/start")
                    ]
                ledger["queue"].append(
                    {
                        **request,
                        "id": event_id,
                        "key": key,
                        "item": item,
                        "occurred_at": occurred_at,
                        "generation": account["generation"],
                        "source": {
                            "media_id": event["media"]["id"],
                            "file_id": event.get("file_id"),
                            "watch_ids": self.source_ids(event.get("watch_source_ids")),
                        },
                        "attempt": 0,
                        "next_at": self.clock(),
                        "uncertain": False,
                    }
                )
            ledger["sessions"][key] = state
            ledger["sessions"] = dict(
                sorted(
                    ledger["sessions"].items(),
                    key=lambda pair: max(
                        pair[1].get("at", pair[1].get("terminal_at", 0)),
                        pair[1].get("sample_at", 0),
                    ),
                )[-16:]
            )
            ledger["seen"] = [*ledger["seen"], event_id][-256:]
            await self.save_ledger(member, ledger)

            if (request and request["path"] != "/scrobble/start") or (
                not item and kind not in ("started", "progress")
            ):
                retained = request and any(j["id"] == event_id for j in ledger["queue"])
                await self.record_activity(
                    member,
                    event_id,
                    **describe(event, kind),
                    category="watched" if completed else "playback",
                    occurred_at=occurred_at,
                    state="queued" if retained else "skipped",
                    reason=None
                    if retained
                    else self.drop_warning(ledger)
                    if request
                    else "缺少有效的外部编号，未发送到 Trakt",
                )

    async def authorized(
        self,
        member,
        account,
        method,
        path,
        body=None,
        params=None,
        *,
        before_send=None,
        after_rejection=None,
    ):
        # 一次投递可能先查历史再写入；前一步可能已经轮换了单次刷新令牌。
        account = await self.get(member, "account", account)
        cooldown = await self.get(member, "history_receipt_backoff", {})
        if (
            cooldown
            and cooldown["generation"] == account.get("generation")
            and cooldown["retry_at"] > self.clock()
        ):
            raise TraktError(429, retry_after=cooldown["retry_at"] - self.clock())
        if member in self.rotated:
            account = self.rotated[member]
            await self.set(member, "account", account, secret=True)
            self.rotated.pop(member, None)
        if account.get("expires_at", 0) <= self.clock() + 120:
            account = await self.refresh(member, account)
        try:
            if before_send:
                await before_send()
            return await self.client.request(method, path, body, account["access_token"], params)
        except TraktError as exc:
            if exc.status != 401:
                raise
            if after_rejection:
                await after_rejection()
            account = await self.refresh(member, account)
            if before_send:
                await before_send()
            return await self.client.request(method, path, body, account["access_token"], params)

    async def refresh(self, member, account):
        tokens = await self.client.refresh(account["refresh_token"])
        updated = {**account, **self.client.credentials(tokens, now=self.clock())}
        # 刷新令牌只能用一次；持久化失败时留住新令牌，下轮先补写，绝不重复兑换旧令牌。
        self.rotated[member] = updated
        await self.set(member, "account", updated, secret=True)
        self.rotated.pop(member, None)
        return updated

    async def history_exists(self, member, account, job):
        found, _ = await self.find_delivered_history(member, account, job)
        return found

    async def find_delivered_history(self, member, account, job, *, proof_action=None):
        when = trakt_minute(job.get("history_at", job["occurred_at"]))
        end = when
        window = job.get("scrobble_window")
        native_window = window and window["item"] == job["item"]
        if native_window:
            # Native scrobbles receive a server time, unlike explicit history writes.
            when, end = trakt_minute(window["start"]), trakt_minute(window["end"])
        kind = "movies" if "movie" in job["item"] else "episodes"
        page = 1
        previous = None
        found = False
        confirmed_id = None
        while True:
            rows = await self.authorized(
                member,
                account,
                "GET",
                f"/sync/history/{kind}",
                params={
                    "start_at": iso_time(when),
                    "end_at": iso_time(end + 60),
                    "limit": 100,
                    "page": page,
                },
            )
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise TraktError(502)
            for row in rows:
                if proof_action and row.get("action") != proof_action:
                    continue
                if not matches(job["item"], row):
                    continue
                watched_at = row.get("watched_at")
                try:
                    row_minute = trakt_minute(watched_at)
                except (AttributeError, TypeError, ValueError):
                    raise TraktError(502) from None
                if when <= row_minute <= end:
                    if not proof_action:
                        return True, None
                    remote_id = row.get("id")
                    if found and (confirmed_id is None or remote_id != confirmed_id):
                        # A history match is enough to avoid a second outgoing write. It
                        # cannot identify which of several matches was this scrobble.
                        return True, None
                    found = True
                    if (
                        row.get("action") == proof_action
                        and type(remote_id) is int
                        and remote_id > 0
                    ):
                        confirmed_id = remote_id
            if not rows or (getattr(rows, "page_count", 0) and page >= rows.page_count):
                return found, confirmed_id
            signature = json.dumps(rows, sort_keys=True)
            if signature == previous:
                raise TraktError(502)
            previous = signature
            page += 1

    async def save_inflight(self, member, ledger, job):
        await self.save_ledger(member, ledger)
        if not any(j["id"] == job["id"] for j in ledger["queue"]):
            raise DeliveryEvicted

    async def explicit_stop(self, member, account, ledger, job):
        async def mark_dispatched(dispatched):
            if dispatched:
                job["history_dispatch"] = {
                    "item": copy.deepcopy(job["item"]),
                    "minute": trakt_minute(job.get("history_at", job["occurred_at"])),
                }
            else:
                job.pop("history_dispatch", None)
            await self.save_inflight(member, ledger, job)

        try:
            return await self.authorized(
                member,
                account,
                "POST",
                job["path"],
                job["body"],
                before_send=lambda: mark_dispatched(True),
                after_rejection=lambda: mark_dispatched(False),
            )
        except TraktError as exc:
            if not exc.uncertain:
                job.pop("history_dispatch", None)
            raise

    async def native_stop(self, member, account, ledger, job):
        async def after_rejection():
            # Token-refresh uncertainty cannot turn a rejected stop into a
            # possibly committed watch. Persist this before refreshing tokens.
            job.pop("scrobble_window", None)
            await self.save_inflight(member, ledger, job)

        async def before_send():
            now = self.clock()
            job["scrobble_window"] = {
                "start": iso_time(now),
                # The live client has a 10s per-operation timeout. Keep a bounded
                # crash envelope; an observed response/error narrows it below.
                "end": iso_time(now + 60),
                "item": copy.deepcopy(job["item"]),
            }
            await self.save_inflight(member, ledger, job)

        try:
            return await self.authorized(
                member,
                account,
                "POST",
                job["path"],
                job["body"],
                before_send=before_send,
                after_rejection=after_rejection,
            )
        except TraktError as exc:
            if not exc.uncertain:
                job.pop("scrobble_window", None)
            raise
        finally:
            if window := job.get("scrobble_window"):
                window["end"] = iso_time(max(timestamp(window["start"]), self.clock()))

    async def deliver_start(self, member, account, ledger, job):
        if not job.get("inferred"):
            return await self.start_watching(member, account, ledger, job)
        state = ledger["sessions"].get(job["key"], {})
        if state.get("inferred_start") != job["id"]:
            return {"action": "expired"}
        try:
            current = await self.authorized(member, account, "GET", "/users/me/watching")
            if not current:
                result = await self.start_watching(member, account, ledger, job)
                ledger["sessions"][job["key"]] = {
                    "session": job["id"],
                    "at": timestamp(job["occurred_at"]),
                }
                return result
            retry_after = 60
        except TraktError as exc:
            if exc.auth_error:
                raise
            # An optional start must not delay a real stop or viewing record in the queue.
            retry_after = max(60, exc.retry_after)
            if exc.status == 429:
                ledger["requests_not_before"] = self.clock() + exc.retry_after
        state.pop("inferred_start", None)
        state["moving_reports"] = 0
        state["retry_inferred_at"] = self.clock() + retry_after
        return {"action": "expired"}

    @staticmethod
    def watching_for(ledger, key):
        for marker in ("unconfirmed_start", "live_watching"):
            live = ledger.get(marker, {})
            if live.get("key") == key:
                return live
        return {}

    async def start_watching(self, member, account, ledger, job):
        previous = ledger.get("unconfirmed_start")

        async def before_send():
            now = self.clock()
            if now - timestamp(job["occurred_at"]) > 300:
                await self.save_inflight(member, ledger, job)
            ledger["unconfirmed_start"] = {
                "key": job["key"],
                "item": job["item"],
                "sent_at": now,
                "window_end": now + 15,
                "progress": job["body"]["progress"],
            }
            await self.save_inflight(member, ledger, job)

        async def clear_rejected():
            if previous:
                ledger["unconfirmed_start"] = previous
            else:
                ledger.pop("unconfirmed_start", None)
            await self.save_ledger(member, ledger)

        try:
            result = await self.authorized(
                member,
                account,
                "POST",
                job["path"],
                job["body"],
                before_send=before_send,
                after_rejection=clear_rejected,
            )
        except TraktError as exc:
            if not exc.uncertain:
                await clear_rejected()
            raise
        live = ledger.pop("unconfirmed_start")
        live["ack_at"] = self.clock()
        live["window_end"] = live["ack_at"] + 1
        ledger["live_watching"] = live
        return result

    async def pause_owned_watching(self, member, account, live, stopped_at):
        end = live.get("window_end")
        if end is None:
            acknowledged = live.get("ack_at")
            if acknowledged is None:
                return
            end = acknowledged + 1
        current = await self.authorized(member, account, "GET", "/users/me/watching")
        if not isinstance(current, dict):
            raise TraktError(502)
        started = current.get("started_at")
        if not started or current.get("action") != "scrobble" or not matches(live["item"], current):
            return
        try:
            started_at = timestamp(started)
        except (AttributeError, TypeError, ValueError):
            return
        acknowledged = live.get("ack_at", stopped_at)
        if live["sent_at"] <= stopped_at and int(live["sent_at"]) <= started_at <= min(
            end, max(stopped_at, acknowledged)
        ):
            await self.authorized(
                member,
                account,
                "POST",
                "/scrobble/pause",
                {**live["item"], "progress": live["progress"]},
            )

    async def retry_watching_cleanup(self, member, account, ledger, cleanup_id, cleanup):
        live = cleanup["live"]
        pending = ledger["watching_cleanups"]
        current = ledger.get("live_watching")
        superseded = (
            current
            and current["sent_at"] > live["sent_at"]
            and matches(live["item"], current["item"])
        )
        if superseded or self.clock() > cleanup["expires_at"]:
            pending.pop(cleanup_id, None)
        else:
            try:
                await self.pause_owned_watching(
                    member,
                    account,
                    {**live, "progress": cleanup.get("progress", 100)},
                    cleanup["stopped_at"],
                )
            except TraktError as exc:
                if exc.auth_error:
                    await self.block_auth(member, account, ledger)
                    return
                cleanup["next_at"] = self.clock() + max(60, exc.retry_after)
                if exc.status == 429:
                    ledger["requests_not_before"] = cleanup["next_at"]
            else:
                pending.pop(cleanup_id, None)
                self.clear_watching_markers(ledger, live["key"], live["sent_at"])
        await self.save_ledger(member, ledger)

    @staticmethod
    def clear_watching_markers(ledger, key, sent_at=None):
        for marker in ("live_watching", "unconfirmed_start"):
            live = ledger.get(marker, {})
            if live.get("key") == key and (sent_at is None or live["sent_at"] == sent_at):
                ledger.pop(marker)

    async def drain(self, member):
        async with self.locks[member]:
            account = await self.get(member, "account", {})
            if (
                not self.enabled
                or not account.get("access_token")
                or account.get("blocked")
                or account.get("client_id") != self.client.client_id
            ):
                await self.store.delete("delivery", scope=self.scope(member))
                return
            await self.store.delete("storage_error", scope=self.scope(member))
            ledger = await self.ledger(member)
            if self.clock() < ledger.get("requests_not_before", 0):
                return
            cleanup = min(
                ledger.get("watching_cleanups", {}).items(),
                key=lambda entry: entry[1]["next_at"],
                default=None,
            )
            if (
                cleanup
                and cleanup[1]["next_at"] <= self.clock()
                and (not ledger["queue"] or ledger["queue"][0]["next_at"] > self.clock())
            ):
                await self.retry_watching_cleanup(member, account, ledger, *cleanup)
                return
            if not ledger["queue"]:
                await self._retry_locked(member, automatic=True)
                ledger = await self.ledger(member)
                if not ledger["queue"]:
                    return
            if ledger["queue"][0]["next_at"] > self.clock():
                return
            job = ledger["queue"][0]
            if job["generation"] != account["generation"]:
                ledger["queue"][:] = [j for j in ledger["queue"] if j["id"] != job["id"]]
                await self.save_ledger(member, ledger)
                return
            if not await self.get(member, "report_watching", False):
                if job["path"] == "/scrobble/start" or (
                    job["path"] == "/scrobble/stop" and not self.finished(job)
                ):
                    ledger["queue"].pop(0)
                    await self.save_ledger(member, ledger)
                    await self.complete_activity(member, job, "expired")
                    return
                if job["path"] == "/scrobble/stop" and not job["uncertain"]:
                    job["path"] = "/sync/history"
                    job["body"] = history_body(job["item"], job["occurred_at"])
            try:
                if job.get("source") and (job.get("attempt") or job.get("repair_attempt")):
                    job["revalidate"] = True
                await self.refresh_job(job)
                late = self.clock() - timestamp(job["occurred_at"]) > 300
                finished = self.finished(job)
                uncertain = job["uncertain"]
                delivered = (
                    await self.source_delivery(
                        member,
                        account["generation"],
                        job["item"],
                        job.get("source", {}).get("watch_ids"),
                        details=True,
                    )
                    if finished
                    else False
                )
                if finished and await self.waiting_unwatch(member, job):
                    job["next_at"] = self.clock() + 2
                    await self.save_ledger(member, ledger)
                    return
                if await self.superseded_by_unwatch(
                    member,
                    account["generation"],
                    job["item"],
                    job["occurred_at"],
                    job.get("source", {}).get("media_id"),
                ):
                    result = {"action": "manual_unwatched"}
                elif delivered and delivered["state"] != "export_pending":
                    result = {
                        "action": "minute_merged"
                        if delivered["state"] == "minute_merged"
                        else "already_synced"
                    }
                elif late and not finished:
                    result = {"action": "expired"}
                else:
                    if delivered and delivered["state"] == "export_pending":
                        # An approved export may have committed before its receipt.
                        # Adopt its explicit minute, never start a second native watch.
                        job.pop("scrobble_window", None)
                        job["history_at"] = delivered["export"]["watched_at"]
                        job["export_collision"] = delivered["export"].get("collision", False)
                        job["path"] = "/sync/history"
                        job["body"] = history_body(job["item"], job["history_at"])
                    # 写前记录不确定状态，覆盖远端成功但本地落盘前进程退出的窗口。
                    if finished:
                        job["uncertain"] = True
                        await self.save_ledger(member, ledger)
                        # 容量清理可能淘汰重新校验后变大的任务。已计入丢弃提示的
                        # 任务不能继续远端写入，否则既无重试凭据，也会误删下一项。
                        if not any(j["id"] == job["id"] for j in ledger["queue"]):
                            return
                    if finished and (job["path"] == "/sync/history" or uncertain or late):
                        existing = await self.history_exists(member, account, job)
                        if existing:
                            result = {
                                "action": "minute_merged"
                                if job.get("export_collision")
                                else "already_synced"
                            }
                            await self.preserve_unconfirmed_history(member, account, job)
                        else:
                            live = self.watching_for(ledger, job["key"])
                            if job.get("clear_watching") and not late and live:
                                try:
                                    await self.pause_owned_watching(
                                        member,
                                        account,
                                        {**live, "progress": 100},
                                        timestamp(job["occurred_at"]),
                                    )
                                except TraktError as exc:
                                    if exc.auth_error or exc.status == 429:
                                        raise
                                    pending_cleanup = ledger.setdefault("watching_cleanups", {})
                                    pending_cleanup[job["key"]] = {
                                        "live": live,
                                        "stopped_at": timestamp(job["occurred_at"]),
                                        "next_at": self.clock() + max(60, exc.retry_after),
                                        "expires_at": self.clock() + 300,
                                    }
                                else:
                                    self.clear_watching_markers(ledger, job["key"])
                            # Persist the change of write contract before POST. If this
                            # response is lost too, reconcile its explicit source minute.
                            job.pop("scrobble_window", None)
                            job["path"] = "/sync/history"
                            job["body"] = history_body(
                                job["item"], job.get("history_at", job["occurred_at"])
                            )
                            result = await self.explicit_stop(member, account, ledger, job)
                    elif finished and job["path"] == "/scrobble/stop":
                        result = await self.native_stop(member, account, ledger, job)
                    elif job["path"] == "/scrobble/start":
                        result = await self.deliver_start(member, account, ledger, job)
                    elif job["path"] == "/scrobble/pause":
                        live = self.watching_for(ledger, job["key"])
                        if live:
                            await self.pause_owned_watching(
                                member,
                                account,
                                {**live, "progress": job["body"]["progress"]},
                                timestamp(job["occurred_at"]),
                            )
                        result = {"action": "pause"}
                    else:
                        result = await self.authorized(
                            member, account, "POST", job["path"], job["body"]
                        )
                    if result.get("not_found"):
                        if any(result["not_found"].values()):
                            raise TraktError(404)
            except DeliveryEvicted:
                return
            except LocalStateError as exc:
                if exc.deleted:
                    result = {"action": "local_deleted"}
                else:
                    ledger["queue"][:] = [j for j in ledger["queue"] if j["id"] != job["id"]]
                    job.update(repair_reason=exc.reason, retry_at=self.clock() + 600)
                    ledger["failed"] = [*ledger.get("failed", []), job][-64:]
                    await self.save_ledger(member, ledger)
                    return
            except OpsError:
                job["revalidate"] = True
                job["next_at"] = self.clock() + 600
                ledger["last_error"] = "暂时无法读取媒体元数据，稍后自动核对"
                await self.save_ledger(member, ledger)
                return
            except TraktError as exc:
                job["error_status"] = exc.status
                job["auth_error"] = exc.auth_error
                if exc.auth_error:
                    await self.block_auth(member, account, ledger)
                    return
                if (
                    exc.status == 422
                    and job["path"] in ("/scrobble/stop", "/scrobble/pause")
                    and 0 <= job["body"].get("progress", -1) < 1
                ):
                    # Trakt 会清除 watching，但不足 1% 的停止不保存进度，按协议返回 422。
                    result = {"action": "ignored_short_play"}
                elif exc.status == 409 and job["path"] == "/scrobble/stop":
                    result = {"action": "already_synced"}
                elif exc.status in (400, 404, 422):
                    # 无法匹配的一部片不能阻塞后面所有播放，保留可手动重试的失败记录。
                    ledger["queue"][:] = [j for j in ledger["queue"] if j["id"] != job["id"]]
                    job["retry_at"] = self.clock() + self.recovery_delay(job)
                    job["repair_attempt"] = job.get("repair_attempt", 0) + 1
                    ledger["failed"] = [*ledger.get("failed", []), job][-64:]
                    ledger["last_error"] = (
                        "有记录等待季集/编号核对；将定时自动核对，也可修正后立即重试"
                    )
                    await self.save_ledger(member, ledger)
                    await self.health.degraded(f"member-{member}", ledger["last_error"])
                    return
                else:
                    job["attempt"] += 1
                    job["uncertain"] = job["uncertain"] or exc.uncertain
                    job["next_at"] = self.clock() + max(
                        exc.retry_after, min(3600, 5 * 2 ** min(job["attempt"], 10))
                    )
                    ledger["last_error"] = str(exc)
                    await self.save_ledger(member, ledger)
                    await self.health.degraded(f"member-{member}", str(exc))
                    return
            if self.finished(job) and result.get("action") not in {
                "expired",
                "local_deleted",
                "manual_unwatched",
            }:
                remote_id = (
                    result.get("id")
                    if job["path"] == "/scrobble/stop" and result.get("action") == "scrobble"
                    else None
                )
                if type(remote_id) is int and remote_id > 0:
                    await self.remember_outbound_history(member, account, remote_id, job["item"])
                elif job["path"] == "/sync/history":
                    retry_at = await self.remember_explicit_history(
                        member,
                        account,
                        job["item"],
                        job.get("history_at", job["occurred_at"]),
                        result,
                    )
                    if retry_at:
                        ledger["requests_not_before"] = max(
                            ledger.get("requests_not_before", 0), retry_at
                        )
                watched_at = job["occurred_at"]
                if delivered and delivered.get("export"):
                    watched_at = max(watched_at, delivered["export"]["watched_at"], key=timestamp)
                await self.remember_watch(
                    member,
                    account["generation"],
                    job["item"],
                    job.get("source", {}).get("media_id"),
                    watched_at,
                )
                if result.get("action") in {"scrobble", "already_synced", "minute_merged"} or (
                    job["path"] == "/sync/history" and isinstance(result.get("added"), dict)
                ):
                    # Commit the source receipt before removing the queued delivery.
                    await self.remember_source_delivery(
                        member,
                        job["generation"],
                        job["item"],
                        job.get("source", {}).get("watch_ids"),
                        "minute_merged" if result.get("action") == "minute_merged" else "sent",
                        export=delivered.get("export") if delivered else None,
                    )
            ledger["queue"][:] = [j for j in ledger["queue"] if j["id"] != job["id"]]
            if ledger["queue"]:
                ledger["queue"][0]["next_at"] = max(ledger["queue"][0]["next_at"], self.clock() + 1)
            if job["path"] in {"/scrobble/stop", "/scrobble/pause"} and result.get(
                "action"
            ) not in {"expired", "manual_unwatched", "local_deleted"}:
                self.clear_watching_markers(ledger, job["key"])
            if result.get("action") not in {"expired", "manual_unwatched"}:
                ledger["last_success"] = iso_time(self.clock())
            ledger["last_error"] = (
                "有记录等待季集/编号核对；将定时自动核对，也可修正后立即重试"
                if ledger.get("failed")
                else None
            )
            await self.save_ledger(member, ledger)
            await self.complete_activity(member, job, result.get("action"))
            if ledger["last_error"]:
                await self.health.degraded(f"member-{member}", ledger["last_error"])
            else:
                await self.health.ok(f"member-{member}")

    async def retry_failed(self, member, delivery_id=None, correction=None):
        async with self.locks[member]:
            if (await self.get(member, "account", {})).get("blocked"):
                raise ValueError("请先断开并重新连接 Trakt 账号")
            return await self._retry_locked(member, delivery_id, correction=correction)

    def due_at(self, member, marker):
        return max(marker["next_at"], self.delivery_failures.get(member, (0, 0))[1])

    async def deliver_ready(self, work):
        for scope, marker in work.items():
            member = int(scope.split(":", 1)[1])
            if self.due_at(member, marker) > self.clock():
                continue
            try:
                await self.drain(member)
                await self.check_rewatches(member)
                self.delivery_failures.pop(member, None)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                attempt = self.delivery_failures.get(member, (0, 0))[0] + 1
                delay = min(300, 5 * 2 ** min(attempt, 6))
                self.delivery_failures[member] = (attempt, self.clock() + delay)
                self.log.warning(
                    "Trakt 单个成员投递暂未完成（%s），%s 秒后重试",
                    type(exc).__name__,
                    delay,
                )

    async def run(self):
        if not self.enabled:
            await asyncio.Future()
        failures = 0
        while True:
            self.wake.clear()
            try:
                await self.initialize()
                await self.deliver_ready(await self.store.scopes("delivery", entity="member"))
                work = await self.store.scopes("delivery", entity="member")
                deadlines = [
                    self.due_at(int(scope.split(":", 1)[1]), marker)
                    for scope, marker in work.items()
                ]
                if self.watching_migration_due is not None:
                    deadlines.append(self.watching_migration_due)
                delay = max(1, min(deadlines) - self.clock()) if deadlines else None
                failures = 0
                try:
                    await asyncio.wait_for(self.wake.wait(), timeout=delay)
                except TimeoutError:
                    pass
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failures += 1
                delay = min(300, 5 * 2 ** min(failures, 6))
                self.log.warning(
                    "Trakt 后台同步暂未完成（%s），%s 秒后重试",
                    type(exc).__name__,
                    delay,
                )
                await asyncio.sleep(delay)
