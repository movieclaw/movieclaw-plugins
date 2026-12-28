"""按账号共享访问节奏；批次级只读索引不充当任何网盘写操作的成功回执。"""
import asyncio
import math
import posixpath
import time
from collections import OrderedDict
from movieclaw_sdk.jobs import JobBlocked

INTERVALS = {'conservative': (.30,.30), 'balanced': (.20,.30), 'fast': (.10,.20)}
WEB_INTERVAL = .30
PARALLEL = 3


class Pacer:
    def __init__(self, profile=None, *, clock=time.monotonic, sleep=asyncio.sleep):
        self.profile = profile or (lambda: 'balanced')
        self.clock, self.sleep = clock, sleep
        self.lock = asyncio.Lock()
        self.last = None
        self.previous = 0.
        self.until = 0.
        self.factor = 1
        self.successes = 0
        self.risk = False

    def gap(self, method, url):
        if not url.startswith('https://proapi.115.com/open/'):
            return WEB_INTERVAL
        read, write = INTERVALS.get(self.profile(), INTERVALS['conservative'])
        return read if method.upper()=='GET' else write

    def limited(self, seconds):
        self.factor = min(8,self.factor*2)
        self.successes = 0
        self.until = max(self.until,self.clock()+max(1,seconds))

    def success(self):
        if self.factor>1 and self.clock()>=self.until:
            self.successes += 1
            if self.successes >= 20:
                self.factor //= 2
                self.successes = 0

    async def acquire(self,method,url):
        from p115api import RiskControl,RateLimited
        async with self.lock:
            while True:
                now = self.clock()
                if self.risk and not url.startswith('https://qrcodeapi.115.com/'):
                    raise RiskControl('115 要求安全验证，操作已暂停；完成验证后请重新扫码或授权')
                if self.until>now:
                    raise RateLimited('115 限流冷却中，暂不发起请求',retry_after=math.ceil(self.until-now))
                gap = self.gap(method,url)*self.factor
                delay = 0. if self.last is None else self.last + max(self.previous,gap) - now
                if delay <= 0.000001:
                    self.last,self.previous = now,gap
                    return
                await self.sleep(delay)

    def view(self):
        read,write = INTERVALS.get(self.profile(),INTERVALS['conservative'])
        return {'mode':self.profile(), 'read_seconds':read*self.factor,'write_seconds':write*self.factor,
                'cooldown_seconds':max(0,math.ceil(self.until-self.clock())), 'security_paused':self.risk}


class BatchIndex:
    """仅缓存层级结构。用叶子目录实时返回的完整父链核验位置，不用过期文件列表判重。"""
    def __init__(self):
        self.groups = OrderedDict()

    def clear(self):
        self.groups.clear()

    def discard_ids(self, ids):
        ids = set(map(str,ids))
        for key, nodes in list(self.groups.items()):
            if ids.intersection(nodes) or ids.intersection(key[1]):
                self.groups.pop(key,None)

    def add(self, stage):
        binding = stage['binding']
        key = (binding['account'], tuple(binding['ids']), stage['cid'])
        nodes = self.groups.setdefault(key,{})
        self.groups.move_to_end(key)
        if len(self.groups)>4:
            self.groups.popitem(last=False)
        names = binding['path'].split('/')
        if len(names)!=len(binding['ids']):
            raise JobBlocked('暂存绑定目录层级异常，未继续')
        chain = tuple(zip(binding['ids'],names)) + ((stage['cid'],stage['name']),)
        paths = {'':chain}
        for path,fid in sorted(stage['folders'].items(),key=lambda item:item[0].count('/')):
            parent,name = posixpath.split(path)
            if parent not in paths or not name or not fid:
                raise JobBlocked('暂存目录索引缺少父级，已停止')
            paths[path] = paths[parent]+((fid,name),)
        for value in paths.values():
            fid = value[-1][0]
            if nodes.setdefault(fid,value)!=value:
                self.groups.pop(key,None)
                raise JobBlocked('本批暂存目录编号或名称发生冲突，已停止')
        wanted = {}
        for path,entry in stage['entries'].items():
            parent = posixpath.dirname(path)
            fid = entry['source_id']
            if parent not in paths or paths[parent][-1][0]!=fid:
                raise JobBlocked('文件不属于预期暂存目录，未处理')
            wanted[fid] = nodes[fid]
        return wanted


def matches_chain(expected, path):
    """仅完全一致的路径可用。部分服务端不提供 path，回退原分层检查。"""
    if not isinstance(path,list) or not path or any(not isinstance(p,dict) for p in path):
        return False
    if str(path[0].get('cid'))=='0':
        path=path[1:]
    if len(path)!=len(expected):
        return False
    parent='0'
    for (fid,name),node in zip(expected,path):
        if node.get('cid') is None or not node.get('name'):
            return False
        if (str(node['cid'])!=fid or node['name']!=name or
                (node.get('pid') is not None and str(node['pid'])!=parent)):
            raise JobBlocked('115 返回的暂存路径与原批次不一致，未继续写入')
        parent=fid
    return True


async def source_snapshot(pan,stage,context):
    """当前批次内仅复用目录映射；每次归位均取实时叶子并检查其文件父编号。"""
    index = getattr(pan,'batch_index',None)
    if not isinstance(index,BatchIndex) or not await pan._use_open():
        return None
    parents=index.add(stage)
    if not parents:
        return None
    result=[]
    for fid,chain in parents.items():
        if context:
            await context.raise_if_cancelled()
        paths=[]
        entries=await pan._open_list(fid, paths=paths)
        if not paths or not all(matches_chain(chain,path) for path in paths):
            return None
        for e in entries:
            if e.is_dir:
                continue
            if not e.parent_id:
                return None
            if str(e.parent_id)!=fid:
                raise JobBlocked('115 返回了批次目录以外的文件，未处理')
            result.append(e)
    return result
