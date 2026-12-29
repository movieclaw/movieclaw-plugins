"""QQ Gateway 收信、心跳与会话恢复。每个账号仅保留当前进程内的会话。"""

import asyncio
import inspect
import json
import logging
import random
import time
from collections import OrderedDict

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from movieclaw_sdk import net
from movieclaw_sdk.channels import ChannelAuthError, ChannelContext, InboundMessage, ReplyContext

from .client import SERVICE, BadCredentials, QQClient, QQError, RateLimited


def _frame(raw: bytes | str) -> dict:
    data = json.loads(raw)
    if not isinstance(data, dict) or type(data.get("op")) is not int:
        raise QQError("QQ 网关消息格式错误。")
    return data


def _text(data: dict, key: str) -> str:
    value = data.get(key)
    return value.strip() if isinstance(value, str) else ""


class QQAdapter:
    def __init__(self, client: QQClient, channel_id: str, bound_user: str | None,
                 logger: logging.Logger):
        self.client = client
        self.channel_id = channel_id
        self.bound_user = bound_user
        self.log = logger
        self.session_id = ""
        self.seq: int | None = None
        self._send_lock = asyncio.Lock()
        self._replies: OrderedDict[str, tuple[float, int]] = OrderedDict()
        self._ready = False

    async def send_text(self, reply: ReplyContext, text: str) -> None:
        if (reply.account_id != self.client.app_id or reply.channel_id != self.channel_id
                or (self.bound_user and reply.user_id != self.bound_user)):
            raise QQError("QQ 收件人或通道与当前账号不符。")
        mid = _text(reply.token, "msg_id")
        if not mid and (not self.bound_user or "msg_id" in reply.token):
            raise QQError("缺少私聊消息标识，已阻止转成主动通知。")
        async with self._send_lock:
            now = time.monotonic()
            while self._replies and next(iter(self._replies.values()))[0] <= now:
                self._replies.popitem(last=False)
            # 仅在成功后推进序号。宿主重试同一片段时复用原序号。
            seq = self._replies.get(mid, (0, 1))[1] if mid else 1
            async with asyncio.timeout(24):
                await self.client.send(reply.user_id, text, mid or None, seq)
            if mid:
                self._replies[mid] = (time.monotonic() + 1800, seq % 65535 + 1)
                self._replies.move_to_end(mid)
                if len(self._replies) > 1024:
                    self._replies.popitem(last=False)

    async def run(self, ctx: ChannelContext) -> None:
        # 终止信号需打断握手、阻塞读取和退避等待。SDK 继续持有 REST 客户端以排空发送。
        assert ctx.stop is not None  # 由 AdapterDriver.run 注入
        pump = asyncio.create_task(self._listen(ctx))
        stop = asyncio.create_task(ctx.stop.wait())
        try:
            done, _ = await asyncio.wait((pump, stop), return_when=asyncio.FIRST_COMPLETED)
            if pump in done:
                pump.result()
        finally:
            for task in (pump, stop):
                task.cancel()
            await asyncio.gather(pump, stop, return_exceptions=True)

    async def _listen(self, ctx: ChannelContext) -> None:
        backoff = 1
        assert ctx.stop is not None
        while not ctx.stop.is_set():
            self._ready = False
            minimum = 0
            token = ""
            try:
                url = await self.client.gateway()
                token = await self.client.token()
                proxy = await net.proxy_url(SERVICE)
                options = {}
                if "proxy" in inspect.signature(connect).parameters:
                    options["proxy"] = proxy
                elif proxy:
                    raise ChannelAuthError("当前 websockets 版本不支持代理，请升级至 15 或以上。")
                async with connect(url, open_timeout=15, close_timeout=1, ping_interval=None,
                                   max_size=2**20, **options) as ws:
                    await self._socket(ws, ctx, token)
                reason = "网关要求重连"
            except BadCredentials as exc:
                raise ChannelAuthError(str(exc)) from None
            except RateLimited as exc:
                reason, minimum = str(exc), 60
            except ChannelAuthError:
                raise
            except ConnectionClosed as exc:
                code = exc.rcvd.code if exc.rcvd else 1006
                reason = f"网关关闭 {code}"
                if code in (4914, 4915):
                    raise ChannelAuthError(f"QQ 网关拒绝连接（{code}），请检查机器人状态与事件权限。") from None
                if code in (4006, 4007) or 4900 <= code <= 4913:
                    self.session_id, self.seq = "", None
                    self.client.invalidate(token)
                elif code == 4004:
                    self.client.invalidate(token)
                if code == 4008:
                    minimum = 60
            except Exception as exc:
                # 不记录第三方异常正文，避免泄露代理凭据、令牌或私聊正文。
                reason = str(exc) if isinstance(exc, QQError) else type(exc).__name__
            if ctx.stop.is_set():
                return
            if self._ready:
                backoff = 1
            delay = max(minimum, backoff) + random.uniform(0, 0.5)
            self.log.warning("QQ %s 连接中断（%s），%.1f 秒后重试", ctx.account_id, reason, delay)
            await asyncio.sleep(delay)
            backoff = min(60, backoff * 2)

    async def _socket(self, ws, ctx: ChannelContext, token: str) -> None:
        assert ctx.stop is not None
        hello = _frame(await asyncio.wait_for(ws.recv(), 15))
        interval = (hello.get("d") or {}).get("heartbeat_interval")
        if hello["op"] != 10 or type(interval) not in (int, float) or not 100 <= interval <= 300000:
            raise QQError("QQ 网关握手或心跳间隔无效。")
        interval /= 1000
        auth = {"token": "QQBot " + token}
        if self.session_id and self.seq is not None:
            auth.update(session_id=self.session_id, seq=self.seq)
            op = 6
        else:
            auth.update(intents=1 << 25, shard=[0, 1])
            op = 2
        await ws.send(json.dumps({"op": op, "d": auth}))
        deadline = time.monotonic() + 30
        beat = time.monotonic() + interval * random.uniform(0.2, 0.8)
        pending = False
        while not ctx.stop.is_set():
            now = time.monotonic()
            if not self._ready and now >= deadline:
                raise QQError("等待 QQ 网关就绪超时。")
            if now >= beat:
                if pending:
                    raise QQError("QQ 网关未确认心跳。")
                await ws.send(json.dumps({"op": 1, "d": self.seq}))
                pending = True
                beat = now + interval
            wait = (beat if self._ready else min(beat, deadline)) - now
            try:
                raw = await asyncio.wait_for(ws.recv(), wait)
            except TimeoutError:
                continue
            frame = _frame(raw)
            op = frame["op"]
            if op == 11:
                pending = False
            elif op == 7:
                return
            elif op == 9:
                if frame.get("d") is not True:
                    self.session_id, self.seq = "", None
                    self.client.invalidate(token)
                raise QQError("QQ 会话失效，请核对单聊事件权限。")
            elif op == 0:
                await self._dispatch(ctx, frame)
                # 仅在中枢接受事件后推进断线续传位置。
                if type(frame.get("s")) is int:
                    self.seq = frame["s"]

    async def _dispatch(self, ctx: ChannelContext, frame: dict) -> None:
        event = frame.get("t")
        data = frame.get("d")
        if event in ("READY", "RESUMED"):
            if event == "READY":
                self.session_id = _text(data, "session_id")
                self.seq = None
            self._ready = True
            self.log.info("QQ %s 网关已连接（%s）", ctx.account_id, event)
            return
        if event != "C2C_MESSAGE_CREATE" or not isinstance(data, dict):
            return
        author = data.get("author")
        if not isinstance(author, dict) or author.get("bot"):
            return
        uid = _text(author, "user_openid")
        mid = _text(data, "id")
        text = _text(data, "content")
        if not uid or not mid or not text or (self.bound_user and uid != self.bound_user):
            return
        if ctx.stop is not None and ctx.stop.is_set():
            return
        reply = ReplyContext(self.channel_id, ctx.account_id, uid, {"msg_id": mid})
        await ctx.on_inbound(InboundMessage(
            channel_id=self.channel_id, account_id=ctx.account_id, user_id=uid,
            text=text, reply=reply, provider_message_id=mid,
        ))
