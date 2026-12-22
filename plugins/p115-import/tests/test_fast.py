"""v0.8：模拟官方接口、回执、跨目录清单及合并扫描，不连接任何实际账号。"""
import copy
import logging
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from movieclaw_sdk.jobs import JobBlocked, JobRetry, JobRef
from movieclaw_sdk.ops import OpsError
import p115api as api
import p115fast as fast
import p115stage as st
import p115flow as flow
import p115_import as plugin
import p115requests as rq
from p115compat import cloud_scan_body
from .test_flow import Store, Context, plan, Ops
from .test_stage import Fake, BASE, ROOT, SHARE, ED, LIBS


class OpenChecks(unittest.IsolatedAsyncioTestCase):
    def sample(self, n=1190):
        # 总共42个一级作品目录，1190个文件，包含1个字幕。
        expected={f'Show {i}':[True,0,''] for i in range(42)}
        folders=[api.Entry(str(i+10),f'Show {i}',True) for i in range(42)]
        entries=[]
        for i in range(n):
            name=f'{i}.mkv' if i else '0.chs.srt'
            checksum=f'{i:040x}'.upper()
            expected[f'Show {i%42}/{name}']=[False,10,checksum]
            entries.append({'fn':name,'fs':10,'sha1':checksum,'pid':str(i%42+10),'fid':str(10000+i),'fc':'1'})
        pan=api.Pan(Store());pan._use_open=AsyncMock(return_value=True)
        pan.web_json=AsyncMock(side_effect=AssertionError('不能调用网页接口'))
        pan.list_dir=AsyncMock(return_value=folders)
        async def read(method,path,params,action):
            self.assertEqual(path,'/open/ufile/files')
            self.assertEqual((params['cur'],params['show_dir'],params['limit']),(0,0,1150))
            offset=params['offset']
            return {'count':n,'offset':offset,'data':entries[offset:offset+1150]}
        pan.open_json=AsyncMock(side_effect=read)
        return pan,expected,entries

    async def test_flat_all_paths_and_subtitle(self):
        pan,expected,_=self.sample()
        rows=await fast.flat(pan,'batch',expected,Context())
        self.assertTrue(st.match_share(expected,rows))
        self.assertEqual(len(rows),1232)
        self.assertEqual(rows['Show 0/0.chs.srt'][0:2],['10000','10'])
        self.assertEqual(pan.open_json.await_count,2)
        pan.list_dir.assert_awaited_once_with('batch')
        pan.web_json.assert_not_awaited()

    async def test_invalid_flat_never_accepted(self):
        for bad in [{'pid':'other'},{'fid':'10001'},{'fn':'../x'},{'sha1':''},{'fc':'0'}]:
            pan,expected,rows=self.sample(42);rows[0].update(bad)
            self.assertIsNone(await fast.flat(pan,'batch',expected,Context()))
        pan,expected,rows=self.sample(42);rows[0]['sha1']='F'*40
        found=await fast.flat(pan,'batch',expected,Context())
        with self.assertRaises(JobBlocked):st.match_share(expected,found)

    async def test_slow_copy_polls_only_stats_then_verifies(self):
        pan,expected,_=self.sample();original=pan.open_json
        results=[(1,1,10),(103,30,1030),fast.totals(expected)]
        async def read(method,path,params,action):
            if path.endswith('get_info'):
                self.assertEqual(params,{'file_id':'batch'})
                total,folders,size=results.pop(0)
                return {'data':{'file_id':'batch','count':total,'folder_count':folders,'size_byte':size}}
            self.assertFalse(results)
            return await original(method,path,params,action)
        pan.open_json=read
        state={'cid':'batch','name':'batch','binding':{'ids':['parent']}}
        raw_list=pan.list_dir
        async def list_dir(cid):
            self.assertFalse(results, '未到齐就遍历暂存')
            if cid=='parent':return [api.Entry('batch','batch',True)]
            return await raw_list(cid)
        pan.list_dir=list_dir
        store=Store();await store.set('k:expected',expected,secret=True)
        with patch.object(flow,'cancellable_sleep',new=AsyncMock()) as pause:
            await st.wait_source(pan,store,Context(),'k',SHARE,[],state)
        self.assertTrue(state['ready']);self.assertEqual(pause.await_count,2)
        self.assertEqual(original.await_count,2)
        self.assertTrue(st.match_share(expected,await store.get('k:files')))

    async def test_stat_is_never_a_receipt(self):
        pan=Fake();pan._use_open.return_value=True
        pan.open_json=AsyncMock(return_value={'data':{'file_id':'batch','count':1,'size_byte':10,'folder_count':0}})
        pan.files['parent']=[api.Entry('batch','batch',True)]
        pan.files['batch']=[api.Entry('f','foreign.mkv',False,10)]
        store=Store();await store.set('k:expected',{'right.mkv':[False,10,'']})
        state={'cid':'batch','name':'batch','binding':{'ids':['parent']}}
        with self.assertRaises(JobBlocked):await st.wait_source(pan,store,Context(),'k',SHARE,[],state)
        self.assertNotIn('ready',state)

    async def test_no_replay_on_rate_auth_or_timeout(self):
        for exc in (api.RateLimited(),api.RiskControl('验证'),api.AuthExpired('登录'),api.ApiError('超时')):
            pan=api.Pan(Store());pan._use_open=AsyncMock(return_value=True)
            pan.web_json=AsyncMock();pan.open_json=AsyncMock(side_effect=exc)
            with self.assertRaises(type(exc)):await pan.rename_many([('1','one.mkv')])
            with self.assertRaises(type(exc)):await pan.move(['1'],'folder')
            with self.assertRaises(type(exc)):await fast.optional(fast.stats,pan,'batch')
            pan.web_json.assert_not_awaited()

    async def test_offline_open_only_without_web(self):
        pan=Fake();pan.web_login.return_value=None;pan._use_open.return_value=True
        pan._web_list=AsyncMock(side_effect=AssertionError('电驴不应访问网页'))
        ops=SimpleNamespace(call=AsyncMock(return_value=LIBS));store=Store()
        binding=await st.bind(pan,ops,store,'影视基地/暂存')
        runner=SimpleNamespace(pan=pan,ops=ops,store=store,ctx=SimpleNamespace(config=plugin.Settings()))
        await st.receive(runner,Context(),'r',{'stage_binding':binding,'stage_sources':[ED]})
        pan._web_list.assert_not_awaited()
        self.assertTrue((await store.get('stage:r:0'))['ready'])

    async def test_unknown_stat_safe_recursive_and_throttling(self):
        pan=Fake();pan._use_open.return_value=True
        pan.open_json=AsyncMock(return_value={'data':{'folder_count':0}})
        pan.files['parent']=[api.Entry('batch','batch',True)]
        pan.files['batch']=[api.Entry('f','right.mkv',False,10)]
        store=Store();await store.set('k:expected',{'right.mkv':[False,10,'']})
        state={'cid':'batch','name':'batch','binding':{'ids':['parent']}}
        await st.wait_source(pan,store,Context(),'k',SHARE,[],state)
        self.assertTrue(state['ready'])
        pan.open_json.assert_awaited_once()

    async def test_share_manifest_no_incomplete_shortcut(self):
        pan=Fake();row={'fn':'A.srt','si':8,'fid':'1','sha1':'a'*40,'pt':'A/Subs'}
        pan.web_json=AsyncMock(return_value={'data':{'name':'A','list':[row]}})
        state={'roots':['1'],'root_dirs':{'1':'A'},'source_count':2,'source_bytes':8}
        self.assertIsNone(await fast.quick_manifest(pan,state,SHARE,Context(),8000))
        state['source_count']=1
        self.assertIn('A/Subs/A.srt',await fast.quick_manifest(pan,state,SHARE,Context(),8000))
        row.pop('sha1');self.assertIsNone(await fast.quick_manifest(pan,state,SHARE,Context(),8000))

    async def test_paging_and_web_file_visibility(self):
        pan=api.Pan(Store());pan._use_open=AsyncMock(return_value=True)
        pan.open_json=AsyncMock(side_effect=[{'count':2,'data':[{'fn':'x','fid':'11','fc':1}]},{'count':2,'data':[{'fn':'y','fid':'12','fc':1}]}])
        pan.web_json=AsyncMock(return_value={'count':1,'data':[{'n':'a.srt','fid':'22','fc':1}]})
        self.assertEqual(len(await pan.list_dir('1')),2);pan.web_json.assert_not_called()
        pan._use_open.return_value=False
        self.assertEqual((await pan.list_dir('1'))[0].name,'a.srt')
        self.assertEqual(pan.web_json.await_args.kwargs['params']['nf'],0)


class Offline(unittest.IsolatedAsyncioTestCase):
    def items(self,n):
        return [api.OfflineItem(url=f'magnet:?xt=urn:btih:{i:040x}',info_hash=f'{i:040x}',kind='magnet') for i in range(n)]

    async def test_400_and_resume_second_chunk(self):
        records=[];state={'cid':'folder'};groups=self.items(400)
        async def add(urls,cid):
            records.append(len(urls))
            if len(records)==2:raise api.RateLimited()
            return [{'state':True,'url':u,'info_hash':u[-40:]} for u in urls]
        pan=SimpleNamespace(offline_add=add)
        with self.assertRaises(api.RateLimited):await st.offline_chunks(pan,Context(),state,groups,AsyncMock())
        await st.offline_chunks(pan,Context(),state,groups,AsyncMock())
        self.assertEqual(records,[115,115,115,115,55]);self.assertTrue(state['submitted'])
        self.assertEqual(len(state['accepted_hashes']),400)

    async def test_lost_receipt_must_not_resend(self):
        group=self.items(1);state={'cid':'f'}
        pan=SimpleNamespace(offline_add=AsyncMock(side_effect=api.ApiError('lost')),offline_tasks=AsyncMock(return_value={'tasks':[]}))
        with self.assertRaises(api.ApiError):await st.offline_chunks(pan,Context(),state,group,AsyncMock())
        with self.assertRaises(JobRetry):await st.offline_chunks(pan,Context(),state,group,AsyncMock())
        pan.offline_tasks.return_value={'tasks':[{'wp_path_id':'f','info_hash':group[0].info_hash,'status':2,'file_id':'21'}]}
        await st.offline_chunks(pan,Context(),state,group,AsyncMock())
        self.assertEqual(pan.offline_add.await_count,1)

    async def test_reject_over_limit_direct_call(self):
        pan=api.Pan(Store());pan.open_json=AsyncMock()
        with self.assertRaises(api.ApiError):await pan.offline_add([g.url for g in self.items(116)],'f')
        pan.open_json.assert_not_awaited()


class Merge(unittest.IsolatedAsyncioTestCase):
    async def test_merge_scopes_limit_and_isolation(self):
        store=Store();sample=plan();sample.update(scan_group='bundle')
        for i in range(54):
            await fast.register_scan(store,dict(sample,request_ref=str(i),entry_dir_name='work'+str(i)))
        body=await fast.scopes(store,sample,cloud_scan_body(sample))
        self.assertEqual(len(body['cloud_paths']),50)
        for k in ['scan_group','cloud_account_id','library_id','cloud_root_id','cloud_root_path']:
            other={**sample,k:'different'}
            self.assertEqual(await fast.scopes(store,other,cloud_scan_body(other)),cloud_scan_body(other))
        await fast.scanned(store,sample,body['cloud_paths'])
        self.assertEqual(len(await store.get(fast.scan_key(sample))),5)

    async def test_two_works_only_one_scan_still_verify_each(self):
        store=Store();ops=Ops();ctx=Context();first=dict(plan(),scan_group='same');second=dict(first,request_ref='r2',entry_dir_name='剧二',tmdb_id=2)
        paths={}
        for work in [first,second]:
            await fast.register_scan(store,work)
            paths[work['tmdb_id']]=cloud_scan_body(work)['cloud_paths'][0]+'/video.mkv'
        async def stock(ops,lib,tmdb,kind):
            return 77, [{'remote_path':paths[tmdb],'size':10}] if ops.scanned else []
        for work in [first,second]:
            f=flow.Flow(None,None,ops,store,ctx,work,existing=stock)
            f.state={'moved':{'x':{'path':paths[work['tmdb_id']],'size':10}}}
            found,_=await f.verify_inventory()
            self.assertIn(paths[work['tmdb_id']],found)
        scans=[v for name,v in ops.calls if name=='library.scan.start']
        self.assertEqual(len(scans),1);self.assertEqual(len(scans[0]['body']['cloud_paths']),2)

    async def test_dispatch_carries_exclusive_lock_and_defers_scan(self):
        pan=Fake();store=Store();ops=Ops();ops.pan=pan
        jobs=SimpleNamespace(create=AsyncMock(side_effect=lambda kind,**kw:JobRef('job'+kw['dedupe_key'],kind,'queued',True)))
        ctx=SimpleNamespace(config=plugin.Settings(),logger=logging.getLogger('test'));context=Context()
        runner=rq.RequestRunner(ctx,store,jobs,ops,plan_body=plugin.PlanBody,build_plan=AsyncMock(),push=AsyncMock(),pan=pan)
        binding={'account':1,'ids':[BASE,ROOT],'path':'影视基地/暂存'}
        stage={'binding':binding,'name':'batch','cid':'staging','folders':{},'entries':{'Show.S01E01.mkv':{'source_id':'staging','source_name':'Show.S01E01.mkv','actual_size':100,'remote_id':'1','sha1':'1'*40}}}
        pan.files[ROOT].append(api.Entry('staging','batch',True));pan.files['staging']=[api.Entry('1','Show.S01E01.mkv',False,100,'1'*40)]
        parts=[{'stage_key':'k','path_filter':[f'{i}.mkv']} for i in range(2)]
        result=await st.dispatch(runner,context,'parent',{'link':SHARE,'stage_binding':binding},{},parts)
        self.assertEqual(len(jobs.create.await_args.kwargs['resources']),2)
        ref=result['requests'][0]['request_ref'];work=dict(plan(),request_ref=ref,stage=stage,scan_group='parent',status='ready')
        with patch.object(st,'prepare',AsyncMock(return_value=work)),patch.object(plugin,'_existing_item',ops.inventory):
            await runner.handle(context,{'request_ref':ref})
        self.assertEqual(jobs.create.await_args.kwargs['priority'],-5)
        self.assertTrue(await store.get(fast.scan_key(work)))
        self.assertEqual(len(pan.files['target']),1)
        self.assertFalse(any(n=='library.scan.start' for n,_ in ops.calls))
        final=await flow.Flow(ctx,pan,ops,store,context,work,existing=ops.inventory).run()
        self.assertTrue(final['inventory_verified']);self.assertEqual(pan.moves,1)

class MoreChecks(unittest.IsolatedAsyncioTestCase):
    async def test_share_requires_web_but_never_creates_before_login(self):
        pan=Fake();pan._use_open.return_value=True;pan.web_login.return_value=None
        runner=SimpleNamespace(pan=pan,ctx=SimpleNamespace(config=plugin.Settings()))
        with self.assertRaises(JobBlocked):await st.receive(runner,Context(),'ref',{'stage_sources':[SHARE]})
        self.assertFalse(pan.calls);self.assertEqual(len(pan.files[ROOT]),1)

    async def test_reused_snapshot_and_work_isolation(self):
        ctx=SimpleNamespace(config=plugin.Settings());store=Store();context=Context()
        runner=SimpleNamespace(ctx=ctx,store=store,ops=Ops(),snapshots={})
        for i in range(3):
            key=str(i)
            await store.set(key,{'ready':True})
            await store.set(key+':files',{f'{i}.mkv':['999','root',False,100,'']})
            with patch.object(plugin,'plan_tree',AsyncMock(return_value={'status':'nothing_to_do'})) as build:
                for j in range(2):await st.prepare(runner,context,'ref',{'stage_key':key},plugin.PlanBody(link=SHARE),{})
                self.assertIs(build.await_args_list[0].args[4],build.await_args_list[1].args[4])
                self.assertEqual(build.await_args.args[4][0].name,f'{i}.mkv')
        self.assertEqual(len(runner.snapshots),2)

    async def test_malformed_group_falls_back_to_single_not_whole_library(self):
        store=Store();ops=Ops();ops.pan=Fake();q=dict(plan(),scan_group='same');other=dict(q,request_ref='o',entry_dir_name='other')
        await fast.register_scan(store,other)
        orig=ops.call;scopes=[]
        async def call(name,args):
            if name=='library.scan.start':
                scopes.append(args['body']['cloud_paths'])
                if len(scopes)==1:raise OpsError(422,'BAD','invalid')
            return await orig(name,args)
        ops.call=call
        job=flow.Flow(None,None,ops,store,Context(),q,existing=ops.inventory)
        job.state={'moved':{'x':{'path':'missing','size':1}}}
        with self.assertRaises(JobRetry):await job.verify_inventory()
        self.assertEqual(list(map(len,scopes)),[2,1]);self.assertEqual(scopes[1],cloud_scan_body(q)['cloud_paths'])
        self.assertFalse(ops.deleted)

class NoOldLimit(unittest.IsolatedAsyncioTestCase):
    async def test_5000_offline_links_only_official_chunks(self):
        pan=Fake();pan._use_open.return_value=True;pan._web_list=pan.list_dir
        runner=SimpleNamespace(pan=pan,ctx=SimpleNamespace(config=plugin.Settings()),ops=SimpleNamespace(),store=Store())
        links=['magnet:?xt=urn:btih:'+f'{i:040x}' for i in range(5000)]
        async def read(*args):
            return LIBS
        runner.ops.call=read
        with self.assertRaises(JobBlocked):
            await st.receive(runner,Context(),'r',{'stage_binding':{'path':'影视基地/暂存','ids':[BASE,ROOT],'account':1},'stage_sources':['\n'.join(links)]})
        self.assertEqual(len(pan.calls),1+(5000-1)//115)
        self.assertTrue((await Store().get('nothing')) is None)
