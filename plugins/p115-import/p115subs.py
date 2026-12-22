"""外挂字幕：在整包范围确定唯一归属，再按作品过滤。无把握时不搬。"""
from collections import defaultdict
import posixpath as pp
import re
import unicodedata

from movieclaw_sdk.jobs import JobBlocked
import p115naming as naming

EXTS = ('.srt', '.ass', '.ssa', '.vtt', '.sub', '.idx', '.sup')
DIR = re.compile(r'(?:subs?|subtitles?|字幕(?:文件|包)?|外挂字幕|外掛字幕|字幕檔)', re.I)
LANG = re.compile(r'(?:zh(?:[-_](?:cn|tw|hans|hant))?|chs|cht|chi|zho|简体中文|繁体中文|简体|繁体|简中|繁中|中文|中英(?:双语)?|双语|中字|英文|en|eng|english|日文|ja|jp|jpn|ko|kor|fr|fra|fre|de|deu|es|spa|ru|rus|it|ita|pt|por|th|tha|ar|ara|yue|粤语|forced|default|sdh|cc|hi)', re.I)
EP = re.compile(r'(?<![a-z0-9])(?:s(\d{1,3})[ ._-]*e(\d{1,4})|ep?(\d{1,4}))(?!\d)|第\s*(\d+)\s*集', re.I)


def norm(s):
    return unicodedata.normalize('NFKC', s).casefold()


def label(s):
    return {'简体中文':'chs', '繁体中文':'cht', '中文':'zh', '英文':'en', '日文':'ja',
            '中英双语':'中英'}.get(s, s.replace('_', '-'))


def scope(path):
    """仅折叠明确的字幕目录与语言层，绝不把不同作品目录折叠成同一个。"""
    dirs = pp.dirname(path).split('/') if '/' in path else []
    tags = []
    plain = []
    in_subs = False
    for i, part in enumerate(dirs):
        if DIR.fullmatch(part):
            in_subs = True
            continue
        if LANG.fullmatch(part) and (in_subs or (i > 0 and i == len(dirs)-1 and part.casefold() != "it")):
            tags.append(label(part))
        else:
            plain.append(norm(part))
    return tuple(plain), tags


def episode(stem):
    match = EP.search(stem)
    if match:
        if EP.search(stem, match.end()):
            return None
        return (int(match[1]) if match[1] else None, int(match[2] or match[3] or match[4]),
                norm(stem[:match.start()]).strip(' ._-[]'), stem[match.end():])
    numbered = re.fullmatch(r'(\d{1,3})([ ._-].*)?', stem)
    if numbered:
        return None, int(numbered[1]), '', numbered[2] or ''
    return None


def find(tree):
    """返回 video_path → {subtitle_path: 新视频名后的完整后缀} 和待确认路径。"""
    groups = defaultdict(list)
    seasons = defaultdict(list)
    subs = []
    for e in tree:
        if e.is_dir:
            continue
        path = e.rel_path or e.name
        if e.name.lower().endswith(EXTS):
            subs.append(path)
        elif naming.is_video(e.name) and not naming.is_sample(e.name):
            # 与字幕目录折叠后的作品/季范围匹配，视频目录本身不折叠。
            group = tuple(norm(d) for d in pp.dirname(path).split('/') if d)
            stem = pp.splitext(e.name)[0]
            unit = episode(stem)
            season = naming.season_from_dir(pp.basename(pp.dirname(path))) if group else None
            if unit and unit[0] is None and season is not None:
                unit = (season, *unit[1:])
            groups[group].append((path, stem, unit))
            if season is not None:
                seasons[group[:-1]].append((path, stem, unit))
    result = defaultdict(dict)
    pending = []
    used = defaultdict(set)
    for sub in sorted(subs):
        stem, ext = pp.splitext(pp.basename(sub))
        group, tags = scope(sub)
        candidates = groups.get(group, []) + seasons.get(group, [])
        scoped_season = naming.season_from_dir(group[-1]) if group else None
        if scoped_season is not None and not candidates:
            candidates = [row for row in groups.get(group[:-1], []) + seasons.get(group[:-1], [])
                          if row[2] and row[2][0] == scoped_season]
        # 常见「片名/Subs/影片原名/English.srt」及「Subs/S01E01/chs.ass」。
        if not candidates and group and LANG.fullmatch(stem) and any(DIR.fullmatch(d) for d in pp.dirname(sub).split('/')):
            candidates = groups.get(group[:-1], [])
            tags.append(label(stem))
            stem = group[-1]
        unit = episode(stem)
        hits = []
        for video, base, vunit in candidates:
            if unit and vunit and unit[0] is not None and vunit[0] is not None and unit[0] != vunit[0]:
                continue
            tail = stem[len(base):]
            if base and norm(stem[:len(base)]) == norm(base) and (not tail or tail.startswith('.')):
                # 短前缀不能抢走另一部有更长同名主干的字幕。
                if tail and episode(tail.lstrip('.')):
                    continue
                hits.append(((3, len(base)), video, tail))
            elif base and norm(stem[:len(base)]) == norm(base) and tail and tail[0] in ' -_[' and LANG.fullmatch(tail.strip(' -_[]')):
                hits.append(((2, len(base)), video, label(tail.strip(' -_[]'))))
            elif unit and vunit and unit[1] == vunit[1] and (unit[0] is None or unit[0] == vunit[0]):
                if unit[2] and unit[2] != vunit[2]:
                    continue
                hits.append(((1, 0), video, unit[3]))
            elif LANG.fullmatch(stem):
                hits.append(((0, 0), video, label(stem)))
        if not hits:
            pending.append(sub)
            continue
        best = max(score for score, _, _ in hits)
        winners = [(video, tail) for score, video, tail in hits if score == best]
        if len(winners) != 1:
            pending.append(sub)
            continue
        video, tail = winners[0]
        extras = tail.lstrip('.') if tail.startswith('.') else tail.strip(' ._-[]')
        tokens = [extras] if extras else []
        for tag in tags:
            if norm(tag) not in norm(extras).split('.'):
                tokens.append(tag)
        suffix = ''.join('.' + t for t in tokens)
        # 同一视频的不同字幕版本各留一份，重名时仅对本批加序号。
        candidate = suffix + ext
        serial = 1
        while norm(candidate) in used[video]:
            serial += 1
            candidate = suffix + '.alt' + str(serial) + ext
        used[video].add(norm(candidate))
        result[video][sub] = candidate
    return dict(result), pending


def restore_rows(cp, old, canonical, entries):
    """洗版还原视频主干时字幕一同改名；同名冲突则整组保留临时名。"""
    rows = []
    old_stem = pp.splitext(old)[0]
    new_stem = pp.splitext(canonical)[0]
    for sub in (cp.get('subtitles') or {}).values():
        if not sub.get('moved'):
            continue
        previous = sub.get('target_name') or ''
        if not previous.startswith(old_stem + '.'):
            raise JobBlocked('字幕与视频临时名不符，停止还原规范名')
        target = new_stem + previous[len(old_stem):]
        fid = sub['remote_id']
        current = next((e for e in entries if e.remote_id == fid), None)
        if (not current or current.is_dir or current.name not in (previous, target)
                or current.size != sub['actual_size'] or (sub.get('sha1') and current.sha1 and current.sha1.upper() != sub['sha1'].upper())):
            raise JobBlocked('洗版字幕身份或内容已变更，未继续还原规范名')
        if any(norm(e.name) == norm(target) and e.remote_id != fid for e in entries):
            return None
        rows.append(({'remote_id':fid, 'source_id':str(cp['target_id']), 'from_name':previous,
                      'name':target, 'size':current.size, 'sha1':sub.get('sha1') or ''}, sub))
    return rows
