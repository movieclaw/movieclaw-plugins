"""匿名磁力：先暂存、再识别；全程内存网盘，不访问真实文件。"""
import logging
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from movieclaw_sdk.jobs import JobBlocked, JobRetry

import p115api as api
import p115probe as probe
import p115_import as plugin
from .test_flow import Store, Context, Ops
import p115flow as flow


class Pan:
    def __init__(self):
        self.files={"root":[], "staging":[]}
        self.adds=[]
        self.moves=[]
        self.tasks=[]
    async def ensure_dir(self,root,parts):
        cid="staging" if root=="root" else "target-staging"
        self.files.setdefault(cid,[])
        return cid
    async def list_dir(self,cid):return list(self.files.get(cid,[]))
    async def offline_add(self,urls,cid):self.adds.append((urls,cid))
    async def offline_tasks(self,page=1):return {"tasks":self.tasks,"page_count":1}
    async def move(self,ids,cid):
        self.moves.append((ids,cid))
        self.files.setdefault(cid,[])
        for rows in self.files.values():
            for row in list(rows):
                if row.remote_id in ids:
                    rows.remove(row);self.files[cid].append(row)


def plan_for(staging_id=None):
    return {"status":"deferred","library_id":9,"library_name":"电影","cloud_root_id":"root",
        "cloud_root_path":"电影","cloud_account_id":1,"staging_dir_name":".p115-import/offline-abc",
        "probe_items":[{"url":"magnet:?xt=urn:btih:"+"a"*40,"name":"","size":0,
                        "info_hash":"a"*40,"kind":"magnet"}]}


class ProbeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.pan=Pan()
        self.ops=SimpleNamespace(call=AsyncMock())
        self.store=Store()
        self.rebuild=AsyncMock(return_value={"status":"not_found","candidates":[]})
        self.worker=probe.OfflineProbe(SimpleNamespace(config=SimpleNamespace(),logger=logging.getLogger("test")),self.pan,self.ops,self.store,self.rebuild)
        self.body=plugin.PlanBody(link="magnet:?xt=urn:btih:"+"a"*40)
        self.saved={}

    async def test_download_then_read_nested_real_filename(self):
        self.pan.tasks=[{"info_hash":"a"*40,"status":2,"wp_path_id":"staging","delete_file_id":"folder"}]
        self.pan.files["staging"]=[api.Entry("folder","Mousetrap.2026.S01",True)]
        self.pan.files["folder"]=[api.Entry("video","Mousetrap.2026.S01E01.2160p.mkv",False,100)]
        with patch("asyncio.sleep",AsyncMock()):
            with self.assertRaises(JobBlocked) as caught:
                await self.worker.handle(Context(),self.body,plan_for(),"ref",self.saved)
        self.assertEqual(self.pan.adds,[])  # 已在115的相同任务不重复提交
        ready=self.saved["probe"]["ready"]
        self.assertEqual(ready["a"*40]["name"],"Mousetrap.2026.S01/Mousetrap.2026.S01E01.2160p.mkv")
        self.assertIn("已读取真实文件名",caught.exception.message)
        self.assertEqual(self.rebuild.await_count,1)

    async def test_success_relocates_same_batch_without_redownload(self):
        self.saved={"probe":{"request_ref":"ref","cloud_root_id":"root","cloud_account_id":1,
            "staging_id":"staging","submitted":True,"ready":{"a"*40:{
                "url":"magnet:?xt=urn:btih:"+"a"*40,"name":"Mousetrap.2026.S01E01.mkv","size":100,
                "info_hash":"a"*40,"kind":"magnet","remote_id":"v"}}}}
        self.pan.files["root"]=[api.Entry("holder",".p115-import",True)]
        self.pan.files["holder"]=[api.Entry("staging","offline-abc",True)]
        self.pan.files["new-root"]=[]
        self.pan.files["staging"]=[api.Entry("v","Mousetrap.2026.S01E01.mkv",False,100)]
        final={"status":"ready","library_id":12,"tmdb_id":1,"cloud_account_id":1,
               "cloud_root_id":"new-root","cloud_root_path":"剧集/日韩剧",
               "staging_dir_name":".p115-import/offline-abc"}
        recognized={"kind":"movie","tmdb_id":1,"title":"Mousetrap","year":2026}
        self.rebuild.return_value=final
        with patch.object(plugin,"_recognize_input",AsyncMock(return_value=(None,recognized))), \
             patch("asyncio.sleep",AsyncMock()):
            result=await self.worker.handle(Context(),self.body,plan_for(),"ref",self.saved)
        self.assertEqual(result["status"],"ready")
        self.assertEqual(result["request_ref"],"ref")
        self.assertEqual(self.pan.moves,[(["staging"],"target-staging")])
        self.assertTrue(self.saved["probe_completed"])
        self.assertEqual(self.pan.adds,[])
        transfer=self.store.data["flow:"+__import__("p115flow").digest(["ref",12,1])]
        self.assertTrue(transfer["probe_ready"])
        self.assertEqual(transfer["staging_id"],"staging")

    async def test_failed_download_does_not_claim_random_file(self):
        self.pan.tasks=[{"info_hash":"a"*40,"status":-1,"wp_path_id":"staging","err_code":1}]
        self.pan.files["staging"]=[api.Entry("random","别的片.2026.mkv",False,100)]
        with self.assertRaises(JobBlocked):
            await self.worker.handle(Context(),self.body,plan_for(),"ref",self.saved)
        self.assertEqual(self.saved["probe"].get("ready",{}),{})

    async def test_existing_task_in_other_directory_adopted_not_resubmitted(self):
        self.pan.tasks=[{"info_hash":"a"*40,"status":2,"wp_path_id":"other","delete_file_id":"v"}]
        async def old_batch(root):
            self.assertEqual(root,"other")
            raise JobRetry("已接上旧落点")
        self.worker.walk=old_batch
        with self.assertRaises(JobRetry):
            await self.worker.handle(Context(),self.body,plan_for(),"ref",self.saved)
        self.assertEqual(self.pan.adds,[])

    async def test_retry_after_intent_does_not_duplicate_add(self):
        self.pan.tasks=[{"info_hash":"a"*40,"status":1,"wp_path_id":"staging"}]
        self.saved={"probe":{"request_ref":"ref","cloud_root_id":"root","cloud_account_id":1,
            "staging_id":"staging","submit_intent":True}}
        original=self.worker.walk
        async def timeout_after_intent(root):
            raise JobRetry("模拟等待超时")
        self.worker.walk=timeout_after_intent
        with self.assertRaises(JobRetry):
            await self.worker.handle(Context(),self.body,plan_for(),"ref",self.saved)
        self.assertEqual(self.pan.adds,[])


class HandoffTests(unittest.IsolatedAsyncioTestCase):
    async def test_probe_checkpoint_moves_real_nested_file_without_resubmit(self):
        pl={"request_ref":"ref","title":"剧","tmdb_id":1,"kind":"tv",
            "library_id":12,"library_name":"日韩剧","cloud_account_id":1,"cloud_root_id":"root",
            "cloud_root_path":"网盘/日韩剧","entry_dir_name":"剧 (2026)",
            "staging_dir_name":".p115-import/offline-abc","items":[{"share_id":"magnet:?xt=urn:btih:"+"a"*40,
                "share_path":"Mousetrap.2026/Mousetrap.2026.2160p.mkv","size":100,"season":1,
                "episode":1,"season_dir":"Season 01","file_name":"剧.2026.S01E01.mkv",
                "action":"replace","subs":[],"existing":[],"source":"magnet","info_hash":"a"*40}],
            "old_files":[],"skipped":[]}
        class NestedPan(Pan):
            async def ensure_dir(self,root,parts):
                if parts[0]==".p115-import":return "staging"
                return "target"
            async def rename_many(self,pairs):
                for fid,name in pairs:
                    for rows in self.files.values():
                        for row in rows:
                            if row.remote_id==fid:row.name=name
            async def delete(self,ids):
                for cid in ids:self.files.pop(cid,None)
                for rows in self.files.values():
                    for row in list(rows):
                        if row.remote_id in ids:rows.remove(row)
        pan=NestedPan()
        pan.files["target"]=[]
        folder=api.Entry("folder","Mousetrap.2026",True);folder.parent_id="staging"
        video=api.Entry("101","Mousetrap.2026.2160p.mkv",False,100);video.parent_id="folder"
        pan.files["staging"]=[folder]
        pan.files["folder"]=[video]
        ops=Ops();ops.pan=pan
        store=Store()
        key="flow:"+flow.digest(["ref",12,1])
        await store.set(key,{"probe_ready":True,"staging_id":"staging","submitted":True},secret=True)
        pipeline=flow.Flow(SimpleNamespace(logger=logging.getLogger("test")),pan,ops,store,
            Context(),pl,existing=ops.inventory,wait_seconds=0,scan_seconds=1,cloud_max_seconds=0)
        result=await pipeline.run()
        self.assertTrue(result["inventory_verified"])
        self.assertEqual(pan.adds,[])
        self.assertEqual(result["moved"][0]["size"],100)
        self.assertEqual(pan.files["target"][0].remote_id,"101")


class Pure(unittest.TestCase):
    def test_choose_staging_uses_existing_115_library(self):
        async def run():
            ops=SimpleNamespace(call=AsyncMock(return_value=[{"id":9,"kind":"movie","is_default":True,
                "name":"电影","cloud_folders":[{"is_primary":True,"backend":"115","account_id":1,
                    "remote_dir_id":"root","display_path":"电影"}]}]))
            return await probe.choose_staging(ops,"movie")
        import asyncio
        result=asyncio.run(run())
        self.assertEqual(result["cloud_root_id"],"root")
        self.assertEqual(result["library_id"],9)


if __name__ == "__main__":unittest.main()
