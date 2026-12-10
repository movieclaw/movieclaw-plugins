"""进程内环形缓冲 + 落盘 JSONL 结构化日志（支持重启保留、自动脱敏与大小上限）。"""

from __future__ import annotations

import os
import re
import threading
import time
import json
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any

LEVEL_RANK: dict[str, int] = {
    "INFO": 20,
    "WARNING": 30,
    "ERROR": 40,
}

DEFAULT_MAX_ENTRIES = 500
DEFAULT_MAX_BYTES = 2 * 1024 * 1024  # 2 MiB 单文件上限，超过即压缩截断
_REDACTED = "[REDACTED]"

_SENSITIVE_KEY_PARTS = (
    "cookie",
    "token",
    "secret",
    "password",
    "passwd",
    "authorization",
    "auth",
    "seid",
    "apikey",
    "api_key",
    "credential",
    "private_key",
)

# 脱敏常见令牌、Authorization 头、115 Cookie 键值（UID/CID/SEID/KID）与键值型密钥
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bBearer\s+[A-Za-z0-9._\-~+/=]+", re.I), f"Bearer {_REDACTED}"),
    (re.compile(r"\b(?:UID|CID|SEID|KID)\s*=\s*[^;\s,'\"]+"), f"115_COOKIE={_REDACTED}"),
    (re.compile(r"\b(?:seid|kid)\s*=\s*[^;\s,'\"]+", re.I), f"115_COOKIE={_REDACTED}"),
    (
        re.compile(
            r"\b(cookie|authorization|access_token|refresh_token|token|api_key|apikey|password|passwd|secret)"
            r"(\s*[:=]\s*)([^\s;,&'\"]+)",
            re.I,
        ),
        rf"\1\2{_REDACTED}",
    ),
)

CONTEXT_FIELDS = ("sub_id", "job_id", "episode", "btih", "dir_id", "skip_reason", "error")


def normalize_level(level: str | None, *, default: str = "INFO") -> str:
    raw = str(level or "").strip().upper()
    if raw == "WARN":
        return "WARNING"
    if raw in LEVEL_RANK:
        return raw
    return default


def sanitize_text(value: Any, *, max_len: int = 800) -> str:
    text = str(value if value is not None else "")
    for pattern, repl in _SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    if len(text) > max_len:
        text = text[: max_len - 1] + "…"
    return text


def _is_sensitive_key(key: str) -> bool:
    low = key.strip().lower()
    return any(part in low for part in _SENSITIVE_KEY_PARTS)


def sanitize_context(raw: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in raw.items():
        if v is None or v == "":
            continue
        key = str(k).strip()
        if not key:
            continue
        if _is_sensitive_key(key):
            out[key] = _REDACTED
        elif isinstance(v, (int, float, bool)):
            out[key] = v
        else:
            out[key] = sanitize_text(v, max_len=400)
    return out


def resolve_log_path(ctx: Any, plugin_id: str) -> Path:
    """解析插件数据目录下的 logs/ring.jsonl 路径。"""
    settings_obj = getattr(ctx, "settings", None)
    data_dir = getattr(settings_obj, "data_dir", "./data") if settings_obj is not None else "./data"
    entry_id = str(getattr(ctx, "entry_id", "") or plugin_id)
    return Path(str(data_dir)) / "plugins" / "data" / entry_id / "logs" / "ring.jsonl"


class RingLogStore:
    """线程安全环形日志缓冲，落盘到 ``logs/ring.jsonl`` 并在重启时自动恢复。"""

    def __init__(
        self,
        path: Path | None,
        *,
        level: str = "INFO",
        max_entries: int = DEFAULT_MAX_ENTRIES,
        max_bytes: int = DEFAULT_MAX_BYTES,
    ) -> None:
        self._path = Path(path) if path is not None else None
        self._level = normalize_level(level, default="INFO")
        self._max_entries = max(10, int(max_entries))
        self._max_bytes = max(4096, int(max_bytes))
        self._lock = threading.Lock()
        self._ring: deque[dict[str, Any]] = deque(maxlen=self._max_entries)
        self._disk_lines = 0
        self._load_existing()

    @property
    def path(self) -> Path | None:
        return self._path

    @property
    def level(self) -> str:
        return self._level

    @property
    def max_entries(self) -> int:
        return self._max_entries

    def _load_existing(self) -> None:
        if self._path is None or not self._path.exists():
            return
        try:
            with self._path.open("r", encoding="utf-8", errors="replace") as fh:
                count = 0
                for line in fh:
                    raw = line.strip()
                    if not raw:
                        continue
                    count += 1
                    try:
                        obj = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(obj, dict) and "message" in obj:
                        self._ring.append(obj)
                self._disk_lines = count
            if self._needs_compact():
                self._compact_locked()
        except OSError:
            pass

    def _needs_compact(self) -> bool:
        if self._path is None:
            return False
        if self._disk_lines >= self._max_entries * 2:
            return True
        try:
            return self._path.exists() and self._path.stat().st_size > self._max_bytes
        except OSError:
            return False

    def _compact_locked(self) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            lines = [json.dumps(item, ensure_ascii=False, separators=(",", ":")) for item in self._ring]
            # 若仍超过字节上限，从最旧条目裁剪直到满足大小约束
            while len(lines) > 1 and sum(len(x.encode("utf-8")) + 1 for x in lines) > self._max_bytes:
                lines.pop(0)
                if self._ring:
                    self._ring.popleft()
            tmp = self._path.with_suffix(".jsonl.tmp")
            tmp.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
            os.replace(tmp, self._path)
            self._disk_lines = len(lines)
        except OSError:
            pass

    def record(
        self,
        level: str,
        module: str,
        message: str,
        *,
        sub_id: str | None = None,
        job_id: str | None = None,
        episode: str | int | None = None,
        btih: str | None = None,
        dir_id: str | None = None,
        skip_reason: str | None = None,
        error: str | None = None,
        extra: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        norm_level = normalize_level(level, default="INFO")
        if LEVEL_RANK[norm_level] < LEVEL_RANK[self._level]:
            return None

        ts = time.time() if now is None else float(now)
        time_iso = datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")
        ctx_raw: dict[str, Any] = {
            "sub_id": sub_id,
            "job_id": job_id,
            "episode": episode,
            "btih": btih,
            "dir_id": dir_id,
            "skip_reason": skip_reason,
            "error": error,
        }
        if extra:
            ctx_raw.update(extra)
        entry: dict[str, Any] = {
            "time": time_iso,
            "ts": round(ts, 3),
            "level": norm_level,
            "module": sanitize_text(module or "plugin", max_len=64),
            "message": sanitize_text(message, max_len=800),
            "context": sanitize_context(ctx_raw),
        }

        with self._lock:
            self._ring.append(entry)
            if self._path is not None:
                try:
                    self._path.parent.mkdir(parents=True, exist_ok=True)
                    encoded = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
                    with self._path.open("a", encoding="utf-8") as fh:
                        fh.write(encoded)
                    self._disk_lines += 1
                    if self._needs_compact():
                        self._compact_locked()
                except OSError:
                    pass
        return entry

    def info(self, module: str, message: str, **kwargs: Any) -> dict[str, Any] | None:
        return self.record("INFO", module, message, **kwargs)

    def warning(self, module: str, message: str, **kwargs: Any) -> dict[str, Any] | None:
        return self.record("WARNING", module, message, **kwargs)

    def error(self, module: str, message: str, **kwargs: Any) -> dict[str, Any] | None:
        return self.record("ERROR", module, message, **kwargs)

    def query(
        self,
        *,
        level: str | None = None,
        q: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        min_rank = LEVEL_RANK[normalize_level(level, default="INFO")] if level and level.strip() else 0
        needle = (q or "").strip().casefold()
        cap = max(1, min(int(limit), self._max_entries))

        with self._lock:
            snapshot = list(reversed(self._ring))
            buf_size = len(self._ring)

        matched: list[dict[str, Any]] = []
        for item in snapshot:
            lvl = normalize_level(item.get("level"), default="INFO")
            if min_rank and LEVEL_RANK[lvl] < min_rank:
                continue
            if needle:
                hay = " ".join(
                    [
                        str(item.get("module") or ""),
                        str(item.get("message") or ""),
                        json.dumps(item.get("context") or {}, ensure_ascii=False),
                    ]
                ).casefold()
                if needle not in hay:
                    continue
            matched.append(item)

        return {
            "items": matched[:cap],
            "total": len(matched),
            "buffer_size": buf_size,
            "max_entries": self._max_entries,
            "log_level": self._level,
            "path": "logs/ring.jsonl",
        }
