"""Bark 单向通知通道。设备密钥由 MovieClaw 保管，仅随 POST 请求体发送。"""

import hashlib

import httpx
from movieclaw_sdk import net, plugin
from movieclaw_sdk.channels import (
    IM_CHANNELS,
    Account,
    Binding,
    BindResult,
    Capabilities,
    ChannelDriver,
    FormField,
    ReplyContext,
)

OFFICIAL = "https://api.day.app"


def _server(raw: str) -> str:
    address = raw.strip() or OFFICIAL
    try:
        url = httpx.URL(address)
    except httpx.InvalidURL:
        raise ValueError("Bark 服务器地址无效，请检查域名和端口。") from None
    if (
        url.scheme not in ("http", "https")
        or not url.host
        or (url.port is not None and not 1 <= url.port <= 65535)
        or url.userinfo
        or any(char.isspace() or char in "?#\\" for char in address)
    ):
        raise ValueError("请填写 HTTP(S) 服务器地址，不含账号、密码或查询参数。")
    server = str(url).rstrip("/").removesuffix("/push")
    if url.host == "api.day.app" and server != OFFICIAL:
        raise ValueError("使用官方服务请留空服务器地址，设备密钥单独填写。")
    return server


async def _push(credentials: dict[str, str], text: str) -> None:
    title, _, body = text.strip().partition("\n")
    payload = {
        "device_key": credentials["device_key"],
        "title": title if body else "MovieClaw",
        "body": body or title,
        "group": "MovieClaw",
    }
    try:
        async with httpx.AsyncClient(
            transport=net.http_transport("bark-channel"), timeout=10.0
        ) as client:
            response = await client.post(f"{credentials['server']}/push", json=payload)
    except httpx.HTTPError:
        raise ValueError("无法连接 Bark，请检查服务器地址、网络和证书。") from None
    if not response.is_success:
        raise ValueError(
            f"Bark 请求失败（HTTP {response.status_code}），请检查服务器地址和设备密钥。"
        )
    try:
        result = response.json()
    except ValueError:
        raise ValueError("Bark 未返回 JSON，请检查服务器地址和反向代理。") from None
    if not isinstance(result, dict) or result.get("code") != 200:
        raise ValueError("Bark 未确认推送成功，请核对服务器和设备密钥是否匹配。")


class BarkDriver(ChannelDriver):
    title = "Bark"
    description = "通过 Bark 推送到 iPhone，通知类型在「账号 → 通知」中选择。"
    capabilities = Capabilities(receive=False, max_text_len=900)
    binding = Binding.form(
        (
            FormField(
                "server",
                "服务器地址",
                required=False,
                placeholder=OFFICIAL,
                help="官方服务留空。自建请填根地址，可含路径前缀，例如 https://nas.example.com/bark",
            ),
            FormField(
                "device_key",
                "设备密钥（Device Key）",
                secret=True,
                help="填 Bark 中对应服务器的 Key，不要粘贴完整推送链接。",
            ),
        ),
        hint="绑定时会发送一条测试通知。请确认服务器可信，公网建议使用 HTTPS。",
    )

    async def validate(self, fields: dict[str, str]) -> BindResult:
        server = _server(fields.get("server", ""))
        key = fields.get("device_key", "").strip()
        if not key or any(c.isspace() or c in "/?#" for c in key):
            raise ValueError("请填写 Bark 设备密钥，不要填写完整推送链接。")
        if key in httpx.URL(server).path.split("/"):
            raise ValueError("请从服务器地址中移除设备密钥，仅在密钥栏填写。")
        credentials = {"server": server, "device_key": key}
        await _push(credentials, "MovieClaw\nBark 已接入，可以接收通知了。")
        account_id = hashlib.sha256(f"{server}\n{key}".encode()).hexdigest()[:24]
        return BindResult(
            account_id=account_id,
            display_name=f"Bark · {httpx.URL(server).host} · {account_id[:6]}",
            credentials=credentials,
        )

    def push_target(self, account: Account) -> ReplyContext:
        return ReplyContext(account.channel_id, account.id, "device")

    async def send(self, account: Account, reply: ReplyContext, text: str) -> None:
        await _push(account.credentials, text)


@plugin("bark-channel", title="Bark 通知")
async def apply(ctx) -> None:
    ctx.contribute(IM_CHANNELS, "bark", BarkDriver())
