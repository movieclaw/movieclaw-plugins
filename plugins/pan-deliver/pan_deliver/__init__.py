"""网盘投递的 inline 插件注册。"""

import asyncio
import hashlib
import json
import logging

from fastapi import APIRouter, HTTPException, Query, status

from movieclaw_api.plugins.keys import PLUGIN_ROUTES
from movieclaw_kernel import DURABLE_EVENTS
from movieclaw_sdk import Context, plugin
from movieclaw_sdk.events import PLUGIN_EVENTS, plugin_event
from movieclaw_sdk.jobs import (
    JOB_HANDLERS,
    PLUGIN_JOBS,
    JobCancelled,
    JobContext,
    JobFailed,
    JobRetry,
    RegisteredJobHandler,
)
from movieclaw_sdk.ops import HOST_OPS

from .delivery import StagingCleaner, deliver
from .log_store import RingLogStore, resolve_log_path
from .note import (
    DeliveryEventPayload,
    DeliveryFinishedEvent,
    DeliveryNote,
    ScanFailedEvent,
    Settings,
    offline_identity,
)
from .pan115 import Pan115Client, Pan115Error

PLUGIN_ID = "pan-deliver"
DELIVER = "pan-deliver:deliver"
SCAN = "library.scan.start"
RECEIPT_POLL_SECONDS = 15.0
_ACTIVE_JOB_STATUSES = frozenset({"queued", "running", "retry_wait", "cancelling", "waiting", "blocked"})
_MAX_EMITTED_CACHE = 4096
logger = logging.getLogger(__name__)


class DeliveryTargetConfigError(ValueError):
    """投递目标目录或默认目录配置无效（入队前即拦截，不创建失败作业）。"""

DELIVERY_FINISHED = plugin_event(
    f"{PLUGIN_ID}.delivery-finished",
    DeliveryFinishedEvent,
    title="网盘投递终态回执",
)
SCAN_FAILED = plugin_event(
    f"{PLUGIN_ID}.scan-failed",
    ScanFailedEvent,
    title="投递后扫库失败",
)


def _extract_receipt_meta(data: dict) -> tuple[str, str, int | None, int | None]:
    note_raw = data.get("note") if isinstance(data, dict) else {}
    if not isinstance(note_raw, dict):
        note_raw = {}
    title = str(note_raw.get("title") or "")
    season = note_raw.get("season")
    episode = note_raw.get("episode")
    btih = ""
    link = str(note_raw.get("link") or "")
    if link:
        try:
            btih = offline_identity(link)[0].lower()
        except ValueError:
            btih = ""
    return (
        btih,
        title,
        int(season) if isinstance(season, int) else None,
        int(episode) if isinstance(episode, int) else None,
    )


def _format_job_error(err: object) -> str:
    if isinstance(err, dict):
        code = str(err.get("code") or "").strip()
        msg = str(err.get("message") or "").strip()
        if code and msg:
            return f"{code}: {msg}"
        return msg or code
    return str(err or "").strip()


class _ReceiptDispatcher:
    """统一终态回执分发器：覆盖 handler 终态与 queued 取消/过期/回收，同一 job_id 幂等只发一次。"""

    def __init__(self, publisher, *, log_store: RingLogStore | None = None) -> None:
        self._publisher = publisher
        self._log_store = log_store
        self._tracked: dict[str, dict] = {}
        self._emitted: dict[str, None] = {}

    def track(self, job_id: str, data: dict) -> None:
        if job_id and job_id not in self._emitted:
            self._tracked[job_id] = data

    async def emit_once(self, job_id: str, data: dict, status_text: str, error: str = "") -> bool:
        if not job_id or job_id in self._emitted:
            self._tracked.pop(job_id, None)
            return False
        self._tracked.pop(job_id, None)
        if self._publisher is None:
            return False
        self._emitted[job_id] = None
        if len(self._emitted) > _MAX_EMITTED_CACHE:
            oldest = next(iter(self._emitted))
            self._emitted.pop(oldest, None)
        btih, title, season, episode = _extract_receipt_meta(data)
        normalized = status_text if status_text in ("succeeded", "failed", "cancelled") else "failed"
        ep_label = (
            f"S{season:02d}E{episode:02d}"
            if season is not None and episode is not None
            else (f"E{episode:02d}" if episode is not None else None)
        )
        payload = DeliveryFinishedEvent(
            job_id=job_id,
            btih=btih,
            status=normalized,  # type: ignore[arg-type]
            title=title,
            season=season,
            episode=episode,
            error=error,
        )
        try:
            await self._publisher.publish(DELIVERY_FINISHED, payload)
            if self._log_store is not None:
                lvl = "INFO" if normalized == "succeeded" else ("WARNING" if normalized == "cancelled" else "ERROR")
                self._log_store.record(
                    lvl,
                    "receipt",
                    f"已发送终态回执（{normalized}）：《{title or job_id}》",
                    job_id=job_id,
                    episode=ep_label,
                    btih=btih or None,
                    error=error or None,
                )
            return True
        except Exception as exc:  # noqa: BLE001 -- 回执发布失败不能掩盖任务终态，允许下次巡检重试
            self._emitted.pop(job_id, None)
            self._tracked[job_id] = data
            logger.warning("发送投递终态回执失败（job=%s, status=%s）", job_id, normalized, exc_info=True)
            if self._log_store is not None:
                self._log_store.warning(
                    "receipt",
                    f"发送终态回执失败（{normalized}），将由巡检重试：《{title or job_id}》",
                    job_id=job_id,
                    episode=ep_label,
                    btih=btih or None,
                    error=str(exc),
                )
            return False

    async def seed_active_jobs(self, ops) -> None:
        """启动时拉取仍在排队的 pan-deliver 任务，避免重启后丢失 queued 取消监控。"""
        try:
            res = await ops.call("jobs.list", {"job_type": DELIVER, "active_only": True, "limit": 100})
        except Exception:  # noqa: BLE001
            return
        items = res.get("items") if isinstance(res, dict) else (res if isinstance(res, list) else [])
        for row in items or []:
            if not isinstance(row, dict):
                continue
            jid = str(row.get("id") or "")
            if jid and jid not in self._emitted:
                self._tracked[jid] = row.get("input_data") or {}

    async def reconcile_once(self, ops) -> int:
        """巡检已跟踪任务：凡已进入终态（含 queued 取消、过期、回收）即补发一次回执。"""
        emitted = 0
        for job_id in list(self._tracked):
            if job_id in self._emitted:
                self._tracked.pop(job_id, None)
                continue
            try:
                row = await ops.call("jobs.show", {"job_id": job_id})
            except Exception as exc:  # noqa: BLE001
                status_code = getattr(exc, "status", None)
                if status_code == 404:
                    # 任务记录已被清理/回收：按 failed 补发一次回执解除上游 pending
                    data = self._tracked.get(job_id) or {}
                    if await self.emit_once(job_id, data, "failed", "job_reaped"):
                        emitted += 1
                continue
            if not isinstance(row, dict):
                continue
            st = str(row.get("status") or "").lower()
            if not st or st in _ACTIVE_JOB_STATUSES:
                continue
            data = row.get("input_data") or self._tracked.get(job_id) or {}
            err_text = _format_job_error(row.get("error"))
            if st == "succeeded":
                target_status = "succeeded"
            elif st == "cancelled":
                target_status = "cancelled"
                err_text = err_text or "cancelled"
            else:
                target_status = "failed"
                err_text = err_text or st
            if await self.emit_once(job_id, data, target_status, err_text):
                emitted += 1
        return emitted


@plugin(
    PLUGIN_ID,
    title="网盘投递",
    inject=(HOST_OPS, PLUGIN_JOBS, PLUGIN_ROUTES, DURABLE_EVENTS, PLUGIN_EVENTS),
    permissions=(SCAN, "library.list", "library.items.list", "library.items.get", "jobs.show", "jobs.list"),
    config=Settings,
)
async def apply(ctx: Context) -> None:
    settings = ctx.config if isinstance(ctx.config, Settings) else Settings.model_validate(ctx.config or {})
    jobs = ctx.use(PLUGIN_JOBS).scoped(ctx)
    router = APIRouter()
    log_store = RingLogStore(
        resolve_log_path(ctx, PLUGIN_ID),
        level=settings.log_level,
        max_entries=settings.log_max_entries,
    )

    try:
        publisher = await ctx.use(PLUGIN_EVENTS).register(ctx, DELIVERY_FINISHED, SCAN_FAILED)
    except ValueError as exc:
        if "已经登记过" not in str(exc):
            raise
        publisher = None
        logger.warning("事件登记冲突，本实例暂不发送事件：%s", exc)
        log_store.warning("plugin", "事件登记冲突，本实例暂不发送事件", error=str(exc))

    receipts = _ReceiptDispatcher(publisher, log_store=log_store)
    staging_cleaner = StagingCleaner(settings, job_type=DELIVER, log_store=log_store)

    async def emit_scan_failed(
        *, job_id: str, title: str, library_id: int, attempts: int, error: str
    ) -> None:
        if publisher is None:
            return
        try:
            await publisher.publish(
                SCAN_FAILED,
                ScanFailedEvent(
                    job_id=job_id,
                    title=title,
                    library_id=library_id,
                    attempts=attempts,
                    error=error,
                ),
            )
        except Exception:  # noqa: BLE001 -- 可选通知，发送失败不影响任务结果
            logger.warning("发送扫库失败通知异常（job=%s）", job_id, exc_info=True)

    async def handle(job: JobContext, data: dict) -> dict:
        ops = await ctx.use(HOST_OPS).client(ctx)
        jid = str(getattr(job, "job_id", ""))
        receipts.track(jid, data)
        try:
            result = await deliver(
                job, data, settings, ops, emit_scan_failed=emit_scan_failed, log_store=log_store
            )
        except JobRetry:
            raise
        except (JobCancelled, asyncio.CancelledError) as exc:
            await receipts.emit_once(jid, data, "cancelled", str(exc) or "cancelled")
            raise
        except JobFailed as exc:
            err_msg = f"{exc.code}: {exc.message}" if getattr(exc, "code", None) else str(exc)
            await receipts.emit_once(jid, data, "failed", err_msg)
            raise
        except Exception as exc:
            await receipts.emit_once(jid, data, "failed", str(exc))
            raise
        await receipts.emit_once(jid, data, "succeeded")
        return result

    ctx.contribute(
        JOB_HANDLERS, DELIVER,
        RegisteredJobHandler(handle, frozenset({1}), title="网盘投递", max_parallel=1),
    )

    async def _validate_enqueue_target(
        target: str,
        *,
        used_default: bool,
        effective_library_id: int | None,
        note_library_id: int | None,
    ) -> None:
        if not target or target == "0":
            if used_default:
                raise DeliveryTargetConfigError(
                    "未传 target_directory_id，且插件设置「default_directory_id」未配置有效目录；"
                    "请在请求中传入 target_directory_id，或在「设置 → 插件 → 网盘投递」将 default_directory_id 设为有效的电影/电视剧（movie/tv）媒体库目录 CID"
                )
            raise DeliveryTargetConfigError(
                "投递请求中的 target_directory_id 不能为网盘根目录（0）；请传入有效的电影/电视剧（movie/tv）媒体库目录 CID"
            )
        try:
            ops = await ctx.use(HOST_OPS).client(ctx)
            libraries = await ops.call("library.list", {"scope": "all"})
        except Exception:  # noqa: BLE001 -- 宿主库列表临时不可用时由作业内 _target_libraries 兜底
            return
        if not isinstance(libraries, list):
            return
        if effective_library_id is not None:
            bad_override = next(
                (lib for lib in libraries if lib.get("id") == effective_library_id and lib.get("kind") == "video"),
                None,
            )
            if bad_override is not None:
                src_hint = "请求中的 library_id" if note_library_id is not None else "「设置 → 插件 → 网盘投递」中的 library_id"
                raise DeliveryTargetConfigError(
                    f"{src_hint} 指向 video 类型媒体库「{bad_override.get('name') or bad_override.get('id')}」(#{bad_override.get('id')})，"
                    "网盘投递仅支持电影（movie）和电视剧（tv）库；请修改为有效的 movie/tv 媒体库或留空"
                )
        for lib in libraries:
            if lib.get("kind") != "video":
                continue
            for folder in lib.get("cloud_folders") or []:
                if "115" in str(folder.get("backend") or "") and str(folder.get("remote_dir_id") or "") == target:
                    lib_label = f"「{lib.get('name') or lib.get('id')}」(#{lib.get('id')})"
                    if used_default:
                        raise DeliveryTargetConfigError(
                            f"未传 target_directory_id，回落的插件设置「default_directory_id」（CID {target}）属于 video 类型媒体库{lib_label}，"
                            "网盘投递仅支持电影（movie）和电视剧（tv）库；请在「设置 → 插件 → 网盘投递」将 default_directory_id 改为有效的 movie/tv 目录 CID（或清空），"
                            "或在请求中显式传入 target_directory_id"
                        )
                    raise DeliveryTargetConfigError(
                        f"请求中的 target_directory_id（CID {target}）属于 video 类型媒体库{lib_label}，"
                        "网盘投递仅支持电影（movie）和电视剧（tv）库；请改传有效的 movie/tv 媒体库目录 CID"
                    )

    async def enqueue_delivery(note: DeliveryNote, *, source: str = "http") -> dict:
        try:
            Pan115Client(settings.cookie_115.get_secret_value())
        except Pan115Error as exc:
            log_store.error("session", f"115 登录态无效，拒绝入队：《{note.title}》", error=str(exc))
            raise
        used_default = not bool(note.target_directory_id)
        target = (note.target_directory_id or settings.default_directory_id or "").strip()
        effective_library_id = note.library_id if note.library_id is not None else settings.library_id
        try:
            await _validate_enqueue_target(
                target,
                used_default=used_default,
                effective_library_id=effective_library_id,
                note_library_id=note.library_id,
            )
        except DeliveryTargetConfigError as exc:
            log_store.error(
                "config",
                f"目标目录配置无效，拒绝入队（source={source}）：《{note.title}》",
                dir_id=target or None,
                error=str(exc),
            )
            raise
        data = {
            "note": note.model_dump(mode="json"),
            "target_directory_id": target,
            "library_id": effective_library_id,
            "scan_after_delivery": settings.scan_after_delivery,
            "scan_delay_seconds": settings.scan_delay_seconds,
        }
        identity = offline_identity(note.link)
        fingerprint_payload = {
            "identity": list(identity),
            "target_directory_id": target,
            "directory_name": note.directory_name,
            "season": note.season,
            "library_id": effective_library_id,
            "scan_after_delivery": settings.scan_after_delivery,
        }
        fingerprint = hashlib.sha256(json.dumps(fingerprint_payload, sort_keys=True).encode()).hexdigest()
        title = note.title
        ref = await jobs.create(DELIVER, input=data, subject=title, dedupe_key=fingerprint)
        receipts.track(str(ref.id), data)
        ep_label = (
            f"S{note.season:02d}E{note.episode:02d}"
            if note.season is not None and note.episode is not None
            else (f"E{note.episode:02d}" if note.episode is not None else None)
        )
        log_store.info(
            "queue",
            f"投递作业{'已创建入队' if ref.created else '命中去重复用'}（source={source}，status={ref.status}）：《{title}》",
            job_id=str(ref.id),
            episode=ep_label,
            btih=identity[0].lower(),
            dir_id=target,
        )
        return {"job_id": ref.id, "status": ref.status, "created": ref.created, "title": title}

    async def _reconcile_loop() -> None:
        try:
            ops = await ctx.use(HOST_OPS).client(ctx)
            await receipts.seed_active_jobs(ops)
            while True:
                await asyncio.sleep(RECEIPT_POLL_SECONDS)
                if receipts._tracked:
                    await receipts.reconcile_once(ops)
                if settings.cleanup_stale_staging and staging_cleaner.is_due():
                    try:
                        await staging_cleaner.sweep_once(ops)
                    except Exception:  # noqa: BLE001
                        logger.warning("残留暂存目录清扫异常", exc_info=True)
        except asyncio.CancelledError:
            return
        except Exception:  # noqa: BLE001
            logger.warning("投递终态回执巡检协程异常退出", exc_info=True)

    task_fn = getattr(ctx, "task", None)
    if callable(task_fn):
        task_fn(_reconcile_loop(), name="receipt-reconciler")

    # 供单测直接驱动单次巡检、暂存清扫与日志校验，无需等待真实后台定时器
    handle._receipts = receipts  # type: ignore[attr-defined]
    handle._staging_cleaner = staging_cleaner  # type: ignore[attr-defined]
    handle._log_store = log_store  # type: ignore[attr-defined]

    @router.post(
        "/deliveries", status_code=status.HTTP_202_ACCEPTED, operation_id=f"plugins.{PLUGIN_ID}.deliveries.create",
    )
    async def enqueue(note: DeliveryNote) -> dict:
        try:
            return await enqueue_delivery(note, source="http")
        except (Pan115Error, DeliveryTargetConfigError) as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None

    @router.get("/logs", operation_id=f"plugins.{PLUGIN_ID}.logs", summary="查看运行日志")
    async def get_logs(
        level: str | None = Query(default=None),
        q: str | None = Query(default=None, max_length=200),
        limit: int = Query(default=100, ge=1, le=5000),
    ) -> dict:
        return log_store.query(level=level, q=q, limit=limit)

    async def handle_event(note: DeliveryNote) -> None:
        await enqueue_delivery(note, source="event")

    for event_name in settings.subscribe_events:
        event = plugin_event(event_name, DeliveryEventPayload, title=f"投递事件 {event_name}")
        ctx.on(event, handle_event, id=f"deliver:{event_name}", durable=True)

    ctx.use(PLUGIN_ROUTES).mount(ctx, router)
    log_store.info(
        "plugin",
        f"网盘投递插件已就绪（日志级别={settings.log_level}，默认目录={settings.default_directory_id or '未配置'}）",
    )
