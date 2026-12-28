"""v0.8.2：不使用网络或真实网盘，测量请求数、并发上限及故障时的降级。"""
import asyncio
import copy
import logging
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from movieclaw_sdk.jobs import JobRef, JobBlocked, JobRetry, JobCancelled
import p115_import as plugin
import p115speed as speed
import p115stage as stage
import p115api as api
import p115flow as flow
import p115requests as req
from .test_flow import Store, Context, Ops, plan, Pan

OPEN='https://proapi.115.com/open/ufile/files'
WEB='https://webapi.115.com/share/snap'


class Clock:
    now=0.
    def time(self):return self.now
    async def sleep(self,seconds):self.now+=seconds


class Profiles(unittest.IsolatedAsyncioTestCase):
    async def test_upgrade_and_hot_change(self):
        store=Store();await store.set(plugin.SettingsManager.KEY,{'auto_cleanup_old':True,'offline_retry':True},secret=True)
        manager=await plugin.SettingsManager.load(store,None)
        pan=api.Pan(store,speed_provider=lambda:manager.current.api_speed)
        self.assertEqual(pan.pacer.gap('GET',OPEN),.2)
        await manager.update({'api_speed':'fast'})
        self.assertEqual(pan.pacer.gap('GET',OPEN),.1)
        self.assertEqual(pan.pacer.gap('POST',OPEN),.2)
        again=await plugin.SettingsManager.load(store,None)
        self.assertEqual(again.current.api_speed,'fast')
        self.assertTrue(again.current.auto_cleanup_old and again.current.offline_retry)
        with self.assertRaises(ValueError):await manager.update({'api_speed':'unlimited'})
        self.assertEqual(manager.current.api_speed,'fast')

    async def test_spacing_concurrent_and_web_floor(self):
        for profile,(read,write) in speed.INTERVALS.items():
            clock=Clock();gate=speed.Pacer(lambda:profile,clock=clock.time,sleep=clock.sleep)
            await asyncio.gather(*(gate.acquire('GET',OPEN) for _ in range(11)))
            self.assertAlmostEqual(clock.now,read*10)
            await gate.acquire('POST',OPEN);await gate.acquire('GET',OPEN)
            self.assertAlmostEqual(clock.now,read*10+write*2)
            await gate.acquire('GET',WEB)
            self.assertAlmostEqual(clock.now,read*10+write*2+.3)

    async def test_429_cools_whole_account_and_recovers(self):
        clock=Clock();pan=api.Pan(Store());pan.pacer=speed.Pacer(clock=clock.time,sleep=clock.sleep)
        pan.open_token=AsyncMock(return_value='fake');pan._client=SimpleNamespace(request=AsyncMock(return_value=SimpleNamespace(status_code=429,headers={'Retry-After':'90'})))
        with self.assertRaises(api.RateLimited):await pan.open_json('GET','/open/user/info')
        with self.assertRaises(api.RateLimited):await pan._request('POST',WEB)
        self.assertEqual(pan._client.request.await_count,1)
        self.assertEqual(pan.pacer.view()['cooldown_seconds'],90)
        self.assertEqual(pan.pacer.view()['read_seconds'],.4)
        clock.now=91
        for _ in range(20):pan._checked({'state':True},'test')
        self.assertEqual(pan.pacer.view()['read_seconds'],.2)

    async def test_business_limit_and_security(self):
        pan=api.Pan(Store())
        with self.assertRaises(api.RateLimited):pan._checked({'state':False,'message':'操作频繁'},'test')
        self.assertGreater(pan.pacer.view()['cooldown_seconds'],0)
        pan=api.Pan(Store())
        with self.assertRaises(api.RiskControl):pan._checked({'state':False,'errno':911},'test')
        for url in (OPEN,WEB):
            with self.assertRaises(api.RiskControl):await pan.pacer.acquire('GET',url)
        await pan.save_open_login({},'test',refreshed=True)
        self.assertTrue(pan.pacer.risk)
        await pan.save_open_login({},'test');self.assertFalse(pan.pacer.risk)

    async def test_network_writes_serialized(self):
        live=0;peak=0
        async def request(*args,**kw):
            nonlocal live,peak
            live+=1;peak=max(peak,live);await asyncio.sleep(0);live-=1
        pan=api.Pan(Store());pan._client=SimpleNamespace(request=request)
        clock=Clock();pan.pacer=speed.Pacer(clock=clock.time,sleep=clock.sleep)
        await asyncio.gather(*(pan._request('POST',OPEN) for _ in range(3)))
        self.assertEqual(peak,1)


def fixture(num=1,first=1):
    pl=plan(num);pl.update(scan_group='bundle',request_ref='work'+str(first))
    st={'binding':{'ids':['11','22'],'path':'影视基地/暂存','account':1},'cid':'33','name':'MC-test',
        'folders':{'剧集':'44','剧集/剧':'55','剧集/剧/Season 01':'66'},'entries':{}}
    pl['stage']=st
    for item in pl['items']:
        fid=str(first+item['episode']-1);name=item['file_name']
        item.update(share_id=fid,share_path='剧集/剧/Season 01/'+name)
        st['entries'][item['share_path']]={'remote_id':fid,'source_id':'66','source_name':name,'actual_size':100,'sha1':item['sha1']}
    return pl


class MeasuredPan(Pan):
    def __init__(self,pl):
        super().__init__();self.batch_index=speed.BatchIndex();self.reads=[]
        self.chains=[('0','根'),('11','影视基地'),('22','暂存'),('33','MC-test'),('44','剧集'),('55','剧'),('66','Season 01')]
        for (src,_),(cid,name) in zip(self.chains,self.chains[1:]):
            self.files[src]=[api.Entry(cid,name,True,parent_id=src)]
        self.files['66']=[api.Entry(e['remote_id'],e['source_name'],False,100,e['sha1'],parent_id='66') for e in pl['stage']['entries'].values()]
    async def _use_open(self):return True
    async def list_dir(self,cid):
        self.reads.append(cid)
        return await super().list_dir(cid)
    async def _open_list(self,cid,*,paths):
        paths.append([{'cid':i,'name':n} for i,n in self.chains])
        return await self.list_dir(cid)


class Placed(unittest.IsolatedAsyncioTestCase):
    def setup(self):
        pl=fixture();pan=MeasuredPan(pl);ops=Ops();ops.pan=pan;store=Store()
        ctx=SimpleNamespace(config=plugin.Settings(),logger=logging.getLogger('speed-test'))
        async def inventory(*args):
            mid,rows=await ops.inventory(*args)
            for row in rows:row['cloud_only']=True
            return mid,rows
        def job():return flow.Flow(ctx,pan,ops,store,Context(),pl,existing=inventory)
        return pl,pan,ops,store,job

    async def test_leaf_chain_and_no_extra_traversal(self):
        pl,pan,ops,store,job=self.setup()
        self.assertEqual((await job().run(defer_scan=True))['status'],'placed')
        self.assertEqual(pan.renames,0)
        self.assertNotIn('0',pan.reads);self.assertNotIn('33',pan.reads)
        before=list(pan.reads);done=await job().run()
        self.assertTrue(done['inventory_verified']);self.assertEqual(before,pan.reads)
        self.assertEqual(pan.moves,1);self.assertEqual(len([n for n,_ in ops.calls if n=='library.scan.start']),1)
        self.assertEqual(pan.deletes,[])

    async def test_incomplete_metadata_reverts_to_full_checks(self):
        pl,pan,ops,store,job=self.setup();pan.chains=[]
        self.assertTrue((await job().run())['inventory_verified'])
        self.assertIn('0',pan.reads);self.assertIn('33',pan.reads)

    async def test_folder_moved_stops_without_mutation(self):
        pl,pan,ops,store,job=self.setup();pan.chains[3]=('88','MC-test')
        with self.assertRaises(JobBlocked):await job().run()
        self.assertFalse(pan.moves or pan.ensures or pan.renames or pan.deletes)

    async def test_index_identity_and_invalidation(self):
        st=fixture()['stage'];pan=api.Pan(Store());pan.batch_index.add(st)
        bad=copy.deepcopy(st);bad['name']='new'
        with self.assertRaises(JobBlocked):pan.batch_index.add(bad)
        pan.batch_index.add(st);pan.invalidate(['66']);self.assertFalse(pan.batch_index.groups)
        pan.batch_index.add(st);await pan.forget('web');self.assertFalse(pan.batch_index.groups)

    async def test_checkpoint_is_not_inventory(self):
        pl,pan,ops,store,job=self.setup();await job().run(defer_scan=True)
        ops.visible=False
        with self.assertRaises(JobRetry):await job().run()
        pan.files['target']=[]
        with self.assertRaises(JobBlocked):await job().run()
        self.assertFalse(ops.deleted)

    async def test_expired_proof_forces_full_recheck(self):
        pl,pan,ops,store,job=self.setup();await job().run(defer_scan=True)
        store.data[job().key]['placement_proof']['at']=0
        pan.files['target'][0].size+=1
        with self.assertRaises(JobBlocked):await job().run()
        self.assertFalse(ops.deleted)

    async def test_mount_change_is_rejected(self):
        pl,pan,ops,store,job=self.setup();pl['cloud_root_id']='different'
        with self.assertRaises(JobBlocked):await job().run()
        self.assertEqual(pan.reads,[])

    async def test_refresh_inventory_after_prefetch(self):
        pl,pan,ops,store,job=self.setup()
        ops.old=[{'season':1,'episode':1,'size':120,'missing':False}]
        self.assertEqual((await job().run(defer_scan=True))['status'],'nothing_to_do')
        self.assertFalse(pan.renames or pan.moves or ops.deleted)


class Prefetch(unittest.IsolatedAsyncioTestCase):
    async def test_parallel_read_only_plans_are_scoped(self):
        store=Store();binding=fixture()['stage']['binding'];ctx=SimpleNamespace(config=plugin.Settings());context=Context()
        jobs=SimpleNamespace(create=AsyncMock(side_effect=lambda kind,**kw: JobRef('j'+kw['dedupe_key'],kind,'queued',True)))
        runner=req.RequestRunner(ctx,store,jobs,Ops(),plan_body=plugin.PlanBody,build_plan=AsyncMock(),push=AsyncMock())
        await store.set('stage:k',{'ready':True,'binding':binding,'title':'合集'})
        runner.snapshots['stage:k']=({},[],{})
        parts=[{'path_filter':[str(i)],'stage_key':'stage:k','tmdb_id':i,'title':str(i)} for i in range(1,8)]
        active=0;peak=0
        async def build(ctx,ops,body,*args):
            nonlocal active,peak
            active+=1;peak=max(peak,active);await asyncio.sleep(.001);active-=1
            return {'status':'nothing_to_do','title':body.title}
        raw={'link':'abc-1234','stage_binding':binding}
        with patch.object(plugin,'plan_tree',new=AsyncMock(side_effect=build)) as builder:
            result=await stage.dispatch(runner,context,'p',raw,{},parts)
            self.assertEqual(peak,3)
            self.assertEqual(builder.await_count,7)
            self.assertTrue(all(any(r.resource_type=='p115-writer' for r in c.kwargs['resources']) for c in jobs.create.await_args_list))
            for i,child in enumerate(result['requests'],1):
                ref=child['request_ref'];payload=await store.get('input:'+ref)
                if i==7:
                    payload['title']='用户修改';await store.set('input:'+ref,payload)
                out=await runner.handle(context,{'request_ref':ref})
                self.assertEqual(out['title'],payload['title'])
            self.assertEqual(builder.await_count,8)
            with self.assertRaises(JobCancelled):await stage.dispatch(runner,Context(cancel=True),'p',raw,{},parts)
            self.assertEqual(jobs.create.await_count,7)

    async def test_multi_pin_keeps_order_and_bounds_parallelism(self):
        import p115recognition as rec
        active=peak=0
        async def call(op,payload):
            nonlocal active,peak
            self.assertEqual(op,'dl.resolve-target')
            i=int(payload['title'][1:]);active+=1;peak=max(peak,active)
            await asyncio.sleep(.001*(3-i%3));active-=1
            return {'status':'ready','kind':'movie','tmdb_id':i,'title':payload['title'],'library_id':1}
        groups=[(f'{i}.mkv',[[rec.Clue(f'X{i}',2020,'movie',f'{i}.mkv','文件')]]) for i in range(1,9)]
        result=await rec.recognize(SimpleNamespace(call=call),{'pins':[1,2],'groups':groups,'kind':'movie','explicit_title':False,'share':[]},plugin.PlanBody(link='abc'))
        self.assertEqual(peak,3);self.assertEqual(result['status'],'mixed')
        self.assertEqual([work['tmdb_id'] for work in result['works']],list(range(1,9)))
