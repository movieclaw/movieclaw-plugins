"""收件即持久化：网页与助手共用同一宿主任务；原链接只存插件加密数据。"""
import asyncio
import time

from fastapi import HTTPException
from movieclaw_sdk.jobs import JobBlocked, JobRetry, JobCancelled, ResourceRef
from movieclaw_sdk.ops import OpsError

import p115api as api
import p115flow as flow
import p115stage as stage

JOB = "p115-import:request"


def safe_progress(state):
    return {k:state.get(k) for k in ("status","message","title","year","kind","tmdb_id","library_id",
        "library_name","media_item_id","candidates","recognition","moved","deleted","delete_failed",
        "inventory_verified","scan_job_id","pending_delete","scan_scope","metrics","not_ready","failed_downloads","subtitle_pending","subtitle_count","subtitle_unmatched",
        "plans","share_title","pending_works")
        if k in state}


async def submit(ctx, store, jobs, ops, body, *, user="", lock=None, preset_plan=None):
    async def enqueue():
        try:
            ref, sources = stage.inputs(body, user)
        except ValueError as exc:
            raise HTTPException(400,detail=str(exc)) from exc
        preview_only = bool(ctx.config.dry_run)
        if preview_only:
            ref = flow.digest(['preview-only', ref])
        cached=await store.get("request:"+ref,default=None)
        if cached and cached.get("job_id"):
            try:
                state=await ops.call("jobs.show",{"job_id":cached["job_id"]})
            except OpsError as exc:
                if exc.status!=404:
                    raise
                # 历史台账已过保留期时正常创建新一代，不被旧引用永久卡住。
                state={"status":"expired"}
            stored=await store.get("request-state:"+str(cached.get("request_ref")),default={}) or {}
            if state.get("status") == "succeeded" and stored.get("stage_children"):
                async for job_id, _, _ in stage.descendants(store, stored):
                    job = await ops.call("jobs.show", {"job_id": job_id})
                    if job.get("status") != "succeeded":
                        return {"status":"started", "job_id":job_id, "job_created":False,
                                "message":"整批已暂存，仍有未完成的子任务，请查看或续跑原任务，未重复转存"}
            child_id=stored.get("transfer_job_id")
            if child_id:
                child_state=await ops.call("jobs.show",{"job_id":child_id})
                if child_state.get("status") in ("failed","blocked","cancelled"):
                    restarted=await ops.call("jobs.retry",{"job_id":child_id})
                    actual=restarted.get("job") or restarted
                    resumed_id=actual.get("id") or actual.get("job_id") or child_id
                    stored["transfer_job_id"]=resumed_id
                    await store.set("request-state:"+cached["request_ref"],stored,secret=True)
                    return {"status":"started","job_id":resumed_id,"request_job_id":cached["job_id"],
                            "job_created":False,"message":"已从原检查点续跑，只处理未完成的步骤"}
                if child_state.get("status") in ("queued","running","retry_wait","waiting","cancelling"):
                    return {"status":"started","job_id":child_id,"request_job_id":cached["job_id"],
                            "job_created":False,"message":"这批链接已在转存/核验，复用原任务，不重复提交"}
            if state.get("status") in ("failed","blocked","cancelled"):
                restarted=await ops.call("jobs.retry",{"job_id":cached["job_id"]})
                actual=restarted.get("job") or restarted
                resumed_id=actual.get("id") or actual.get("job_id") or cached["job_id"]
                await store.set("request:"+ref,{**cached,"job_id":resumed_id})
                return {"status":"started","job_id":resumed_id,"job_created":False,
                        "message":"已重新唤醒原请求，保留已完成的步骤"}
            if state.get("status") in ("queued","running","retry_wait","waiting","cancelling"):
                return {"status":"started","job_id":cached["job_id"],"job_created":False,
                        "message":"这批链接已在处理，复用同一任务，不重复转存"}
        # 覆盖配置引用前先换一代，历史任务重试不读到新请求/新凭据。
        generation=flow.digest([ref,time.time_ns()])
        payload={**body.model_dump(exclude={"yes"}),"user":user,"request_ref":generation}
        if preset_plan is None:
            payload["preview_only"] = preview_only
            payload["stage_binding"] = await store.get(stage.BINDING, default=None)
            if not preview_only and not payload["stage_binding"]:
                raise HTTPException(409, detail=stage.GUIDE if user != "member" else "请联系管理员设置 115 暂存目录")
            payload["stage_sources"] = sources
            payload["path_filter"] = []
            if len(sources) == 1:
                payload["link"] = sources[0]
        if preset_plan is not None:
            payload["preset_plan"]=preset_plan
        await store.set("input:"+generation,payload,secret=True)
        job=await jobs.create(JOB,input={"request_ref":generation},subject="115 链接入库",
                              dedupe_key="input:"+ref,
                              resources=[ResourceRef("p115-input",ref,"target")])
        if not job.created:
            # 上次入队成功、索引写回前中断：以宿主已经存在的任务输入为准。
            existing=await ops.call("jobs.show",{"job_id":job.id})
            real_ref=(existing.get("input_data") or {}).get("request_ref")
            if real_ref:
                await store.delete("input:"+generation)
                generation=real_ref
        await store.set("request:"+ref,{"job_id":job.id,"request_ref":generation})
        return {"status":"started","job_id":job.id,"job_created":job.created,
                "message":"只预演模式，未提交网盘转存" if preview_only else "已收到链接并持久化；先整批暂存，到齐后识别、整理并核验"}
    if lock is None:
        return await enqueue()
    async with lock:
        return await enqueue()


async def notify_pause(ctx,store,ops,context,ref,message,push,*,retry=False):
    if not ref:
        return
    if retry:
        original = await store.get("input:" + ref, default={}) or {}
        if original.get("user") == "member":
            return
        if not original.get("user"):
            return
        state=await ops.call("jobs.show",{"job_id":context.job_id})
        if int(state.get("attempt") or 0)<int(state.get("max_attempts") or 3):
            return
    original=await store.get("input:"+ref,default={}) or {}
    saved=await store.get("request-state:"+ref,default={}) or {}
    if original.get("user") == "member":
        return
    if original.get("user") and saved.get("notified_error")!=message:
        await push(ctx,"【MovieClaw】处理暂停："+message+"；已完成步骤保留，可从原任务继续")
        saved["notified_error"]=message
        await store.set("request-state:"+ref,saved,secret=True)


async def notify_result_once(ctx, store, lock, ref, result, plan, push):
    """受理任务和转存任务可能同时看到成功；在同一锁内复核通知检查点。"""
    async with lock:
        original = await store.get("input:" + ref, default={}) or {}
        saved = await store.get("request-state:" + ref, default={}) or {}
        if original.get("user") == "member" or not original.get("user") or saved.get("notified"):
            return False
        text = "【MovieClaw】" + (result.get("message") or "已处理")
        if result.get("inventory_verified"):
            text += f"\n已核验，可在「{result.get('library_name') or '媒体库'}」播放"
        sent = await push(ctx, text, plan=plan, result=result)
        if sent is False:
            return False
        saved["notified"] = True
        await store.set("request-state:" + ref, saved, secret=True)
        return True


class RequestRunner:
    def __init__(self,ctx,store,jobs,ops,*,plan_body,build_plan,push,execute=None,dispatch_lock=None,probe=None,pan=None):
        self.ctx,self.store,self.jobs,self.ops=ctx,store,jobs,ops
        self.plan_body,self.build_plan,self.push=plan_body,build_plan,push
        self.probe=probe
        self.pan=pan
        self.snapshots={}
        self.plan_slots=asyncio.Semaphore(stage.speed.PARALLEL)
        self.dispatch_lock=dispatch_lock or asyncio.Lock()

    async def _walk_staging(self,root):
        """递归列出暂存目录，返回 (相对路径→文件信息, 相对路径→目录cid)。"""
        entry_map={}; dir_cid={}
        async def visit(cid,prefix):
            for e in await self.pan.list_dir(cid):
                rel=f"{prefix}{e.name}"
                if e.is_dir:
                    dir_cid[rel]=e.remote_id
                    await visit(e.remote_id,rel+"/")
                else:
                    entry_map[rel]={"remote_id":e.remote_id,"size":int(e.size or 0),
                                    "source_id":cid,"name":e.name,"sha1":e.sha1 or ""}
        await visit(root,"")
        return entry_map,dir_cid

    async def _bulk_receive(self,context,body,ref,cloud_root):
        """把整包分享内容一次性转存到一个共享暂存目录，按 115 节奏等它全部拷贝到位。

        返回 (相对路径→文件信息, 相对路径→目录cid, 暂存根cid)。
        跟“逐部各自转存”相比：只发 1 次转存（根目录的文件夹/文件一次交过去），
        115 当成一个任务并行拷贝，避开大量并发转存把网页接口打到限流。
        """
        share_code,receive_code=api.parse_share_link(body.link)
        await context.update_progress(mode="waiting",phase="cloud",message="读取整包分享目录，准备一次性转存")
        tree=await self.pan.share_tree(share_code,receive_code,max_files=8000)
        videos=[f for f in tree if not f.is_dir and flow.naming.is_video(f.name) and not flow.naming.is_sample(f.name)]
        expected=len(videos)
        root_ids=[f.share_id for f in tree if "/" not in (f.rel_path or f.name) and f.share_id]
        root_ids=list(dict.fromkeys(root_ids))
        if not root_ids:
            raise api.ApiError("分享根目录为空，未转存")
        staging_cid=await self.pan.ensure_dir(cloud_root,[".p115-import","bulk-"+flow.digest(ref)[:10]])
        receipt=await self.pan.share_receive(share_code,receive_code,root_ids,staging_cid)
        if flow.receipt_empty(receipt):
            raise api.ApiError("115 明确回执为零文件：分享可能已失效或容量不足，未转存成功")
        await context.update_progress(mode="waiting",phase="cloud",message=f"已提交整包转存，等待 115 拷贝 0/{expected} 个文件")
        deadline=time.monotonic()+3600
        prev=None; unchanged=0; entry_map={}; dir_cid={}
        while True:
            await context.raise_if_cancelled()
            entry_map,dir_cid=await self._walk_staging(staging_cid)
            ready=sum(1 for f in videos if (f.rel_path or f.name) in entry_map)
            await context.update_progress(mode="waiting",phase="cloud",message=f"等待 115 完成整包拷贝 {ready}/{expected} 个文件")
            if expected==0 or ready>=expected:
                break
            if time.monotonic()>=deadline:
                raise api.ApiError(f"整包拷贝超时（{ready}/{expected}），暂存已保留，可稍后重试")
            unchanged=unchanged+1 if ready==prev else 0; prev=ready
            await asyncio.sleep(20)
        return entry_map,dir_cid,staging_cid

    async def handle(self,context,data):
        ref=data.get("request_ref")
        raw=await self.store.get("input:"+str(ref),default=None)
        if not raw:
            raise JobBlocked("请求资料不存在，未执行转存；请重新发链接")
        body=self.plan_body(**{k:v for k,v in raw.items() if k in self.plan_body.model_fields})
        saved=await self.store.get("request-state:"+ref,default={}) or {}
        started=time.monotonic()
        try:
            await context.raise_if_cancelled()
            if raw.get("user") not in (None,"","member") and not raw.get("stage_parent") and not saved.get("receipt_notified"):
                await self.push(self.ctx,"【MovieClaw】已收到链接，已排队处理；完成后会通知你，不用重复发送。")
                saved["receipt_notified"]=True
                await self.store.set("request-state:"+ref,saved,secret=True)
            if not saved.get("plan"):
                before=time.monotonic()
                staged = bool(raw.get("stage_sources") or raw.get("stage_key"))
                preview_only = bool(raw.get("preview_only") or self.ctx.config.dry_run)
                if staged and not preview_only:
                    plan = await stage.prepare(self, context, ref, raw, body, saved)
                    if plan.get("status") == "dispatched":
                        await self.store.set("request-result:" + ref, plan, secret=True)
                        return plan
                elif staged and (raw.get("stage_key") or len(raw.get("stage_sources", [])) > 1):
                    return {"status":"dry_run", "message":"只预演模式，未写入网盘；多组链接请分别预演"}
                else:
                    await context.update_progress(mode="waiting",phase="recognize",message="读取分享并交给 MovieClaw 识别、分库和检查库存")
                    plan=raw.get("preset_plan") or await self.build_plan(self.ctx,body)
                plan=dict(plan)
                await context.raise_if_cancelled()
                plan["request_ref"]=ref
                if not saved.get("probe") and not plan.get("stage"):
                    plan["staging_dir_name"]=".p115-import/request-"+ref
                if saved.get("probe"):
                    saved["probe"]["request_ref"]=ref
                    saved["probe"].setdefault("cloud_root_id",plan.get("cloud_root_id"))
                    saved["probe"].setdefault("cloud_root_path",plan.get("cloud_root_path"))
                    saved["probe"].setdefault("cloud_account_id",plan.get("cloud_account_id"))
                saved["plan_seconds"]=round(time.monotonic()-before,3)
                if plan.get("status") == "deferred" and self.probe is not None and not preview_only:
                    await context.update_progress(mode="waiting",phase="submit",
                        message="文件名线索不足，先云下载到暂存区，下载后自动识别")
                    plan=await self.probe.handle(context,body,plan,ref,saved)
                    await context.raise_if_cancelled()
                    if plan.get("status") != "ready":
                        result=safe_progress(plan)
                        result.update(request_ref=ref,job_id=context.job_id)
                        await self.store.set("request-result:"+ref,result)
                        return result
                    saved["plan"]=plan
                    plan["request_ref"]=ref
                    await self.store.set("request-state:"+ref,saved,secret=True)
                if plan.get("status") in ("ambiguous","not_found"):
                    result=safe_progress(plan)
                    result.update(request_ref=ref,job_id=context.job_id)
                    await self.store.set("request-result:"+ref,result)
                    if raw.get("user") and raw.get("user") != "member":
                        choices="、".join(f"{c.get('title')}（{c.get('year') or '年份未知'}）" for c in plan.get("candidates",[])[:4])
                        await self.push(self.ctx,"【MovieClaw】需要确认作品：\n"+plan.get("message","无法可靠确定作品")
                                        +("\n候选："+choices if choices else ""))
                    raise JobBlocked(plan.get("message") or "需要确认作品",
                        details={"request_ref":ref,"candidates":plan.get("candidates") or []})
                if plan.get("status")=="mixed" and not preview_only:
                    works=plan.get("plans") or []
                    total=len(works)
                    children=[]
                    skipped=[]
                    # 1) 先算每部作品的落地计划（到哪个库/目录、条目、命名），只读不转存
                    prepared=[]
                    for index,part in enumerate(works):
                        await context.raise_if_cancelled()
                        sub_body=body.model_copy(update={
                            "path_filter":list(part.get("paths") or []),
                            "tmdb_id":part.get("tmdb_id"),
                            "kind":part.get("kind") or body.kind,
                            "title":part.get("title"),
                            "year":part.get("year"),
                        })
                        try:
                            sub_plan=await self.build_plan(self.ctx,sub_body)
                        except HTTPException as exc:
                            skipped.append({"status":"not_found","title":part.get("title") or "","message":str(exc.detail)}); continue
                        except (api.ApiError,OpsError) as exc:
                            skipped.append({"status":"failed","title":part.get("title") or "","message":getattr(exc,"message",str(exc))}); continue
                        if sub_plan.get("status")!="ready":
                            skipped.append({"status":sub_plan.get("status") or "nothing_to_do",
                                            "title":part.get("title") or "",
                                            "message":sub_plan.get("message") or "没有需要转存的文件"}); continue
                        prepared.append((index,part,sub_plan))
                    # 2) 整包一次性转存到共享暂存（默认）。无网盘句柄时退回逐部各自转存。
                    entry_map={}; dir_cid={}; shared_root=None; bulk_ok=False
                    if prepared and self.pan is not None:
                        await context.update_progress(mode="waiting",phase="cloud",
                            message=f"一次性把整包 {len(prepared)} 部转存到暂存目录，等待 115 拷贝完成…")
                        try:
                            entry_map,dir_cid,shared_root=await self._bulk_receive(
                                context,body,ref,prepared[0][2].get("cloud_root_id"))
                            bulk_ok=True
                        except (api.AuthExpired,api.ShareGone,api.ShareLocked) as exc:
                            raise JobBlocked(getattr(exc,"message",str(exc))) from exc
                        except api.ApiError as exc:
                            raise JobBlocked(f"整包转存到暂存失败：{exc.message}") from exc
                    # 3) 逐部按已落地的暂存文件整理（OpenAPI 改名+移动+扫描+比体积，不再各自转存）
                    for index,part,sub_plan in prepared:
                        await context.raise_if_cancelled()
                        await context.update_progress(mode="waiting",phase="dispatch",
                            message=f"整包共 {total} 部，正在整理第 {index+1} 部《{sub_plan.get('title') or ''}》")
                        sub_ref=f"bulk:{ref}:{index}"
                        sub_plan["request_ref"]=sub_ref
                        if bulk_ok:
                            # 预填每部条目在暂存里的真实 remote_id（按 share_path 从整包 walk 里取），
                            # 让整理任务不再转存，只做改名/移动/扫描，并按落地体积与库存比体积。
                            items_state={}; missing=0; source_ids=set()
                            for it in sub_plan.get("items") or []:
                                ent=entry_map.get(it.get("share_path") or "")
                                if not ent:
                                    missing+=1; continue
                                ident=str(it.get("share_id") or it.get("info_hash") or flow.digest(it))
                                items_state[ident]={"remote_id":ent["remote_id"],"actual_size":ent["size"],
                                                    "source_id":ent.get("source_id"),"source_name":ent.get("name"),
                                                    "sha1":ent.get("sha1") or it.get("sha1") or ""}
                                if ent.get("source_id"): source_ids.add(str(ent["source_id"]))
                            # 把暂存定位到这部作品自己所在的目录（而不是整个 1190 文件的整包根），
                            # 让整理时只列自己这一两层的文件，请求数从两三百降到几十。
                            staging_id=next(iter(source_ids)) if len(source_ids)==1 else shared_root
                            if missing or not staging_id:
                                skipped.append({"status":"not_ready","title":sub_plan.get("title") or "",
                                                "message":(f"{missing} 个文件未转存到暂存" if missing else "暂存定位失败")}); continue
                            fkey="flow:"+flow.digest([sub_ref, sub_plan.get("library_id"), sub_plan.get("tmdb_id")])
                            await self.store.set(fkey,{"staging_id":staging_id,"submitted":True,"items":items_state},secret=True)
                        key="transfer:"+sub_ref
                        await self.store.set(key,sub_plan,secret=True)
                        child=await self.jobs.create("p115-import:transfer",
                            input={"plan_ref":key},
                            subject=sub_plan.get("title") or "115 转存",
                            dedupe_key="transfer:"+sub_ref,
                            resources=[ResourceRef("p115-writer",str(sub_plan["cloud_account_id"]),"target"),
                                       ResourceRef("p115-input",sub_ref,"target"),
                                       ResourceRef("library",sub_plan["library_id"],"context")])
                        child_id=child.id
                        status=None
                        while True:
                            try:
                                await context.raise_if_cancelled()
                            except JobCancelled:
                                await self.ops.call("jobs.cancel",{"job_id":child_id})
                                raise
                            st=await self.ops.call("jobs.show",{"job_id":child_id})
                            status=st.get("status")
                            if status in ("succeeded","failed","blocked","cancelled"):
                                break
                            msg=(st.get("progress") or {}).get("message") or status
                            await context.update_progress(mode="waiting",phase="dispatch",
                                message=f"整包共 {total} 部，整理第 {index+1} 部《{sub_plan.get('title') or ''}》：{msg}")
                            await asyncio.sleep(15)
                        if status=="succeeded":
                            children.append({"status":"succeeded","job_id":child_id,"title":sub_plan.get("title") or ""})
                        else:
                            err=(st.get("error") or {}).get("message") or "整理未成功"
                            skipped.append({"status":status,"title":sub_plan.get("title") or "","message":err,"job_id":child_id})
                    result={"status":"dispatched","request_ref":ref,"job_id":context.job_id,
                            "requests":children,"skipped":skipped,
                            "message":f"整包一次转存后整理完成：成功 {len(children)} 部"
                                      +(f"，{len(skipped)} 部未完成" if skipped else "")}
                    saved["mixed_children"]=children
                    await self.store.set("request-state:"+ref,saved,secret=True)
                    await self.store.set("request-result:"+ref,result,secret=True)
                    return result
                if plan.get("status")!="ready" or preview_only or self.ctx.config.dry_run:
                    result=safe_progress(plan)
                    result["status"]="dry_run" if preview_only or self.ctx.config.dry_run else plan.get("status")
                    result.update(request_ref=ref,job_id=context.job_id)
                    await self.store.set("request-result:"+ref,result)
                    if raw.get("user") and raw.get("user") != "member":
                        await self.push(self.ctx,"【MovieClaw】"+(plan.get("message") or "没有需要转存的文件"))
                    return result
                saved["plan"]=plan
                await self.store.set("request-state:"+ref,saved,secret=True)
            plan=saved["plan"]
            if plan.get("stage") and self.ctx.config.dry_run:
                raise JobBlocked("只预演模式已开启，暂存文件未整理")
            if saved.get("probe") and not saved.get("probe_completed") and self.probe is not None:
                # 补充片名后原任务重试：复用已经下载的真实文件，不换批、不重下。
                plan["probe_items"]=list((saved.get("probe") or {}).get("ready",{}).values())
                plan["deferred_recognition"]=True
                plan=await self.probe.handle(context,body,plan,ref,saved)
                if plan.get("status") != "ready":
                    return plan
                saved["plan"]=plan
                await self.store.set("request-state:"+ref,saved,secret=True)
            grouped = bool(plan.get('stage') and plan.get('scan_group') and raw.get('scan_group')==plan['scan_group'])
            if grouped and not saved.get('transfer_job_id'):
                # 仅限 dispatch 已带账号独占锁的拆分请求。先归位再交接，不能提前报入库或清理旧版。
                from p115_import import _existing_item
                saved['placement_started']=True
                await self.store.set('request-state:'+ref,saved,secret=True)
                pipeline=flow.Flow(self.ctx,self.pan,self.ops,self.store,context,plan,existing=_existing_item)
                placed=await pipeline.run(defer_scan=True)
                if placed.get('status')=='nothing_to_do':
                    await self.store.set('request-result:'+ref,placed,secret=True)
                    await notify_result_once(self.ctx,self.store,self.dispatch_lock,ref,placed,plan,self.push)
                    return placed
            await context.update_progress(mode="waiting",phase="dispatch",message=("已归位，等待同库合并扫描与逐文件核验" if grouped else "已识别，排队执行网盘归位与本体库存核验"))
            # 源请求不持有同作品锁；实际写操作在串行子任务执行，避免两个分享互相覆盖。
            async with self.dispatch_lock:
                await context.raise_if_cancelled()
                if not saved.get("transfer_job_id"):
                    private_key="transfer:"+ref
                    await self.store.set(private_key,plan,secret=True)
                    child=await self.jobs.create("p115-import:transfer",input={"plan_ref":private_key},
                        subject=plan.get("title") or "115 转存", priority=-5 if grouped else 0,
                        dedupe_key="transfer:"+ref,
                        resources=[ResourceRef("p115-writer",str(plan["cloud_account_id"]),"target"),
                                   ResourceRef("p115-input",ref,"target"),
                                   ResourceRef("library",plan["library_id"],"context")])
                    saved["transfer_job_id"]=child.id
                    await self.store.set("request-state:"+ref,saved,secret=True)
                # 交接期间取消/停用也不能留下无人照管的转存子任务。
                try:
                    await context.raise_if_cancelled()
                except JobCancelled:
                    await self.ops.call("jobs.cancel", {"job_id": saved["transfer_job_id"]})
                    raise
            async with self.dispatch_lock:
                await context.raise_if_cancelled()
                state=await self.ops.call("jobs.show",{"job_id":saved["transfer_job_id"]})
                # 用户取消不属于可自动恢复的失败，即便以前发过暂停通知也不能复活。
                if state.get("status") in ("failed","blocked") and saved.get("notified_error"):
                    restarted=await self.ops.call("jobs.retry",{"job_id":saved["transfer_job_id"]})
                    actual=restarted.get("job") or restarted
                    saved["transfer_job_id"]=actual.get("id") or actual.get("job_id") or saved["transfer_job_id"]
                    saved.pop("notified_error",None)
                    await self.store.set("request-state:"+ref,saved,secret=True)
                    state=await self.ops.call("jobs.show",{"job_id":saved["transfer_job_id"]})
                if state.get("status") == "cancelled":
                    raise JobCancelled()
            if state.get("status")=="succeeded":
                result=state.get("result") or {}
                result.update(request_ref=ref,job_id=context.job_id,
                              metrics={**(result.get("metrics") or {}),"plan_seconds":saved.get("plan_seconds"),
                                       "request_attempt_seconds":round(time.monotonic()-started,3)})
                await self.store.set("request-result:"+ref,result)
                await notify_result_once(self.ctx, self.store, self.dispatch_lock, ref, result, plan, self.push)
                return result
            if state.get("status") in ("failed","blocked","cancelled"):
                message=(state.get("error") or {}).get("message") or "转存任务未成功"
                if raw.get("user") and raw.get("user") != "member" and saved.get("notified_error")!=message:
                    await self.push(self.ctx,"【MovieClaw】处理暂停："+message)
                    saved["notified_error"]=message
                    await self.store.set("request-state:"+ref,saved,secret=True)
                raise JobBlocked(message,details={"transfer_job_id":saved["transfer_job_id"]})
            # 不创建监控子任务占满宿主4个worker：将请求任务结束为已交接，子任务完成时
            # 由其处理器统一通知/更新 request-result。任务页显示真正执行的子任务。
            result={"status":"dispatched","request_ref":ref,"job_id":context.job_id,
                    "transfer_job_id":saved["transfer_job_id"],"title":plan["title"],
                    "library_id":plan["library_id"],"message":"已完成识别并交给转存入库任务，结果以该任务核验为准"}
            await self.store.set("request-result:"+ref,result)
            return result
        except JobRetry as exc:
            await notify_pause(self.ctx,self.store,self.ops,context,ref,exc.message,self.push,retry=True)
            raise
        except JobBlocked as exc:
            if (raw.get("stage_sources") or raw.get("stage_key")) and "candidates" not in (getattr(exc, "details", None) or {}):
                await notify_pause(self.ctx, self.store, self.ops, context, ref, exc.message, self.push)
            raise
        except HTTPException as exc:
            await notify_pause(self.ctx,self.store,self.ops,context,ref,str(exc.detail),self.push,retry=exc.status_code>=500)
            if exc.status_code>=500:
                raise JobRetry(str(exc.detail),delay_seconds=30) from exc
            raise JobBlocked(str(exc.detail)) from exc
        except (api.AuthExpired,api.ShareGone,api.ShareLocked,api.Conflict) as exc:
            await notify_pause(self.ctx,self.store,self.ops,context,ref,exc.message,self.push)
            raise JobBlocked(exc.message) from exc
        except api.RiskControl as exc:
            await notify_pause(self.ctx,self.store,self.ops,context,ref,exc.message,self.push)
            raise JobBlocked(exc.message) from exc
        except (api.ApiError,OpsError) as exc:
            message=exc.message if isinstance(exc,api.ApiError) else "宿主接口暂时不可用"
            await notify_pause(self.ctx,self.store,self.ops,context,ref,message,self.push,retry=True)
            raise JobRetry(message+"；未完成的步骤保留，将自动重试",delay_seconds=getattr(exc,"retry_after",None) or 30) from exc
