"""115 输入适配层：复用 MovieClaw 的名称抽取库和宿主识别接口，不自建匹配引擎。

这里仅整理分享目录/文件的证据、检测冲突；哪部作品和进哪个库一律由宿主确认。
"""

import asyncio
import os
import re
import tempfile
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from pathlib import PurePosixPath

import p115naming as naming
from p115speed import PARALLEL
from movieclaw_enrich import enrich
from movieclaw_sdk.ops import OpsError

MODEL_DIRECTORY = "/app/models/torrent-ner"
MODEL_FILES = ("model.int8.onnx", "tokenizer.json", "labels.json")
MAX_RESOLVE_CALLS = 200
_PIN = re.compile(r"(?i)(?<![a-z0-9])tmdb(?:id)?\s*[-=:：]\s*([1-9]\d{0,9})(?!\d)")
_PIN_GROUP = re.compile(r"(?i)[\[{(]\s*tmdb(?:id)?\s*[-=:：]\s*\d+\s*[\]})]")
_AD_GROUP = re.compile(r"[\[【](?:[^\]】]*(?:公众号|公眾號|资源分享|資源分享|www\.|https?://|关注|關注|转自|轉自|严禁|嚴禁)[^\]】]*)[\]】]", re.I)
_TECH_GROUP = re.compile(r"[\[【](?:\s*(?:2160p|1080p|720p|4K|HDR10?\+?|DV|WEB-DL|BluRay|REMUX|中字|简繁|簡繁|内封|外挂|国粤|双语|多音轨|[ ._+,-]))+[\]】]", re.I)
_INDEX = re.compile(r"^[A-Za-z]\s*[-_]\s*(?=[\u3400-\u9fff])")
_CONVENTIONAL = re.compile(r"^(.+?)\s*[（(]((?:19|20)\d{2})[)）](?:\s|$|[.\[【_-])")
_CUT = re.compile(r"(?i)(?<![a-z0-9])(?:S\d{1,3}(?:[ ._-]*E\d{1,4})?|E[Pp]?\d{1,4}|(?:2160|1080|720|4320)[pi]|WEB[ ._-]*DL|Blu[ ._-]*Ray|BDRip|REMUX|HDTV|[xh][ .]?26[45]|HEVC|AVC|HDR10?\+?|DDP?\d|AAC|DTS)(?![a-z])|第\s*[0-9一二三四五六七八九十]+\s*[季集话話]|全\s*\d+\s*集")
_GENERIC = re.compile(r"^(?:season[ ._-]*\d+|s\d+|第[0-9一二三四五六七八九十]+季|电影|電影|剧集|劇集|电视剧|電視劇|国产剧|日韩剧|欧美剧|大陆|欧美|日韩|韩国|日本|中国|资源|資源|影剧资源|影视资源|影视|分享|视频|影片|合集|待整理|movies?|tv|videos?|downloads?|extras?|bonus|4k|1080p|2160p|[0-9 ._-]+)$", re.I)
_HASH = re.compile(r"^[a-f0-9]{16,}$", re.I)


class CoreParser:
    """经授权文件接口读取本体模型，在插件私有临时空间中给本体抽取库使用。"""

    def __init__(self, files, logger):
        self.files = files
        self.logger = logger
        self.lock = asyncio.Lock()
        self.ready = False
        self.temp = None

    async def ensure(self):
        if self.ready:
            return
        async with self.lock:
            if self.ready:
                return
            temp = tempfile.TemporaryDirectory(prefix="p115-core-ner-")
            try:
                for name in MODEL_FILES:
                    # 宿主检查 read 授权后递交文件描述符；不直接绕过文件接口读服务器。
                    with await self.files.open(f"{MODEL_DIRECTORY}/{name}", "rb") as source:
                        data = await asyncio.to_thread(source.read, 32 * 1024 * 1024 + 1)
                    if not data or len(data) > 32 * 1024 * 1024:
                        raise ValueError("模型文件为空或过大")
                    # 仅写本插件的临时工作区，不写回模型或媒体目录。
                    await asyncio.to_thread(_write_temporary, temp.name, name, data)
                os.environ["MOVIECLAW_NER_DIR"] = temp.name
                probe = await asyncio.to_thread(parsed, "Mousetrap.2026.S01E01.2160p.mkv")
                if not probe.get("titles_en") or probe.get("year") != 2026:
                    raise RuntimeError("本体名称模型没有成功加载，已停止识别，未执行任何转存")
            except Exception:
                temp.cleanup()
                raise
            self.temp = temp
            self.ready = True
            self.logger.info("已接入 MovieClaw 本体的文件名抽取库与只读模型")

    def close(self):
        if self.temp:
            self.temp.cleanup()
            self.temp = None
        self.ready = False


def _write_temporary(directory, name, data):
    with open(os.path.join(directory, name), "wb") as target:
        target.write(data)


def normalize(text):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text or "")).casefold()


def clean_source(text):
    value = unicodedata.normalize("NFKC", text or "").strip()
    ext = naming.video_ext(value)
    if ext:
        value = value[:-len(ext)]
    value = _PIN_GROUP.sub(" ", value)
    value = _AD_GROUP.sub(" ", value)
    value = _TECH_GROUP.sub(" ", value)
    value = re.sub(r"[\[【](?:韩剧|韓劇|日剧|日劇|美剧|美劇|国产剧|國產劇|电影|電影|剧集|劇集)[\]】]", " ", value)
    value = _INDEX.sub("", value)
    return re.sub(r"\s+", " ", value).strip(" ._-[]【】")


def usable_title(title):
    title = (title or "").strip(" ._-()[]{}【】")
    return bool(title and not _GENERIC.fullmatch(title) and not _HASH.fullmatch(title)
                and re.search(r"[A-Za-z\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]", title))


@lru_cache(maxsize=2048)
def parsed(text):
    # 与本体搜索、扫描使用同一个解析库；绝不改写其结果缓存。
    return enrich(text).model_dump()


@dataclass(frozen=True)
class Clue:
    title: str
    year: int | None
    kind: str
    source: str
    origin: str

    @property
    def key(self):
        return self.kind, normalize(self.title), self.year


def source_clues(text, kind, origin, *, year=None, explicit=False):
    clean = clean_source(text)
    if not clean or _HASH.fullmatch(clean) or _GENERIC.fullmatch(clean):
        return []
    attrs = parsed(clean)
    observed_year = year or attrs.get("year")
    titles = []
    convention = _CONVENTIONAL.match(clean)
    if explicit:
        titles.append(clean)
    elif convention:
        # 规范目录名整名优先，避免模型截短中文或吞掉片名自带的数字。
        titles.append(convention.group(1))
        observed_year = year or int(convention.group(2))
    else:
        # 只适配确定性发布结构，不按第一个年份盲切（Blade Runner 2049）。
        stem = _CUT.split(clean, maxsplit=1)[0].strip(" ._-()[]{}【】")
        years = list(re.finditer(r"(?<!\d)(?:19|20)\d{2}(?!\d)", stem))
        if years:
            chosen = years[-1]
            # 只有尾部年份/紧邻发布字段的年份才作为结构年份剥离。
            if not stem[chosen.end():].strip(" ._-()[]{}"):
                prefix = stem[:chosen.start()].strip(" ._-()[]{}")
                if prefix:
                    stem = prefix
                    observed_year = year or int(chosen.group())
        if usable_title(stem) or (observed_year and re.fullmatch(r"\d{3,4}", stem)):
            titles.append(stem)
    titles.extend(attrs.get("titles_zh") or [])
    titles.extend(attrs.get("titles_en") or [])
    titles.extend(attrs.get("title_candidates") or [])
    clues = []
    seen = set()
    for title in titles:
        title = re.sub(r"\s+", " ", title.replace(".", " ").replace("_", " ")).strip(" ._-()[]{}【】")
        key = normalize(title)
        numeric_movie = kind == "movie" and observed_year and re.fullmatch(r"\d{3,4}", title)
        if (usable_title(title) or numeric_movie) and key not in seen:
            seen.add(key)
            clues.append(Clue(title[:100], observed_year, kind, text[:400], origin))
    return clues[:4]


def collect_evidence(share_title, paths, body):
    # 115 的标题经常由「某剧等N个文件」拼成，完全排除。真实内容里的编号标签
    # 仅是消除同名歧义的证据；必须先独立解析作品，不能拿它强套整包身份。
    paths = [str(p).replace("\\", "/") for p in paths]
    pinned = []
    for text in paths:
        for match in _PIN.finditer(text or ""):
            value = int(match.group(1))
            if value not in pinned:
                pinned.append(value)
    # 显式季集/季目录比模型对单独中文片名的 movie 猜测可靠。
    has_episodes = any(naming.episode_from_path(p)[1] is not None for p in paths)
    requested_kind = getattr(body, "kind", None)
    if requested_kind not in (None, "", "tv", "movie"):
        raise ValueError("类型只能是 movie 或 tv")
    kind = requested_kind or ("tv" if has_episodes else None)
    if not kind:
        texts = list(paths)
        declared_tv = any(re.search(r"全\s*\d+\s*集|第\s*[0-9一二三四五六七八九十]+\s*季|[\[【](?:韩剧|韓劇|日剧|日劇|美剧|美劇|剧集|劇集)[\]】]", text) for text in texts)
        votes = [parsed(clean_source(PurePosixPath(p).name)).get("media_type") for p in paths]
        kind = "tv" if declared_tv or votes.count("tv") > votes.count("movie") else "movie"
    year = getattr(body, "year", None)
    explicit_title = (getattr(body, "title", None) or "").strip()
    share = source_clues(explicit_title, kind, "指定片名", year=year, explicit=bool(explicit_title)) if explicit_title else []
    groups = []
    for path in paths:
        parts = PurePosixPath(path).parts
        sources = []
        # 同一分享可能既有电影又有剧集：按每个文件自身结构选用识别类型。
        item_kind = requested_kind or ("tv" if naming.episode_from_path(path)[1] is not None else "movie")
        # 相近作品目录与视频文件均保留，独立匹配后交叉核对。
        for directory in reversed(parts[:-1]):
            if naming.season_from_dir(directory) is None and usable_title(clean_source(directory)):
                sources.append(source_clues(directory, item_kind, "作品目录", year=year))
        sources.append(source_clues(parts[-1] if parts else path, item_kind, "视频文件", year=year))
        sources = [s for s in sources if s]
        groups.append((path, sources))
    return {"kind": kind, "pins": pinned, "share": share, "groups": groups,
            "explicit_title": bool(explicit_title), "has_episodes": has_episodes}


def merge_candidates(rows):
    unique = {}
    for row in rows:
        tmdb_id = row.get("tmdb_id")
        kind = row.get("kind")
        if tmdb_id and kind in ("tv", "movie"):
            unique.setdefault((kind, int(tmdb_id)), dict(row))
    return list(unique.values())


def candidate_of(result):
    return {k: result.get(k) for k in ("tmdb_id", "kind", "title", "year")}


async def recognize(ops, evidence, body):
    """宿主确认全部有效证据，冲突/空候选绝不自动执行；无写媒体操作。"""
    trace = []
    candidates = []
    cache = {}
    ready = {}
    selected = getattr(body, "tmdb_id", None)
    # 仅用户显式确认的编号可用于消歧；分享里的编号仍只是待核验证据。
    confirmed = int(selected) if selected else None
    kind = evidence["kind"]
    budget_exceeded = False
    authoritative = None

    prefetched = {}
    calls = 0

    async def resolve_one(clue, select=None):
        payload = {"kind": clue.kind, "title": clue.title, "hint": clue.title}
        if clue.year:
            payload["year"] = clue.year
        if select:
            payload.update(selected_tmdb_id=int(select), selected_kind=clue.kind)
        # 原始目录/发布名作副标题，留给本体抽取中英文备选词，不先截坏。
        payload["subtitle"] = clue.source
        return await ops.call("dl.resolve-target", payload)

    async def query(clue, select=None):
        nonlocal budget_exceeded, calls
        key = (clue.key, select)
        if key in cache:
            return cache[key]
        pending = (clue.key, clue.source, select)
        if pending in prefetched:
            result = prefetched.pop(pending)
        else:
            if calls >= MAX_RESOLVE_CALLS:
                budget_exceeded = True
                return None
            calls += 1
            try:
                result = await resolve_one(clue, select)
            except OpsError as exc:
                if select and exc.status == 400:
                    result = {"status": "not_found", "candidates": []}
                else:
                    raise
        result = result or {"status": "not_found"}
        cache[key] = result
        trace.append({"origin": clue.origin, "title": clue.title, "year": clue.year,
                      "kind": clue.kind, "status": result.get("status"),
                      "tmdb_id": result.get("tmdb_id")})
        candidates.extend(result.get("candidates") or [])
        if result.get("status") == "ready":
            if result.get("ok") is False or not result.get("library_id"):
                raise RuntimeError("MovieClaw 已识别作品，但未通过目标媒体库检查，未执行转存")
            ready[(result["kind"], int(result["tmdb_id"]))] = result
        return result

    async def source(variants):
        for clue in variants:
            result = await query(clue, selected if selected else None)
            if result and result.get("status") == "ready":
                return result
            if confirmed and result and result.get("status") == "ambiguous":
                # 先独立识别文件；仅当确认作品确实在此线索的候选中，
                # 才请宿主以用户确认消歧。独立识别到其他作品仍会阻止混合集合。
                matches = any(c.get("kind") == clue.kind and c.get("tmdb_id") == confirmed
                              for c in result.get("candidates", []))
                if matches:
                    checked = await query(clue, confirmed)
                    if checked and checked.get("status") == "ready":
                        return checked
            if result and not clue.year and not selected:
                # 无年份时宿主先返回候选；各年份仅作检验假设，不把首个候选当答案。
                # 所有同类型年份分别回交宿主验证；出现多个身份就保留歧义。
                years = list(dict.fromkeys(c.get("year") for c in result.get("candidates", [])
                                           if c.get("kind") == clue.kind and c.get("year")))
                hits = {}
                unresolved_year = False
                for hypothesis in years:
                    checked = await query(Clue(clue.title, int(hypothesis), clue.kind,
                                              clue.source, clue.origin + "（无年份候选复核）"))
                    if checked and checked.get("status") == "ready":
                        hits[(checked["kind"], int(checked["tmdb_id"]))] = checked
                    elif checked and checked.get("status") == "ambiguous":
                        unresolved_year = True
                if len(hits) == 1 and not unresolved_year:
                    return next(iter(hits.values()))
                if len(hits) > 1 or unresolved_year:
                    # 真正的同名歧义不能再改用截短的模型别名来规避。
                    return None
        return None

    # 只有用户明确选择的编号可以锚定身份；真实目录里的 tmdb 标签仅作内容证据，
    # 不允许一部作品的标签覆盖同批其它作品。
    pin = int(selected) if selected else None
    if pin:
        # 编号是原始证据/用户确认；先向宿主取正式资料再进入同一条路由预检。
        details = await ops.call("discover.get-title-details", {"title_ref": f"tmdb:{kind}:{int(pin)}"})
        official = (details or {}).get("title") or {}
        if not official.get("title"):
            return {"status": "not_found", "kind": kind, "candidates": [], "recognition": trace,
                    "message": "指定编号没有查到作品资料；请确认片名和电影/剧集类型"}
        clue = Clue(official["title"], official.get("release_year"), kind, official["title"], "编号资料核验")
        authoritative = await query(clue, int(pin))
        if not authoritative or authoritative.get("status") != "ready":
            return {"status": "ambiguous", "kind": kind, "candidates": merge_candidates(candidates),
                    "recognition": trace, "message": "编号未通过 MovieClaw 的作品与分库校验，未执行转存"}
        # 之后每个文件仍独立检查，不把一个编号强套给整个合集。
        selected = None

    # 分享标题不检索、不作为识别依据，也不阻止多作品按内容拆分。
    # 用户明确输入的片名是独立输入，仍须通过宿主的作品与分库核验。
    share_result = await source(evidence["share"]) if evidence["explicit_title"] else None
    effective_share = authoritative or share_result
    failures = []
    group_cache = {}
    path_matches = {}
    path_conflicts = {}
    excluded_hits = set()

    def unique_hits(rows):
        unique = {}
        for hit in rows:
            if hit:
                unique[(hit["kind"], int(hit["tmdb_id"]))] = hit
        return list(unique.values())

    async def match_path(sources):
        """目录是作品归属的主证据；明确目录内的文件名只用于季集、体积和命名。

        中文目录中的英文别名常与其它作品同名，不应再次把文件名单独搜索成
        另一部作品。没有可用作品目录时，才直接根据文件名识别并分组。
        """
        directory_hits = []
        if sources:
            for variants in sources[:-1]:
                hit = await source(variants)
                if hit:
                    directory_hits.append(hit)
        directories = unique_hits(directory_hits)
        if len(directories) > 1:
            return None, directories, directories
        if len(directories) == 1:
            return directories[0], directories, []
        file_hit = await source(sources[-1]) if sources else None
        files = unique_hits([file_hit] if file_hit else [])
        if len(files) == 1:
            return files[0], files, []
        return None, [], []

    # 多作品整包只预取本来就会读取的第一条目录线索；之后仍逐路径裁决。
    if not pin:
        first = {}
        for _, sources in evidence['groups']:
            if sources and sources[0]:
                clue=sources[0][0]
                first.setdefault(clue.key,clue)
        if 1 < len(first) <= MAX_RESOLVE_CALLS:
            unique=list(first.values())
            for offset in range(0,len(unique),PARALLEL):
                group=unique[offset:offset+PARALLEL]
                results=await asyncio.gather(*(resolve_one(c) for c in group),return_exceptions=True)
                calls+=len(group)
                for clue,result in zip(group,results):
                    if isinstance(result,BaseException):
                        raise result
                    prefetched[clue.key,clue.source,None]=result

    for path, sources in evidence["groups"]:
        if budget_exceeded:
            break
        signature = tuple(tuple(c.key for c in variants) for variants in sources)
        if signature in group_cache:
            chosen, hits, conflicts = group_cache[signature]
        else:
            chosen, hits, conflicts = await match_path(sources)
            group_cache[signature] = (chosen, hits, conflicts)
        for hit in hits:
            ready[(hit["kind"], int(hit["tmdb_id"]))] = hit
        if conflicts:
            path_conflicts[path] = conflicts
        elif chosen is not None:
            path_matches[path] = chosen
        elif effective_share and evidence["explicit_title"] and not candidates:
            # 仅限用户另行补充的片名，115 页面标题永远不会走到这里。
            path_matches[path] = effective_share
        elif authoritative and not candidates:
            # 人工确认过的作品允许文件保持真实归属；页面标题仍完全不参与。
            path_matches[path] = authoritative
        else:
            failures.append(path)

    used_keys = {(hit["kind"], int(hit["tmdb_id"])) for hit in path_matches.values()}
    ready = {key: hit for key, hit in ready.items() if key not in excluded_hits or key in used_keys}
    if path_conflicts:
        names = "、".join(sorted(path_conflicts)[:4])
        candidates.extend(candidate_of(hit) for hit in ready.values())
        return {"status": "ambiguous", "kind": kind, "candidates": merge_candidates(candidates),
                "recognition": trace,
                "message": f"文件「{names}」同时匹配到不同作品，无法安全拆分；请分别提供作品目录链接"}
    if budget_exceeded:
        return {"status": "ambiguous", "kind": kind, "candidates": merge_candidates(candidates),
                "recognition": trace, "message": "独立识别线索过多，未完成全部文件的身份核对；请按作品拆分链接"}
    if (failures and path_matches and not authoritative
            and not evidence["explicit_title"] and not path_conflicts):
        # 大合集里一、两个无法确认的独立作品目录，不应拖住其余已确认作品。
        # 只按真实的顶层作品目录隔离待处理组；散文件或目录交错时仍整批停下。
        recognized_roots = {path.split("/", 1)[0] for path in path_matches if "/" in path}
        unresolved = {}
        for path in failures:
            if "/" not in path:
                unresolved = {}
                break
            root = path.split("/", 1)[0]
            if root in recognized_roots:
                unresolved = {}
                break
            unresolved.setdefault(root, []).append(path)
        if unresolved and len(path_matches) + len(failures) == len(evidence["groups"]):
            order = {path: index for index, (path, _) in enumerate(evidence["groups"])}
            works = []
            for key, hit in ready.items():
                paths = sorted((path for path, match in path_matches.items()
                                if (match["kind"], int(match["tmdb_id"])) == key),
                               key=lambda value: order.get(value, len(order)))
                if paths:
                    works.append({**candidate_of(hit), "paths": paths})
            works.sort(key=lambda work: order.get(work["paths"][0], len(order)))
            pending = [{"directory": root, "paths": sorted(paths, key=lambda value: order[value])}
                       for root, paths in sorted(unresolved.items(), key=lambda pair: order[pair[1][0]])]
            return {"status": "mixed", "kind": kind, "works": works, "pending_works": pending,
                    "recognition": trace,
                    "message": f"已确认 {len(works)} 部作品，将分别整理；另有 {len(pending)} 个作品目录待确认，文件继续留在暂存"}
    if len(ready) > 1:
        path_keys = {(hit["kind"], int(hit["tmdb_id"])) for hit in path_matches.values()}
        share_only = any(key not in path_keys for key in ready)
        can_split = (not authoritative and not evidence["explicit_title"] and not share_only
                     and not failures and len(path_keys) == len(ready))
        if can_split:
            order = {path: index for index, (path, _) in enumerate(evidence["groups"])}
            works = []
            for key, hit in ready.items():
                paths = [path for path, match in path_matches.items()
                         if (match["kind"], int(match["tmdb_id"])) == key]
                if not paths:
                    continue
                paths.sort(key=lambda value: order.get(value, len(order)))
                works.append({**candidate_of(hit), "paths": paths})
            works.sort(key=lambda work: order.get(work["paths"][0], len(order)))
            return {"status": "mixed", "kind": kind, "works": works, "recognition": trace,
                    "message": "识别出不同作品，将分别转存：" + "、".join(
                        f"《{work['title']}》{('（' + str(work['year']) + '）') if work.get('year') else ''}（{len(work['paths'])} 个文件）"
                        for work in works)}
        # 检查过的未命中查询不应把正常拆分误判为「额外作品」。
        candidates = [candidate_of(hit) for hit in ready.values()]
        return {"status": "ambiguous", "kind": kind, "candidates": merge_candidates(candidates),
                "recognition": trace, "message": "目录或文件识别出了不同作品，暂存已保留，待确认各作品的归属"}
    if failures:
        # 已有明确归属时，不把其它文件的无关候选误算成冲突；
        # 一个作品都没有时，保留宿主返回的真实候选供页面消歧。
        if ready:
            return {"status": "ambiguous", "kind": kind,
                    "candidates": [candidate_of(hit) for hit in ready.values()], "recognition": trace,
                    "message": f"还有 {len(failures)} 个文件不能确定作品，未整理；请为这些内容补充片名和年份，或按作品目录分别提交，不需要 TMDB 编号"}
        return {"status": "ambiguous" if candidates else "not_found", "kind": kind,
                "candidates": merge_candidates(candidates), "recognition": trace,
                "message": f"还有 {len(failures)} 个文件不能确定作品，未转存；请补充片名和年份"
                           + ("，或从候选确认" if candidates else "") + "，不需要 TMDB 编号"}
    if ready:
        result = dict(next(iter(ready.values())))
        result["recognition"] = trace
        return result
    return {"status": "ambiguous" if candidates else "not_found", "kind": kind,
            "candidates": merge_candidates(candidates), "recognition": trace,
            "message": "找到候选但不能可靠确定作品，请确认片名和年份后重试" if candidates else
                       "已检查作品目录和视频文件，仍未找到可确认的作品；请为无法识别的内容补充片名和年份，或按作品目录分别提交，不需要 TMDB 编号"}
