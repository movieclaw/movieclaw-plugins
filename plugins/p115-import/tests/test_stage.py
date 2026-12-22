"""先收齐后识别。所有 115、扫描、提交流程均为内存模拟。"""
import logging
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from movieclaw_sdk.jobs import JobBlocked, JobRef, JobCancelled
import p115_import as p
import p115requests as req
import p115stage as st
import p115flow as flow
import p115api as api
from .test_flow import Store, Context, Pan, Ops, plan

ROOT = 'test-staging'
BASE = 'test-base'
LIBS = [{'cloud_folders':[{'backend':'115','account_id':1,'remote_dir_id':'root','display_path':'影视基地/电影'}]}]
SHARE = 'https://115.com/s/abc?password=1234'
ED = 'ed2k://|file|old.mkv|300|' + 'a'*32 + '|/'
MAG = 'magnet:?xt=urn:btih:' + 'b'*40


class Fake(Pan):
    def __init__(self):
        super().__init__()
        self.files.update({'0':[api.Entry(BASE, '影视基地', True)], BASE:[api.Entry(ROOT, '暂存', True)],
                           ROOT:[api.Entry('private', '原有文件.mkv', False, 999)]})
        self.files[BASE].append(api.Entry('root','电影',True))
        self._use_open=AsyncMock(return_value=False)
        self.web_login=AsyncMock(return_value=True)
        self.calls=[]
        self.delayed=False
        self.lost=False

    async def mkdir(self, parent, name):
        assert parent == ROOT
        cid = 'batch' + str(len(self.files[parent]))
        self.files[parent].append(api.Entry(cid, name, True))
        self.files[cid]=[]
        return cid

    async def share_snap(self, *args):
        return {'data':{'count':1,'list':[{'cid':'s1','n':'Show'}]}}

    async def share_receive(self, code, pwd, ids, cid):
        assert ids == ['s1'] and cid.startswith('batch')
        self.calls.append('share')
        self.files[cid].append(api.Entry('d1','Show',True))
        self.files['d1']=[api.Entry('101','Show.S01E01.mkv',False,100,'A')]
        if not self.delayed:
            self.add_sub()
        if self.lost:
            raise api.ApiError('回执丢失')
        return {'data':1}

    def add_sub(self):
        self.files['d1'].append(api.Entry('102','Show.S01E01.srt',False,10))

    async def share_tree(self, *args, **kwargs):
        assert kwargs['fresh']
        self.calls.append('verify')
        return [api.ShareFile('s1','Show',True,rel_path='Show'),
                api.ShareFile('sv','Show.S01E01.mkv',False,100,'A','Show/Show.S01E01.mkv'),
                api.ShareFile('ss','Show.S01E01.srt',False,10,'','Show/Show.S01E01.srt')]

    async def offline_add(self, urls, cid):
        self.calls.append('offline')
        for n,url in enumerate(urls):
            item=api.parse_offline(url)[0]
            fid=str(110+n)
            self.files[cid].append(api.Entry(fid, f'Show.S01E{n+1:02d}.mkv',False,500+n))
            self.tasks.append({'status':2,'wp_path_id':cid,'delete_file_id':fid,'info_hash':item.info_hash})
        return [{'state':True,'url':u,'info_hash':api.parse_offline(u)[0].info_hash} for u in urls]


class Central(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.pan=Fake()
        self.context=Context()
        self.store=Store()
        self.store.data[st.BINDING]={'account':1,'ids':[BASE,ROOT],'path':'影视基地/暂存'}
        self.ctx=SimpleNamespace(config=p.Settings(),logger=logging.getLogger('stage'))
        self.jobs=SimpleNamespace(create=AsyncMock(side_effect=lambda name,**kw: JobRef('job'+kw['dedupe_key'],name,'queued',True)))
        self.ops=SimpleNamespace(call=AsyncMock(side_effect=lambda name, args: LIBS if name=='library.list' else {'status':'queued'}))
        self.runner=req.RequestRunner(self.ctx,self.store,self.jobs,self.ops,plan_body=p.PlanBody,
            build_plan=AsyncMock(),push=AsyncMock(),pan=self.pan)

    async def send(self, link):
        if api.parse_offline(link):
            self.pan._use_open.return_value=True
            self.pan._web_list=self.pan.list_dir
            self.pan.open_json=AsyncMock(return_value={'data':{}})
        await req.submit(self.ctx,self.store,self.jobs,self.ops,p.ApplyBody(link=link,yes=True))
        return self.jobs.create.call_args.kwargs['input']

    async def test_share_waits_for_subtitle_then_real_ids_and_real_flow(self):
        data=await self.send(SHARE)
        self.pan.delayed=True
        async def arrived(*args):
            self.assertEqual(self.pan.calls,['share','verify'])
            self.assertEqual(self.jobs.create.await_count,1)
            self.pan.add_sub()
        async def build(ctx,ops,body,meta,tree,*_):
            self.assertEqual(tree[-1].share_id,'102')
            result=plan();result['status']='ready'
            result['items'][0].update(share_id='101',sha1='A',share_path='Show/Show.S01E01.mkv',subs=['Show/Show.S01E01.srt'])
            return result
        with patch.object(flow,'cancellable_sleep',arrived),patch.object(p,'plan_tree',build):
            result=await self.runner.handle(self.context,data)
        self.assertEqual(result['status'],'dispatched')
        ref=self.jobs.create.call_args.kwargs['input']['plan_ref']
        work=await self.store.get(ref)
        self.assertEqual(work['stage']['cid'],'batch1')
        self.assertFalse(self.runner.build_plan.called)
        ops=Ops();ops.pan=self.pan
        job=flow.Flow(self.ctx,self.pan,ops,self.store,self.context,work,existing=ops.inventory)
        result=await job.run()
        self.assertTrue(result['inventory_verified'])
        self.assertEqual({e.remote_id for e in self.pan.files['target']},{'101','102'})
        self.assertFalse(self.pan.deletes)
        self.assertEqual(self.pan.files[ROOT][0].remote_id,'private')
        self.assertEqual(self.pan.calls.count('share'),1)
        self.assertTrue((await job.run())['inventory_verified'])

    async def test_lost_response_rechecks_without_receiving_again(self):
        data=await self.send(SHARE)
        self.pan.lost=True
        raw=await self.store.get('input:'+data['request_ref'])
        with self.assertRaises(api.ApiError):
            await st.receive(self.runner,self.context,'r',raw)
        keys=await st.receive(self.runner,self.context,'r',raw)
        self.assertTrue((await self.store.get(keys[0]))['ready'])
        self.assertEqual(self.pan.calls.count('share'),1)

    async def test_offline_waits_for_all_real_sizes(self):
        data=await self.send(ED+'\n'+MAG)
        orig=self.pan.offline_add
        async def delayed(*args):
            response=await orig(*args)
            self.pan.tasks[-1]['status']=1
            return response
        self.pan.offline_add=delayed
        async def arrive(*args):
            self.assertEqual(self.jobs.create.await_count,1)
            self.pan.tasks[-1]['status']=2
        with patch.object(flow,'cancellable_sleep',arrive),patch.object(p,'plan_tree',new=AsyncMock(return_value={'status':'nothing_to_do'})) as build:
            await self.runner.handle(self.context,data)
            tree=build.await_args.args[4]
            self.assertEqual([row.size for row in tree],[500,501])
            self.assertEqual(tree[0].name,'Show.S01E01.mkv')
        self.assertEqual(self.pan.calls,['offline'])

    async def test_mixed_submits_both_before_check_and_cancels_without_dispatch(self):
        data=await self.send(SHARE+'\n'+ED)
        self.pan.delayed=True
        with patch.object(flow,'cancellable_sleep',side_effect=JobCancelled()):
            with self.assertRaises(JobCancelled):
                await self.runner.handle(self.context,data)
        self.assertEqual(self.pan.calls,['share','offline','verify'])
        self.assertEqual(self.jobs.create.await_count,1)
        self.pan.add_sub()
        result=await self.runner.handle(self.context,data)
        self.assertEqual(len(result['requests']),2)
        self.assertEqual(self.pan.calls,['share','offline','verify'])
        with patch.object(p,'plan_tree',new=AsyncMock(return_value={'status':'nothing_to_do'})):
            for item in result['requests']:
                await self.runner.handle(self.context,{'request_ref':item['request_ref']})
        self.assertEqual(self.pan.calls,['share','offline','verify'])

    async def test_failed_offline_no_partial_dispatch(self):
        data=await self.send(ED+'\n'+MAG)
        orig=self.pan.offline_add
        async def failed(*args):
            response=await orig(*args)
            self.pan.tasks[-1]['status']=-1
            return response
        self.pan.offline_add=failed
        with self.assertRaises(JobBlocked):await self.runner.handle(self.context,data)
        self.assertEqual(self.jobs.create.await_count,1)
        self.assertFalse(self.pan.deletes)

    async def test_wrong_root_or_old_batch_never_used(self):
        data=await self.send(SHARE)
        self.pan.files[BASE][0].remote_id='wrong'
        with self.assertRaises(JobBlocked):await self.runner.handle(self.context,data)
        self.assertFalse(self.pan.calls)
        self.pan.files[BASE][0].remote_id=ROOT
        self.pan.delayed=True
        with patch.object(flow,'cancellable_sleep',side_effect=JobCancelled()):
            with self.assertRaises(JobCancelled):await self.runner.handle(self.context,data)
        self.pan.files[ROOT][-1].remote_id='replaced'
        with self.assertRaises(JobBlocked):await self.runner.handle(self.context,data)
        self.assertEqual(self.pan.calls.count('share'),1)

    async def test_mixed_work_split_never_resubmits(self):
        data=await self.send(SHARE)
        parts=[{'title':'Show','paths':['Show/Show.S01E01.mkv'],'kind':'tv','tmdb_id':5}]
        pending=[{'directory':'待确认','paths':['待确认/E01.mkv']}]
        with patch.object(p,'plan_tree',new=AsyncMock(return_value={'status':'mixed','plans':parts,'pending_works':pending})):
            result=await self.runner.handle(self.context,data)
        self.assertEqual(result['pending_works'],pending)
        self.assertEqual((await self.store.get('request-state:'+data['request_ref']))['pending_works'],pending)
        self.assertEqual(await self.pan.list_dir('batch1'),self.pan.files['batch1'])
        child=result['requests'][0]['request_ref']
        with patch.object(p,'plan_tree',new=AsyncMock(return_value={'status':'nothing_to_do'})) as build:
            await self.runner.handle(self.context,{'request_ref':child})
            self.assertEqual(build.await_args.args[2].path_filter,parts[0]['paths'])
        self.assertEqual(self.pan.calls.count('share'),1)

    async def test_dry_run(self):
        data=await self.send(SHARE)
        self.ctx.config.dry_run=True
        self.runner.build_plan.return_value={'status':'ready'}
        self.assertEqual((await self.runner.handle(self.context,data))['status'],'dry_run')
        self.assertFalse(self.pan.calls)
        self.assertEqual(len(self.pan.files[ROOT]),1)

    async def test_actual_plan_with_real_tree_and_recheck(self):
        data=await self.send(SHARE)
        result=plan()
        result.update(status='ready',templates=p.naming.Templates(),media_item_id=None,year=2026,existing=[],known_seasons=[1])
        with patch.object(p,'_recognize_input',new=AsyncMock(return_value=({'kind':'tv'},result))),patch.object(p,'_target',new=AsyncMock(return_value=result)):
            await self.runner.handle(self.context,data)
        ref=self.jobs.create.call_args.kwargs['input']['plan_ref']
        work=await self.store.get(ref)
        self.assertEqual(work['items'][0]['share_id'],'101')
        self.assertEqual(work['items'][0]['subs'],['Show/Show.S01E01.srt'])
        ops=Ops();ops.pan=self.pan
        ops.old=[{'season':1,'episode':1,'size':200,'missing':False}]
        job=flow.Flow(self.ctx,self.pan,ops,self.store,self.context,work,existing=ops.inventory)
        self.assertEqual((await job.run())['status'],'nothing_to_do')
        self.assertFalse(self.pan.moves or self.pan.renames or self.pan.deletes)

    async def test_queued_preview_stays_read_only_when_switch_changes(self):
        self.ctx.config.dry_run=True
        data=await self.send(SHARE)
        self.ctx.config.dry_run=False
        self.runner.build_plan.return_value={'status':'ready'}
        result=await self.runner.handle(self.context,data)
        self.assertEqual(result['status'],'dry_run')
        self.assertEqual(self.jobs.create.await_count,1)
        self.assertFalse(self.pan.calls)

    async def test_offline_folder_keeps_all_episodes(self):
        data=await self.send(MAG)
        async def add(urls,cid):
            self.pan.tasks=[{'info_hash':'b'*40,'wp_path_id':cid,'delete_file_id':'folder','status':2}]
            self.pan.files[cid]=[api.Entry('folder','合集',True)]
            self.pan.files['folder']=[api.Entry(str(i),f'Show.S01E{i:02d}.mkv',False,i*100) for i in range(1,4)]
            return [{'state':True, 'url':urls[0],'info_hash':'b'*40}]
        self.pan.offline_add=add
        with patch.object(p,'plan_tree',new=AsyncMock(return_value={'status':'nothing_to_do'})) as build:
            await self.runner.handle(self.context,data)
            self.assertEqual(len([e for e in build.await_args.args[4] if not e.is_dir]),3)

    async def test_external_file_blocks_before_planning(self):
        data=await self.send(SHARE)
        original=self.pan.share_receive
        async def replace(*args):
            res=await original(*args)
            self.pan.files['d1'].append(api.Entry('bad','external.mkv',False,1))
            return res
        self.pan.share_receive=replace
        with self.assertRaises(JobBlocked):await self.runner.handle(self.context,data)
        self.assertEqual(self.jobs.create.await_count,1)
        self.assertFalse(self.pan.deletes)

    async def test_first_install_blocks_without_creating(self):
        from fastapi import HTTPException
        self.store.data.clear()
        view=await st.status(self.pan,self.store,True)
        self.assertFalse(view['staging_ready'])
        self.assertIn('自行创建',view['staging_message'])
        with self.assertRaises(HTTPException):await self.send(SHARE)
        self.jobs.create.assert_not_awaited()
        with self.assertRaises(JobBlocked):await st.bind(self.pan,self.ops,self.store,'影视基地/不存在')
        self.assertNotIn(st.BINDING,self.store.data)
        self.assertEqual(len(self.pan.files[BASE]),2)

    async def test_two_users_different_roots_and_custom_path(self):
        self.pan.files['0'].append(api.Entry('custom','中转站',True))
        self.pan.files['custom']=[]
        ops=SimpleNamespace(call=AsyncMock(return_value=[{'cloud_folders':[dict(LIBS[0]['cloud_folders'][0],account_id=77)]}]))
        b=await st.bind(self.pan,ops,self.store,'/中转站/')
        self.assertEqual(b,{'ids':['custom'],'path':'中转站','account':77})
        self.assertTrue((await st.status(self.pan,self.store,True))['staging_ready'])
        self.assertEqual(self.store.secrets[-1],(st.BINDING,True))
        self.pan.files['0'][-1].remote_id='new'
        self.assertFalse((await st.status(self.pan,self.store,True))['staging_ready'])

    async def test_reject_overlap_and_non_paths(self):
        self.pan.files['root']=[api.Entry('bad','子目录',True)]
        for path in ['/', '影视基地', '影视基地/电影', '影视基地/电影/子目录', '../电影', '电影//暂存', '影视基地/暂存/原有文件.mkv']:
            with self.subTest(path=path),self.assertRaises(JobBlocked):
                await st.bind(self.pan,self.ops,self.store,path)
        self.assertEqual(self.store.data[st.BINDING]['ids'],[BASE,ROOT])

    async def test_rebind_does_not_redirect_queued_job(self):
        data=await self.send(SHARE)
        self.pan.files['0'].append(api.Entry('custom','新暂存',True))
        await st.bind(self.pan,self.ops,self.store,'新暂存')
        with patch.object(p,'plan_tree',new=AsyncMock(return_value={'status':'nothing_to_do'})):
            await self.runner.handle(self.context,data)
        self.assertEqual(self.pan.files[ROOT][-1].remote_id,'batch1')

    async def test_wrong_login_and_mismatched_web_drive_do_not_save(self):
        self.pan.web_login.return_value=False
        with self.assertRaises(JobBlocked):await st.bind(self.pan,self.ops,self.store,'影视基地/暂存')
        self.pan.web_login.return_value=True
        self.pan._use_open.return_value=True
        self.pan._web_list=AsyncMock(return_value=[])
        with self.assertRaises(JobBlocked):await st.bind(self.pan,self.ops,self.store,'影视基地/暂存')
        self.assertEqual(self.store.secrets,[])
