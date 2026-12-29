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
    infer_season_with_base,
    inject_tmdb_id_into_tvshow_nfo,
    normalize_match_title,
    parse_show_and_season,
    pick_tmdb_tv_id,
    read_tvshow_nfo_info,
    read_tvshow_nfo_tmdb_id,
    render_episode_nfo,
    render_tvshow_nfo,
    sanitize_filename,
    split_show_dir_name,
    update_episode_nfo_season,
)

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
ENGINE_DIR = Path(__file__).resolve().parent / "engine"
ENGINE_ENTRY = ENGINE_DIR / "server" / "src" / "main.js"
ENGINE_CONFIG = ENGINE_DIR / "server" / "config" / "config.json"

KEYSTORE_DATA_KEY = "engine_keystore"
DOWNLOAD_DIR_DATA_KEY = "download_dir_override"
DOWNLOAD_SERIES_INDEX_KEY = "downloaded_series_index"
_LOCAL_DOWNLOADS_TTL_S = 15.0
_NODE_MAJOR_RE = re.compile(r"^v?(\d+)\.")
_RAW_EP_FILE_RE = re.compile(r"^第(\d+)集\.mp4$")
_ORGANIZED_EP_RE = re.compile(r"S(\d{2})E(\d+)\.mp4$", re.IGNORECASE)
_ORGANIZED_STEM_RE = re.compile(r"^(?P<prefix>.+?\s*-\s*)S(?P<season>\d{2})E(?P<ep>\d+)(?P<tail>.*)$", re.IGNORECASE)
_SEASON_DIR_RE = re.compile(r"^Season\s+(\d{1,2})$", re.IGNORECASE)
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
        host_ops: Any = None,
    ) -> None:
        self.settings = settings
        self._store = store
        self._files = files
        self._health = health
        self._logger = logger
        self._host_ops = host_ops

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
        self._default_download_root: Path | None = None
        self._selected_download_dir: str = settings.download_dir
        self._download_dir_override_loaded: bool = False
        self.output_download_root: Path | None = None
        self._use_plugin_files_for_output: bool = False
        self.download_dir_error: str | None = None
        self._mirror_downloads: bool = False
        self._mirrored_files: set[tuple[str, int]] = set()
        self._last_keystore_raw: str = ""
        self._stopping: bool = False

        # 媒体库元数据收集、下载任务上下文与后台整理任务
        self.metadata_collector = MetadataCollector()
        self._task_meta: dict[str, SeriesMetadata] = {}
        self._task_synced_eps: dict[str, set[int]] = {}
        self._task_poster_file: dict[str, str | None] = {}
        self._task_poster_blob: dict[str, tuple[bytes, str] | None] = {}
        self._task_ep_poster_written: set[str] = set()
        self._task_show_ready: set[str] = set()
        self._task_sync_locks: dict[str, asyncio.Lock] = {}
        self._download_watchers: dict[str, asyncio.Task[None]] = {}
        self._tmdb_id_cache: dict[tuple[str, int | None], int | None] = {}
        self._series_download_index: dict[str, dict[str, Any]] = {}
        self._series_index_loaded: bool = False
        self._local_downloads_cache: tuple[float, str, dict[str, Any]] | None = None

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

    async def _report_health(self, ok: bool, message: str, *, key: str = "engine") -> None:
        if self._health is None:
            return
        with contextlib.suppress(Exception):
            if ok:
                await self._health.ok(key, message)
            else:
                await self._health.degraded(key, message)

    async def _load_download_dir_override(self) -> None:
        """同步用户在目录选择器中保存的下载目录（与设置页 download_dir 协调生效）。"""
        if self._download_dir_override_loaded:
            return
        self._download_dir_override_loaded = True
        self._selected_download_dir = self.settings.download_dir
        if self._store is None:
            return
        saved = None
        with contextlib.suppress(Exception):
            saved = await self._store.get(DOWNLOAD_DIR_DATA_KEY)
        if not isinstance(saved, dict):
            return
        based_on = saved.get("based_on_setting")
        if isinstance(based_on, dict):
            based_dir = str(based_on.get("dir") or "").strip()
        else:
            based_dir = str(based_on or "").strip()
        # 若用户在 MovieClaw 设置页修改了 download_dir，则以设置页新值为准；
        # 否则沿用目录选择器最近保存的路径。
        if based_dir == self.settings.download_dir:
            self._selected_download_dir = str(saved.get("selected") or "").strip()

    async def _probe_plugin_files_writable(self, target: str) -> tuple[bool, str | None]:
        """探测目标目录是否已获 PLUGIN_FILES 写授权且宿主可建目录。"""
        if self._files is None:
            return False, "PLUGIN_FILES 不可用"
        try:
            await self._files.makedirs(target)
            return True, None
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)

    async def _discover_writable_dirs(self) -> list[dict[str, Any]]:
        """枚举当前已授权且可写的目录入口（供目录选择器快捷跳转，不绑定特定媒体库逻辑）。"""
        seen_paths: set[str] = set()
        if self._default_download_root is not None:
            seen_paths.add(str(self._default_download_root))

        candidates: list[tuple[str, str, str]] = []
        if self._host_ops is not None:
            try:
                raw_libs = await asyncio.wait_for(
                    self._host_ops.call("library.list", {"scope": "all"}),
                    timeout=5.0,
                )
                libs = (
                    raw_libs.get("data", raw_libs)
                    if isinstance(raw_libs, dict)
                    else raw_libs
                )
                if isinstance(libs, list):
                    for lib in libs:
                        if not isinstance(lib, dict):
                            continue
                        lib_name = str(lib.get("name") or "").strip()
                        lib_kind = str(lib.get("kind") or "").strip().lower()
                        roots = lib.get("root_paths") or []
                        if not roots and lib.get("primary_root"):
                            roots = [lib["primary_root"]]
                        for raw_root in roots:
                            root_str = str(raw_root or "").strip()
                            if not root_str or not Path(root_str).is_absolute():
                                continue
                            candidates.append((root_str, lib_name, lib_kind))
            except Exception as exc:  # noqa: BLE001
                self._logger.warning("查询可写目录候选失败：%s", exc)

        candidates.sort(key=lambda row: row[0].casefold())
        result: list[dict[str, Any]] = []
        for root_str, hint, lib_kind in candidates:
            if root_str in seen_paths:
                continue
            writable = False
            if self._files is not None:
                ok, _ = await self._probe_plugin_files_writable(root_str)
                writable = ok
            if not writable:
                writable = _dir_writable(Path(root_str))
            if not writable:
                continue
            seen_paths.add(root_str)
            result.append(
                {
                    "path": root_str,
                    "resolved_path": root_str,
                    "label": f"{root_str}（{hint}）" if hint else root_str,
                    "hint": hint,
                    "library_kind": lib_kind,
                    "writable": True,
                }
            )
        return result

    async def _library_kind_notice_for_path(self, target_path: Path) -> str | None:
        """若所选目录归属 MovieClaw「其他（video）」库，返回友好说明（不影响落盘目录结构）。"""
        if self._host_ops is None:
            return None
        try:
            raw_libs = await asyncio.wait_for(
                self._host_ops.call("library.list", {"scope": "all"}),
                timeout=3.0,
            )
        except Exception:  # noqa: BLE001
            return None
        libs = raw_libs.get("data", raw_libs) if isinstance(raw_libs, dict) else raw_libs
        if not isinstance(libs, list):
            return None
        resolved_target = Path(os.path.normpath(str(target_path)))
        matched_video_lib: str | None = None
        for lib in libs:
            if not isinstance(lib, dict):
                continue
            kind = str(lib.get("kind") or "").strip().lower()
            roots = lib.get("root_paths") or []
            if not roots and lib.get("primary_root"):
                roots = [lib["primary_root"]]
            for raw_root in roots:
                root_str = str(raw_root or "").strip()
                if not root_str or not Path(root_str).is_absolute():
                    continue
                root_p = Path(os.path.normpath(root_str))
                if resolved_target == root_p or resolved_target.is_relative_to(root_p):
                    if kind == "tv":
                        return None
                    if kind == "video":
                        matched_video_lib = str(lib.get("name") or "其他").strip()
        if matched_video_lib is not None:
            return (
                f"提示：插件下载产物会严格按「剧名 (年份)/Season 01/剧名 - S01E01.mp4」+ poster.jpg + tvshow.nfo 整理落盘。"
                f"但该目录当前在 MovieClaw 中建为「其他」类型媒体库（{matched_video_lib}），"
                "MovieClaw 的「其他」库按单文件逐集平铺展示、不会按剧集聚合；"
                "如需在 MovieClaw 媒体库里按剧聚合选集与展示海报，建议将该目录建为「剧集」类型媒体库。"
            )
        return None

    async def check_download_dir(self, candidate: str) -> dict[str, Any]:
        """只读校验某个目录路径是否可写（供目录浏览器实时提示，不改动当前生效配置）。"""
        await self._prepare_workspace_base()
        cleaned = str(candidate or "").strip()
        if not cleaned:
            assert self._default_download_root is not None
            return {
                "ok": True,
                "path": "",
                "resolved_path": str(self._default_download_root),
                "writable": True,
                "via": "plugin_files" if (self.workspace_mode == "isolated" and self._files is not None) else "direct",
                "error": None,
                "notice": None,
            }

        target_path = Path(cleaned)
        if not target_path.is_absolute():
            return {
                "ok": True,
                "path": cleaned,
                "resolved_path": cleaned,
                "writable": False,
                "via": "invalid",
                "error": f"目录必须为绝对路径（当前为「{cleaned}」）",
                "notice": None,
            }

        pf_err: str | None = None
        if self._files is not None:
            # 仅对已存在目录调用 makedirs（no-op 且会触发宿主 check(write=True) 鉴权）；
            # 若目录尚未创建，向上校验最近存在的祖先目录，避免浏览时误建目录。
            probe = target_path
            while not probe.exists() and probe != probe.parent:
                probe = probe.parent
            ok, pf_err = await self._probe_plugin_files_writable(str(probe))
            if ok:
                notice = await self._library_kind_notice_for_path(target_path)
                return {
                    "ok": True,
                    "path": cleaned,
                    "resolved_path": cleaned,
                    "writable": True,
                    "via": "plugin_files",
                    "error": None,
                    "notice": notice,
                }

        probe = target_path
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        if probe.is_dir() and _dir_writable(probe):
            notice = await self._library_kind_notice_for_path(target_path)
            return {
                "ok": True,
                "path": cleaned,
                "resolved_path": cleaned,
                "writable": True,
                "via": "direct",
                "error": None,
                "notice": notice,
            }

        detail = f"（{pf_err}）" if pf_err else ""
        return {
            "ok": True,
            "path": cleaned,
            "resolved_path": cleaned,
            "writable": False,
            "via": "invalid",
            "error": (
                f"该目录当前无写入权限或未获授权：{cleaned}{detail}。"
                "隔离模式下仅可写入插件私有目录、或已授权目录及其子目录。"
            ),
            "notice": None,
        }

    async def resolve_output_download_dir(
        self,
        override_path: str | None = None,
    ) -> tuple[Path | None, str | None]:
        """解析并校验最终下载目录。

        - 留空：使用插件私有目录 downloads/（直写或经 PLUGIN_FILES）。
        - 指定绝对路径：优先经 PLUGIN_FILES（支持隔离模式下写入已授权目录及其任意子目录），
          其次在非隔离环境检测进程直写权限；均不可用时返回明确中文错误并上报降级健康，
          绝不静默回落插件私有目录。
        """
        await self._prepare_workspace_base()
        await self._load_download_dir_override()
        target = (
            self._selected_download_dir
            if override_path is None
            else str(override_path or "").strip()
        )

        # 1) 默认：插件私有 downloads 目录
        if not target:
            if self._default_download_root is None:
                if self._files is not None:
                    self._default_download_root = Path(self._files.path("plugin", "downloads"))
                elif self.download_dir is not None:
                    self._default_download_root = self.download_dir
                elif self.work_dir is not None:
                    self._default_download_root = self.work_dir / "downloads"
            assert self._default_download_root is not None
            self.output_download_root = self._default_download_root
            self._use_plugin_files_for_output = (
                self.workspace_mode == "isolated" and self._files is not None
            )
            self._mirror_downloads = self._use_plugin_files_for_output
            self.download_dir_error = None
            await self._report_health(
                True,
                f"下载目录就绪：{self.output_download_root}",
                key="download_dir",
            )
            return self.output_download_root, None

        # 2) 自定义目录必须为绝对路径
        target_path = Path(target)
        if not target_path.is_absolute():
            err = f"下载目录必须为绝对路径（当前为「{target}」），例如 /media/manju"
            self.output_download_root = None
            self._use_plugin_files_for_output = False
            self.download_dir_error = err
            await self._report_health(False, err, key="download_dir")
            return None, err

        # 3) 优先通过 PLUGIN_FILES 授权通道校验（隔离模式下由宿主代理建目录与写入）
        if self._files is not None:
            ok, pf_err = await self._probe_plugin_files_writable(target)
            if ok:
                self.output_download_root = target_path
                self._use_plugin_files_for_output = True
                self._mirror_downloads = True
                self.download_dir_error = None
                await self._report_health(
                    True,
                    f"下载目录就绪（宿主授权）：{target_path}",
                    key="download_dir",
                )
                return self.output_download_root, None
        else:
            pf_err = None

        # 4) 回退：非隔离环境或进程拥有 OS 写权限时允许直写
        if _dir_writable(target_path):
            self.output_download_root = target_path
            self._use_plugin_files_for_output = False
            self._mirror_downloads = False
            self.download_dir_error = None
            await self._report_health(
                True,
                f"下载目录就绪（直写）：{target_path}",
                key="download_dir",
            )
            return self.output_download_root, None

        # 5) 均不可用：明确报错，绝不静默回落插件私有目录
        detail = f"（{pf_err}）" if pf_err else ""
        err = (
            f"下载目录不可写或未获授权：{target}{detail}。"
            "在隔离模式下插件仅能写入插件私有目录，或已授权目录及其子目录；"
            "请打开目录选择器（/apps/hongguo-web/settings.html）选择其他可用目录。"
        )
        self.output_download_root = None
        self._use_plugin_files_for_output = False
        self.download_dir_error = err
        self._logger.warning("%s", err)
        await self._report_health(False, err, key="download_dir")
        return None, err

    async def ensure_output_download_ready(self) -> tuple[Path | None, str | None]:
        """发起下载前再次确认目标目录可用。"""
        return await self.resolve_output_download_dir()

    async def list_download_dir_options(self) -> dict[str, Any]:
        """列出当前可用下载目录（插件私有目录 + 已授权可写目录快捷入口 + 当前选中目录）。"""
        await self.resolve_output_download_dir()
        assert self._default_download_root is not None
        options: list[dict[str, Any]] = [
            {
                "path": "",
                "resolved_path": str(self._default_download_root),
                "label": "插件私有目录（默认）",
                "hint": "",
                "writable": True,
            }
        ]
        seen_paths: set[str] = {str(self._default_download_root)}

        for item in await self._discover_writable_dirs():
            p = str(item["path"])
            if p in seen_paths:
                continue
            seen_paths.add(p)
            options.append(item)

        # 若当前选中的路径（如某个子目录）不在上述快捷入口中，显式附带以便前端回显
        cur = self._selected_download_dir
        if cur and cur not in seen_paths:
            options.append(
                {
                    "path": cur,
                    "resolved_path": cur,
                    "label": cur + ("" if self.download_dir_error is None else "（不可用）"),
                    "hint": "",
                    "writable": self.download_dir_error is None,
                }
            )

        return {
            "ok": True,
            "current": cur,
            "effective_path": str(self.output_download_root or ""),
            "default_path": str(self._default_download_root),
            "via": (
                "plugin_files"
                if self._use_plugin_files_for_output
                else ("direct" if self.output_download_root is not None else "invalid")
            ),
            "error": self.download_dir_error,
            "options": options,
        }

    async def set_download_dir(self, new_path: str) -> dict[str, Any]:
        """切换并保存下载目录（严格校验权限，持久化到 PLUGIN_DATA，立即生效）。"""
        cleaned = str(new_path or "").strip()
        resolved, err = await self.resolve_output_download_dir(override_path=cleaned)
        if err is not None or resolved is None:
            await self.resolve_output_download_dir()
            raise ValueError(err or "目标目录不可用")

        self._selected_download_dir = cleaned
        self.invalidate_local_downloads_cache()
        if self._store is not None:
            await self._store.set(
                DOWNLOAD_DIR_DATA_KEY,
                {
                    "selected": cleaned,
                    "based_on_setting": self.settings.download_dir,
                },
            )
        return await self.list_download_dir_options()

    def invalidate_local_downloads_cache(self) -> None:
        self._local_downloads_cache = None

    async def _load_series_download_index(self) -> dict[str, dict[str, Any]]:
        if self._series_index_loaded:
            return self._series_download_index
        self._series_index_loaded = True
        if self._store is None:
            return self._series_download_index
        saved = None
        with contextlib.suppress(Exception):
            saved = await self._store.get(DOWNLOAD_SERIES_INDEX_KEY)
        if isinstance(saved, dict):
            for sid, row in saved.items():
                sid_s = str(sid or "").strip()
                if not sid_s or not isinstance(row, dict):
                    continue
                show_dir = str(row.get("show_dir") or "").strip()
                show_title = str(row.get("show_title") or "").strip()
                try:
                    season = max(1, int(row.get("season") or 1))
                except (ValueError, TypeError):
                    season = 1
                if show_dir or show_title:
                    self._series_download_index[sid_s] = {
                        "show_dir": show_dir,
                        "show_title": show_title,
                        "season": season,
                    }
        return self._series_download_index

    async def _record_series_download(self, meta: SeriesMetadata) -> None:
        sid = str(meta.series_id or "").strip()
        if not sid or sid == "unknown":
            return
        await self._load_series_download_index()
        entry = {
            "show_dir": meta.show_dir_name,
            "show_title": meta.show_title,
            "season": max(1, int(meta.season or 1)),
        }
        if self._series_download_index.get(sid) == entry:
            return
        self._series_download_index[sid] = entry
        while len(self._series_download_index) > 500:
            oldest = next(iter(self._series_download_index))
            if oldest == sid:
                break
            self._series_download_index.pop(oldest, None)
        if self._store is not None:
            with contextlib.suppress(Exception):
                await self._store.set(DOWNLOAD_SERIES_INDEX_KEY, dict(self._series_download_index))

    async def scan_local_downloads(self, *, refresh: bool = False) -> dict[str, Any]:
        """扫描当前生效下载目录（结合已持久化的剧集映射），返回本地已下载剧集与分季集数。"""
        out_root, _ = await self.resolve_output_download_dir()
        if out_root is None:
            return {
                "ok": True,
                "root": "",
                "total_shows": 0,
                "total_episodes": 0,
                "shows": [],
                "series_map": {},
            }

        root_str = str(out_root)
        now = time.monotonic()
        if (
            not refresh
            and self._local_downloads_cache is not None
            and self._local_downloads_cache[1] == root_str
            and (now - self._local_downloads_cache[0]) < _LOCAL_DOWNLOADS_TTL_S
        ):
            return self._local_downloads_cache[2]

        persisted = await self._load_series_download_index()
        top_entries = await self._list_output_dir(out_root)

        shows_by_key: dict[str, dict[str, Any]] = {}
        dir_to_key: dict[str, str] = {}
        nfo_series_hints: list[tuple[str, str, int | None]] = []

        for dname in top_entries:
            if not dname or dname.startswith("."):
                continue
            show_path = out_root / dname
            entries = await self._list_output_dir(show_path)
            if not entries:
                continue

            dir_base, dir_season, dir_year = split_show_dir_name(dname)
            seasons_count: dict[int, int] = {}

            for entry in entries:
                m_s = _SEASON_DIR_RE.match(entry)
                if not m_s:
                    continue
                raw_season = int(m_s.group(1))
                if raw_season <= 0:
                    continue
                season_files = await self._list_output_dir(show_path / entry)
                mp4_count = sum(
                    1
                    for fname in season_files
                    if fname.lower().endswith(".mp4") and not fname.startswith(".")
                )
                if mp4_count <= 0:
                    continue
                effective_season = (
                    dir_season
                    if (dir_season is not None and dir_season > 1 and raw_season == 1)
                    else raw_season
                )
                seasons_count[effective_season] = seasons_count.get(effective_season, 0) + mp4_count

            # 兼容未开启媒体库元数据时的平铺目录（<剧名>/第N集.mp4）
            if not seasons_count:
                legacy_mp4 = sum(
                    1
                    for fname in entries
                    if fname.lower().endswith(".mp4") and not fname.startswith(".")
                )
                if legacy_mp4 > 0:
                    seasons_count[dir_season or 1] = legacy_mp4

            if not seasons_count:
                continue

            nfo_info: dict[str, Any] = {
                "titles": [],
                "hongguo_ids": [],
                "tmdb_id": None,
                "year": None,
            }
            if "tvshow.nfo" in entries:
                raw_nfo = await self._read_output_bytes((dname, "tvshow.nfo"))
                if raw_nfo:
                    nfo_info = read_tvshow_nfo_info(raw_nfo.decode("utf-8", errors="replace"))

            show_title = (
                (nfo_info["titles"][0] if nfo_info["titles"] else "")
                or dir_base
                or dname
            ).strip()
            show_base, _ = parse_show_and_season(show_title)
            group_key = normalize_match_title(dir_base) or normalize_match_title(show_base) or dname
            dir_to_key[dname] = group_key

            record = shows_by_key.get(group_key)
            if record is None:
                record = {
                    "show_dir": dname,
                    "show_title": show_base or show_title,
                    "year": dir_year or nfo_info["year"],
                    "norm_titles": set(),
                    "hongguo_ids": [],
                    "seasons": {},
                }
                shows_by_key[group_key] = record
            elif dir_season is None and record["show_dir"] != dname:
                # 优先保留无季后缀的标准目录名
                _, prev_season, _ = split_show_dir_name(record["show_dir"])
                if prev_season is not None:
                    record["show_dir"] = dname

            if record["year"] is None and (dir_year or nfo_info["year"]):
                record["year"] = dir_year or nfo_info["year"]

            for s_num, cnt in seasons_count.items():
                record["seasons"][s_num] = record["seasons"].get(s_num, 0) + cnt

            for cand_title in (dir_base, show_title, show_base, *nfo_info["titles"]):
                nt = normalize_match_title(cand_title)
                if nt:
                    record["norm_titles"].add(nt)
                stripped, _ = parse_show_and_season(cand_title)
                ns = normalize_match_title(stripped)
                if ns:
                    record["norm_titles"].add(ns)

            for hgid in nfo_info["hongguo_ids"]:
                if hgid not in record["hongguo_ids"]:
                    record["hongguo_ids"].append(hgid)
                nfo_series_hints.append((hgid, group_key, dir_season))

        # 汇总标准化剧集清单与 series_id 精确映射（均以磁盘实际存在的 mp4 集数为准）
        shows_list: list[dict[str, Any]] = []
        key_to_show_out: dict[str, dict[str, Any]] = {}
        total_episodes = 0

        for group_key, rec in sorted(
            shows_by_key.items(), key=lambda pair: (pair[1]["show_title"], pair[0])
        ):
            seasons_sorted = {
                str(s): rec["seasons"][s] for s in sorted(rec["seasons"]) if rec["seasons"][s] > 0
            }
            show_total = sum(seasons_sorted.values())
            if show_total <= 0:
                continue
            total_episodes += show_total
            show_out = {
                "show_dir": rec["show_dir"],
                "show_title": rec["show_title"],
                "year": rec["year"],
                "norm_titles": sorted(rec["norm_titles"]),
                "hongguo_ids": list(rec["hongguo_ids"]),
                "seasons": seasons_sorted,
                "season_count": len(seasons_sorted),
                "total_episodes": show_total,
            }
            shows_list.append(show_out)
            key_to_show_out[group_key] = show_out

        series_map: dict[str, dict[str, Any]] = {}

        def _bind_series(sid: str, show_out: dict[str, Any], season_num: int) -> None:
            s_key = str(max(1, season_num))
            ep_cnt = int(show_out["seasons"].get(s_key) or 0)
            if ep_cnt <= 0:
                return
            series_map[sid] = {
                "show_dir": show_out["show_dir"],
                "show_title": show_out["show_title"],
                "season": int(s_key),
                "episodes": ep_cnt,
                "seasons": show_out["seasons"],
                "season_count": show_out["season_count"],
                "total_episodes": show_out["total_episodes"],
            }

        # 1) tvshow.nfo 中声明的红果 series_id
        for hgid, group_key, dir_season in nfo_series_hints:
            show_out = key_to_show_out.get(group_key)
            if show_out is None:
                continue
            persisted_row = persisted.get(hgid)
            target_season = (
                int(persisted_row["season"])
                if isinstance(persisted_row, dict) and persisted_row.get("season")
                else (dir_season or 1)
            )
            if str(target_season) not in show_out["seasons"] and len(show_out["seasons"]) == 1:
                target_season = int(next(iter(show_out["seasons"])))
            _bind_series(hgid, show_out, target_season)

        # 2) 插件持久化的 series_id → (show_dir, season) 映射（覆盖多季后续季 & TMDB 覆写 NFO 场景）
        for sid, row in persisted.items():
            target_dir = str(row.get("show_dir") or "").strip()
            target_title = str(row.get("show_title") or "").strip()
            group_key = dir_to_key.get(target_dir)
            if group_key is None and target_title:
                norm_t = normalize_match_title(target_title)
                if norm_t in key_to_show_out:
                    group_key = norm_t
                else:
                    for k, show_out in key_to_show_out.items():
                        if norm_t in show_out["norm_titles"]:
                            group_key = k
                            break
            if group_key is None:
                continue
            show_out = key_to_show_out.get(group_key)
            if show_out is None:
                continue
            season_num = max(1, int(row.get("season") or 1))
            _bind_series(sid, show_out, season_num)

        payload = {
            "ok": True,
            "root": root_str,
            "total_shows": len(shows_list),
            "total_episodes": total_episodes,
            "shows": shows_list,
            "series_map": series_map,
        }
        self._local_downloads_cache = (now, root_str, payload)
        return payload

    async def _prepare_workspace_base(self) -> None:
        """初始化运行目录、缓存目录与默认私有下载目录（幂等）。"""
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
            self._default_download_root = private_downloads or (private_runtime / "downloads")
            self.download_dir = self._default_download_root
        else:
            # Docker root 隔离场景（uid 65534）：TMPDIR 是宿主为该插件分配的专属可写目录
            self.workspace_mode = "isolated"
            self.work_dir = Path(tempfile.gettempdir()) / "hongguo-web-runtime"
            self.work_dir.mkdir(parents=True, exist_ok=True)
            self.download_dir = self.work_dir / "downloads"
            self.download_dir.mkdir(parents=True, exist_ok=True)
            self._default_download_root = (
                private_downloads
                if private_downloads is not None
                else (
                    Path(self._files.path("plugin", "downloads"))
                    if self._files is not None
                    else self.download_dir
                )
            )

        self.cache_dir = self.work_dir / "stream-cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        # Node 引擎统一先落盘到可写的暂存目录 raw-downloads/，再由 Python 层按最终目标目录
        # （插件私有目录或用户选定的媒体库目录，支持 PLUGIN_FILES 授权通道）整理或同步落盘，
        # 这样既支持运行中随时切换下载目录而无需重启 Node，又避免媒体库扫到中间态「第N集.mp4」。
        self.raw_download_dir = self.work_dir / "raw-downloads"
        self.raw_download_dir.mkdir(parents=True, exist_ok=True)
        (self.work_dir / "server" / "config").mkdir(parents=True, exist_ok=True)

    async def _prepare_workspace(self) -> None:
        """确定可写的运行目录、缓存目录与最终下载目录。"""
        await self._prepare_workspace_base()
        await self.resolve_output_download_dir()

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

    def _effective_output_root(self) -> Path | None:
        if self.output_download_root is not None:
            return self.output_download_root
        if self.download_dir_error is not None:
            return None
        if self._mirror_downloads and self._files is not None:
            return Path(self._files.path("plugin", "downloads"))
        return self.download_dir

    def _use_files_api_for_output(self) -> bool:
        return (self._use_plugin_files_for_output or self._mirror_downloads) and (
            self._files is not None
        )

    def _output_downloads_root(self) -> str:
        root = self._effective_output_root()
        return str(root) if root is not None else ""

    async def _write_output_bytes(self, rel_parts: tuple[str, ...], data: bytes) -> Path:
        """统一落盘字节内容到最终下载目录（兼容直写与 PLUGIN_FILES 授权写入）。"""
        root = self._effective_output_root()
        if root is None:
            raise PermissionError(self.download_dir_error or "下载目录不可用")
        dst = root.joinpath(*rel_parts)
        if self._use_files_api_for_output():
            assert self._files is not None
            await self._files.makedirs(str(dst.parent))
            dst_fp = await self._files.open(str(dst), "wb")
            try:
                dst_fp.write(data)
            finally:
                dst_fp.close()
            return dst

        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + ".part")
        await asyncio.to_thread(tmp.write_bytes, data)
        await asyncio.to_thread(os.replace, tmp, dst)
        return dst

    async def _copy_output_file(self, src: Path, rel_parts: tuple[str, ...]) -> Path:
        """统一复制视频成品到最终下载目录（兼容直写与 PLUGIN_FILES 授权写入）。"""
        root = self._effective_output_root()
        if root is None:
            raise PermissionError(self.download_dir_error or "下载目录不可用")
        dst = root.joinpath(*rel_parts)
        if self._use_files_api_for_output():
            assert self._files is not None
            await self._files.makedirs(str(dst.parent))
            with src.open("rb") as src_fp:
                dst_fp = await self._files.open(str(dst), "wb")
                try:
                    while True:
                        chunk = src_fp.read(256 * 1024)
                        if not chunk:
                            break
                        dst_fp.write(chunk)
                finally:
                    dst_fp.close()
            return dst

        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + ".part")
        await asyncio.to_thread(shutil.copy2, src, tmp)
        await asyncio.to_thread(os.replace, tmp, dst)
        return dst

    async def _read_output_bytes(self, rel_parts: tuple[str, ...]) -> bytes | None:
        """统一读取目标下载目录中的文件字节（兼容直写与 PLUGIN_FILES）。"""
        root = self._effective_output_root()
        if root is None:
            return None
        target = root.joinpath(*rel_parts)
        if self._use_files_api_for_output():
            assert self._files is not None
            try:
                fp = await self._files.open(str(target), "rb")
                try:
                    return fp.read()
                finally:
                    fp.close()
            except Exception:  # noqa: BLE001
                return None
        try:
            return await asyncio.to_thread(target.read_bytes)
        except OSError:
            return None

    async def _rename_output_path(
        self, src_rel: tuple[str, ...], dst_rel: tuple[str, ...]
    ) -> Path:
        """统一移动/重命名目标下载目录中的文件（兼容直写与 PLUGIN_FILES）。"""
        root = self._effective_output_root()
        if root is None:
            raise PermissionError(self.download_dir_error or "下载目录不可用")
        src = root.joinpath(*src_rel)
        dst = root.joinpath(*dst_rel)
        if self._use_files_api_for_output():
            assert self._files is not None
            await self._files.makedirs(str(dst.parent))
            await self._files.rename(str(src), str(dst))
            return dst
        dst.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(os.replace, src, dst)
        return dst

    async def _remove_output_path(self, rel_parts: tuple[str, ...]) -> bool:
        """统一删除目标下载目录中的文件或空目录（兼容直写与 PLUGIN_FILES）。"""
        root = self._effective_output_root()
        if root is None:
            return False
        target = root.joinpath(*rel_parts)
        if self._use_files_api_for_output():
            assert self._files is not None
            try:
                await self._files.remove(str(target))
                return True
            except Exception:  # noqa: BLE001
                return False
        try:
            if target.is_dir():
                await asyncio.to_thread(target.rmdir)
            elif target.exists():
                await asyncio.to_thread(target.unlink)
            else:
                return False
            return True
        except OSError:
            return False

    async def resolve_tmdb_tv_id(
        self, show_title: str, year: int | None = None
    ) -> int | None:
        """通过 MovieClaw 宿主 search.titles 保守查找精确匹配的 TMDB 剧集 ID。

        原因：红果多季短剧/漫剧（如 7 季、11 季）在 TMDB 往往只录了第 1 季。
        若 tvshow.nfo 缺少 <tmdbid>，MovieClaw 扫描器会对 Season 02+ 触发「季数反证」
        并将后续季全部打入待识别清单，导致媒体库只显示第 1 季。
        在 tvshow.nfo 精确写入 <tmdbid> 后，扫描器走 NFO 身份直通，所有季统一归入同一部剧。
        """
        title = (show_title or "").strip()
        if not title or self._host_ops is None:
            return None
        cache_key = (normalize_match_title(title), year)
        if cache_key in self._tmdb_id_cache:
            return self._tmdb_id_cache[cache_key]

        tmdb_id: int | None = None
        try:
            resp = await asyncio.wait_for(
                self._host_ops.call(
                    "search.titles",
                    {"query": title, "provider": "tmdb", "save_history": False},
                ),
                timeout=10.0,
            )
            payload = resp.get("data") if isinstance(resp, dict) and "data" in resp else resp
            titles = payload.get("titles") if isinstance(payload, dict) else None
            if isinstance(titles, list):
                tmdb_id = pick_tmdb_tv_id(title, year, titles)
        except Exception as exc:  # noqa: BLE001
            self._logger.debug("查询 MovieClaw TMDB 剧集 ID 跳过（%s）：%s", title, exc)
            return None

        if len(self._tmdb_id_cache) >= 256:
            self._tmdb_id_cache.pop(next(iter(self._tmdb_id_cache)), None)
        self._tmdb_id_cache[cache_key] = tmdb_id
        return tmdb_id

    async def _adopt_existing_show_dir(self, meta: SeriesMetadata) -> None:
        """若下载根目录已存在同名剧集目录（如先下第 1 季 2025，后单下第 2 季 2026），自动复用该目录与 TMDB ID。"""
        out_root = self._effective_output_root()
        if out_root is None:
            return
        entries = await self._list_output_dir(out_root)
        if not entries:
            return
        target_norm = normalize_match_title(meta.show_title)
        if not target_norm:
            return
        candidates: list[tuple[int, str, int | None]] = []
        for name in entries:
            if name.startswith("."):
                continue
            base, dir_season, dir_year = split_show_dir_name(name)
            if dir_season is not None:
                continue
            if normalize_match_title(base) != target_norm:
                continue
            sort_year = dir_year if dir_year is not None else 9999
            candidates.append((sort_year, name, dir_year))
        if not candidates:
            return
        candidates.sort(key=lambda item: (item[0], item[1]))
        _, chosen_dir, chosen_year = candidates[0]
        if chosen_year is not None:
            meta.year = chosen_year
        if meta.tmdb_id is None:
            raw_nfo = await self._read_output_bytes((chosen_dir, "tvshow.nfo"))
            if raw_nfo:
                existing_tmdb = read_tvshow_nfo_tmdb_id(raw_nfo.decode("utf-8", errors="replace"))
                if existing_tmdb is not None:
                    meta.tmdb_id = existing_tmdb

    async def _trigger_library_scan(self, target_paths: list[Path]) -> list[dict[str, Any]]:
        """通知 MovieClaw 宿主对指定已变更的剧集目录做增量扫描（仅在授权可用时执行）。"""
        if not target_paths or self._host_ops is None:
            return []
        try:
            resp = await asyncio.wait_for(self._host_ops.call("library.list", {}), timeout=15.0)
        except Exception as exc:  # noqa: BLE001
            self._logger.debug("读取媒体库列表以触发扫描失败：%s", exc)
            return []
        libraries = resp.get("data") if isinstance(resp, dict) and "data" in resp else resp
        if not isinstance(libraries, list):
            return []

        by_lib: dict[int, list[str]] = {}
        for target in target_paths:
            t_str = str(target).rstrip("/")
            for lib in libraries:
                if not isinstance(lib, dict) or lib.get("id") is None:
                    continue
                roots = lib.get("root_paths") or []
                if lib.get("primary_root") and lib["primary_root"] not in roots:
                    roots = [lib["primary_root"], *roots]
                for r in roots:
                    r_str = str(r or "").rstrip("/")
                    if r_str and (t_str == r_str or t_str.startswith(r_str + "/")):
                        lib_id = int(lib["id"])
                        by_lib.setdefault(lib_id, [])
                        if t_str not in by_lib[lib_id]:
                            by_lib[lib_id].append(t_str)
                        break

        triggered: list[dict[str, Any]] = []
        for lib_id, paths in by_lib.items():
            try:
                res = await asyncio.wait_for(
                    self._host_ops.call(
                        "library.scan.start",
                        {"library_id": lib_id, "body": {"paths": paths}},
                    ),
                    timeout=20.0,
                )
                triggered.append({"library_id": lib_id, "paths": paths, "ok": True, "result": res})
            except Exception as exc:  # noqa: BLE001
                self._logger.warning("触发媒体库 %d 扫描失败（%s）：%s", lib_id, paths, exc)
                triggered.append({"library_id": lib_id, "paths": paths, "ok": False, "error": str(exc)})
        return triggered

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

        meta = build_series_metadata(sid or "unknown", episodes_payload=ep_payload, cached_hints=hints)
        await self._adopt_existing_show_dir(meta)
        return meta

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
            self._task_poster_blob.pop(oldest, None)
            self._task_ep_poster_written.discard(oldest)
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
        """为剧集目录落盘真实海报与 tvshow.nfo（含 TMDB ID 对齐，海报取不到绝不写空引用）。"""
        if task_id in self._task_show_ready:
            return self._task_poster_file.get(task_id)

        out_root = self._effective_output_root()
        existing_entries: set[str] = set()
        if out_root is not None:
            existing_entries = set(await self._list_output_dir(out_root / meta.show_dir_name))
        has_existing_poster = any(name.startswith("poster.") for name in existing_entries)
        has_existing_tvshow = "tvshow.nfo" in existing_entries

        if meta.tmdb_id is None:
            meta.tmdb_id = await self.resolve_tmdb_tv_id(meta.show_title, meta.year)

        poster_filename: str | None = None
        poster = await self.fetch_poster_bytes(meta)
        if poster is not None:
            poster_bytes, ext = poster
            poster_filename = f"poster{ext}"
            season_poster = f"season{meta.season:02d}-poster{ext}"
            try:
                if meta.season == 1 or not has_existing_poster:
                    await self._write_output_bytes(
                        (meta.show_dir_name, poster_filename), poster_bytes
                    )
                await self._write_output_bytes((meta.show_dir_name, season_poster), poster_bytes)
                self._task_poster_blob[task_id] = (poster_bytes, ext)
            except Exception as exc:  # noqa: BLE001
                self._logger.warning("写出剧集海报失败（%s）：%s", meta.show_title, exc)
                poster_filename = None
                self._task_poster_blob[task_id] = None
        else:
            self._task_poster_blob[task_id] = None

        try:
            if meta.season == 1 or not has_existing_tvshow:
                nfo_xml = render_tvshow_nfo(meta, poster_filename=poster_filename).encode("utf-8")
                await self._write_output_bytes((meta.show_dir_name, "tvshow.nfo"), nfo_xml)
            elif meta.tmdb_id is not None:
                # 若旧版先落盘了缺少 <tmdbid> 的 tvshow.nfo，下载后续季时自动原地补齐 <tmdbid>，
                # 防止 MovieClaw 对 Season 02+ 触发「季数反证」而拆散多季。
                existing_bytes = await self._read_output_bytes((meta.show_dir_name, "tvshow.nfo"))
                if existing_bytes:
                    updated_xml, changed = inject_tmdb_id_into_tvshow_nfo(
                        existing_bytes.decode("utf-8", errors="replace"),
                        meta.tmdb_id,
                    )
                    if changed:
                        await self._write_output_bytes(
                            (meta.show_dir_name, "tvshow.nfo"),
                            updated_xml.encode("utf-8"),
                        )
            self._task_poster_file[task_id] = poster_filename
            self._task_show_ready.add(task_id)
        except Exception as exc:  # noqa: BLE001
            self._logger.warning("写出 tvshow.nfo 失败（%s）：%s", meta.show_title, exc)
        return poster_filename

    async def _ensure_first_episode_poster_sidecar(
        self, task_id: str, meta: SeriesMetadata, ep_idx: int
    ) -> None:
        """为首集（第 1 集或本任务最先同步的分集）在 Season 目录写入 <stem>-poster.<ext>。

        原因：MovieClaw 对无 TMDB 身份的本地/临时剧集生成海报墙资产时（thumbs.py），
        只按路径首文件在 Season 目录内查 `<stem>-poster.jpg`；补充该 sidecar 后，
        海报墙也能直接渲染竖版真实海报而非 16:9 视频抓帧，同时不影响剧集详情页与分集剧照。
        """
        blob = self._task_poster_blob.get(task_id)
        if blob is None:
            return
        if ep_idx != 1 and task_id in self._task_ep_poster_written:
            return
        poster_bytes, ext = blob
        sidecar_rel = meta.episode_rel_parts(ep_idx, f"-poster{ext}")
        with contextlib.suppress(Exception):
            await self._write_output_bytes(sidecar_rel, poster_bytes)
            self._task_ep_poster_written.add(task_id)

    async def _list_output_dir(self, path: Path) -> list[str]:
        if self._use_files_api_for_output():
            assert self._files is not None
            try:
                return sorted(await self._files.listdir(str(path)))
            except Exception:  # noqa: BLE001
                return []
        try:
            return sorted(p.name for p in path.iterdir())
        except OSError:
            return []

    async def repair_show_metadata(
        self,
        series_id: str,
        *,
        show_dir_name: str | None = None,
    ) -> dict[str, Any]:
        """原地重生成指定已下载剧集目录的海报、tvshow.nfo、首集海报 sidecar 与全部分集 .nfo。

        仅操作目标剧集目录内已存在的标准分集视频对应的元数据文件，不改视频本体、不碰其他剧集。
        """
        out_root, err = await self.resolve_output_download_dir()
        if err is not None or out_root is None:
            raise ValueError(err or "下载目录不可用")

        meta = await self.prepare_download_metadata(series_id)
        if meta.tmdb_id is None:
            meta.tmdb_id = await self.resolve_tmdb_tv_id(meta.show_title, meta.year)
        target_show_dir_name = (show_dir_name or meta.show_dir_name).strip()
        show_path = out_root / target_show_dir_name
        show_entries = await self._list_output_dir(show_path)
        if not show_entries:
            raise FileNotFoundError(f"未找到剧集目录或目录为空：{show_path}")

        poster_filename: str | None = None
        poster = await self.fetch_poster_bytes(meta)
        if poster is not None:
            poster_bytes, ext = poster
            poster_filename = f"poster{ext}"
            await self._write_output_bytes((target_show_dir_name, poster_filename), poster_bytes)
            await self._write_output_bytes(
                (target_show_dir_name, f"season{meta.season:02d}-poster{ext}"), poster_bytes
            )
        else:
            poster_bytes, ext = b"", ""

        tvshow_xml = render_tvshow_nfo(meta, poster_filename=poster_filename).encode("utf-8")
        await self._write_output_bytes((target_show_dir_name, "tvshow.nfo"), tvshow_xml)

        season_dir_name = meta.season_dir_name
        season_path = show_path / season_dir_name
        season_entries = await self._list_output_dir(season_path)
        mp4_files = [name for name in season_entries if name.lower().endswith(".mp4")]

        rewritten_nfos = 0
        first_poster_sidecar: str | None = None
        ep_numbers: list[int] = []
        for idx_pos, fname in enumerate(mp4_files):
            m = _ORGANIZED_EP_RE.search(fname)
            if not m:
                continue
            ep_idx = int(m.group(2))
            ep_numbers.append(ep_idx)
            stem = fname[:-4]
            ep_nfo_xml = render_episode_nfo(meta, ep_idx).encode("utf-8")
            await self._write_output_bytes(
                (target_show_dir_name, season_dir_name, f"{stem}.nfo"),
                ep_nfo_xml,
            )
            rewritten_nfos += 1
            if idx_pos == 0 and poster is not None:
                sidecar_name = f"{stem}-poster{ext}"
                await self._write_output_bytes(
                    (target_show_dir_name, season_dir_name, sidecar_name),
                    poster_bytes,
                )
                first_poster_sidecar = sidecar_name

        ep_numbers.sort()
        self.invalidate_local_downloads_cache()
        return {
            "ok": True,
            "series_id": meta.series_id,
            "show_title": meta.show_title,
            "tmdb_id": meta.tmdb_id,
            "year": meta.year,
            "show_dir": str(show_path),
            "season_dir": str(season_path),
            "poster": poster_filename,
            "first_episode_poster": first_poster_sidecar,
            "tvshow_nfo": "tvshow.nfo",
            "mp4_count": len(mp4_files),
            "rewritten_episode_nfos": rewritten_nfos,
            "episode_min": ep_numbers[0] if ep_numbers else None,
            "episode_max": ep_numbers[-1] if ep_numbers else None,
            "show_dir_entries": await self._list_output_dir(show_path),
        }

    async def repair_multiseason_library(
        self,
        *,
        show_dir_name: str | None = None,
        merge_split_dirs: bool = True,
        trigger_scan: bool = True,
    ) -> dict[str, Any]:
        """迁移整理旧版拆散的多季目录，并为既有剧集 tvshow.nfo 补齐精确 TMDB ID，使 MovieClaw 合并多季显示。"""
        out_root, err = await self.resolve_output_download_dir()
        if err is not None or out_root is None:
            raise ValueError(err or "下载目录不可用")

        top_entries = [
            name for name in await self._list_output_dir(out_root) if not name.startswith(".")
        ]
        merged_dirs: list[dict[str, Any]] = []
        updated_nfos: list[dict[str, Any]] = []
        touched_paths: list[Path] = []

        # 1) 合并旧版按季拆散的目录（如「剧名第一季 (2026)」+「剧名第二季 (2026)」，或「剧名 (2025)」+「剧名 (2026)」）
        if merge_split_dirs and not show_dir_name:
            groups: dict[str, list[tuple[str, str, int | None, int | None]]] = {}
            for name in top_entries:
                base, dir_season, dir_year = split_show_dir_name(name)
                key = normalize_match_title(base)
                if key:
                    groups.setdefault(key, []).append((name, base, dir_season, dir_year))

            for group_rows in groups.values():
                if len(group_rows) < 2 and all(r[2] is None for r in group_rows):
                    continue
                # 选出规范目标目录：优先无季后缀、年份最早的目录
                canonical_base = min(
                    (r[1] for r in group_rows), key=lambda b: (len(b), b)
                )
                years = [r[3] for r in group_rows if r[3] is not None]
                canonical_year = min(years) if years else None
                safe_base = sanitize_filename(canonical_base)
                canonical_dir = f"{safe_base} ({canonical_year})" if canonical_year else safe_base

                for src_name, _, dir_season, _ in sorted(
                    group_rows, key=lambda r: (r[2] or 0, r[3] or 9999, r[0])
                ):
                    if src_name == canonical_dir:
                        continue
                    src_entries = await self._list_output_dir(out_root / src_name)
                    season_subdirs = [
                        e for e in src_entries if _SEASON_DIR_RE.match(e)
                    ]
                    if not season_subdirs:
                        continue

                    moved_files = 0
                    for s_dir in sorted(season_subdirs):
                        m_s = _SEASON_DIR_RE.match(s_dir)
                        assert m_s is not None
                        orig_season = int(m_s.group(1))
                        # 旧版「剧名第二季 (2026)/Season 01」应重映射为 Season 02
                        target_season = (
                            dir_season
                            if (dir_season is not None and dir_season > 1 and orig_season == 1)
                            else orig_season
                        )
                        target_s_dir = f"Season {target_season:02d}"
                        existing_dst = set(
                            await self._list_output_dir(out_root / canonical_dir / target_s_dir)
                        )
                        src_files = await self._list_output_dir(out_root / src_name / s_dir)
                        for fname in src_files:
                            dst_fname = fname
                            m_stem = _ORGANIZED_STEM_RE.match(fname)
                            if m_stem and (
                                target_season != orig_season or dir_season is not None
                            ):
                                dst_fname = (
                                    f"{safe_base} - S{target_season:02d}"
                                    f"E{m_stem.group('ep')}{m_stem.group('tail')}"
                                )
                            if dst_fname in existing_dst:
                                continue
                            if dst_fname.lower().endswith(".nfo"):
                                raw = await self._read_output_bytes((src_name, s_dir, fname))
                                if raw is not None:
                                    updated, _ = update_episode_nfo_season(
                                        raw.decode("utf-8", errors="replace"),
                                        show_title=canonical_base,
                                        season=target_season,
                                    )
                                    await self._write_output_bytes(
                                        (canonical_dir, target_s_dir, dst_fname),
                                        updated.encode("utf-8"),
                                    )
                                    await self._remove_output_path((src_name, s_dir, fname))
                                    moved_files += 1
                                    continue
                            await self._rename_output_path(
                                (src_name, s_dir, fname),
                                (canonical_dir, target_s_dir, dst_fname),
                            )
                            moved_files += 1

                        if not await self._list_output_dir(out_root / src_name / s_dir):
                            await self._remove_output_path((src_name, s_dir))

                    # 搬运季海报、主海报与 tvshow.nfo（不覆盖目标已有文件）
                    dst_top = set(await self._list_output_dir(out_root / canonical_dir))
                    for entry in await self._list_output_dir(out_root / src_name):
                        dst_entry = entry
                        if (
                            dir_season is not None
                            and dir_season > 1
                            and entry.lower().startswith("season01-poster.")
                        ):
                            ext = Path(entry).suffix
                            dst_entry = f"season{dir_season:02d}-poster{ext}"
                        if dst_entry not in dst_top and (
                            entry == "tvshow.nfo"
                            or entry.lower().startswith(("poster.", "season"))
                        ):
                            await self._rename_output_path(
                                (src_name, entry), (canonical_dir, dst_entry)
                            )
                            dst_top.add(dst_entry)
                        elif entry in ("tvshow.nfo",) or entry.lower().startswith(("poster.", "season")):
                            await self._remove_output_path((src_name, entry))

                    if not await self._list_output_dir(out_root / src_name):
                        await self._remove_output_path((src_name,))

                    if moved_files > 0:
                        merged_dirs.append(
                            {
                                "from": src_name,
                                "to": canonical_dir,
                                "moved_files": moved_files,
                            }
                        )
                        target_path = out_root / canonical_dir
                        if target_path not in touched_paths:
                            touched_paths.append(target_path)

            # 合并后重新列举顶层目录
            top_entries = [
                name for name in await self._list_output_dir(out_root) if not name.startswith(".")
            ]

        # 2) 为既有剧集目录补齐 tvshow.nfo 的精确 <tmdbid>（消除多季季数反证）
        target_dirs = [show_dir_name.strip()] if show_dir_name else top_entries
        for dname in target_dirs:
            dpath = out_root / dname
            entries = await self._list_output_dir(dpath)
            if "tvshow.nfo" not in entries:
                continue
            raw_nfo = await self._read_output_bytes((dname, "tvshow.nfo"))
            if not raw_nfo:
                continue
            nfo_text = raw_nfo.decode("utf-8", errors="replace")
            existing_tmdb = read_tvshow_nfo_tmdb_id(nfo_text)
            if existing_tmdb is not None:
                continue

            season_dirs = sorted(e for e in entries if _SEASON_DIR_RE.match(e))
            base, _, dir_year = split_show_dir_name(dname)
            tmdb_id = await self.resolve_tmdb_tv_id(base, dir_year)
            if tmdb_id is None:
                continue
            new_xml, changed = inject_tmdb_id_into_tvshow_nfo(nfo_text, tmdb_id)
            if changed:
                await self._write_output_bytes((dname, "tvshow.nfo"), new_xml.encode("utf-8"))
                updated_nfos.append(
                    {
                        "show_dir": dname,
                        "show_title": base,
                        "tmdb_id": tmdb_id,
                        "seasons": season_dirs,
                    }
                )
                if dpath not in touched_paths:
                    touched_paths.append(dpath)

        scans: list[dict[str, Any]] = []
        if trigger_scan and touched_paths:
            scans = await self._trigger_library_scan(touched_paths)

        self.invalidate_local_downloads_cache()
        return {
            "ok": True,
            "root": str(out_root),
            "merged_dirs": merged_dirs,
            "updated_nfos": updated_nfos,
            "scans": scans,
        }

    async def start_seasons_download(
        self,
        items: list[dict[str, Any]],
        *,
        base_title: str = "",
        year: int | None = None,
    ) -> dict[str, Any]:
        """一次性启动多季整部下载：统一归入同一剧集目录（Season 01 / Season 02 …），避免分季冲突或拆散目录。"""
        out_root, err = await self.ensure_output_download_ready()
        if err is not None or out_root is None:
            raise ValueError(err or "下载目录不可用")

        deduped: list[dict[str, Any]] = []
        seen_sids: set[str] = set()
        for row in items:
            sid = str(row.get("series_id") or "").strip()
            if not sid or sid in seen_sids:
                continue
            seen_sids.add(sid)
            deduped.append(row)
        if not deduped:
            raise ValueError("请至少选择一季进行下载")

        # 1) 预先拉取并汇总所有待下载季的元数据，计算统一剧名、统一首播年份与不冲突的季号
        prepared: list[tuple[dict[str, Any], SeriesMetadata]] = []
        for row in deduped:
            sid = str(row["series_id"]).strip()
            hints = dict(row.get("metadata") or {})
            if row.get("title") and not hints.get("title"):
                hints["title"] = str(row["title"]).strip()
            meta = await self.prepare_download_metadata(sid, extra_hints=hints or None)
            prepared.append((row, meta))

        unified_title = (base_title or "").strip()
        if not unified_title:
            unified_title = prepared[0][1].show_title
        else:
            from .media_meta import parse_show_and_season

            unified_title, _ = parse_show_and_season(unified_title)

        candidate_years = [m.year for _, m in prepared if m.year is not None]
        unified_year = year if year is not None else (min(candidate_years) if candidate_years else None)
        unified_tmdb = await self.resolve_tmdb_tv_id(unified_title, unified_year)

        used_seasons: set[int] = set()
        ordered: list[tuple[int, dict[str, Any], SeriesMetadata]] = []
        for row, meta in prepared:
            req_season = row.get("season")
            try:
                explicit_s = int(req_season) if req_season is not None else None
            except (ValueError, TypeError):
                explicit_s = None
            inferred = infer_season_with_base(
                meta.raw_title or str(row.get("title") or ""),
                unified_title,
                fallback=explicit_s or meta.season or 1,
            )
            season_num = explicit_s if (explicit_s and explicit_s > 1 and inferred == 1) else inferred
            while season_num in used_seasons:
                season_num += 1
            used_seasons.add(season_num)
            meta.show_title = unified_title
            meta.season = season_num
            if unified_year is not None:
                meta.year = unified_year
            if unified_tmdb is not None and meta.tmdb_id is None:
                meta.tmdb_id = unified_tmdb
            ordered.append((season_num, row, meta))

        ordered.sort(key=lambda pair: pair[0])

        # 2) 按季号顺序逐季启动 Node 下载任务并挂接统一元数据与后台整理器
        headers = {"x-api-key": self.api_key} if self.api_key else {}
        client = self.client()
        tasks_out: list[dict[str, Any]] = []
        failed_out: list[dict[str, Any]] = []

        for season_num, row, meta in ordered:
            body: dict[str, Any] = {"series_id": meta.series_id}
            if row.get("start") is not None:
                body["start"] = int(row["start"])
            if row.get("end") is not None:
                body["end"] = int(row["end"])
            try:
                resp = await client.post(
                    f"{self.base_url}/download/task",
                    headers=headers,
                    json=body,
                    timeout=60.0,
                )
            except httpx.HTTPError as exc:
                failed_out.append(
                    {"series_id": meta.series_id, "season": season_num, "error": f"连接引擎失败：{exc}"}
                )
                continue
            if resp.status_code != 200:
                detail = resp.text[:200]
                with contextlib.suppress(ValueError):
                    j = resp.json()
                    if isinstance(j, dict):
                        detail = str(j.get("error") or j.get("detail") or detail)
                failed_out.append(
                    {"series_id": meta.series_id, "season": season_num, "error": detail}
                )
                continue
            try:
                payload = resp.json()
            except ValueError:
                failed_out.append(
                    {"series_id": meta.series_id, "season": season_num, "error": "引擎返回非 JSON"}
                )
                continue
            task = payload.get("task") if isinstance(payload, dict) else None
            if not isinstance(task, dict) or not task.get("id"):
                failed_out.append(
                    {"series_id": meta.series_id, "season": season_num, "error": "引擎未返回任务 ID"}
                )
                continue
            tid = str(task["id"])
            if self.settings.generate_media_metadata:
                self.register_download_task(tid, meta)
            payload = await self.sync_download_task(payload)
            self.watch_download_task(tid)
            tasks_out.append(payload["task"])

        show_dir_display = str(out_root / ordered[0][2].show_dir_name)
        return {
            "ok": len(tasks_out) > 0,
            "show_title": unified_title,
            "year": unified_year,
            "show_dir": show_dir_display,
            "started": len(tasks_out),
            "failed": failed_out,
            "tasks": tasks_out,
        }

    async def _mirror_legacy_mp4s(self, task: dict[str, Any]) -> None:
        """关闭媒体库元数据时，把成品 mp4 同步落盘到目标下载目录（按剧名建子目录，绝不平铺）。"""
        out_root = self._effective_output_root()
        if out_root is None:
            out_root, _ = await self.resolve_output_download_dir()
        if out_root is None:
            return
        raw_dir = task.get("dir")
        if not raw_dir:
            return
        src_dir = Path(str(raw_dir))
        if not src_dir.is_dir():
            return
        series_folder = src_dir.name
        dst_series_dir = out_root / series_folder
        if src_dir.resolve() == dst_series_dir.resolve():
            return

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
                dst_video = await self._copy_output_file(entry, (series_folder, entry.name))
                self._mirrored_files.add(sig)
                self.invalidate_local_downloads_cache()
                if entry.resolve() != dst_video.resolve() and self.raw_download_dir is not None:
                    with contextlib.suppress(OSError, ValueError):
                        entry.resolve().relative_to(self.raw_download_dir.resolve())
                        entry.unlink()
            except Exception as exc:  # noqa: BLE001
                self._logger.warning("同步下载文件到目标目录失败（%s）：%s", entry.name, exc)

        if task.get("status") != "running" and self.raw_download_dir is not None:
            with contextlib.suppress(OSError, ValueError):
                src_dir.resolve().relative_to(self.raw_download_dir.resolve())
                if not any(src_dir.iterdir()):
                    src_dir.rmdir()
        task["dir"] = str(dst_series_dir)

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
            # 下载过程中若用户重建或调整了媒体库/目录授权，自动重新探测恢复写权限，避免后续分集永久卡死
            if self._effective_output_root() is None:
                await self.resolve_output_download_dir()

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
                            await self._ensure_first_episode_poster_sidecar(task_id, meta, ep_idx)
                            synced.add(ep_idx)
                            await self._record_series_download(meta)
                            self.invalidate_local_downloads_cache()
                            # 清理暂存原始「第N集.mp4」，避免与整理后的 SxxEyy.mp4 重复入库
                            if src_entry.resolve() != dst_video.resolve():
                                with contextlib.suppress(OSError):
                                    src_entry.unlink()
                        except PermissionError as exc:
                            self._logger.warning(
                                "整理分集与生成 NFO 权限异常（%s 第%d集）：%s；将在下一轮自动重试恢复",
                                meta.show_title,
                                ep_idx,
                                exc,
                            )
                            await self.resolve_output_download_dir()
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

            out_root = self._effective_output_root()
            show_dir_display = (
                str(out_root / meta.show_dir_name)
                if out_root is not None
                else meta.show_dir_name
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
            "download_dir_configured": self._selected_download_dir,
            "download_dir_via": (
                "plugin_files"
                if self._use_files_api_for_output()
                else ("direct" if self._effective_output_root() is not None else "invalid")
            ),
            "download_dir_error": self.download_dir_error,
            "generate_media_metadata": self.settings.generate_media_metadata,
            "cache": self.cache_stats(),
            "started_at": self.started_at,
            "last_error": self.last_error,
        }
