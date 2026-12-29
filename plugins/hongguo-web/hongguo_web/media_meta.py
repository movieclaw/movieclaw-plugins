"""红果短剧媒体库元数据、海报下载与 Kodi/MovieClaw NFO 生成模块。

目录与命名约定对齐 MovieClaw 电视剧扫描规范（naming.py / artwork.py / nfo.py）：
    <downloads_root>/
      <剧名> (<年份>)/                  # 无年份时为 <剧名>/
        tvshow.nfo                      # Kodi/MovieClaw <tvshow> NFO
        poster.jpg                      # 剧集海报（按真实图片魔数确定扩展名）
        season01-poster.jpg             # 季海报
        Season 01/
          <剧名> - S01E01.mp4           # 电视剧标准集名
          <剧名> - S01E01.nfo           # 分集 <episodedetails> NFO
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

# 非法文件名字符（Windows/macOS/Linux 通用安全化）
_ILLEGAL_NAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')
_MULTI_SPACE_RE = re.compile(r"\s+")
_NON_WORD_RE = re.compile(r"[^\w]+", re.UNICODE)
_DIR_YEAR_SUFFIX_RE = re.compile(r"^(?P<name>.+?)\s*\((?P<year>(?:19|20)\d{2})\)\s*$")
_TMDB_PIN_YEAR_TOLERANCE = 2

# 季号识别（对齐 hongguo-web/server/src/util/season.js）
_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_SEASON_PATTERNS = (
    re.compile(r"[\s·:：\-]*第\s*(\d{1,2})\s*[季部]\s*$"),
    re.compile(r"[\s·:：\-]*第\s*([一二两三四五六七八九十]{1,3})\s*[季部]\s*$"),
    re.compile(r"[\s·:：\-]*(?:Season|S)\s*(\d{1,2})\s*$", re.IGNORECASE),
    re.compile(r"\s*[（(]\s*(\d{1,2})\s*[)）]\s*$"),
)
_TITLE_YEAR_RE = re.compile(r"[（(]\s*((?:19|20)\d{2})\s*[)）]")


def _parse_cn_number(raw: str) -> int | None:
    if raw.isdigit():
        return int(raw)
    if raw == "十":
        return 10
    if "十" in raw:
        left, _, right = raw.partition("十")
        tens = _CN_DIGITS.get(left, 1) if left else 1
        ones = _CN_DIGITS.get(right, 0) if right else 0
        return tens * 10 + ones
    return _CN_DIGITS.get(raw)


def parse_show_and_season(raw_title: str) -> tuple[str, int]:
    """从剧名提取基础剧名与季号（例如「万妖图录传第一季」→ („万妖图录传“, 1)）。"""
    title = (raw_title or "").strip()
    if not title:
        return "未命名短剧", 1
    for pattern in _SEASON_PATTERNS:
        m = pattern.search(title)
        if not m:
            continue
        season = _parse_cn_number(m.group(1))
        if season is None or season < 1 or season > 99:
            continue
        base = title[: m.start()].strip(" ·:：-_")
        if base:
            return base, season
    return title, 1


def infer_season_with_base(raw_title: str, base_title: str, fallback: int = 1) -> int:
    """结合已知基础剧名推断季号（兼容「剧名10」这类无「第/季」后缀的续季命名）。"""
    _, parsed = parse_show_and_season(raw_title)
    if parsed > 1:
        return parsed
    raw = (raw_title or "").strip()
    base = (base_title or "").strip()
    if raw and base and raw.startswith(base):
        suffix = raw[len(base) :].strip(" ·:：-_")
        if suffix.isdigit():
            num = int(suffix)
            if 1 <= num <= 99:
                return num
    return fallback if 1 <= fallback <= 99 else 1


def sanitize_filename(name: str, *, fallback: str = "未命名") -> str:
    cleaned = _ILLEGAL_NAME_RE.sub(" ", str(name or ""))
    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned).strip(" .")
    if len(cleaned) > 60:
        cleaned = cleaned[:60].strip(" .")
    return cleaned or fallback


def normalize_match_title(text: str) -> str:
    """对齐 MovieClaw resolve.normalize_title：去标点空白与下划线后 casefold。"""
    return _NON_WORD_RE.sub("", str(text or "")).replace("_", "").casefold()


def split_show_dir_name(dir_name: str) -> tuple[str, int | None, int | None]:
    """解析剧集目录名 → (基础剧名, 目录名自带季号或 None, 年份或 None)。

    例：
    - ``魔神人生 弃子问天 (2026)`` → ``("魔神人生 弃子问天", None, 2026)``
    - ``万妖图录传第二季 (2026)`` → ``("万妖图录传", 2, 2026)``
    """
    raw = (dir_name or "").strip()
    year: int | None = None
    m_year = _DIR_YEAR_SUFFIX_RE.match(raw)
    if m_year:
        raw = m_year.group("name").strip()
        year = int(m_year.group("year"))
    # 检测目录名是否自带显式季后缀
    for pattern in _SEASON_PATTERNS:
        m = pattern.search(raw)
        if not m:
            continue
        season = _parse_cn_number(m.group(1))
        if season is not None and 1 <= season <= 99:
            base = raw[: m.start()].strip(" ·:：-_")
            if base:
                return base, season, year
    return raw, None, year


def pick_tmdb_tv_id(
    show_title: str, year: int | None, titles: list[dict[str, Any]]
) -> int | None:
    """从 MovieClaw search.titles 返回的 TMDB 候选中保守筛选精确匹配的 TV tmdb_id。

    规则对齐 MovieClaw 扫描器（resolve.py / scan.py）：
    1) 仅接受 TMDB 剧集（media_type == "tv" 或 title_ref 以 "tmdb:tv:" 开头）；
    2) 标题或原名经标点归一后必须与 show_title 精确相等；
    3) 双方均有年份时偏差须在 MovieClaw _PINNED_YEAR_TOLERANCE（±2 年）内，避免错挂同名老剧；
    4) 仅在唯一收敛（或多候选中仅一条精确同年）时返回 tmdb_id，宁缺毋滥。
    """
    target = normalize_match_title(show_title)
    if not target or not isinstance(titles, list):
        return None

    matched: list[tuple[int, int | None]] = []
    seen_ids: set[int] = set()
    for row in titles:
        if not isinstance(row, dict):
            continue
        provider = str(row.get("provider") or "").lower()
        title_ref = str(row.get("title_ref") or "").lower()
        media_type = str(row.get("media_type") or row.get("kind") or "").lower()
        if provider and provider != "tmdb":
            continue
        if media_type != "tv" and not title_ref.startswith("tmdb:tv:"):
            continue

        raw_id = row.get("external_id") or row.get("tmdb_id")
        if not raw_id and title_ref.startswith("tmdb:tv:"):
            raw_id = title_ref.split(":")[-1]
        try:
            tmdb_id = int(str(raw_id or "").strip())
        except ValueError:
            continue
        if tmdb_id <= 0 or tmdb_id in seen_ids:
            continue

        names = {
            normalize_match_title(str(row.get("title") or "")),
            normalize_match_title(str(row.get("original_title") or "")),
        } - {""}
        if target not in names:
            continue

        cand_year: int | None = None
        raw_year = row.get("release_year") if row.get("release_year") is not None else row.get("year")
        if raw_year is not None:
            try:
                cand_year = int(raw_year)
            except (ValueError, TypeError):
                cand_year = None
        if year is not None and cand_year is not None and abs(cand_year - year) > _TMDB_PIN_YEAR_TOLERANCE:
            continue

        seen_ids.add(tmdb_id)
        matched.append((tmdb_id, cand_year))

    if len(matched) == 1:
        return matched[0][0]
    if len(matched) > 1 and year is not None:
        exact_year = [tid for tid, cy in matched if cy == year]
        if len(exact_year) == 1:
            return exact_year[0]
    return None


def read_tvshow_nfo_tmdb_id(nfo_xml: str) -> int | None:
    """从 tvshow.nfo 读取已声明的 TMDB ID（对齐 MovieClaw nfo._read_tmdb_id）。"""
    return read_tvshow_nfo_info(nfo_xml)["tmdb_id"]


def read_tvshow_nfo_info(nfo_xml: str) -> dict[str, Any]:
    """从 tvshow.nfo 提取标题、红果 series_id、TMDB ID 与年份（解析失败返回空结构）。"""
    empty: dict[str, Any] = {
        "titles": [],
        "hongguo_ids": [],
        "tmdb_id": None,
        "year": None,
    }
    try:
        root = ET.fromstring(nfo_xml.lstrip("\ufeff").strip())
    except ET.ParseError:
        return empty

    titles: list[str] = []
    for tag in ("title", "showtitle", "originaltitle"):
        val = (root.findtext(tag) or "").strip()
        if val and val not in titles:
            titles.append(val)

    tmdb_id: int | None = None
    hongguo_ids: list[str] = []
    for node in root.findall("uniqueid"):
        uid_type = (node.get("type") or "").strip().lower()
        raw = (node.text or "").strip()
        if not raw:
            continue
        if uid_type == "tmdb" and tmdb_id is None and raw.isdigit() and int(raw) > 0:
            tmdb_id = int(raw)
        elif uid_type == "hongguo" and raw not in hongguo_ids:
            hongguo_ids.append(raw)

    if tmdb_id is None:
        raw_tmdb = (root.findtext("tmdbid") or "").strip()
        if raw_tmdb.isdigit() and int(raw_tmdb) > 0:
            tmdb_id = int(raw_tmdb)

    year: int | None = None
    raw_year = (root.findtext("year") or "").strip()
    if raw_year.isdigit():
        y = int(raw_year)
        if 1900 <= y <= 2100:
            year = y

    return {
        "titles": titles,
        "hongguo_ids": hongguo_ids,
        "tmdb_id": tmdb_id,
        "year": year,
    }


def inject_tmdb_id_into_tvshow_nfo(nfo_xml: str, tmdb_id: int) -> tuple[str, bool]:
    """在既有 tvshow.nfo 中无损补入 <tmdbid> 与 <uniqueid type="tmdb" default="true">。

    保留原有剧情、分类、海报引用与 hongguo uniqueid；若已存在同值 TMDB 声明则返回 (原串, False)。
    """
    existing = read_tvshow_nfo_tmdb_id(nfo_xml)
    if existing == tmdb_id:
        return nfo_xml, False
    if existing is not None and existing != tmdb_id:
        # 已有不同 TMDB 声明（例如人工认领），不强行覆写
        return nfo_xml, False

    try:
        root = ET.fromstring(nfo_xml.lstrip("\ufeff").strip())
    except ET.ParseError:
        return nfo_xml, False
    if root.tag.lower() != "tvshow":
        return nfo_xml, False

    # 将原有 hongguo default="true" 降级为普通 uniqueid，让 tmdb 成为默认身份键
    for node in root.findall("uniqueid"):
        if node.get("default") == "true" and (node.get("type") or "").lower() != "tmdb":
            node.attrib.pop("default", None)

    tmdb_el = ET.Element("tmdbid")
    tmdb_el.text = str(tmdb_id)
    uid_el = ET.Element("uniqueid", {"type": "tmdb", "default": "true"})
    uid_el.text = str(tmdb_id)

    # 插到最后一个非 uniqueid 元素之后（风格整洁）
    insert_at = len(list(root))
    for idx, child in enumerate(list(root)):
        if child.tag == "uniqueid":
            insert_at = idx
            break
    root.insert(insert_at, tmdb_el)
    root.insert(insert_at + 1, uid_el)
    ET.indent(root, space="  ")
    body = ET.tostring(root, encoding="unicode")
    return f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n{body}\n', True


def update_episode_nfo_season(
    nfo_xml: str, *, show_title: str, season: int
) -> tuple[str, bool]:
    """迁移旧版分季目录时同步更新分集 .nfo 的 <season>/<localtitle>/<showtitle>。"""
    try:
        root = ET.fromstring(nfo_xml.lstrip("\ufeff").strip())
    except ET.ParseError:
        return nfo_xml, False
    if root.tag.lower() != "episodedetails":
        return nfo_xml, False

    changed = False
    for tag, value in (
        ("localtitle", show_title),
        ("showtitle", show_title),
        ("season", str(season)),
    ):
        el = root.find(tag)
        if el is None:
            el = ET.SubElement(root, tag)
            el.text = value
            changed = True
        elif (el.text or "").strip() != value:
            el.text = value
            changed = True

    # 移除可能残留的旧版带集号 <title>（防止本地/临时识别污染剧名）
    title_el = root.find("title")
    if title_el is not None and re.search(r"第\s*\d+\s*集", title_el.text or ""):
        root.remove(title_el)
        changed = True

    if not changed:
        return nfo_xml, False
    ET.indent(root, space="  ")
    body = ET.tostring(root, encoding="unicode")
    return f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n{body}\n', True


def detect_image_ext(data: bytes) -> str | None:
    """按文件头魔数识别真实图片格式，拒绝 HTML 错误页或空数据。"""
    if not data or len(data) < 64:
        return None
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    return None


def _extract_year_and_date(meta: dict[str, Any], raw_title: str) -> tuple[int | None, str | None]:
    # 1) 显式日期字段
    for key in ("premiered", "aired", "release_date"):
        val = str(meta.get(key) or "").strip()
        if re.match(r"^\d{4}-\d{2}-\d{2}", val):
            return int(val[:4]), val[:10]

    # 2) 上游 create_time（Unix 秒或毫秒时间戳）
    ct = meta.get("create_time") or meta.get("publish_time")
    if ct is not None:
        try:
            ts = int(ct)
            if ts > 10_000_000_000:
                ts //= 1000
            if 946684800 <= ts <= 2147483647:  # 2000 ~ 2038
                dt = datetime.fromtimestamp(ts, tz=UTC)
                return dt.year, dt.strftime("%Y-%m-%d")
        except (ValueError, TypeError, OverflowError, OSError):
            pass

    # 3) 显式 year 字段
    raw_year = meta.get("year")
    if raw_year is not None:
        try:
            y = int(raw_year)
            if 1900 <= y <= 2100:
                return y, None
        except (ValueError, TypeError):
            pass

    # 4) 剧名里的括号年份（如「某剧 (2025)」）
    m = _TITLE_YEAR_RE.search(raw_title or "")
    if m:
        return int(m.group(1)), None

    return None, None


def _normalize_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        items = re.split(r"[,，/、|]+", value)
    elif isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, dict):
            text = str(item.get("name") or item.get("title") or "").strip()
        else:
            text = str(item or "").strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


def _normalize_actors(raw: Any) -> list[dict[str, str]]:
    if not raw:
        return []
    items = raw if isinstance(raw, list) else [raw]
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for entry in items:
        if isinstance(entry, str):
            name = entry.strip()
            role = ""
            thumb = ""
        elif isinstance(entry, dict):
            name = str(entry.get("name") or entry.get("actor_name") or "").strip()
            role = str(entry.get("role") or entry.get("character") or "").strip()
            thumb = str(entry.get("thumb") or entry.get("avatar") or entry.get("avatar_url") or "").strip()
        else:
            continue
        if not name or name in seen:
            continue
        seen.add(name)
        actor: dict[str, str] = {"name": name}
        if role:
            actor["role"] = role
        if thumb.lower().startswith(("http://", "https://")):
            actor["thumb"] = thumb
        out.append(actor)
    return out


@dataclass
class EpisodeMeta:
    index: int
    vid: str = ""
    title: str = ""
    duration_seconds: int = 0
    cover_url: str = ""
    aired: str | None = None


@dataclass
class SeriesMetadata:
    series_id: str
    raw_title: str
    show_title: str
    season: int = 1
    year: int | None = None
    premiered: str | None = None
    plot: str = ""
    genres: list[str] = field(default_factory=list)
    studios: list[str] = field(default_factory=list)
    actors: list[dict[str, str]] = field(default_factory=list)
    status: str = ""
    episode_cnt: int = 0
    cover_url: str = ""
    tmdb_id: int | None = None
    episodes: dict[int, EpisodeMeta] = field(default_factory=dict)

    @property
    def show_dir_name(self) -> str:
        safe = sanitize_filename(self.show_title, fallback=sanitize_filename(self.series_id))
        if self.year:
            return f"{safe} ({self.year})"
        return safe

    @property
    def season_dir_name(self) -> str:
        return f"Season {self.season:02d}"

    def episode_stem(self, episode_index: int) -> str:
        safe = sanitize_filename(self.show_title, fallback=sanitize_filename(self.series_id))
        return f"{safe} - S{self.season:02d}E{episode_index:02d}"

    def episode_rel_parts(self, episode_index: int, ext: str = ".mp4") -> tuple[str, str, str]:
        return (self.show_dir_name, self.season_dir_name, f"{self.episode_stem(episode_index)}{ext}")

    def cover_candidates(self) -> list[str]:
        """按优先级返回真实封面 URL 候选（去重、跳过空串）。"""
        urls: list[str] = []
        if self.cover_url and self.cover_url.lower().startswith(("http://", "https://")):
            urls.append(self.cover_url)
        for idx in sorted(self.episodes):
            ep_cover = self.episodes[idx].cover_url
            if ep_cover and ep_cover.lower().startswith(("http://", "https://")) and ep_cover not in urls:
                urls.append(ep_cover)
                if len(urls) >= 4:
                    break
        return urls


def build_series_metadata(
    series_id: str,
    episodes_payload: dict[str, Any] | None = None,
    cached_hints: dict[str, Any] | None = None,
) -> SeriesMetadata:
    """合并 /episodes 返回与缓存的列表/分享提示信息，产出完整的 SeriesMetadata。"""
    ep_data = episodes_payload if isinstance(episodes_payload, dict) else {}
    raw_meta = ep_data.get("meta") if isinstance(ep_data.get("meta"), dict) else {}
    hints = cached_hints if isinstance(cached_hints, dict) else {}

    merged: dict[str, Any] = {**hints, **{k: v for k, v in raw_meta.items() if v not in (None, "", [])}}

    raw_title = str(merged.get("title") or merged.get("series_title") or series_id).strip()
    show_title, season = parse_show_and_season(raw_title)
    year, premiered = _extract_year_and_date(merged, raw_title)

    plot = str(
        merged.get("abstract") or merged.get("intro") or merged.get("desc") or merged.get("plot") or ""
    ).strip()

    genres: list[str] = []
    for g in _normalize_str_list(merged.get("category")) + _normalize_str_list(merged.get("tags")):
        if g not in genres:
            genres.append(g)
    if not genres:
        genres = ["短剧"]

    copyright_name = str(merged.get("copyright") or merged.get("studio") or "").strip()
    studios = [copyright_name] if copyright_name else ["红果短剧"]

    actors = _normalize_actors(merged.get("celebrities") or merged.get("actors"))

    raw_status = str(merged.get("status") or "").strip()
    if "完结" in raw_status or raw_status.lower() == "ended":
        status = "Ended"
    elif raw_status:
        status = "Continuing"
    else:
        status = ""

    cover_url = str(merged.get("cover") or merged.get("thumb_url") or merged.get("poster") or "").strip()

    episodes: dict[int, EpisodeMeta] = {}
    for row in ep_data.get("episodes") or []:
        if not isinstance(row, dict):
            continue
        try:
            idx = int(row.get("index") or 0)
        except (ValueError, TypeError):
            continue
        if idx <= 0:
            continue
        try:
            dur = int(row.get("duration") or 0)
        except (ValueError, TypeError):
            dur = 0
        ep_title = str(row.get("title") or "").strip()
        ep_cover = str(row.get("cover") or "").strip()
        episodes[idx] = EpisodeMeta(
            index=idx,
            vid=str(row.get("vid") or "").strip(),
            title=ep_title,
            duration_seconds=max(0, dur),
            cover_url=ep_cover,
            aired=premiered,
        )

    try:
        episode_cnt = int(merged.get("episode_cnt") or len(episodes) or 0)
    except (ValueError, TypeError):
        episode_cnt = len(episodes)

    return SeriesMetadata(
        series_id=str(series_id),
        raw_title=raw_title,
        show_title=show_title,
        season=season,
        year=year,
        premiered=premiered,
        plot=plot,
        genres=genres,
        studios=studios,
        actors=actors,
        status=status,
        episode_cnt=episode_cnt,
        cover_url=cover_url,
        episodes=episodes,
    )


def render_tvshow_nfo(meta: SeriesMetadata, *, poster_filename: str | None = None) -> str:
    """生成 Kodi / Emby / Jellyfin / MovieClaw 兼容的 tvshow.nfo。"""
    lines = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        "<tvshow>",
        f"  <title>{escape(meta.show_title)}</title>",
        f"  <originaltitle>{escape(meta.raw_title)}</originaltitle>",
        f"  <showtitle>{escape(meta.show_title)}</showtitle>",
    ]
    if meta.year is not None:
        lines.append(f"  <year>{meta.year}</year>")
    if meta.premiered:
        lines.append(f"  <premiered>{escape(meta.premiered)}</premiered>")
    if meta.status:
        lines.append(f"  <status>{escape(meta.status)}</status>")
    if meta.plot:
        lines.append(f"  <plot>{escape(meta.plot)}</plot>")
        lines.append(f"  <outline>{escape(meta.plot[:200])}</outline>")
    for g in meta.genres:
        lines.append(f"  <genre>{escape(g)}</genre>")
    for s in meta.studios:
        lines.append(f"  <studio>{escape(s)}</studio>")
    for order, actor in enumerate(meta.actors):
        lines.append("  <actor>")
        lines.append(f"    <name>{escape(actor['name'])}</name>")
        if actor.get("role"):
            lines.append(f"    <role>{escape(actor['role'])}</role>")
        if actor.get("thumb"):
            lines.append(f"    <thumb>{escape(actor['thumb'])}</thumb>")
        lines.append(f"    <order>{order}</order>")
        lines.append("  </actor>")
    # 仅在真实海报落盘成功后写入本地引用，绝不留空引用
    if poster_filename:
        lines.append(f'  <thumb aspect="poster">{escape(poster_filename)}</thumb>')
    if meta.tmdb_id is not None and meta.tmdb_id > 0:
        lines.append(f"  <tmdbid>{meta.tmdb_id}</tmdbid>")
        lines.append(f'  <uniqueid type="tmdb" default="true">{meta.tmdb_id}</uniqueid>')
        lines.append(f'  <uniqueid type="hongguo">{escape(meta.series_id)}</uniqueid>')
    else:
        lines.append(f'  <uniqueid type="hongguo" default="true">{escape(meta.series_id)}</uniqueid>')
    lines.append("</tvshow>")
    return "\n".join(lines) + "\n"


def render_episode_nfo(meta: SeriesMetadata, episode_index: int) -> str:
    """生成 Kodi / MovieClaw 兼容的分集 <episodedetails> NFO。

    关键兼容点（对齐 MovieClaw local_identity.py / nfo.py / nfo_absorb.py）：
    - MovieClaw 扫描无 TMDB 身份的本地/临时剧集时，会通过 ``read_local_sidecar`` 读取
      分集 .nfo 的 ``<title>`` → ``<name>`` → ``<localtitle>`` 作为**整部剧**的标题；
      若在此写 ``<title>剧名 - 第99集</title>``，会把整部剧名污染成某一集的集名！
    - 同时 ``read_episode_metadata``（分集列表标题）只读 ``<title>``。
    - 因此分集 NFO 用 ``<localtitle>剧名</localtitle>``（不写带集号的 ``<title>``），
      保证：
      1) 无 TMDB 身份的本地/临时剧集始终得到干净的剧名（绝不带「- 第N集」）；
      2) 分集列表按季集号清晰展示「第 1 集 / 第 2 集 …」，也不覆盖 TMDB 分集标题；
      3) 剧集简介、年份、分类、演职员等完整元数据一并保留，供本地扫描与刮削吸收。
    """
    ep = meta.episodes.get(episode_index)
    ep_sub = ep.title.strip() if ep and ep.title else ""

    aired = (ep.aired if ep and ep.aired else None) or meta.premiered
    runtime_min = max(1, round(ep.duration_seconds / 60)) if ep and ep.duration_seconds > 0 else None

    lines = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        "<episodedetails>",
        f"  <localtitle>{escape(meta.show_title)}</localtitle>",
        f"  <showtitle>{escape(meta.show_title)}</showtitle>",
        f"  <season>{meta.season}</season>",
        f"  <episode>{episode_index}</episode>",
    ]
    if ep_sub and ep_sub != meta.show_title and ep_sub != meta.raw_title:
        lines.append(f"  <outline>{escape(ep_sub)}</outline>")
    if meta.year is not None:
        lines.append(f"  <year>{meta.year}</year>")
    if aired:
        lines.append(f"  <aired>{escape(aired)}</aired>")
    if runtime_min is not None:
        lines.append(f"  <runtime>{runtime_min}</runtime>")
    if meta.plot:
        lines.append(f"  <plot>{escape(meta.plot)}</plot>")
    for g in meta.genres:
        lines.append(f"  <genre>{escape(g)}</genre>")
    for s in meta.studios:
        lines.append(f"  <studio>{escape(s)}</studio>")
    for order, actor in enumerate(meta.actors):
        lines.append("  <actor>")
        lines.append(f"    <name>{escape(actor['name'])}</name>")
        if actor.get("role"):
            lines.append(f"    <role>{escape(actor['role'])}</role>")
        if actor.get("thumb"):
            lines.append(f"    <thumb>{escape(actor['thumb'])}</thumb>")
        lines.append(f"    <order>{order}</order>")
        lines.append("  </actor>")
    if ep and ep.vid:
        lines.append(f'  <uniqueid type="hongguo_vid" default="true">{escape(ep.vid)}</uniqueid>')
    lines.append("</episodedetails>")
    return "\n".join(lines) + "\n"


class MetadataCollector:
    """被动收集 /rank /latest /browse /search /seasons /share/resolve /episodes 返回的剧集元数据。"""

    def __init__(self, max_entries: int = 512) -> None:
        self._max = max_entries
        self._cache: OrderedDict[str, dict[str, Any]] = OrderedDict()

    def remember(self, series_id: str, item: dict[str, Any]) -> None:
        sid = str(series_id or "").strip()
        if not sid or not isinstance(item, dict):
            return
        cur = dict(self._cache.get(sid) or {})
        for key in (
            "title",
            "series_title",
            "abstract",
            "intro",
            "desc",
            "copyright",
            "studio",
            "cover",
            "thumb_url",
            "episode_cnt",
            "status",
            "create_time",
            "year",
            "premiered",
            "category",
            "tags",
            "celebrities",
            "actors",
        ):
            val = item.get(key)
            if val not in (None, "", []):
                cur[key] = val
        self._cache[sid] = cur
        self._cache.move_to_end(sid)
        while len(self._cache) > self._max:
            self._cache.popitem(last=False)

    def ingest_response(self, path: str, payload: Any) -> None:
        if not isinstance(payload, dict):
            return
        if path == "/episodes":
            meta = payload.get("meta")
            if isinstance(meta, dict) and meta.get("series_id"):
                self.remember(str(meta["series_id"]), meta)
            return
        if path == "/share/resolve":
            sid = payload.get("series_id")
            if sid:
                self.remember(str(sid), payload)
            return
        for list_key in ("items", "results", "seasons"):
            rows = payload.get(list_key)
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, dict) and row.get("series_id"):
                        self.remember(str(row["series_id"]), row)

    def get(self, series_id: str) -> dict[str, Any]:
        sid = str(series_id or "").strip()
        return dict(self._cache.get(sid) or {})
