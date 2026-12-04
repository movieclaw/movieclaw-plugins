"""成员共享入口的纯逻辑与隔离自测；不连接真实网盘，不触发真实任务。"""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

import p115board as board
import p115requests as requests
import p115flow as flow
import p115_import as plugin
from .test_flow import Store


class MemberSharing(unittest.IsolatedAsyncioTestCase):
    def test_member_preview_never_returns_cloud_or_delete_parameters(self):
        source = {
            "status": "ready", "message": "可以入库", "title": "测试剧", "year": 2026,
            "kind": "tv", "library_name": "剧集", "cloud_root_id": "private-id",
            "receive_code": "secret", "staging_dir_name": ".private",
            "items": [{"file_name": "测试剧 S01E01.mkv", "size": 100,
                       "season": 1, "episode": 1, "action": "replace", "share_id": "private"}],
            "old_files": [{"file_id": 1, "remote_path": "private"}],
        }
        result = board.member_plan_view(source)
        self.assertEqual(result["items"][0]["file_name"], "测试剧 S01E01.mkv")
        self.assertNotIn("share_id", result["items"][0])
        for private in ("cloud_root_id", "receive_code", "staging_dir_name", "old_files"):
            self.assertNotIn(private, result)

    def test_member_and_admin_same_link_do_not_share_request(self):
        args = ("abc-1234", "tv", None, None, None)
        self.assertNotEqual(flow.input_key(*args, owner="member"), flow.input_key(*args, owner=""))
        self.assertEqual(flow.input_key(*args), flow.input_key(*args, owner=""))

    async def test_member_notifications_are_never_broadcast(self):
        store = Store()
        await store.set("input:r", {"user": "member"}, secret=True)
        push = AsyncMock()
        await requests.notify_result_once(None, store, asyncio.Lock(), "r", {"message": "已入库"}, {}, push)
        await requests.notify_pause(None, store, SimpleNamespace(call=AsyncMock()), SimpleNamespace(job_id="j"),
                                    "r", "失败", push)
        push.assert_not_awaited()
        self.assertFalse((await store.get("request-state:r", {})).get("notified", False))

    async def test_member_target_must_remain_in_shared_libraries(self):
        ops = SimpleNamespace(call=AsyncMock())
        body = plugin.PlanBody(link="abc-1234", member_access=True, visible_library_ids=[1, 2])
        evidence = {"kind": "tv"}
        for target, expected_calls in ((None, 0), (3, 1)):
            resolved = {"status": "ready", "tmdb_id": 1, "kind": "tv", "library_id": target}
            ops.call.reset_mock()
            with self.assertRaises(Exception):
                await plugin._target(SimpleNamespace(), ops, kind="tv", title="测试", year=2026,
                                     tmdb_id=1, resolved=resolved)
            self.assertEqual(ops.call.await_count, expected_calls)


if __name__ == "__main__":
    unittest.main(verbosity=2)
