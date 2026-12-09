# SPDX-License-Identifier: GPL-3.0-or-later
"""115 网盘存储后端插件：往注册表 ``drive-backends`` 贡献 115 的协议实现。"""

from __future__ import annotations

from movieclaw_sdk import drives, plugin

from .backend import Pan115

# The older host cannot export this RPC and must not see it in inject.
_PATH_CACHE = getattr(drives, "DRIVE_PATH_CACHE", None)


@plugin("cloud-115", title="115 网盘", inject=(_PATH_CACHE,) if _PATH_CACHE is not None else ())
async def apply(ctx) -> None:
    cache = ctx.use(_PATH_CACHE).scoped(ctx) if _PATH_CACHE is not None else None
    ctx.contribute(drives.DRIVE_BACKENDS, "115", Pan115(path_cache=cache))
