"""Count real Api115 HTTP calls with the upstream directory omission reproduced."""

from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, mock, skipUnless

import httpx
from cloud_115 import apply
from cloud_115.api import Api115
from cloud_115.backend import Pan115
from movieclaw_sdk import drives as dv


class Library115:
    def __init__(self):
        self.counts = Counter()
        self.names = {str(i): f"剧集 {i}" for i in range(100, 443)}
        self.videos = [
            {"fid": str(1000 + i), "cid": str(100 + i % 343), "n": f"{i}.mkv"}
            for i in range(11_512)
        ]
        self.events = []

    def respond(self, request):
        params = request.url.params
        if request.url.path == "/behavior/detail":
            return httpx.Response(200, json={"state": True, "data": {"list": self.events}})
        assert request.url.path == "/files"
        cid = params["cid"]
        offset = int(params["offset"])
        path = [{"cid": 0, "pid": 0, "name": "根目录"}, {"cid": 10, "pid": 0, "name": "大陆"}]
        if params.get("limit") == "1":
            self.counts["ancestors"] += 1
            path.append({"cid": cid, "pid": 10, "name": self.names[cid]})
            items, total = [], 0
        elif params["cur"] == "1":
            self.counts["direct_dirs"] += 1
            items = [{"cid": cid, "pid": 10, "n": name} for cid, name in self.names.items()]
            total = len(items)
        elif params.get("nf") == "1":
            self.counts["recursive_dirs"] += 1
            items, total = [], 0
        else:
            self.counts["recursive_files"] += 1
            items, total = self.videos[offset : offset + 360], len(self.videos)
        return httpx.Response(
            200, json={"state": True, "cid": cid, "count": total, "data": items, "path": path}
        )


def account():
    return dv.DriveAccount(user_id="10001", credentials={"UID": "1", "CID": "2", "SEID": "3", "KID": "4"})


class DirectoryPathTest(IsolatedAsyncioTestCase):
    async def test_apply_negotiates_cache_and_lists_without_it(self):
        cache_key = getattr(dv, "DRIVE_PATH_CACHE", None)
        ctx = mock.Mock()
        cache = ctx.use.return_value.scoped.return_value
        with mock.patch("cloud_115.Pan115", wraps=Pan115) as create_backend:
            await apply.apply(ctx)
        registry, backend_id, backend = ctx.contribute.call_args.args
        assert registry == dv.DRIVE_BACKENDS
        assert backend_id == "115"
        assert isinstance(backend, Pan115)
        if cache_key is None:
            assert apply.inject == ()
            ctx.use.assert_not_called()
            create_backend.assert_called_once_with(path_cache=None)
        else:
            assert apply.inject == (cache_key,)
            ctx.use.assert_called_once_with(cache_key)
            ctx.use.return_value.scoped.assert_called_once_with(ctx)
            create_backend.assert_called_once_with(path_cache=cache)

        remote = Library115()
        backend = Pan115(Api115(httpx.MockTransport(remote.respond)))
        for _ in range(2):
            remote.counts.clear()
            tree = await backend.list_tree(account(), "10")
            assert len(tree.files) == 11_512
            assert remote.counts == {
                "ancestors": 2, "direct_dirs": 1, "recursive_dirs": 1, "recursive_files": 32
            }

    @skipUnless(hasattr(dv, "DRIVE_PATH_CACHE"), "host has no persistent path cache")
    async def test_cold_warm_and_incremental_poll(self):
        from movieclaw_api.services.drives.path_cache import PathCache

        remote = Library115()
        directory = self.enterContext(TemporaryDirectory())
        tmp_path = Path(directory)
        cache_file = tmp_path / "paths.sqlite3"
        backend = Pan115(Api115(httpx.MockTransport(remote.respond)), path_cache=PathCache(cache_file))
        cold = await backend.list_tree(account(), "10")
        assert len(cold.files) == 11_512
        assert set(cold.dir_ids) == {"10", *remote.names}
        assert remote.counts == {
            "ancestors": 2, "direct_dirs": 1, "recursive_dirs": 1, "recursive_files": 32
        }
        print("Cold:", sum(remote.counts.values()), dict(remote.counts))

        remote.counts.clear()
        restarted = Pan115(Api115(httpx.MockTransport(remote.respond)), path_cache=PathCache(cache_file))
        warm = await restarted.list_tree(account(), "10")
        assert warm == cold
        assert remote.counts == {"recursive_dirs": 1, "recursive_files": 32}
        print("Warm:", sum(remote.counts.values()), dict(remote.counts))

        # A rename and a removal invalidate only the changed directories and their descendants.
        remote.names["100"] = "已改名"
        del remote.names["101"]
        remote.videos = [f for f in remote.videos if f["cid"] != "101"]
        remote.events = [
            {"id": "3", "type": 22, "file_id": "101", "parent_id": "10"},
            {"id": "2", "type": 20, "file_id": "100", "file_name": "已改名", "parent_id": "10"},
        ]
        page = await restarted.changes(account(), "1")
        assert page.cursor == "3"
        assert set(await PathCache(cache_file).get(account=account().user_id, cids={"100", "101", "102"})) == {"102"}
        remote.counts.clear()
        updated = await restarted.list_tree(account(), "10")
        assert updated.files[0].rel_path == "已改名/0.mkv"
        assert all(f.parent_id != "101" for f in updated.files)
        assert remote.counts["ancestors"] == 1

        remote.events = [
            {"id": "4", "type": 17, "file_id": "443", "file_name": "新剧", "parent_id": "10"},
            *remote.events,
        ]
        remote.names["443"] = "新剧"
        remote.videos.append({"fid": "98765", "cid": "443", "n": "新剧.mkv"})
        await restarted.changes(account(), "3")
        remote.counts.clear()
        added = await restarted.list_tree(account(), "10")
        assert added.files[-1].rel_path == "新剧/新剧.mkv"
        assert remote.counts["ancestors"] == 1
        assert set(await PathCache(cache_file).get(account=account().user_id, cids={"100", "443"})) == {
            "100", "443"
        }


    @skipUnless(hasattr(dv, "DRIVE_PATH_CACHE"), "host has no persistent path cache")
    async def test_path_cache_limits_expiration_and_account_scope(self):
        from movieclaw_api.services.drives import path_cache
        from movieclaw_api.services.drives.path_cache import PathCache

        directory = self.enterContext(TemporaryDirectory())
        tmp_path = Path(directory)
        now = 100
        self.enterContext(mock.patch.object(path_cache.time, "time", lambda: now))
        self.enterContext(mock.patch.object(path_cache, "MAX_ROWS", 3))
        cache = PathCache(tmp_path / "paths.sqlite3")
        chain = (("10", "大陆"), ("11", "剧集"), ("12", "第一季"))
        await cache.put(account="account-a", paths={"10": chain[:1], "11": chain[:2], "12": chain})
        await cache.put(account="account-b", paths={"12": chain})
        assert await cache.get(account="account-a", cids={"10", "11", "12"}) == {"11": chain[:2], "12": chain}
        await cache.invalidate(account="account-a", cids={"11"})
        assert await cache.get(account="account-a", cids={"11", "12"}) == {}
        assert await cache.get(account="account-b", cids={"12"}) == {"12": chain}
        now += path_cache.TTL
        assert await cache.get(account="account-b", cids={"12"}) == {}
