"""115 OpenAPI：统计只控制轮询节奏；文件、目录及归属必须另行确认。"""
import posixpath
from movieclaw_sdk.jobs import JobBlocked
import p115api as api

PAGE = 1150
MAX_PATHS = 50


def number(value):
    if isinstance(value, bool) or not str(value).isascii() or not str(value).isdigit():
        return None
    return int(value)


async def stats(pan, cid):
    response = await pan.open_json('GET', '/open/folder/get_info', params={'file_id': str(cid)}, action='读取暂存批次统计')
    data = response.get('data')
    if not isinstance(data, dict):
        return None
    if data.get('file_id') and str(data['file_id']) != str(cid):
        raise JobBlocked('115 返回的暂存目录不属于本批，未继续整理')
    total = tuple(number(data.get(k)) for k in ('count', 'folder_count', 'size_byte'))
    return None if None in total else total


def totals(expected):
    files = [row[1] for row in expected.values() if not row[0]]
    return len(files), len(expected) - len(files), sum(files)


def valid_name(name):
    return bool(name and name not in ('.', '..') and '/' not in name and chr(92) not in name and chr(0) not in name)


async def flat(pan, cid, expected, context):
    """只列有子目录的父层，再跨目录分页补齐叶子。任何不完整的快照都退回普通盘点。"""
    dirs = {path for path, row in expected.items() if row[0]}
    parents = {posixpath.dirname(path) for path in dirs}
    count = len(expected) - len(dirs)
    if not count or len(parents) + (count + PAGE - 1) // PAGE >= len(dirs) + 1:
        return None
    by_id = {str(cid): ''}
    by_name = {'': str(cid)}
    result = {}
    for parent in sorted(parents, key=lambda x: (x.count('/'), x)):
        await context.raise_if_cancelled()
        if parent not in by_name:
            return None
        pid = by_name[parent]
        for entry in await pan.list_dir(pid):
            if not entry.is_dir:
                continue
            path = posixpath.join(parent, entry.name)
            fid = str(entry.remote_id or '')
            if (not valid_name(entry.name) or not fid or fid == '0' or fid in by_id
                    or path in result or path not in dirs):
                return None
            by_id[fid], by_name[path] = path, fid
            result[path] = [fid, pid, True, 0, '']
    if result.keys() != dirs:
        return None
    seen = set(by_id)
    offset = 0
    while offset < count:
        await context.raise_if_cancelled()
        page = await pan.open_json('GET', '/open/ufile/files', params={
            'cid':str(cid), 'cur':0, 'show_dir':0, 'limit':PAGE, 'offset':offset,
            'o':'file_name', 'asc':1, 'custom_order':1}, action='跨目录获取暂存文件清单')
        data = page.get('data')
        if (number(page.get('count')) != count or not isinstance(data, list) or not data
                or number(page.get('offset',offset)) != offset or offset + len(data) > count):
            return None
        for item in data:
            if not isinstance(item,dict) or str(item.get('fc')) != '1':
                return None
            fid = str(item.get('fid') or '')
            parent = str(item.get('pid') or '')
            name = api._decoded(item.get('fn'))
            size = number(item.get('fs'))
            if not valid_name(name) or fid in seen or fid in ('','0') or parent not in by_id or size is None:
                return None
            path = posixpath.join(by_id[parent],name)
            sha = str(item.get('sha1') or item.get('sha') or '').upper()
            if path in result or path not in expected or (expected[path][2] and not sha):
                return None
            result[path] = [fid,parent,False,size,sha]
            seen.add(fid)
        offset += len(data)
    return result if result.keys() == expected.keys() else None


async def optional(read, *args):
    # 仅优化查询可回到常规 OpenAPI 读取；禁止换通道重放写入或规避风控。
    try:
        return await read(*args)
    except (api.AuthExpired, api.RiskControl, api.RateLimited, api.Conflict, api.ShareLocked, api.ShareGone):
        raise
    except api.ApiError as exc:
        if exc.code in api.BAD_PARAM_CODES:
            return None
        raise


async def quick_manifest(pan, state, link, context, limit):
    """分享端没有 OpenAPI。只有独立回执能证明数量、体积且每项有摘要时才采用简表。"""
    roots = state.get('root_dirs')
    count = number(state.get('source_count'))
    size = number(state.get('source_bytes'))
    if not roots or not count or not size or count > limit or len(roots) != len(state['roots']):
        return None
    code, password = api.parse_share_link(link)
    result = {}
    seen = set()
    for fid, root in roots.items():
        if not valid_name(root) or root in result or fid not in state['roots']:
            return None
        await context.raise_if_cancelled()
        try:
            payload = await pan.web_json('GET', 'https://webapi.115.com/share/downlist',
                params={'cid':fid,'share_code':code,'receive_code':password}, action='获取分享文件简表')
        except api.ApiError as exc:
            if type(exc) is api.ApiError and exc.code == 4100030:
                return None
            raise
        data = payload.get('data') or {}
        if not isinstance(data,dict) or data.get('name') != root or not isinstance(data.get('list'),list):
            return None
        result[root] = [True,0,'']
        for row in data['list']:
            if not isinstance(row,dict):
                return None
            dirs = str(row.get('pt') or '').strip('/').split('/')
            name = api._decoded(row.get('fn'))
            length = number(row.get('si'))
            sha = str(row.get('sha1') or row.get('sha') or '').upper()
            file_id = str(row.get('fid') or '').split('_')[0]
            if (not file_id or file_id in seen or not valid_name(name) or dirs[0]!=root or len(dirs)>64
                    or not all(map(valid_name,dirs)) or length is None or len(sha)!=40
                    or any(c not in '0123456789ABCDEF' for c in sha)):
                return None
            seen.add(file_id)
            for i in range(1,len(dirs)+1):
                parent = '/'.join(dirs[:i])
                if not result.setdefault(parent, [True,0,''])[0]:
                    return None
            path = '/'.join([*dirs,name])
            if path in result or len(result)>=limit:
                return None
            result[path] = [False,length,sha]
    measured = totals(result)
    if (measured[0],measured[2]) != (count,size):
        return None
    return result


def scan_key(plan):
    # 仅限同一分享拆成的多部作品；所有读改写都持有同一个账号的 p115-writer 独占资源。
    from p115flow import digest
    return 'ready-scan:' + digest([plan['scan_group'],plan['cloud_account_id'],plan['library_id'],plan['cloud_root_id'],plan['cloud_root_path']])


async def register_scan(store, plan):
    from p115compat import cloud_scan_body
    key = scan_key(plan)
    ready = await store.get(key, default={}) or {}
    ready[plan['request_ref']] = cloud_scan_body(plan)['cloud_paths'][0]
    await store.set(key,ready,secret=True)


async def scopes(store, plan, own):
    if not plan.get('scan_group'):
        return own
    ready = await store.get(scan_key(plan), default={}) or {}
    # 仅读取本批已经逐文件归位成功的目录，严禁传空范围或退到库根。
    paths = list(own['cloud_paths'])
    root = plan['cloud_root_path'].rstrip('/')
    for path in ready.values():
        if len(paths) >= MAX_PATHS:
            break
        if (path not in paths and posixpath.dirname(path)==root and posixpath.basename(path)
                and not posixpath.basename(path).startswith('.') and chr(92) not in path):
            paths.append(path)
    return {'cloud_paths':paths}


async def scanned(store,plan,paths):
    if not plan.get('scan_group'):
        return
    key = scan_key(plan)
    ready = await store.get(key,default={}) or {}
    if ready:
        await store.set(key,{r:p for r,p in ready.items() if p not in paths},secret=True)
