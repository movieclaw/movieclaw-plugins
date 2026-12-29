"""扫码会话独立测试。凭据样本用 Node.js crypto 合成，与任何实际账号无关。"""

import asyncio
import base64
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from movieclaw_sdk import net
from movieclaw_sdk.channels import ChannelInputError
from movieclaw_sdk.runner import RemoteContext, Runner
from qqbot_channel import binding
from qqbot_channel.client import QQError
from qqbot_channel.driver import QQDriver

KEY = base64.b64decode("KWzxEUft4a9HiOZpr79fyV2w5LEyWTq9IT3hpECUKaY=")
SAMPLE = {"bot_appid": "2468", "user_openid": "user-test",
          "bot_encrypt_secret": "1lyWhjs2a6bbUolY41q4a8rK42BuWC9XT6VB4Yl+HLwWlzSwoca97A=="}


class ScanTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ctx = RemoteContext(Runner(), "qqbot-channel", "QQ", None, ())
        self.driver = QQDriver(self.ctx)
        self.addAsyncCleanup(self.ctx.dispose)
        self.addAsyncCleanup(self.driver.close)
        self.enterContext(patch.object(binding, "POLL_SECONDS", 0.01))
        self.enterContext(patch.object(net, "http_transport", lambda _: httpx.MockTransport(
            lambda req: httpx.Response(200, json={"retcode": 5, "msg": "test-private-details"}))))

    def test_interop_with_node(self):
        self.assertEqual(binding.credentials(SAMPLE, KEY), ("2468", "example-only", "user-test"))

    def test_invalid_response(self):
        for detail in ({"bot_appid": "nan"}, {"bot_encrypt_secret": "bad"},
                       {"bot_encrypt_secret": ""}, {"user_openid": ["alice"]}):
            with self.assertRaises(QQError):
                binding.credentials({**SAMPLE, **detail}, KEY)
        with self.assertRaises(QQError):
            binding.credentials(SAMPLE, bytes(32))

    async def test_creation_failure_hides_qq_response(self):
        with self.assertRaises(ChannelInputError) as error:
            await self.driver.begin_flow([])
        self.assertNotIn("test-private-details", str(error.exception))
        self.assertFalse(self.driver.scans)

    async def test_auto_refresh_and_cancel(self):
        actions = [{"task_id": "a"}, {"status": 3}, {"task_id": "b"}]
        events = []
        async def service(name, data):
            events.append((name, data))
            if actions:
                return actions.pop(0)
            return {"status": 1}

        with patch.object(binding, "_call", service):
            first = await self.driver.begin_flow([])
            async with asyncio.timeout(1):
                while len(events) < 4:
                    await asyncio.sleep(0.01)
            second = await self.driver.flow_state(first.flow_id)
            self.assertIn("task_id=a&", first.qr)
            self.assertIn("task_id=b&", second.qr)
            self.assertNotEqual(events[0][1]["key"], events[2][1]["key"])
            self.assertEqual(events[3][1], {"task_id": "b"})
            await self.driver.cancel_flow(first.flow_id)
            self.assertFalse(self.driver.scans)
            self.assertEqual((await self.driver.flow_state(first.flow_id)).status, "expired")
            count = len(events)
            await asyncio.sleep(0.04)
            self.assertEqual(len(events), count)

    async def test_timeout_stops_polling(self):
        with patch.object(binding, "SCAN_SECONDS", 0.05), patch.object(
            binding, "_call", AsyncMock(return_value={"task_id": "waiting", "status": 1})
        ):
            state = await self.driver.begin_flow([])
            await asyncio.wait_for(self.driver.scans[state.flow_id].worker, 1)
            result = await self.driver.flow_state(state.flow_id)
            self.assertEqual(result.status, "expired")
            self.assertIsNone(result.qr)
            self.assertIsNone(result.result)

    async def test_parallel_scans_independent(self):
        async def service(name, data):
            if name == "create_bind_task":
                return {"task_id": "task"}
            return {"status": 1}
        with patch.object(binding, "_call", service):
            a, b = await asyncio.gather(self.driver.begin_flow([]), self.driver.begin_flow([]))
            self.assertNotEqual(a.flow_id, b.flow_id)
            await self.driver.cancel_flow(a.flow_id)
            self.assertEqual((await self.driver.flow_state(b.flow_id)).status, "pending")
            await self.driver.close()
            self.assertFalse(self.driver.scans)
