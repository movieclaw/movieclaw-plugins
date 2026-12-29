"""腾讯 QQBot Connector 的扫码协议。二维码只含任务 ID，解密密钥仅存在于当前流程。"""

from __future__ import annotations

import asyncio
import base64
import binascii
import secrets
from urllib.parse import quote

import httpx
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from movieclaw_sdk import Context, net
from movieclaw_sdk.channels import (
    BindResult, ChannelAuthError, ChannelContext, ChannelInputError, FlowState, InboundMessage,
)

from .client import AGENT, SERVICE, QQClient, QQError
from .gateway import QQAdapter

BASE = "https://q.qq.com/lite/"
POLL_SECONDS = 2
SCAN_SECONDS = 300
VERIFY_SECONDS = 120


async def _call(endpoint: str, body: dict) -> dict:
    # 独立于机器人 REST 客户端，不向扫码接口发送 Authorization。
    try:
        async with asyncio.timeout(12), httpx.AsyncClient(
            transport=net.http_transport(SERVICE), trust_env=False, timeout=10,
            headers={"Accept": "application/json", "User-Agent": AGENT},
        ) as client:
            response = await client.post(BASE + endpoint, json=body)
            response.raise_for_status()
            obj = response.json()
    except (httpx.HTTPError, TimeoutError, ValueError):
        raise QQError("无法访问 QQ 扫码服务，请检查 q.qq.com 的出站网络。") from None
    if not isinstance(obj, dict) or obj.get("retcode") != 0 or not isinstance(obj.get("data"), dict):
        raise QQError("QQ 扫码服务未返回有效结果，请重新发起。")
    return obj["data"]


async def create_task() -> tuple[str, bytes, str]:
    key = AESGCM.generate_key(bit_length=256)
    result = await _call("create_bind_task", {"key": base64.b64encode(key).decode("ascii")})
    task_id = result.get("task_id")
    if not isinstance(task_id, str) or not task_id.strip() or len(task_id) > 512:
        raise QQError("QQ 未返回扫码任务，请重试。")
    # 使用腾讯向第三方开放的默认来源，不冒用其他产品的品牌。
    url = ("https://q.qq.com/qqbot/openclaw/connect.html?task_id="
           + quote(task_id, safe="") + "&source=&_wv=2")
    return task_id, key, url


def credentials(data: dict, key: bytes) -> tuple[str, str, str]:
    app_id = str(data.get("bot_appid", "")).strip()
    owner = data.get("user_openid") or ""
    encrypted = data.get("bot_encrypt_secret")
    if (not app_id.isascii() or not app_id.isdigit() or len(app_id) > 40
            or not isinstance(owner, str) or len(owner) > 256 or not isinstance(encrypted, str)):
        raise QQError("QQ 返回的机器人信息不完整，请重新授权。")
    try:
        raw = base64.b64decode(encrypted, validate=True)
        if len(raw) <= 28:
            raise ValueError
        # 官方格式为 12 字节 nonce，后接密文和 16 字节认证标签。
        secret = AESGCM(key).decrypt(raw[:12], raw[12:], None).decode("utf-8").strip()
        if not secret:
            raise ValueError
    except (InvalidTag, ValueError, binascii.Error):
        raise QQError("QQ 授权凭据校验失败，请重新扫码。") from None
    return app_id, secret, owner.strip()


class Scan:
    def __init__(self, ctx: Context, existing: dict[str, str | None]):
        self.ctx = ctx
        self.existing = existing
        self.id = secrets.token_urlsafe(18)
        self.claimed_app = ""
        self.worker: asyncio.Task | None = None
        self.cleanup: asyncio.TimerHandle | None = None
        self.state = FlowState(self.id, "pending")

    async def start(self, registry: dict[str, Scan]) -> None:
        try:
            task_id, key, url = await create_task()
        except QQError as exc:
            raise ChannelInputError(str(exc)) from None
        self.state = FlowState(self.id, "pending", "请用手机 QQ 扫码，在手机上确认授权。", qr=url)
        registry[self.id] = self
        self.worker = self.ctx.task(self._run(task_id, key, registry), name="QQ 扫码授权")

    async def close(self) -> None:
        if self.worker is not None:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
        if self.cleanup is not None:
            self.cleanup.cancel()
        self.state = FlowState(self.id, "expired", "扫码已取消。")

    async def _run(self, task_id: str, key: bytes, registry: dict[str, Scan]) -> None:
        try:
            async with asyncio.timeout(SCAN_SECONDS):
                app_id, secret, owner = await self._poll(task_id, key)
            if any(item.claimed_app == app_id and not item.state.terminal for item in registry.values()):
                raise QQError("该机器人正在另一个窗口绑定，请先完成那次授权。")
            self.claimed_app = app_id
            self.state = FlowState(self.id, "scanned", "授权成功，正在连接机器人。")
            client = QQClient(app_id, secret)
            try:
                async with asyncio.timeout(24):
                    await client.gateway()
                previous = self.existing.get(app_id)
                if previous and previous != owner:
                    raise QQError("该机器人已有绑定人，请用原账号扫码，或先在设置中解绑。")
                if not owner:
                    owner = await self._verify_owner(client)
            finally:
                await client.aclose()
            result = BindResult(
                account_id=app_id,
                display_name=f"QQ 机器人 · {app_id}",
                credentials={"app_id": app_id, "app_secret": secret},
                bound_user=owner,
            )
            # 已打开的窗口拿到的是发起时的账号快照，避免用旧快照覆盖刚绑定的账号。
            for item in registry.values():
                if not item.state.terminal:
                    item.existing[app_id] = owner
            self.state = FlowState(self.id, "confirmed", "QQ 已接入，可以私聊机器人了。", result=result)
        except TimeoutError:
            self.state = FlowState(self.id, "expired", "授权超时，请重新扫码。")
        except (QQError, ChannelAuthError) as exc:
            self.state = FlowState(self.id, "failed", str(exc))
        except Exception as exc:
            self.ctx.logger.warning("QQ 扫码流程失败（%s）", type(exc).__name__)
            self.state = FlowState(self.id, "failed", "扫码未完成，请重新发起。")
        finally:
            # 中枢每秒取一次结果。短暂保留终态供 RPC 重试，不长期缓存凭据。
            if registry.get(self.id) is self:
                self.cleanup = asyncio.get_running_loop().call_later(30, registry.pop, self.id, None)

    async def _poll(self, task_id: str, key: bytes) -> tuple[str, str, str]:
        failures = 0
        while True:
            await asyncio.sleep(POLL_SECONDS)
            try:
                data = await _call("poll_bind_result", {"task_id": task_id})
            except QQError:
                failures += 1
                if failures >= 3:
                    raise
                continue
            failures = 0
            status = data.get("status", 0)
            if status == 2:
                return credentials(data, key)
            if status == 3:
                task_id, key, url = await create_task()
                self.state = FlowState(self.id, "pending", "二维码已刷新，请扫描当前二维码。", qr=url)
            elif status not in (0, 1):
                raise QQError("QQ 未确认本次授权，请重新发起。")

    async def _verify_owner(self, client: QQClient) -> str:
        # 兼容未返回 user_openid 的授权结果。临时连接仅校验一次性口令，不交给 Agent。
        code = f"{secrets.randbelow(100_000_000):08d}"
        self.state = FlowState(
            self.id, "scanned",
            f"QQ 未返回扫码人身份。请在两分钟内私聊该机器人发送 {code}，不要转发给他人。",
        )
        stop = asyncio.Event()
        owner = ""
        attempts = 0

        async def verify(msg: InboundMessage) -> None:
            nonlocal owner, attempts
            attempts += 1
            if msg.text == code:
                owner = msg.user_id
            if owner or attempts >= 5:
                stop.set()

        async def noop(_: str) -> None:
            pass

        adapter = QQAdapter(client, "qqbot", None, self.ctx.logger)
        async with asyncio.timeout(VERIFY_SECONDS):
            await adapter.run(ChannelContext(client.app_id, verify, noop, "", stop))
        if not owner:
            raise QQError("验证未通过，请重新扫码。")
        return owner
