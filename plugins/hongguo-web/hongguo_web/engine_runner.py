"""托管内置 hongguo-web Node.js 引擎的子进程管理器。

设计要点：
1. 仅监听 127.0.0.1 随机空闲端口，对外不可直接访问，所有流量经 MovieClaw 插件路由反代；
2. 兼容非隔离环境（直接写 PLUGIN_FILES 私有目录）与 Docker root 降权隔离环境（uid 65534 写 TMPDIR，
   同时把 apikeys.json（含 device_id 与链路密钥）持久化到 PLUGIN_DATA，把下载成品同步回 PLUGIN_FILES）；
3. 进程退出时经 ctx.effect 保证发送 SIGTERM / SIGKILL，不留孤儿 Node 进程；
4. 节点异常退出时按需自动拉起，并通过 PLUGIN_HEALTH 上报健康/降级状态。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx

from .config import Settings
from .media_meta import (
    MetadataCollector,
    SeriesMetadata,
    build_series_metadata,
    detect_image_ext,
    render_episode_nfo,
    render_tvshow_nfo,
)

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
ENGINE_DIR = Path(__file__).resolve().parent / "engine"
ENGINE_ENTRY = ENGINE_DIR / "server" / "src" / "main.js"
ENGINE_CONFIG = ENGINE_DIR / "server" / "config" / "config.json"

KEYSTORE_DATA_KEY = "engine_keystore"
_NODE_MAJOR_RE = re.compile(r"^v?(\d+)\.")
_RAW_EP_FILE_RE = re.compile(r"^第(\d+)集\.mp4$")
_MIN_NODE_MAJOR = 18

_COMMON_NODE_CANDIDATES = (
    "/usr/local/bin/node",
    "/usr/bin/node",
    "/opt/homebrew/bin/node",
    str(Path.home() / ".local" / "bin" / "node"),
)


class EngineUnavailableError(RuntimeError):
    """内置 Node.js 引擎尚未就绪或缺少运行环境。"""


def _probe_node(candidate: str) -> tuple[str | None, str | None, str | None]:
    """校验候选 node 路径可执行且版本 >= 18。"""
    resolved = shutil.which(candidate) if os.sep not in candidate else candidate
    if not resolved or not Path(resolved).is_file():
        return None, None, f"未找到可执行文件：{candidate}"
    try:
        proc = subprocess.run(
            [resolved, "-v"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, None, f"执行 {resolved} -v 失败：{exc}"
    version = (proc.stdout or proc.stderr or "").strip()
    match = _NODE_MAJOR_RE.match(version)
    if proc.returncode != 0 or not match:
        return None, version or None, f"无法识别 Node.js 版本输出：{version or proc.returncode}"
    major = int(match.group(1))
    if major < _MIN_NODE_MAJOR:
        return (
            None,
            version,
            f"Node.js 版本过低（{version}），hongguo-web 需要 Node.js >= {_MIN_NODE_MAJOR}",
        )
    return resolved, version, None


def find_node_binary(preferred: str = "") -> tuple[str | None, str | None, str | None]:
    """按优先级探测可用的 Node.js (>= 18) 二进制路径。"""
    tried: list[str] = []
    candidates: list[str] = []
    if preferred:
        candidates.append(preferred)
    else:
        which_node = shutil.which("node")
        if which_node:
            candidates.append(which_node)
        for path in _COMMON_NODE_CANDIDATES:
            if path not in candidates:
                candidates.append(path)

    last_error = "未在系统 PATH 或常见目录找到 Node.js（需要 Node.js >= 18）"
    last_version: str | None = None
    for cand in candidates:
        if cand in tried:
            continue
        tried.append(cand)
        binary, version, err = _probe_node(cand)
        if binary:
            return binary, version, None
        if version:
            last_version = version
        if err:
            last_error = err
    return None, last_version, last_error


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _dir_writable(path: Path) -> bool:
    """实际探测当前进程 uid 对目录是否拥有创建/删除文件权限。"""
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / f".write-probe-{os.getpid()}"
        probe.write_bytes(b"ok")
        probe.unlink()
        return True
    except OSError:
        return False


class EngineManager:
    """管理 hongguo-web Node.js 子进程、内部 HTTP 连接池与状态持久化。"""

    def __init__(
        self,
        settings: Settings,
        *,
        store: Any,
        files: Any,
        health: Any,
        logger: logging.Logger,
    ) -> None:
        self.settings = settings
        self._store = store
        self._files = files
        self._health = health
        self._logger = logger

        self._lock = asyncio.Lock()
        self._proc: asyncio.subprocess.Process | None = None
        self._log_task: asyncio.Task[None] | None = None
        self._client: httpx.AsyncClient | None = None

        self.node_bin: str | None = None
        self.node_version: str | None = None
        self.port: int | None = None
        self.api_key: str = ""
        self.admin_token: str = ""
        self.last_error: str | None = None
        self.started_at: float | None = None

        self.workspace_mode: str = "uninitialized"
        self.work_dir: Path | None = None
        self.cache_dir: Path | None = None
        self.download_dir: Path | None = None
        self.raw_download_dir: Path | None = None
        self._mirror_downloads: bool = False
        self._mirrored_files: set[tuple[str, int]] = set()
        self._last_keystore_raw: str = ""
        self._stopping: bool = False

        # 媒体库元数据收集、下载任务上下文与后台整理任务
        self.metadata_collector = MetadataCollector()
        self._task_meta: dict[str, SeriesMetadata] = {}
        self._task_synced_eps: dict[str, set[int]] = {}
        self._task_poster_file: dict[str, str | None] = {}
        self._task_show_ready: set[str] = set()
        self._task_sync_locks: dict[str, asyncio.Lock] = {}
        self._download_watchers: dict[str, asyncio.Task[None]] = {}

    @property
    def base_url(self) -> str:
        if not self.port:
            raise EngineUnavailableError("引擎尚未监听端口")
        return f"http://127.0.0.1:{self.port}"

    @property
    def running(self) -> bool:
        return (
            self._proc is not None
            and self._proc.returncode is None
            and self.port is not None
            and bool(self.api_key)
        )

    @property
    def keystore_path(self) -> Path | None:
        if self.work_dir is None:
            return None
        return self.work_dir / "server" / "config" / "apikeys.json"

    async def _report_health(self, ok: bool, message: str) -> None:
        if self._health is None:
            return
        with contextlib.suppress(Exception):
            if ok:
                await self._health.ok("engine", message)
            else:
                await self._health.degraded("engine", message)

    async def _prepare_workspace(self) -> None:
        """确定可写的运行目录、缓存目录与下载目录。"""
        if self.work_dir is not None:
            return

        private_runtime: Path | None = None
        private_downloads: Path | None = None
        if self._files is not None:
            with contextlib.suppress(Exception):
                private_runtime = Path(self._files.path("plugin", "runtime"))
                private_downloads = Path(self._files.path("plugin", "downloads"))
                await self._files.makedirs(str(private_runtime))
                await self._files.makedirs(str(private_downloads))

        if private_runtime is not None and _dir_writable(private_runtime):
            self.workspace_mode = "direct"
            self.work_dir = private_runtime
            self._mirror_downloads = False
            if self.settings.download_dir:
                custom = Path(self.settings.download_dir)
                if _dir_writable(custom):
                    self.download_dir = custom
                else:
                    self._logger.warning(
                        "自定义下载目录不可写（%s），回落到插件私有目录 %s",
                        custom,
                        private_downloads,
                    )
                    self.download_dir = private_downloads or (private_runtime / "downloads")
            else:
                self.download_dir = private_downloads or (private_runtime / "downloads")
        else:
            # Docker root 隔离场景（uid 65534）：TMPDIR 是宿主为该插件分配的专属可写目录
            self.workspace_mode = "isolated"
            self.work_dir = Path(tempfile.gettempdir()) / "hongguo-web-runtime"
            self.work_dir.mkdir(parents=True, exist_ok=True)
            if self.settings.download_dir and _dir_writable(Path(self.settings.download_dir)):
                self.download_dir = Path(self.settings.download_dir)
                self._mirror_downloads = False
            else:
                self.download_dir = self.work_dir / "downloads"
                self.download_dir.mkdir(parents=True, exist_ok=True)
                self._mirror_downloads = self._files is not None

        self.cache_dir = self.work_dir / "stream-cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        # 开启海报与 NFO 生成时，Node 引擎先落盘到临时暂存目录，再由 Python 层统一整理为
        # MovieClaw 电视剧目录结构（剧名 (年份)/Season NN/剧名 - SxxEyy.mp4 + NFO + poster），
        # 避免媒体库扫库扫到中间态「第N集.mp4」或产生重复文件。
        if self.settings.generate_media_metadata:
            self.raw_download_dir = self.work_dir / "raw-downloads"
            self.raw_download_dir.mkdir(parents=True, exist_ok=True)
        else:
            self.raw_download_dir = self.download_dir
        (self.work_dir / "server" / "config").mkdir(parents=True, exist_ok=True)

    async def _restore_keystore(self) -> None:
        """启动前把 PLUGIN_DATA 中持久化的 apikeys.json（含 device_id）还原到运行目录。"""
        ks_path = self.keystore_path
        if ks_path is None or self._store is None:
            return
        if ks_path.is_file() and ks_path.stat().st_size > 2:
            with contextlib.suppress(OSError):
                self._last_keystore_raw = ks_path.read_text("utf-8")
            return
        try:
            saved = await self._store.get(KEYSTORE_DATA_KEY)
        except Exception as exc:  # noqa: BLE001
            self._logger.warning("读取持久化 keystore 失败：%s", exc)
            return
        if isinstance(saved, dict) and saved:
            raw = json.dumps(saved, ensure_ascii=False, indent=2)
            ks_path.parent.mkdir(parents=True, exist_ok=True)
            ks_path.write_text(raw, encoding="utf-8")
            self._last_keystore_raw = raw

    async def sync_keystore(self) -> None:
        """把最新的 apikeys.json（device_id / keys / admin_token）同步回 PLUGIN_DATA。"""
        ks_path = self.keystore_path
        if ks_path is None or not ks_path.is_file():
            return
        try:
            raw = ks_path.read_text("utf-8")
        except OSError:
            return
        if not raw.strip() or raw == self._last_keystore_raw:
            return
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return
        if not isinstance(data, dict):
            return
        if data.get("admin_token"):
            self.admin_token = str(data["admin_token"])
        self._last_keystore_raw = raw
        if self._store is not None:
            with contextlib.suppress(Exception):
                await self._store.set(KEYSTORE_DATA_KEY, data, secret=True)

    def _build_env(self, port: int) -> dict[str, str]:
        assert self.work_dir is not None
        assert self.cache_dir is not None
        assert self.download_dir is not None

        env = dict(os.environ)
        env.update(
            {
                "BIND_HOST": "127.0.0.1",
                "PORT": str(port),
                "HG_OPEN_BROWSER": "0",
                "RATE_PER_MIN": "600",
                "HONGGUO_CONFIG": str(ENGINE_CONFIG),
                "HONGGUO_DATA_DIR": str(self.work_dir),
                "HONGGUO_STREAM_CACHE": str(self.cache_dir),
                "HONGGUO_DOWNLOAD_DIR": str(self.raw_download_dir or self.download_dir),
                "HONGGUO_CACHE_MAX_FILES": str(self.settings.cache_max_files),
                "HONGGUO_DOWNLOAD_CONCURRENCY": str(self.settings.download_concurrency),
                "HG_THROTTLE_MS": str(self.settings.throttle_ms),
                "HONGGUO_TRANSCODE": self.settings.transcode,
                "WEB_DIR": str(PLUGIN_ROOT / "web"),
            }
        )
        if self.settings.ffmpeg_path:
            env["HONGGUO_FFMPEG"] = self.settings.ffmpeg_path
        else:
            env.pop("HONGGUO_FFMPEG", None)
        if self.settings.device_id:
            env["HONGGUO_DEVICE_ID"] = self.settings.device_id
        else:
            env.pop("HONGGUO_DEVICE_ID", None)
        return env

    async def _pump_logs(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="replace").rstrip()
            if text:
                self._logger.info("[hongguo-engine] %s", text)

    async def ensure_ready(self) -> None:
        """确保内置 Node.js 引擎正在运行且完成引导；失败时抛出 EngineUnavailableError。"""
        if self.running:
            return
        async with self._lock:
            if self.running:
                return
            if self._stopping:
                raise EngineUnavailableError("插件正在停止")
            await self._start_locked()

    async def _start_locked(self) -> None:
        await self._terminate_proc()

        if not ENGINE_ENTRY.is_file():
            self.last_error = f"缺少内置引擎入口文件：{ENGINE_ENTRY}"
            await self._report_health(False, self.last_error)
            raise EngineUnavailableError(self.last_error)

        node_bin, node_version, err = await asyncio.to_thread(
            find_node_binary, self.settings.node_path
        )
        if not node_bin:
            self.last_error = err or "未找到可用的 Node.js 运行时（需 >= 18）"
            await self._report_health(False, self.last_error)
            raise EngineUnavailableError(self.last_error)

        self.node_bin = node_bin
        self.node_version = node_version
        await self._prepare_workspace()
        await self._restore_keystore()

        port = _pick_free_port()
        env = self._build_env(port)

        self._logger.info(
            "启动红果短剧引擎：node=%s (%s) port=%d mode=%s",
            node_bin,
            node_version,
            port,
            self.workspace_mode,
        )
        proc = await asyncio.create_subprocess_exec(
            node_bin,
            str(ENGINE_ENTRY),
            cwd=str(self.work_dir),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        self._proc = proc
        self.port = port
        self._log_task = asyncio.create_task(self._pump_logs(proc), name="hongguo-engine-logs")

        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=5.0, read=120.0, write=30.0, pool=10.0),
                follow_redirects=False,
                trust_env=False,
            )

        deadline = time.monotonic() + 15.0
        ready_error = "等待红果短剧引擎就绪超时"
        while time.monotonic() < deadline:
            if proc.returncode is not None:
                ready_error = f"红果短剧引擎异常退出（exit={proc.returncode}）"
                break
            try:
                resp = await self._client.get(f"http://127.0.0.1:{port}/health", timeout=2.0)
                if resp.status_code == 200:
                    key_resp = await self._client.get(
                        f"http://127.0.0.1:{port}/api-key", timeout=2.0
                    )
                    if key_resp.status_code == 200:
                        payload = key_resp.json()
                        key = str(payload.get("api_key") or "")
                        if key:
                            self.api_key = key
                            self.last_error = None
                            self.started_at = time.time()
                            await self.sync_keystore()
                            await self._report_health(
                                True,
                                f"引擎已就绪（Node {node_version}，模式 {self.workspace_mode}）",
                            )
                            return
            except (httpx.HTTPError, ValueError):
                pass
            await asyncio.sleep(0.15)

        await self._terminate_proc()
        self.last_error = ready_error
        await self._report_health(False, ready_error)
        raise EngineUnavailableError(ready_error)

    async def restart(self) -> dict[str, Any]:
        async with self._lock:
            await self._start_locked()
        return self.status_snapshot()

    async def _terminate_proc(self) -> None:
        proc, self._proc = self._proc, None
        log_task, self._log_task = self._log_task, None
        self.port = None
        self.api_key = ""

        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()

        if log_task is not None:
            log_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await log_task

    async def stop(self) -> None:
        self._stopping = True
        watchers = list(self._download_watchers.values())
        self._download_watchers.clear()
        for task in watchers:
            task.cancel()
        for task in watchers:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        async with self._lock:
            await self.sync_keystore()
            await self._terminate_proc()
            client, self._client = self._client, None
            if client is not None:
                await client.aclose()

    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=5.0, read=120.0, write=30.0, pool=10.0),
                follow_redirects=False,
                trust_env=False,
            )
        return self._client

    def cache_stats(self) -> dict[str, Any]:
        if self.cache_dir is None or not self.cache_dir.is_dir():
            return {"files": 0, "bytes": 0, "dir": str(self.cache_dir or "")}
        files = 0
        total = 0
        for entry in self.cache_dir.iterdir():
            if entry.is_file():
                files += 1
                with contextlib.suppress(OSError):
                    total += entry.stat().st_size
        return {"files": files, "bytes": total, "dir": str(self.cache_dir)}

    def clear_cache(self) -> dict[str, Any]:
        if self.cache_dir is None or not self.cache_dir.is_dir():
            return {"removed": 0, "freed_bytes": 0}
        removed = 0
        freed = 0
        for entry in list(self.cache_dir.iterdir()):
            if not entry.is_file():
                continue
            size = 0
            with contextlib.suppress(OSError):
                size = entry.stat().st_size
            try:
                entry.unlink()
                removed += 1
                freed += size
            except OSError:
                pass
        return {"removed": removed, "freed_bytes": freed}

    def _output_downloads_root(self) -> str:
        if self._mirror_downloads and self._files is not None:
            return str(self._files.path("plugin", "downloads"))
        return str(self.download_dir or "")

    async def _write_output_bytes(self, rel_parts: tuple[str, ...], data: bytes) -> Path:
        """统一落盘字节内容到最终下载目录（兼容直写与隔离模式 PLUGIN_FILES）。"""
        if self._mirror_downloads and self._files is not None:
            if len(rel_parts) > 1:
                parent_dir = self._files.path("plugin", "downloads", *rel_parts[:-1])
                await self._files.makedirs(parent_dir)
            dst_path = self._files.path("plugin", "downloads", *rel_parts)
            dst_fp = await self._files.open(dst_path, "wb")
            try:
                dst_fp.write(data)
            finally:
                dst_fp.close()
            return Path(dst_path)

        assert self.download_dir is not None
        dst = self.download_dir.joinpath(*rel_parts)
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + ".part")
        await asyncio.to_thread(tmp.write_bytes, data)
        await asyncio.to_thread(os.replace, tmp, dst)
        return dst

    async def _copy_output_file(self, src: Path, rel_parts: tuple[str, ...]) -> Path:
        """统一复制视频成品到最终下载目录（兼容直写与隔离模式 PLUGIN_FILES）。"""
        if self._mirror_downloads and self._files is not None:
            if len(rel_parts) > 1:
                parent_dir = self._files.path("plugin", "downloads", *rel_parts[:-1])
                await self._files.makedirs(parent_dir)
            dst_path = self._files.path("plugin", "downloads", *rel_parts)
            with src.open("rb") as src_fp:
                dst_fp = await self._files.open(dst_path, "wb")
                try:
                    while True:
                        chunk = src_fp.read(256 * 1024)
                        if not chunk:
                            break
                        dst_fp.write(chunk)
                finally:
                    dst_fp.close()
            return Path(dst_path)

        assert self.download_dir is not None
        dst = self.download_dir.joinpath(*rel_parts)
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + ".part")
        await asyncio.to_thread(shutil.copy2, src, tmp)
        await asyncio.to_thread(os.replace, tmp, dst)
        return dst

    async def prepare_download_metadata(
        self,
        series_id: str,
        *,
        extra_hints: dict[str, Any] | None = None,
    ) -> SeriesMetadata:
        """在下载开始时收集并组装完整剧集元数据（/episodes + 缓存的榜单/搜索/分享提示）。"""
        sid = str(series_id or "").strip()
        hints = self.metadata_collector.get(sid)
        if isinstance(extra_hints, dict):
            for k, v in extra_hints.items():
                if v not in (None, "", []):
                    hints[k] = v

        ep_payload: dict[str, Any] | None = None
        if sid and self.running:
            headers = {"x-api-key": self.api_key} if self.api_key else {}
            try:
                resp = await self.client().get(
                    f"{self.base_url}/episodes",
                    params={"series_id": sid},
                    headers=headers,
                    timeout=15.0,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, dict):
                        ep_payload = data
                        self.metadata_collector.ingest_response("/episodes", data)
            except (httpx.HTTPError, ValueError) as exc:
                self._logger.warning("获取下载元数据 /episodes 失败（series_id=%s）：%s", sid, exc)

        return build_series_metadata(sid or "unknown", episodes_payload=ep_payload, cached_hints=hints)

    def register_download_task(self, task_id: str, meta: SeriesMetadata) -> None:
        tid = str(task_id or "").strip()
        if not tid:
            return
        self._task_meta[tid] = meta
        while len(self._task_meta) > 100:
            oldest = next(iter(self._task_meta))
            if oldest == tid:
                break
            self._task_meta.pop(oldest, None)
            self._task_synced_eps.pop(oldest, None)
            self._task_poster_file.pop(oldest, None)
            self._task_show_ready.discard(oldest)
            self._task_sync_locks.pop(oldest, None)

    async def fetch_poster_bytes(self, meta: SeriesMetadata) -> tuple[bytes, str] | None:
        """通过内置引擎 /img 代理抓取真实海报图片，按魔数校验，取不到返回 None。"""
        candidates = meta.cover_candidates()
        if not candidates or not self.running:
            return None
        headers = {"x-api-key": self.api_key} if self.api_key else {}
        client = self.client()
        for url in candidates:
            try:
                resp = await client.get(
                    f"{self.base_url}/img",
                    params={"url": url},
                    headers=headers,
                    timeout=20.0,
                )
            except httpx.HTTPError as exc:
                self._logger.warning("拉取剧集海报失败（%s）：%s", meta.show_title, exc)
                continue
            if resp.status_code != 200:
                continue
            ext = detect_image_ext(resp.content)
            if ext is not None:
                return resp.content, ext
        return None

    async def _ensure_show_assets(self, task_id: str, meta: SeriesMetadata) -> str | None:
        """为剧集目录落盘真实海报与 tvshow.nfo（海报取不到绝不写空文件或空引用）。"""
        if task_id in self._task_show_ready:
            return self._task_poster_file.get(task_id)

        poster_filename: str | None = None
        poster = await self.fetch_poster_bytes(meta)
        if poster is not None:
            poster_bytes, ext = poster
            poster_filename = f"poster{ext}"
            season_poster = f"season{meta.season:02d}-poster{ext}"
            try:
                await self._write_output_bytes((meta.show_dir_name, poster_filename), poster_bytes)
                await self._write_output_bytes((meta.show_dir_name, season_poster), poster_bytes)
            except Exception as exc:  # noqa: BLE001
                self._logger.warning("写出剧集海报失败（%s）：%s", meta.show_title, exc)
                poster_filename = None

        nfo_xml = render_tvshow_nfo(meta, poster_filename=poster_filename).encode("utf-8")
        try:
            await self._write_output_bytes((meta.show_dir_name, "tvshow.nfo"), nfo_xml)
            self._task_poster_file[task_id] = poster_filename
            self._task_show_ready.add(task_id)
        except Exception as exc:  # noqa: BLE001
            self._logger.warning("写出 tvshow.nfo 失败（%s）：%s", meta.show_title, exc)
        return poster_filename

    async def _mirror_legacy_mp4s(self, task: dict[str, Any]) -> None:
        """关闭媒体库元数据时，保持隔离模式下的纯 mp4 平铺镜像同步（不碰 .nfo / 图片）。"""
        if not self._mirror_downloads or self._files is None:
            return
        raw_dir = task.get("dir")
        if not raw_dir:
            return
        src_dir = Path(str(raw_dir))
        if not src_dir.is_dir():
            return
        series_folder = src_dir.name
        dst_dir = self._files.path("plugin", "downloads", series_folder)
        with contextlib.suppress(Exception):
            await self._files.makedirs(dst_dir)

        for entry in sorted(src_dir.iterdir()):
            if not entry.is_file() or not entry.name.endswith(".mp4"):
                continue
            try:
                size = entry.stat().st_size
            except OSError:
                continue
            sig = (str(entry), size)
            if sig in self._mirrored_files:
                continue
            try:
                await self._copy_output_file(entry, (series_folder, entry.name))
                self._mirrored_files.add(sig)
            except Exception as exc:  # noqa: BLE001
                self._logger.warning("同步下载文件到插件私有目录失败（%s）：%s", entry.name, exc)

    async def sync_download_task(self, task_payload: dict[str, Any]) -> dict[str, Any]:
        """整理下载产物：按开关落盘 MovieClaw 电视剧目录结构 + 海报 + NFO，并补全回执信息。"""
        if not isinstance(task_payload, dict):
            return task_payload
        task = task_payload.get("task")
        if not isinstance(task, dict):
            return task_payload

        if not self.settings.generate_media_metadata:
            await self._mirror_legacy_mp4s(task)
            task["media_metadata"] = {"enabled": False}
            return task_payload

        task_id = str(task.get("id") or task.get("series_id") or task.get("dir") or "default")
        lock = self._task_sync_locks.setdefault(task_id, asyncio.Lock())
        async with lock:
            meta = self._task_meta.get(task_id)
            if meta is None:
                raw_title = str(task.get("title") or "").strip()
                raw_dir_name = Path(str(task.get("dir") or "")).name
                extra_hints = {"title": raw_title or raw_dir_name} if (raw_title or raw_dir_name) else None
                meta = await self.prepare_download_metadata(
                    str(task.get("series_id") or raw_title or raw_dir_name or "unknown"),
                    extra_hints=extra_hints,
                )
                self.register_download_task(task_id, meta)

            synced = self._task_synced_eps.setdefault(task_id, set())
            raw_dir = task.get("dir")
            src_dir = Path(str(raw_dir)) if raw_dir else None

            if src_dir is not None and src_dir.is_dir():
                # 仅认引擎写出的成品「第N集.mp4」，绝不把 .part / .nfo / 图片当视频处理
                matched_eps: list[tuple[int, Path]] = []
                for entry in sorted(src_dir.iterdir()):
                    if not entry.is_file():
                        continue
                    m = _RAW_EP_FILE_RE.match(entry.name)
                    if not m:
                        continue
                    ep_idx = int(m.group(1))
                    if ep_idx > 0 and ep_idx not in synced:
                        matched_eps.append((ep_idx, entry))

                if matched_eps:
                    await self._ensure_show_assets(task_id, meta)
                    for ep_idx, src_entry in matched_eps:
                        video_rel = meta.episode_rel_parts(ep_idx, ".mp4")
                        nfo_rel = meta.episode_rel_parts(ep_idx, ".nfo")
                        try:
                            dst_video = await self._copy_output_file(src_entry, video_rel)
                            ep_nfo_bytes = render_episode_nfo(meta, ep_idx).encode("utf-8")
                            await self._write_output_bytes(nfo_rel, ep_nfo_bytes)
                            synced.add(ep_idx)
                            # 清理暂存原始「第N集.mp4」，避免与整理后的 SxxEyy.mp4 重复入库
                            if src_entry.resolve() != dst_video.resolve():
                                with contextlib.suppress(OSError):
                                    src_entry.unlink()
                        except Exception as exc:  # noqa: BLE001
                            self._logger.warning(
                                "整理分集与生成 NFO 失败（%s 第%d集）：%s",
                                meta.show_title,
                                ep_idx,
                                exc,
                            )

                # 任务结束且暂存目录已空时回收空目录
                if task.get("status") != "running" and self.raw_download_dir is not None:
                    with contextlib.suppress(OSError, ValueError):
                        src_dir.resolve().relative_to(self.raw_download_dir.resolve())
                        if not any(src_dir.iterdir()):
                            src_dir.rmdir()

            show_dir_display = (
                self._files.path("plugin", "downloads", meta.show_dir_name)
                if self._mirror_downloads and self._files is not None
                else str((self.download_dir / meta.show_dir_name) if self.download_dir else meta.show_dir_name)
            )
            task["dir"] = show_dir_display
            task["media_metadata"] = {
                "enabled": True,
                "show_title": meta.show_title,
                "year": meta.year,
                "season": meta.season,
                "show_dir": meta.show_dir_name,
                "season_dir": meta.season_dir_name,
                "poster": self._task_poster_file.get(task_id),
                "tvshow_nfo": "tvshow.nfo" if task_id in self._task_show_ready else None,
                "episodes_synced": sorted(synced),
            }
        return task_payload

    async def mirror_task_downloads(self, task_payload: dict[str, Any]) -> None:
        """兼容旧调用入口：委派到 sync_download_task。"""
        await self.sync_download_task(task_payload)

    def watch_download_task(self, task_id: str) -> None:
        """后台持续跟踪下载任务，确保即使前端关闭页面也能完成整理、海报与 NFO 落盘。"""
        tid = str(task_id or "").strip()
        if not tid or self._stopping:
            return
        existing = self._download_watchers.get(tid)
        if existing is not None and not existing.done():
            return

        async def _watch() -> None:
            try:
                while not self._stopping and self.running:
                    await asyncio.sleep(1.0)
                    if self._stopping or not self.running:
                        break
                    headers = {"x-api-key": self.api_key} if self.api_key else {}
                    try:
                        resp = await self.client().get(
                            f"{self.base_url}/download/task",
                            params={"id": tid},
                            headers=headers,
                            timeout=10.0,
                        )
                    except httpx.HTTPError:
                        continue
                    if resp.status_code != 200:
                        if resp.status_code == 404:
                            break
                        continue
                    try:
                        payload = resp.json()
                    except ValueError:
                        continue
                    await self.sync_download_task(payload)
                    task_obj = payload.get("task") if isinstance(payload, dict) else None
                    if not isinstance(task_obj, dict) or task_obj.get("status") != "running":
                        break
            except asyncio.CancelledError:
                raise
            finally:
                if self._download_watchers.get(tid) is asyncio.current_task():
                    self._download_watchers.pop(tid, None)

        self._download_watchers[tid] = asyncio.create_task(
            _watch(), name=f"hongguo-dl-watch-{tid}"
        )

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "pid": self._proc.pid if self._proc is not None and self._proc.returncode is None else None,
            "node_bin": self.node_bin,
            "node_version": self.node_version,
            "workspace_mode": self.workspace_mode,
            "download_dir": self._output_downloads_root(),
            "generate_media_metadata": self.settings.generate_media_metadata,
            "cache": self.cache_stats(),
            "started_at": self.started_at,
            "last_error": self.last_error,
        }
