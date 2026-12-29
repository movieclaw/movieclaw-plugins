"""QQ OpenAPI v2。客户端属于单个运行中的账号，不共享密钥、令牌或序号。"""

import asyncio
import time
from urllib.parse import quote, urlsplit

import httpx
from movieclaw_sdk import net

SERVICE = "qqbot-channel"
AGENT = "MovieClaw-QQBot/0.2.0"
TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"
API = "https://api.sgroup.qq.com"


class QQError(Exception):
    """只携带可公开的摘要，不拼接响应正文、请求头或异常原文。"""


class BadCredentials(QQError):
    pass


class RateLimited(QQError):
    pass


def _response(resp: httpx.Response, action: str, *, token_request: bool = False) -> dict:
    try:
        data = resp.json()
    except ValueError:
        data = None
    code = None
    if isinstance(data, dict):
        code = data.get("code", data.get("err_code"))
    if resp.status_code == 429:
        raise RateLimited(f"{action}被 QQ 限流（HTTP 429）。")
    if not resp.is_success or code not in (None, 0, "0"):
        detail = f"HTTP {resp.status_code}"
        if code is not None and str(code).isdigit() and len(str(code)) <= 10:
            detail += f"，QQ 错误码 {code}"
        if token_request and resp.status_code in (400, 401, 403):
            raise BadCredentials(f"获取令牌失败（{detail}），请核对应用凭据与 IP 白名单。")
        raise QQError(f"{action}失败（{detail}）。")
    if not isinstance(data, dict):
        raise QQError(f"{action}返回了无效数据。")
    return data


class QQClient:
    def __init__(self, app_id: str, secret: str):
        self.app_id = app_id
        self._secret = secret
        self._token = ""
        self._refresh_at = 0.0
        self._lock = asyncio.Lock()
        self._http = httpx.AsyncClient(
            transport=net.http_transport(SERVICE), timeout=httpx.Timeout(10, connect=6),
            headers={"User-Agent": AGENT}, trust_env=False,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    def invalidate(self, token: str) -> None:
        if self._token == token:
            self._token = ""

    async def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        try:
            return await self._http.request(method, url, **kwargs)
        except httpx.HTTPError:
            raise QQError("无法连接 QQ 接口，请检查网络和代理设置。") from None

    async def token(self) -> str:
        async with self._lock:
            if self._token and time.monotonic() < self._refresh_at:
                return self._token
            resp = await self._request(
                "POST", TOKEN_URL, json={"appId": self.app_id, "clientSecret": self._secret}
            )
            data = _response(resp, "获取令牌", token_request=True)
            token = data.get("access_token")
            ttl = str(data.get("expires_in", 7200))
            if (not isinstance(token, str) or not token or not token.isascii()
                    or not token.isprintable() or " " in token):
                raise QQError("未收到有效的访问令牌，请检查应用凭据。")
            if not ttl.isdecimal() or len(ttl) > 10 or int(ttl) <= 0:
                raise QQError("QQ 返回的令牌有效期无效。")
            self._token = token
            self._refresh_at = time.monotonic() + int(ttl) - min(120, int(ttl) / 5)
            return token

    async def api(self, path: str, action: str, body: dict | None = None) -> dict:
        for _ in range(2):
            token = await self.token()
            resp = await self._request(
                "GET" if body is None else "POST", API + path,
                headers={"Authorization": f"QQBot {token}"}, json=body,
            )
            if resp.status_code != 401:
                break
            self.invalidate(token)
        return _response(resp, action)

    async def gateway(self) -> str:
        url = (await self.api("/gateway", "获取网关")).get("url")
        try:
            parts = urlsplit(url) if isinstance(url, str) else None
            if (parts and parts.scheme == "wss" and not parts.username
                    and (parts.hostname or "").endswith(".qq.com") and parts.port in (None, 443)):
                return url
        except ValueError:
            pass
        raise QQError("QQ 未返回可信的 WSS 网关地址。")

    async def send(self, uid: str, text: str, mid: str | None, seq: int) -> None:
        if not uid or uid in (".", ".."):
            raise QQError("收件人标识无效。")
        body = {"content": text, "msg_type": 0, "msg_seq": seq}
        if mid:
            body["msg_id"] = mid
        action = "回复私聊" if mid else "主动通知（请核对权限和额度）"
        await self.api(f"/v2/users/{quote(uid, safe='')}/messages", action, body)
