"""统一暂存：新任务先整批落地，再以实际目录快照驱动原有作品识别及入库。
只在指定目录下新建独占批次，不收编已有目录，不删除任何暂存内容。
"""
import time
import asyncio
import p115speed as speed
from fastapi import HTTPException
from movieclaw_sdk.ops import OpsError
from movieclaw_sdk.jobs import JobBlocked, JobRetry, ResourceRef
import p115api as api
import p115fast as fast
import p115flow as flow
import p115links as links

BINDING = 'stage-binding-v1'
GUIDE = '请先在 115 网盘自行创建独立的暂存文件夹，再到「115 转存」页面验证并保存路径'
LIMIT = 8000


def inputs(body, user):
    sources = {}
    for link in links.split_inputs(body.link):
        key = flow.input_key(link, body.kind, body.title, body.year, body.tmdb_id, owner=user)
        sources.setdefault(key, link)
    key = next(iter(sources)) if len(sources) == 1 else flow.digest(['batch', sorted(sources)])
    return key, list(sources.values())


def normalize(path):
    path = (path or '').strip().strip('/')
    parts = path.split('/')
    if (not path or len(parts) > 32 or len(path) > 1024 or chr(92) in path
            or any(ord(c) < 32 for c in path)
            or any(not p.strip() or p in ('.', '..') for p in parts)):
        raise JobBlocked('请输入从 115 根目录开始的文件夹路径，例如「影视基地/暂存」，不能使用根目录')
    return path


async def resolve(list_dir, path, cache):
    parent = '0'
    ids = []
    for name in normalize(path).split('/'):
        if parent not in cache:
            cache[parent] = await list_dir(parent)
        matches = [e for e in cache[parent] if e.name == name]
        if len(matches) != 1 or not matches[0].is_dir:
            raise JobBlocked('找不到唯一的文件夹「' + name + '」。' + GUIDE)
        parent = str(matches[0].remote_id or '')
        if parent in ('', '0') or parent in ids:
            raise JobBlocked('网盘目录编号异常，请检查所选路径')
        ids.append(parent)
    return ids


def folders(libraries):
    for library in libraries or []:
        for folder in library.get('cloud_folders') or []:
            if '115' in str(folder.get('backend') or '') and folder.get('account_id'):
                yield folder


def separate(binding, libraries):
    path = binding['path'] + '/'
    matched = False
    for folder in folders(libraries):
        if int(folder['account_id']) != binding['account']:
            continue
        matched = True
        other = str(folder.get('display_path') or '').strip('/') + '/'
        if (other == '/' or path.startswith(other) or other.startswith(path)
                or str(folder.get('remote_dir_id')) in binding['ids']):
            raise JobBlocked('暂存目录不能与媒体库相同或互相包含，请在媒体库外单独创建文件夹')
    if not matched:
        raise JobBlocked('请先给媒体库关联同一账号的 115 网盘目录')


async def locate(pan, ops, path):
    # 不创建用户目录。用真实媒体库目录编号识别宿主账号，不依赖账号序号或昵称。
    path = normalize(path)
    cache = {}
    ids = await resolve(pan.list_dir, path, cache)
    if await pan._use_open() and await pan.web_login() and await resolve(pan._web_list, path, {}) != ids:
        raise JobBlocked('扫码账号和开放平台账号的目录不一致，请使用同一个 115 账号')
    libraries = await ops.call('library.list', {'scope':'all'})
    accounts = set()
    for folder in folders(libraries):
        account = int(folder['account_id'])
        if account in accounts:
            continue
        try:
            chain = await resolve(pan.list_dir, folder.get('display_path'), cache)
        except JobBlocked:
            continue
        if chain[-1] == str(folder.get('remote_dir_id')):
            accounts.add(account)
    if len(accounts) != 1:
        raise JobBlocked('无法匹配唯一的 115 媒体库账号，请检查媒体库的网盘目录和插件登录账号')
    binding = {'path':path, 'ids':ids, 'account':accounts.pop()}
    separate(binding, libraries)
    return binding


async def check_root(pan, binding):
    if not binding or not binding.get('ids'):
        raise JobBlocked(GUIDE)
    if await resolve(pan.list_dir, binding['path'], {}) != binding['ids']:
        raise JobBlocked('暂存目录已变动，请核对后重新验证并保存；未自动改用同名目录')


async def bind(pan, ops, store, path):
    if not await pan._use_open() and not await pan.web_login():
        raise JobBlocked('请先在「设置与登录」扫码登录 115')
    binding = await locate(pan, ops, path)
    await store.set(BINDING, binding, secret=True)
    return binding


async def status(pan, store, logged_in):
    saved = await store.get(BINDING, default=None)
    result = {'staging_ready':False, 'staging_path':(saved or {}).get('path', ''), 'staging_message':GUIDE}
    if not logged_in:
        result['staging_message'] = '请先在「设置与登录」扫码登录 115，再验证暂存目录'
    elif saved:
        try:
            await check_root(pan, saved)
            result.update(staging_ready=True, staging_id=saved['ids'][-1], staging_message='暂存目录已验证')
        except JobBlocked as exc:
            result['staging_message'] = exc.message
        except api.ApiError:
            result['staging_message'] = '暂时无法读取暂存目录，请检查 115 登录和网络后重试'
    return result


async def check_batch(pan, batch):
    if not batch.get('binding'):
        raise JobBlocked(GUIDE)
    rows = [e for e in await pan.list_dir(batch['binding']['ids'][-1]) if e.name == batch['name']]
    if len(rows) != 1 or not rows[0].is_dir or str(rows[0].remote_id) != batch['cid']:
        raise JobBlocked('暂存批次位置或编号已变，未重新转存或整理')


async def share_roots(pan, link, state):
    code, password = api.parse_share_link(link)
    ids = []
    state["root_dirs"] = {}
    title = ''
    while True:
        data = (await pan.share_snap(code, password, '0', len(ids), 1000)).get('data') or {}
        if not ids:
            title = api._decoded((data.get('shareinfo') or {}).get('share_title'))
        rows = data.get('list') or []
        for row in rows:
            folder = str(row.get('fc', '1')) == '0' or 'fid' not in row
            fid = str((row.get('cid') or row.get('fid')) if folder else row.get('fid'))
            if fid in ('None', '0', '') or fid in ids or len(ids) >= LIMIT:
                raise JobBlocked('分享根目录清单不完整或过大，未提交该分享')
            if folder:
                state['root_dirs'][fid] = api._decoded(row.get('n') or row.get('fn'))
            ids.append(fid)
        if not ids or not rows:
            raise JobBlocked('分享根目录为空或分页不完整，未提交该分享')
        if len(ids) >= int(data.get('count') or 0):
            return ids, title


async def inventory(pan, cid, context):
    rows, seen = {}, {cid}
    async def visit(parent, prefix, depth):
        if depth > 64:
            raise JobBlocked('暂存子目录过深，已停止')
        await context.raise_if_cancelled()
        for e in await pan.list_dir(parent):
            fid = str(e.remote_id or '')
            path = prefix + e.name
            if (not fid or fid in seen or path in rows or len(rows) >= LIMIT or
                    not e.name or e.name in ('.', '..') or '/' in e.name or '\\' in e.name):
                raise JobBlocked('暂存存在重复编号、同名、异常路径或超出清单上限，未整理')
            seen.add(fid)
            rows[path] = [fid, str(parent), e.is_dir, int(e.size or 0), e.sha1 or '']
            if e.is_dir:
                await visit(fid, path + '/', depth + 1)
    await visit(cid, '', 0)
    return rows


def match_share(expected, rows):
    if not expected or rows.keys() - expected.keys():
        raise JobBlocked('暂存目录包含清单外的文件或目录，未整理，请核对原批次')
    for path, (_, _, is_dir, size, sha) in rows.items():
        folder, length, checksum = expected[path]
        if folder != is_dir or (checksum and sha and checksum.upper() != sha.upper()):
            raise JobBlocked('暂存内容与分享不一致，未整理')
        if not folder and length != size:
            return False
    return len(rows) == len(expected)


async def tasks_for(pan, batch, items):
    registered = batch.get('accepted_hashes') or {}
    pending = {registered.get(flow.digest(i.url), i.info_hash).lower(): i for i in items}
    files = set()
    for page in range(1, 21):
        payload = await pan.offline_tasks(page)
        tasks = payload.get('tasks') or []
        for task in tasks:
            key = str(task.get('info_hash') or '').lower()
            if key not in pending or not key:
                if '' not in pending or task.get('url') != pending[''].url:
                    continue
                key = ''
            if str(task.get('wp_path_id') or '') != batch['cid']:
                continue
            if int(task.get('status') or 0) < 0 or str(task.get('err_code') or '0') != '0':
                raise JobBlocked('115 报告本批云下载失败；已暂存的内容保留，整批未开始整理')
            landed = task.get('delete_file_id') or task.get('file_id')
            if int(task.get('status') or 0) == 2 and landed and str(landed) not in ('0',batch['cid']):
                files.add(str(landed))
                pending.pop(key)
        if not pending or not tasks or page >= int(payload.get('page_count') or payload.get('page_num') or 1):
            break
    if pending:
        return None
    if len(files) != len(items):
        raise JobBlocked('多个云下载任务指向同一文件，不能确认整批完整性')
    return files


async def offline_chunks(pan, context, state, items, save):
    # 独立保存每 115 条的提交意图。失去响应绝不盲重投；只在查到落地后越过未知批次。
    completed = state.setdefault('offline_slices', {})
    for offset in range(0,len(items),api.OFFLINE_LIMIT):
        group = items[offset:offset+api.OFFLINE_LIMIT]
        ident = flow.digest([i.url for i in group])
        await context.raise_if_cancelled()
        if completed.get(ident) == 'accepted':
            continue
        if completed.get(ident) == 'intent':
            if not await tasks_for(pan,state,group):
                raise JobRetry('云下载回执不明，等待核对该组原任务，未重复提交',delay_seconds=60)
        else:
            completed[ident] = 'intent'
            await save()
            try:
                response = await pan.offline_add([i.url for i in group],state['cid'])
            except (api.AuthExpired,api.RiskControl,api.RateLimited):
                completed.pop(ident,None)
                await save()
                raise
            if not isinstance(response,list) or len(response)!=len(group):
                raise JobRetry('云下载受理回执不完整，稍后核对原任务',delay_seconds=60)
            if any(not isinstance(r,dict) or r.get('state') not in (1,True) for r in response):
                state['rejected']='115 未受理全部云下载，已暂停，未整理或重复提交'
                await save()
                raise JobBlocked(state['rejected'])
            urls = {i.url for i in group}
            for r in response:
                if r.get('url') in urls and r.get('info_hash'):
                    state.setdefault('accepted_hashes',{})[flow.digest(r['url'])] = str(r['info_hash'])
        completed[ident]='accepted'
        await save()
    state.update(intent=True, submitted=True)
    await save()
    return state


async def submit_source(pan, store, context, key, link, items, binding):
    root = binding['ids'][-1]
    state = await store.get(key, default={}) or {}
    async def save():
        await store.set(key, state, secret=True)
    if state and state.get('binding') != binding:
        raise JobBlocked('原批次暂存绑定不一致，未重新提交')
    if not state:
        name = 'MC-' + flow.digest(key)
        if any(e.name == name for e in await pan.list_dir(root)):
            raise JobBlocked('已有同名暂存批次但缺少检查点，未认领或覆盖')
        if not items:
            state['roots'], state['title'] = await share_roots(pan, link, state)
        await context.raise_if_cancelled()
        cid = str(await pan.mkdir(root, name))
        if cid in ('', '0', 'None', *binding['ids']):
            raise JobBlocked('115 未返回有效的暂存批次目录')
        state.update(name=name, cid=cid, binding=binding)
        await save()
    await check_batch(pan, state)
    if state.get('rejected'):
        raise JobBlocked(state['rejected'])
    if state.get('intent'):
        return state
    if not state.get('offline_slices') and await pan.list_dir(state['cid']):
        raise JobBlocked('暂存批次在提交前不是空目录，未认领外来文件')
    await context.raise_if_cancelled()
    if items:
        return await offline_chunks(pan,context,state,items,save)
    state['intent'] = True
    await save()
    try:
        code, password = api.parse_share_link(link)
        receipt = await pan.share_receive(code, password, state['roots'], state['cid'])
        if flow.receipt_empty(receipt):
            state['rejected'] = '115 明确返回零文件，未整理，请检查分享和网盘容量'
        data = (receipt or {}).get('data')
        if isinstance(data,dict):
            state['source_count'] = fast.number(data.get('recv_file_count'))
            state['source_bytes'] = fast.number(data.get('receive_size'))
    except (api.AuthExpired, api.ShareLocked, api.ShareGone, api.RiskControl, api.RateLimited):
        state.pop('intent', None)
        await save()
        raise
    # 其他网络错误保留 intent，重试只查实际落地，不再投递。
    state['submitted'] = True
    await save()
    if state.get('rejected'):
        raise JobBlocked(state['rejected'])
    return state


async def wait_source(pan, store, context, key, link, items, state):
    if state.get('ready'):
        return
    expected = None
    if not items:
        # 提交只需要顶层编号。提交后取完整清单，仅作到齐校验，不能拿它识别或决定洗版。
        expected = await store.get(key + ':expected', default=None)
        if expected is None:
            expected = await fast.quick_manifest(pan,state,link,context,LIMIT)
            if expected:
                await store.set(key + ':expected', expected, secret=True)
        if expected is None:
            code, password = api.parse_share_link(link)
            tree = await pan.share_tree(code, password, max_files=LIMIT, fresh=True)
            ids = {str(e.share_id) for e in tree if '/' not in e.rel_path}
            expected = {e.rel_path: [e.is_dir, int(e.size or 0), e.sha1 or ''] for e in tree}
            if ids != set(state['roots']) or len(expected) != len(tree):
                raise JobBlocked('分享内容已变化或有重复路径，已保留暂存，未整理')
            await store.set(key + ':expected', expected, secret=True)
    # 统计信息不等于到齐。每隔几轮强制实查，防止统计缓存滞后导致永远等不到。
    target = fast.totals(expected) if expected else None
    use_stats = bool(target and await pan._use_open())
    polls = 0
    end = time.monotonic() + (21600 if items else 3600)
    while True:
        await context.raise_if_cancelled()
        ids = await tasks_for(pan, state, items) if items else None
        measured = None
        if use_stats:
            measured = await fast.optional(fast.stats,pan,state['cid'])
            polls += 1
            if measured is None:
                use_stats = False
            elif measured != target and polls % 5 and time.monotonic() < end:
                await context.update_progress(mode='waiting',phase='stage_wait',
                    message=f'115 暂存统计 {measured[0]}/{target[0]} 个文件（含字幕），等待核对完整清单')
                await flow.cancellable_sleep(min(10 * polls,30),context)
                continue
        if not items or ids:
            await check_batch(pan, state)
            rows = None
            if measured is not None and measured == target:
                rows = await fast.optional(fast.flat,pan,state['cid'],expected,context)
            if rows is None:
                rows = await inventory(pan, state['cid'], context)
            if items:
                roots = {r[0] for r in rows.values() if r[1] == state['cid']}
                if roots - ids:
                    raise JobBlocked('暂存含不属于本批云下载的内容，未进行整理')
                complete = roots == ids and all(not folder or any(v[1] == fid for v in rows.values())
                                                for fid, _, folder, _, _ in rows.values() if fid in roots)
            else:
                complete = match_share(expected, rows)
            if complete:
                if any(not row[2] and row[3] <= 0 and flow.naming.is_video(path) for path, row in rows.items()):
                    raise JobBlocked('暂存仍有空视频文件，未开始整理')
                await store.set(key + ':files', rows, secret=True)
                state['ready'] = True
                await store.set(key, state, secret=True)
                return
        if time.monotonic() >= end:
            raise JobRetry('未核实整批到齐，暂存及进度已保留，稍后复查', delay_seconds=60)
        await flow.cancellable_sleep(20, context)


async def receive(runner, context, ref, raw):
    sources = raw['stage_sources']
    queue = []
    for index, link in enumerate(sources):
        items = list({(i.info_hash or i.url).lower(): i for i in api.parse_offline(link)}.values())
        if items and not runner.ctx.config.offline_enabled:
            raise JobBlocked('云下载开关已关闭，未提交本批')
        if len(items) > LIMIT or any(not i.info_hash and i.kind != 'http' for i in items):
            raise JobBlocked('本次云下载超出完整清单安全上限，或磁力缺少可核对的任务标识')
        queue.append((f'stage:{ref}:{index}', link, items))
    if any(not group for _,_,group in queue) and not await runner.pan.web_login():
        raise JobBlocked('接收 115 分享仍需扫码登录，未提交或创建暂存批次')
    if any(group for _,_,group in queue) and not await runner.pan._use_open():
        raise JobBlocked('电驴或磁力需要 115 开放平台授权，本批尚未提交')
    binding = raw.get('stage_binding')
    await check_root(runner.pan, binding)
    separate(binding, await runner.ops.call('library.list', {'scope':'all'}))
    if any(not group for _,_,group in queue) and await runner.pan._use_open() and await resolve(runner.pan._web_list, binding['path'], {}) != binding['ids']:
        raise JobBlocked('扫码和开放平台的暂存目录不一致，已暂停')
    batches = []
    for index, (key, link, items) in enumerate(queue, 1):
        await context.raise_if_cancelled()
        if runner.ctx.config.dry_run:
            raise JobBlocked('只预演模式已开启，未继续提交')
        await context.update_progress(mode='waiting', phase='submit', message=f'提交到暂存目录，第 {index}/{len(queue)} 组')
        batches.append(await submit_source(runner.pan, runner.store, context, key, link, items, binding))
    for index, ((key, link, items), batch) in enumerate(zip(queue, batches), 1):
        await context.update_progress(mode='waiting', phase='stage_wait', message=f'核对整批到齐情况 {index}/{len(queue)}，未开始整理')
        await wait_source(runner.pan, runner.store, context, key, link, items, batch)
    return [key for key, _, _ in queue]


async def descendants(store, saved, depth=0):
    # 来源组 → 作品 → 归位；信息只取加密检查点，避免轮询整张任务表。
    if depth > 2:
        raise JobBlocked('暂存任务层级异常')
    for child in saved.get('stage_children', []):
        ref = child['request_ref']
        yield child['job_id'], ref, 'p115-import:request'
        sub = await store.get('request-state:' + ref, default={}) or {}
        if sub.get('transfer_job_id'):
            yield sub['transfer_job_id'], ref, 'p115-import:transfer'
        if sub.get('stage_children'):
            async for row in descendants(store, sub, depth + 1):
                yield row


def plan_token(body):
    # 选片、权限或筛选路径变动即废弃预取计划。只保存摘要和内存中的只读结论。
    return flow.digest(body.model_dump())


async def prefetch(runner,raw,part):
    from p115_import import plan_tree
    key=part.get('stage_key')
    cached=runner.snapshots.get(key)
    if not cached or not part.get('path_filter'):
        return
    _, tree, memo=cached
    values={**raw,**part}
    body=runner.plan_body(**{k:v for k,v in values.items() if k in runner.plan_body.model_fields})
    try:
        async with runner.plan_slots:
            if runner.ctx.config.dry_run:
                return
            batch=await runner.store.get(key,default=None)
            if not batch or not batch.get('ready') or batch.get('binding')!=raw.get('stage_binding'):
                return
            # 只读取本体元数据、分库和库存，绝不持有网盘写锁或提交其他任务。
            planned=await plan_tree(runner.ctx,runner.ops,body,{'title':'','memo':memo},tree,'','')
            if planned.get('status') in ('ready','nothing_to_do'):
                memo.setdefault('prefetched',{})[plan_token(body)]=(time.monotonic(),planned)
    except (HTTPException,OpsError,JobBlocked,JobRetry):
        # 任一作品的识别失败由自己的原生子任务处理，不能让它阻塞整批。
        return


async def dispatch(runner, context, ref, raw, saved, parts):
    """每组或每部作品独立处理；只传已验收的清单引用，不占用父任务等待子任务。"""
    if not parts:
        raise JobBlocked('未找到可独立整理的作品，暂存已保留')
    await context.update_progress(mode='waiting', phase='dispatch', message=f'已全部暂存，分派 {len(parts)} 组整理任务')
    children = saved.setdefault('stage_children', [])
    if not saved.get('parts'):
        saved['parts'] = parts
        await runner.store.set('request-state:' + ref, saved, secret=True)
    start=len(children)
    for idx, part in enumerate(parts):
        if idx < start:
            continue
        if (len(parts)>1 and (idx-start)%speed.PARALLEL==0 and part.get('path_filter')
                and part.get('stage_key') in runner.snapshots):
            await context.raise_if_cancelled()
            results=await asyncio.gather(*(prefetch(runner,raw,one) for one in parts[idx:idx+speed.PARALLEL]),return_exceptions=True)
            for result in results:
                if isinstance(result,BaseException):
                    raise result
        async with runner.dispatch_lock:
            await context.raise_if_cancelled()
            child_ref = flow.digest(['stage-child', ref, idx])
            child = {**raw, **part, 'request_ref': child_ref, 'stage_parent': ref}
            child.pop('stage_sources', None)
            if runner.ctx.config.dry_run:
                raise JobBlocked('只预演模式已开启，未继续分派整理任务')
            resources=[ResourceRef('p115-input',child_ref,'target')]
            if part.get('path_filter') and len(parts)>1 and raw.get('stage_binding'):
                # 先分作品归位，低优先级的核验任务随后合并扫描。归位和核验共用原账号写锁。
                child['scan_group']=ref
                resources.append(ResourceRef('p115-writer',str(raw['stage_binding']['account']),'target'))
            if not await runner.store.get('input:' + child_ref, default=None):
                await runner.store.set('input:' + child_ref, child, secret=True)
            job = await runner.jobs.create('p115-import:request', input={'request_ref': child_ref},
                subject=child.get('title') or '115 暂存整理', dedupe_key='stage:' + child_ref,
                resources=resources)
            children.append({'job_id': job.id, 'request_ref': child_ref})
            await runner.store.set('request-state:' + ref, saved, secret=True)
    await context.raise_if_cancelled()
    result = {'status': 'dispatched', 'request_ref': ref, 'job_id': context.job_id,
            'requests': children, 'message': f'整批已到齐，已交给 {len(children)} 个整理任务，以各任务核验结果为准'}
    if saved.get('pending_works'):
        result['pending_works'] = saved['pending_works']
        result['message'] += f"；另有 {len(saved['pending_works'])} 个作品目录待确认，原文件仍在暂存"
    return result


async def prepare(runner, context, ref, raw, body, saved):
    from p115_import import plan_tree
    if saved.get('parts'):
        return await dispatch(runner, context, ref, raw, saved, saved['parts'])
    if raw.get('stage_key'):
        key = raw['stage_key']
    else:
        keys = await receive(runner, context, ref, raw)
        if len(keys) > 1:
            parts = [{'stage_key': k, 'link': link} for k, link in zip(keys, raw['stage_sources'])]
            return await dispatch(runner, context, ref, raw, saved, parts)
        key = keys[0]
    batch = await runner.store.get(key, default={})
    if not batch.get('ready'):
        raise JobBlocked('原暂存快照未完成，未重新提交')
    await context.raise_if_cancelled()
    await context.update_progress(mode='waiting', phase='recognize', message='本批全部到齐，按网盘真实文件名、目录和体积识别分库')
    # 缓存仅供只读识别，保留最近两个已到齐批次，写入前仍按编号和实际目录复查。
    cached = getattr(runner, 'snapshots', {}).get(key)
    if cached is None:
        rows = await runner.store.get(key + ':files', default={})
        if not rows:
            raise JobBlocked('已暂存清单为空或缺失，未重新提交')
        tree = [api.ShareFile(fid, path.rsplit('/', 1)[-1], folder, size, sha, path)
                for path, (fid, _, folder, size, sha) in rows.items()]
        cached = (rows,tree,{})
        if hasattr(runner,'snapshots'):
            runner.snapshots[key]=cached
            while len(runner.snapshots)>2:
                runner.snapshots.pop(next(iter(runner.snapshots)))
    rows,tree,memo = cached
    candidates=memo.get('prefetched',{})
    cached_plan=candidates.pop(plan_token(body),None) if candidates else None
    if cached_plan and time.monotonic()-cached_plan[0] <= 900:
        plan=cached_plan[1]
    else:
        plan = await plan_tree(runner.ctx, runner.ops, body, {'title': '', 'memo':memo}, tree, '', '')
    if runner.ctx.config.dry_run:
        raise JobBlocked('只预演模式已开启，暂存保留，未继续整理')
    if plan['status'] == 'mixed':
        if plan.get('pending_works'):
            saved['pending_works'] = plan['pending_works']
            await runner.store.set('request-state:' + ref, saved, secret=True)
        if body.path_filter:
            raise JobBlocked('拆分后仍有多部作品，已停止，暂存保留')
        if len(plan['plans'])>1 and 'subtitles' not in memo:
            import p115subs
            memo['subtitles']=await asyncio.to_thread(p115subs.find,tree)
            memo['file_ids']={f.rel_path or f.name:f.share_id for f in tree if not f.is_dir}
        parts = [{'stage_key': key, 'path_filter': part['paths'], **{k: part.get(k) for k in ('title','tmdb_id','year','kind')}}
                 for part in plan['plans']]
        return await dispatch(runner, context, ref, raw, saved, parts)
    if plan['status'] != 'ready':
        plan['message'] = '已全部暂存，' + plan.get('message', '').replace('未转存', '未整理').replace('没有需要转存的文件', '无需替换') + '；原文件留在暂存'
        return plan
    binding = batch.get('binding')
    if not binding or binding != raw.get('stage_binding'):
        raise JobBlocked('暂存绑定与原批次不一致，已暂停')
    target_path = str(plan.get('cloud_root_path') or '').strip('/')
    if (plan.get('cloud_account_id') != binding['account'] or str(plan.get('cloud_root_id') or '') in (*binding['ids'], '0', '')
            or (target_path + '/').startswith(binding['path'] + '/') or (binding['path'] + '/').startswith(target_path + '/')):
        raise JobBlocked('目标库与暂存不在同一115账号或目标目录异常，暂存保留')
    # 仅记录被选中视频和关联字幕。由 Flow 在写锁内重新比较实时库存。
    entries, folders = {}, {}
    for item in plan['items']:
        if item['action'] != 'replace':
            continue
        for path in [item['share_path'], *item['subs']]:
            fid, parent, _, size, sha = rows[path]
            entries[path] = dict(remote_id=fid, source_id=parent, source_name=path.rsplit('/', 1)[-1], actual_size=size, sha1=sha)
            while '/' in path:
                path = path.rsplit('/', 1)[0]
                folders[path] = rows[path][0]
    plan['stage'] = {'binding': binding, 'cid': batch['cid'], 'name': batch['name'], 'entries': entries, 'folders': folders}
    if raw.get('scan_group') and raw.get('stage_parent') == raw['scan_group']:
        plan['scan_group'] = raw['scan_group']
    plan['staging_dir_name'] = binding['path'] + '/' + batch['name']
    return plan


async def staged_files(pan, batch, context):
    """只复查本作品的来源目录链；不可跨批次或用另一个同名目录代替。"""
    await check_batch(pan, batch)
    parents = {'': batch['cid']}
    cache = {}
    async def listing(cid):
        if cid not in cache:
            if context:
                await context.raise_if_cancelled()
            cache[cid] = await pan.list_dir(cid)
        return cache[cid]
    for path, fid in sorted(batch['folders'].items(), key=lambda pair: pair[0].count('/')):
        parent, _, name = path.rpartition('/')
        if not any(e.is_dir and e.name == name and str(e.remote_id) == fid for e in await listing(parents[parent])):
            raise JobBlocked('暂存作品目录已变更，未继续整理')
        parents[path] = fid
    out = []
    for cid in dict.fromkeys(e['source_id'] for e in batch['entries'].values()):
        if cid not in parents.values():
            raise JobBlocked('暂存文件不在本批目录内')
        for e in await listing(cid):
            if not e.is_dir:
                e.parent_id = cid
                out.append(e)
    return out
