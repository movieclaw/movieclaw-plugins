"""没有完整发布名的离线链接：先下暂存，读真实目录/文件名，再交给本体识别。

这里只认领本批云下载回执指定的文件，不扫描媒体库、不按体积猜文件。
"""
import posixpath
import time

from fastapi import HTTPException
from movieclaw_sdk.jobs import JobBlocked, JobRetry

import p115api as api
import p115naming as naming


async def choose_staging(ops, kind):
    """先用同类型媒体库所在网盘；识别后若库不同，在同一账号内搬暂存目录。"""
    rows = await ops.call("library.list", {"scope": "all"})
    candidates = []
    for library in rows:
        if library.get("kind") not in (None, kind):
            continue
        folders = library.get("cloud_folders") or []
        primary = next((row for row in folders if row.get("is_primary")), None)
        primary = primary or (folders[0] if folders else None)
        if not primary or "115" not in str(primary.get("backend") or ""):
            continue
        if not primary.get("remote_dir_id") or not primary.get("account_id"):
            continue
        candidates.append((not library.get("is_default"), str(library.get("id")), library, primary))
    if not candidates:
        raise HTTPException(409, detail="没有可用于云下载暂存的115媒体库网盘目录")
    _, _, library, primary = sorted(candidates, key=lambda row: row[:2])[0]
    return {"library_id": library.get("id"), "library_name": library.get("name") or "",
            "cloud_account_id": primary["account_id"],
            "cloud_root_id": str(primary["remote_dir_id"]),
            "cloud_root_path": str(primary.get("display_path") or "")}


def failed(task):
    return bool(task and (int(task.get("status") or 0) == -1 or task.get("err_code")))


class OfflineProbe:
    def __init__(self, ctx, pan, ops, store, rebuild):
        self.ctx, self.pan, self.ops, self.store, self.rebuild = ctx, pan, ops, store, rebuild
        self.items = []

    async def save(self, ref, saved):
        await self.store.set("request-state:" + ref, saved, secret=True)

    async def task_index(self):
        tasks = {}
        for page in range(1, 21):
            payload = await self.pan.offline_tasks(page)
            rows = payload.get("tasks") or []
            for task in rows:
                digest = str(task.get("info_hash") or "").lower()
                if digest:
                    tasks[digest] = task
            pages = int(payload.get("page_count") or payload.get("page_num") or 1)
            if page >= pages or not rows:
                break
        return tasks

    async def walk(self, root):
        entries, folders, parents = [], {}, {}
        seen = set()
        async def visit(cid):
            if cid in seen:
                return
            seen.add(cid)
            if len(seen) > 1000:
                raise JobBlocked("暂存目录层级异常，已停止")
            for entry in await self.pan.list_dir(cid):
                entry.parent_id = str(cid)
                entries.append(entry)
                parents[str(entry.remote_id)] = str(cid)
                if entry.is_dir:
                    folders[str(entry.remote_id)] = entry
                    await visit(entry.remote_id)
        await visit(str(root))
        return entries, folders, parents

    @staticmethod
    def relative(entry, by_id, parents, root):
        parts = []
        current = entry
        seen = set()
        while current is not None and str(current.remote_id) != str(root):
            if str(current.remote_id) in seen:
                return None
            seen.add(str(current.remote_id))
            parts.append(current.name)
            parent = parents.get(str(current.remote_id))
            if not parent:
                return None
            if parent == str(root):
                return "/".join(reversed(parts))
            current = by_id.get(parent)
        return None

    @staticmethod
    def under(entry, folder_id, parents, root):
        current = str(entry.parent_id or "")
        seen = set()
        while current and current not in seen:
            if current == str(folder_id):
                return True
            if current == str(root):
                return False
            seen.add(current)
            current = str(parents.get(current) or "")
        return False

    def claim(self, item, task, entries, folders, parents, root):
        if not task or int(task.get("status") or 0) != 2:
            return None
        task_root = str(task.get("wp_path_id") or task.get("file_id") or "")
        file_id = str(task.get("delete_file_id") or "")
        if task_root != str(root):
            # 老回执的落点字段可能不可靠：只认能从该文件/目录回溯到本批根
            # 的对象，不是“换个目录就相信哈希”。
            by_id = {str(row.remote_id): row for row in entries}
            candidate = by_id.get(file_id) or folders.get(file_id)
            if candidate is None or self.relative(candidate, by_id, parents, root) is None:
                raise JobBlocked("云下载任务落点与本批暂存目录不一致，未认领或重复提交")
        if not file_id:
            return None
        by_id = {str(row.remote_id): row for row in entries}
        if file_id in folders:
            videos = [row for row in entries if not row.is_dir and naming.is_video(row.name)
                      and not naming.is_sample(row.name)
                      and self.under(row, file_id, parents, root)]
            if not videos:
                raise JobBlocked("115 云下载已完成，但内容目录里没有可入库的视频；暂存已保留")
            entry = max(videos, key=lambda row: int(row.size or 0))
        else:
            entry = by_id.get(file_id)
            if entry is None or entry.is_dir or not naming.is_video(entry.name) or naming.is_sample(entry.name):
                return None
            if str(entry.parent_id) != str(root) and not self.under(entry, root, parents, root):
                return None
        path = self.relative(entry, by_id, parents, root)
        if not path or path.startswith("/") or any(part in ("", ".", "..") for part in path.split("/")):
            raise JobBlocked("真实文件的暂存路径不能安全确认，未识别或归位")
        return {"url": item["url"], "name": path, "size": int(entry.size or 0),
                "info_hash": item.get("info_hash") or "", "kind": item["kind"],
                "remote_id": str(entry.remote_id), "source_name": entry.name}

    async def relocate(self, plan, saved):
        """目标库换到另一个目录时搬整批，不能换目录名，否则115回执落点会失真。"""
        probe = saved["probe"]
        target_root = str(plan["cloud_root_id"])
        if str(plan["cloud_account_id"]) != str(probe["cloud_account_id"]):
            raise JobBlocked("作品属于另一个115账号的媒体库，暂存文件已保留；请提供片名后按该账号重新提交")
        if target_root == str(probe["cloud_root_id"]):
            return
        staging_id = str(probe["staging_id"])
        root_rows = await self.pan.list_dir(target_root)
        holder = next((row for row in root_rows if row.is_dir and row.name == ".p115-import"), None)
        holder_id = holder.remote_id if holder else await self.pan.ensure_dir(target_root, [".p115-import"])
        siblings = await self.pan.list_dir(holder_id)
        name = posixpath.basename(plan["staging_dir_name"])
        if any(str(row.remote_id) != staging_id and row.name == name for row in siblings):
            raise JobBlocked("目标媒体库已有同名暂存批次，未移动或覆盖任何文件")
        await self.pan.move([staging_id], holder_id)
        probe.update(cloud_root_id=target_root, cloud_root_path=plan["cloud_root_path"],
                     cloud_account_id=plan["cloud_account_id"], migrated=True)
        await self.save(probe["request_ref"], saved)

    async def handle(self, context, body, plan, ref, saved):
        state = dict(saved.get("probe") or {})
        state["request_ref"] = ref
        state.setdefault("cloud_root_id", str(plan["cloud_root_id"]))
        state.setdefault("cloud_root_path", plan.get("cloud_root_path") or "")
        state.setdefault("cloud_account_id", plan["cloud_account_id"])
        saved["probe"] = state
        # 原暂存已被外部移动时，只接受唯一同名目录，绝不跨库认一个编号。
        if state.get("staging_id"):
            try:
                await self.pan.list_dir(str(state["staging_id"]))
            except api.ApiError:
                raise JobBlocked("原暂存目录不存在或不可读，未重复下载；请检查115网盘") from None
        if state.get("migrated"):
            state["cloud_root_id"] = str(plan["cloud_root_id"])
            state["cloud_root_path"] = plan.get("cloud_root_path") or state["cloud_root_path"]
        self.items = plan.get("probe_items") or [
            {"url": item["share_id"], "name": item.get("share_path") or "", "size": item.get("size") or 0,
             "info_hash": item.get("info_hash") or "", "kind": item.get("source") or "magnet"}
            for item in plan.get("items") or []
        ]
        if not self.items:
            raise JobBlocked("原磁力资料已缺失，暂存文件仍保留；请重新提交链接")
        staging_id = state.get("staging_id")
        tasks = await self.task_index()
        if not staging_id:
            # 老任务可能在升级前已经提交过磁力：沿用115已有落点，而不是再下一遍。
            landed = {str(tasks.get(str(item.get("info_hash") or "").lower(), {}).get("wp_path_id")
                      or tasks.get(str(item.get("info_hash") or "").lower(), {}).get("file_id") or "")
                      for item in self.items}
            landed.discard("")
            if len(landed) == 1:
                staging_id = landed.pop()
            elif len(landed) > 1:
                raise JobBlocked("同一批磁力已有多个云端落点，已保留文件，请分开提交")
            else:
                staging_id = await self.pan.ensure_dir(state["cloud_root_id"], plan["staging_dir_name"].split("/"))
            state["staging_id"] = str(staging_id)
            await self.save(ref, saved)
        else:
            # 父目录搬家之后目录编号不变；继续用编号读，不能在新位置重复提交。
            staging_id = str(staging_id)
        if not state.get("submitted") and not state.get("submit_intent"):
            state["submit_intent"] = True
            await self.save(ref, saved)
            urls = []
            for item in self.items:
                task = tasks.get(str(item.get("info_hash") or "").lower())
                if failed(task):
                    raise JobBlocked("115 已明确报告该云下载失败，请换资源")
                if not task:
                    urls.append(item["url"])
            if urls:
                await self.pan.offline_add(urls, staging_id)
            state["submitted"] = True
            await self.save(ref, saved)

        ready = dict(state.get("ready") or {})
        if len(ready) >= len(self.items):
            # 有用户补充片名时，用暂存文件名把身份收窄后再走同一套本体核验。
            discovered = list(ready.values())
            names = [row["name"] for row in discovered]
            inferred = naming.batch_units(names) if body.kind != "movie" else {}
            kind = body.kind or ("tv" if any(inferred.get(name) for name in names) else "movie")
            evidence_body = body.model_copy(update={"kind": kind})
            import p115_import as plugin
            _, resolved = await plugin._recognize_input(self.ctx, self.ops, "", names, evidence_body)
            self.ctx.logger.info("暂存真实文件名识别结果：%s", resolved)
            rebuild_body = body.model_copy(update={"kind": resolved.get("kind") or kind})
            rebuild_body._deferred_recognition = True
            rebuild_body.tmdb_id = resolved.get("tmdb_id")
            # 宿主已经用真实文件名核验过身份；重建计划只补分库、命名和库存。
            # 不能把身份核验结果丢掉，否则下一步会被误判成 not_found。
            rebuild_body._probe_resolved = resolved
            rebuild_body._probe_staging = {"cloud_root_id": state["cloud_root_id"],
                "cloud_root_path": state.get("cloud_root_path") or "",
                "cloud_account_id": state["cloud_account_id"],
                "library_id": plan.get("library_id"), "library_name": plan.get("library_name") or ""}
            final = await self.rebuild(rebuild_body, discovered)
            if final.get("status") == "deferred":
                final["status"] = "not_found"
                final["message"] = "已读取真实文件名，但仍不能可靠确定作品；暂存已保留，请补充片名和年份"
            return await self.finish(final, context, body, plan, ref, saved)
        deadline = time.monotonic() + 6 * 3600
        while len(ready) < len(self.items):
            await context.raise_if_cancelled()
            entries, folders, parents = await self.walk(staging_id)
            tasks = await self.task_index()
            changed = False
            for item in self.items:
                key = str(item.get("info_hash") or item["url"]).lower()
                if key in ready:
                    continue
                entry = self.claim(item, tasks.get(key), entries, folders, parents, staging_id)
                if entry:
                    ready[key] = entry
                    changed = True
                elif failed(tasks.get(key)):
                    raise JobBlocked("115 已明确报告云下载失败，暂存目录保留，请换资源")
            if changed:
                state["ready"] = ready
                await self.save(ref, saved)
            await context.update_progress(mode="determinate", phase="cloud",
                message=f"先云下载到暂存区，读取真实文件名 {len(ready)}/{len(self.items)}",
                current=len(ready), total=len(self.items))
            if len(ready) >= len(self.items):
                break
            if time.monotonic() >= deadline:
                raise JobRetry("115 云下载仍未完成，暂存与检查点已保留，稍后继续", delay_seconds=60)
            until = time.monotonic() + 30
            while time.monotonic() < until:
                await context.raise_if_cancelled()
                await __import__("asyncio").sleep(1)

        await context.update_progress(mode="waiting", phase="recognize",
            message="已读取真实文件名，正在识别作品、选择媒体库和核对库存")
        body = body.model_copy(update={"title": body.title, "year": body.year})
        final = await self.rebuild(body, list(ready.values()))
        return await self.finish(final, context, body, plan, ref, saved)

    async def finish(self, final, context, body, plan, ref, saved):
        state = saved["probe"]
        # 暂存计划可能没有请求编号；后续转存必须沿用同一个持久化检查点键。
        final["request_ref"] = ref
        if final.get("status") != "ready":
            result = {key: final.get(key) for key in ("status", "title", "year", "kind", "tmdb_id",
                "library_id", "library_name", "candidates", "recognition") if key in final}
            result.update(request_ref=ref, job_id=context.job_id)
            await self.store.set("request-result:" + ref, result)
            if final.get("status") in ("ambiguous", "not_found", "deferred"):
                raise JobBlocked(final.get("message") or
                    "已读取真实文件名，但仍不能可靠确定作品；暂存已保留，请补充片名和年份",
                    details={"request_ref": ref, "candidates": final.get("candidates") or []})
            return final
        await self.relocate(final, saved)
        flow_key = "flow:" + __import__("p115flow").digest([ref, final["library_id"], final["tmdb_id"]])
        # 写入的是持久化任务读取的传输检查点键；不能用不带前缀的内部键。
        transfer = await self.store.get(flow_key, default={}) or {}
        transfer["probe_ready"] = True
        transfer["staging_id"] = str(state["staging_id"])
        transfer["submitted"] = True
        transfer.pop("submit_intent", None)
        await self.store.set(flow_key, transfer, secret=True)
        self.ctx.logger.info("写入暂存归位检查点：key=%s staging_id=%s", flow_key, transfer["staging_id"])
        saved.pop("submit_intent", None)
        saved["probe_completed"] = True
        await self.save(ref, saved)
        return final
