"""只用内存模拟计划和删除回执，绝不操作真实文件。"""
import asyncio
import logging
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock
from movieclaw_sdk.jobs import JobBlocked
import p115api as api
import p115night as night
import p115stage as stage
from .test_flow import Store


class Night(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store=Store()
        self.binding={'path':'影视基地/暂存','ids':['11','22'],'account':7}
        self.store.data[stage.BINDING]=self.binding
        self.files={'0':[api.Entry('11','影视基地',True)],'11':[api.Entry('22','暂存',True)],
            '22':[api.Entry('31','MC-'+'b'*24,True,parent_id='22'),api.Entry('32','自己放的',True,parent_id='22'),
                  api.Entry('33','散文件.mkv',False,100,parent_id='22')],
            '31':[api.Entry('45','未入库.mkv',False,30),api.Entry('46','字幕.ass',False,40)]}
        self.pan=SimpleNamespace(_use_open=AsyncMock(return_value=True),_open_list=AsyncMock(side_effect=lambda cid:self.files[cid]),
            open_json=AsyncMock(return_value={'state':True}),offline_tasks=AsyncMock(return_value={'count':0,'tasks':[]}))
        self.active=[]
        self.library={'account_id':7,'backend':'115','display_path':'影视基地/电影','remote_dir_id':'999'}
        async def call(name,args):
            if name=='jobs.list':return {'items':self.active}
            if name=='library.list':return [{'cloud_folders':[self.library]}]
            raise AssertionError(name)
        self.ctx=SimpleNamespace(config=SimpleNamespace(dry_run=False),logger=logging.getLogger('night-test'))
        self.task=night.Nightly(self.ctx,self.pan,SimpleNamespace(call=call),self.store,asyncio.Lock())

    async def enable(self,mode='all'):
        await self.task.configure(night.NightSettings(mode=mode,expected_dir_id='22',yes=True))
        self.pan.open_json.assert_not_awaited()

    async def test_disabled_and_preview(self):
        view=await self.task.configure(night.NightSettings(mode='all'))
        self.assertEqual(view['count'],2)
        await self.task.run()
        self.pan.open_json.assert_not_awaited()
        self.assertEqual((await self.task.settings())['mode'],'off')

    async def test_all_and_root_protection(self):
        await self.enable()
        await self.task.run()
        self.pan.open_json.assert_awaited_once()
        self.assertEqual(self.pan.open_json.await_args.kwargs['form'],{'parent_id':'22','file_ids':'31,32'})
        self.assertEqual((await self.task.settings())['last']['accepted'],2)
        await self.task.configure(night.NightSettings(mode='off'))
        await self.task.run()
        self.pan.open_json.assert_awaited_once()

    async def test_mc_only(self):
        await self.enable('batches')
        await self.task.run()
        self.assertEqual(self.pan.open_json.await_args.kwargs['form']['file_ids'],'31')

    async def test_wrong_confirmation(self):
        with self.assertRaises(JobBlocked):await self.task.configure(night.NightSettings(mode='all',yes=True,expected_dir_id='31'))
        await self.task.run();self.pan.open_json.assert_not_awaited()

    async def test_busy_or_preview_mode(self):
        await self.enable();self.active=[{'status':'running'}]
        await self.task.run();self.active=[]
        self.ctx.config.dry_run=True;await self.task.run()
        self.ctx.config.dry_run=False
        self.pan.offline_tasks.return_value={'tasks':[{'wp_path_id':'31','status':1}],'page_count':1}
        await self.task.run();self.pan.open_json.assert_not_awaited()

    async def test_changed_binding_or_moved_library(self):
        await self.enable();self.store.data[stage.BINDING]={**self.binding,'ids':['11','23']}
        with self.assertRaises(JobBlocked):await self.task.run()
        self.store.data[stage.BINDING]=self.binding
        self.library['display_path']='影视基地/暂存/子文件夹'
        with self.assertRaises(JobBlocked):await self.task.run()
        self.pan.open_json.assert_not_awaited()

    async def test_invalid_parent_or_ancestor(self):
        await self.enable();self.files['22'][0].parent_id='99'
        with self.assertRaises(JobBlocked):await self.task.run()
        self.files['22'][0].parent_id='22';self.files['22'][0].remote_id='11'
        with self.assertRaises(JobBlocked):await self.task.run()
        self.pan.open_json.assert_not_awaited()

    async def test_race_new_folder_excluded(self):
        await self.enable()
        async def change(page):
            self.files['22'].append(api.Entry('99','刚创建',True,parent_id='22'))
            return {'tasks':[]}
        self.pan.offline_tasks.side_effect=change
        await self.task.run()
        self.assertEqual(self.pan.open_json.await_args.kwargs['form']['file_ids'],'31,32')

    async def test_no_web_fallback(self):
        await self.enable();self.pan._use_open.return_value=False
        with self.assertRaises(JobBlocked):await self.task.run()
        self.pan.open_json.assert_not_awaited()
