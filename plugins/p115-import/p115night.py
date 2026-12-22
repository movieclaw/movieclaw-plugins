"""统一暂存夜间清理。只删除绑定根的直接子目录，非空也移入回收站。"""
import asyncio
import re
from datetime import datetime, timezone

from fastapi import HTTPException
from movieclaw_scheduler import SCHEDULED_TASKS, TaskDefinition, TriggerType
from movieclaw_sdk.jobs import JobBlocked
from movieclaw_sdk.ops import OpsError
from pydantic import BaseModel, Field

import p115api as api
import p115stage as stage

POLICY = 'night-clean:policy-v1'
LAST = 'night-clean:last-v1'
BATCH = re.compile(r'MC-[0-9a-f]{24}')
CRON = '0 3 * * *'


class NightSettings(BaseModel):
    mode: str = Field(description='off 关闭；batches 只清理 MC-批次目录；all 所有直接子目录。非空也删除')
    expected_dir_id: str = Field('', description='开启时必须填写已核对的暂存根编号')
    yes: bool = Field(False, description='确认此后定时移入回收站，包含子目录中的全部文件，不立即删除')


def positive_id(value):
    return isinstance(value, str) and bool(re.fullmatch('[1-9][0-9]{0,24}',value))


def select(entries, binding, mode):
    if mode not in ('all','batches') or not binding or not binding.get('ids'):
        raise JobBlocked('清理范围或暂存根不明确')
    root = binding['ids'][-1]
    if not positive_id(root):
        raise JobBlocked('暂存根编号无效')
    folders = {}
    for e in entries:
        if not e.is_dir:
            continue
        fid = str(e.remote_id)
        if (not positive_id(fid) or fid in binding['ids'] or fid in folders or not e.name
                or e.name in ('.','..') or '/' in e.name or chr(92) in e.name
                or str(e.parent_id or "") != root):
            raise JobBlocked('目录编号或归属异常，未继续清理')
        if mode == 'all' or BATCH.fullmatch(e.name):
            folders[fid] = e.name
    return folders


async def busy(ops):
    for kind in ('p115-import:request','p115-import:transfer'):
        result = await ops.call('jobs.list', {'job_type':kind, 'active_only':True, 'limit':1})
        rows = result.get('items') if isinstance(result,dict) else result
        if not isinstance(rows,list):
            raise JobBlocked('无法确认入库任务是否空闲')
        if rows:
            return True
    return False


async def cloud_busy(pan, ids):
    # 取消本地任务不一定停止网盘云下载；尚在写入的目录仍要保护。
    for page in range(1,21):
        data = await pan.offline_tasks(page)
        if not isinstance(data,dict) or not isinstance(data.get('tasks'),list):
            raise JobBlocked('云下载任务状态不完整，暂不清理')
        for task in data['tasks']:
            if str(task.get('status')) in ('2','-1'):
                continue
            parent = str(task.get('wp_path_id') or '')
            if not parent or parent in ids or str(task.get('delete_file_id')) in ids:
                return True
        pages = int(data.get('page_count') or data.get('page_num') or 0)
        if not data['tasks'] and not int(data.get('count') or 0):
            return False
        if pages and page >= pages:
            return False
        if not pages or not data['tasks']:
            break
    raise JobBlocked('云下载任务分页未核对完，暂不清理')


class Nightly:
    def __init__(self,ctx,pan,ops,store,submit_lock):
        self.ctx,self.pan,self.ops,self.store = ctx,pan,ops,store
        self.lock = submit_lock
        self.running = asyncio.Lock()

    async def settings(self):
        binding = await self.store.get(stage.BINDING,default=None)
        policy = await self.store.get(POLICY,default={}) or {}
        mode = policy.get('mode','off') if binding and policy.get('binding') == binding else 'off'
        return {'mode':mode, 'default_cron':CRON, 'last':await self.store.get(LAST,default=None)}

    async def snapshot(self,binding,mode):
        if not binding or not binding.get('ids') or not await self.pan._use_open():
            raise JobBlocked('夜间清理要求已绑定暂存目录且 OpenAPI 授权有效')
        if binding != await self.store.get(stage.BINDING,default=None):
            raise JobBlocked('暂存绑定已变化，未清理')
        root = binding['ids'][-1]
        # 删除路径只允许 OpenAPI，不切换网页会话。核对完整路径及每级编号。
        if not positive_id(root) or await stage.resolve(self.pan._open_list,binding['path'],{}) != binding['ids']:
            raise JobBlocked('暂存路径或编号变化，需重新绑定')
        libraries = await self.ops.call('library.list',{'scope':'all'})
        stage.separate(binding,libraries)
        entries = await self.pan._open_list(root)
        found = select(entries,binding,mode)
        if any(str(f.get('remote_dir_id')) in found for f in stage.folders(libraries)):
            raise JobBlocked('目录包含媒体库挂载点，已停止')
        return found

    async def configure(self,body):
        async with self.lock:
            binding = await self.store.get(stage.BINDING,default=None)
            if body.mode == 'off':
                await self.store.set(POLICY,{},secret=True)
                return {'mode':'off','message':'每日清理已关闭'}
            if body.mode not in ('batches','all') or not binding or not binding.get('ids'):
                raise JobBlocked('请先绑定暂存目录，并选择 batches 或 all')
            folders = await self.snapshot(binding,body.mode)
            if not body.yes:
                return {'mode':'preview','scope':body.mode,'path':binding['path'],'dir_id':binding['ids'][-1],
                        'count':len(folders),'sample':list(folders.values())[:10],
                        'message':'仅预览。开启后将定时删除范围内的子目录及全部内容，不要求为空，包含未入库视频和字幕。'}
            if body.expected_dir_id != binding['ids'][-1]:
                raise JobBlocked('确认的目录编号与绑定不符，未开启清理')
            await self.store.set(POLICY,{'binding':binding,'mode':body.mode},secret=True)
            return {'mode':body.mode,'path':binding['path'],'message':'已启用定时清理，现在不删除任何内容'}

    async def run(self):
        if self.running.locked():
            return
        async with self.running:
            policy = await self.store.get(POLICY,default={}) or {}
            if policy.get('mode') not in ('all','batches'):
                return
            report = {'time':datetime.now(timezone.utc).isoformat(),'accepted':0,'mode':policy['mode']}
            try:
                binding = policy['binding']
                mode = policy['mode']
                if self.ctx.config.dry_run or await busy(self.ops):
                    report['status']='skipped_busy_or_dry_run'
                    return
                original = await self.snapshot(binding,mode)
                report['folders']=len(original)
                if original and await cloud_busy(self.pan,original):
                    report['status']='skipped_cloud_busy'
                    return
                # 只处理本次启动时已存在且仍在原位置的目录，任务期间新建的不纳入。
                ids = list(original)
                for start in range(0,len(ids),100):
                    async with self.lock:
                        if self.ctx.config.dry_run or policy != await self.store.get(POLICY,default=None):
                            report['status']='stopped_settings_changed'
                            return
                        current = await self.snapshot(binding,mode)
                        if await busy(self.ops):
                            report['status']='skipped_busy'
                            return
                        chunk = ids[start:start+100]
                        if any(current.get(fid)!=original[fid] for fid in chunk):
                            raise JobBlocked('待清理子目录发生变化，停止本次清理')
                        if hasattr(self.pan, 'invalidate'):
                            self.pan.invalidate(chunk)
                        await self.pan.open_json('POST','/open/ufile/delete',form={
                            'parent_id':binding['ids'][-1], 'file_ids':','.join(chunk)},action='将暂存子目录移入回收站')
                        report['accepted']+=len(chunk)
                report['status']='accepted' if ids else 'empty'
            except Exception:
                report['status']='failed'
                self.ctx.logger.warning('115 夜间清理未完成，已停止，不自动重发删除请求')
                raise
            finally:
                await self.store.set(LAST,report,secret=True)
                self.ctx.logger.info('115 暂存夜间清理：%s',report)


def register(ctx,pan,ops,store,lock,router):
    task = Nightly(ctx,pan,ops,store,lock)
    ctx.contribute(SCHEDULED_TASKS,'nightly',TaskDefinition(
        key='p115-import.nightly',title='115 暂存目录每日清理', handler=task.run,
        default_trigger_type=TriggerType.CRON,default_cron=CRON,
        description='只在管理员明确开启后执行。子文件夹及内部所有文件移入 115 回收站；保留暂存根和根下散文件。'))

    @router.get('/staging/nightly',operation_id='plugins.p115-import.staging.nightly.show',summary='查看暂存定时清理范围和最近执行情况')
    async def show_nightly():
        return await task.settings()

    @router.post('/staging/nightly',operation_id='plugins.p115-import.staging.nightly.set',summary='预览或启用暂存子目录每日清理，关闭用 off；不立即执行删除')
    async def set_nightly(body:NightSettings):
        try:
            return await task.configure(body)
        except JobBlocked as exc:
            raise HTTPException(409,detail=exc.message) from exc
        except (api.ApiError,OpsError) as exc:
            raise HTTPException(502,detail='未能核对 115 目录或媒体库，清理设置未变') from exc
    return task
