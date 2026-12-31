"""验证 Bark 的官方接口、自建地址和绑定失败行为，不访问外网。"""

import asyncio
import json

import httpx
import pytest

import bark_channel as bark

KEY = "OnlyForThisTestKey"


def intercept(monkeypatch, handler):
    def transport(service):
        assert service == "bark-channel"
        return httpx.MockTransport(handler)

    monkeypatch.setattr(bark.net, "http_transport", transport)


def test_official(monkeypatch):
    messages = []

    def handler(request):
        assert (
            request.method == "POST" and str(request.url) == "https://api.day.app/push"
        )
        assert request.headers["content-type"] == "application/json"
        assert KEY not in str(request.headers)
        messages.append(json.loads(request.content))
        return httpx.Response(200, json={"code": 200, "message": "success"})

    intercept(monkeypatch, handler)
    driver = bark.BarkDriver()
    account = asyncio.run(driver.validate({"device_key": " " + KEY + " "}))
    again = asyncio.run(
        driver.validate({"device_key": KEY, "server": "https://api.day.app/"})
    )
    assert account.account_id == again.account_id
    assert KEY not in account.account_id + account.display_name
    assert messages[0]["device_key"] == KEY
    asyncio.run(bark._push(account.credentials, '新片入库\n标题 / "电影" & 🎞️\n第 2 季'))
    assert messages[-1] == {
        "device_key": KEY,
        "group": "MovieClaw",
        "title": "新片入库",
        "body": '标题 / "电影" & 🎞️\n第 2 季',
    }


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("   ", "https://api.day.app"),
        ("https://api.day.app/push/", "https://api.day.app"),
        (" http://192.168.1.3:8080/ ", "http://192.168.1.3:8080"),
        ("https://nas.example:9443/Bark/push", "https://nas.example:9443/Bark"),
        ("http://[::1]:9080/bark/", "http://[::1]:9080/bark"),
    ],
)
def test_server(raw, expected):
    assert bark._server(raw) == expected


@pytest.mark.parametrize(
    "address",
    [
        "no-scheme",
        "ftp://example.org",
        "https://",
        "https://user:pw@example.org",
        "http://api.day.app",
        "https://api.day.app/aKey",
        "https://example.org?key=a",
        "https://example.org#key",
        "https://a b",
        "http://localhost:abc",
        "http://localhost:65536",
        "http://localhost:0",
    ],
)
def test_bad_address(address):
    with pytest.raises(ValueError):
        bark._server(address)


@pytest.mark.parametrize(
    "key", ["", "  ", "with space", "https://api.day.app/secret/示例"]
)
def test_bad_key(key):
    with pytest.raises(ValueError, match="设备密钥"):
        asyncio.run(bark.BarkDriver().validate({"device_key": key}))


@pytest.mark.parametrize(
    "status,content",
    [
        (200, '{"code":400,"message":"' + KEY + '"}'),
        (200, "<html>请登录</html>"),
        (200, "[]"),
        (307, ""),
        (401, KEY),
        (500, KEY),
        (None, ""),
    ],
)
def test_rejected(monkeypatch, status, content):
    def reject(request):
        if status is None:
            raise httpx.ConnectTimeout(KEY)
        return httpx.Response(
            status, text=content, headers={"Location": "https://other.example/"}
        )

    intercept(monkeypatch, reject)
    with pytest.raises(ValueError) as caught:
        asyncio.run(bark.BarkDriver().validate({"device_key": KEY}))
    assert KEY not in str(caught.value)


def test_no_key_in_server():
    with pytest.raises(ValueError, match="移除设备密钥"):
        asyncio.run(
            bark.BarkDriver().validate(
                {"server": "https://nas.example/" + KEY, "device_key": KEY}
            )
        )
