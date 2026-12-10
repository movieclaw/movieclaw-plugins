"""字幕组标题集号解析、合集/特别篇识别与关键词过滤单元测试。"""

from __future__ import annotations

import pytest

from mikan_subscribe.parser import (
    check_keywords,
    exclude_keyword_matches,
    extract_subgroup,
    is_batch_title,
    is_special_title,
    keyword_matches,
    parse_episode,
    pick_best_revisions,
)


@pytest.mark.parametrize(
    ("title", "expected_ep", "expected_rev"),
    [
        ("[Skymoon-Raws] 夜樱家大作战 / Yozakurasan Chi no Daisakusen - 48 [ViuTV][WEB-DL][CHT][1080p][AVC AAC]", 48, 1),
        ("[LoliHouse] 葬送的芙莉莲 / Sousou no Frieren - 05 [WebRip 1080p HEVC-10bit AAC][简繁内封字幕]", 5, 1),
        ("[ANi] 葬送的芙莉莲 - 12 [1080P][Baha][WEB-DL][AAC AVC][CHT].mp4", 12, 1),
        ("【喵萌奶茶屋】★01月新番★[葬送的芙莉莲 / Sousou no Frieren][07v2][1080p][简日双语][招募翻译]", 7, 2),
        ("[桜都字幕组] 86 -不存在的战区- / 86 -Eighty Six- [23][1080p][简体内嵌]", 23, 1),
        ("[北宇治字幕组] 吹响！上低音号 第三季 / Hibike! Euphonium S3 [09][WebRip][HEVC_AAC][简繁日内封]", 9, 1),
        ("[Lilith-Raws] 某番剧 第2季 - 03v2 [Baha][WEB-DL][1080p][AVC AAC][CHS]", 3, 2),
        ("[字幕组] 番剧名 S02E14 1080p HEVC 10bit", 14, 1),
        ("【字幕组】某番剧 第11话 2026年10月新番 1080p", 11, 1),
        ("[漫猫字幕组] 100个非常非常非常非常非常喜欢你的女朋友 第二季 [04][1080P][MP4][简日双语]", 4, 1),
        ("[SweetSub] Show Name - 01 END [WebRip][1080P][HEVC 8bit]", 1, 1),
    ],
)
def test_parse_episode_common_fansubs(title: str, expected_ep: int, expected_rev: int) -> None:
    parsed = parse_episode(title)
    assert parsed is not None
    assert not parsed.is_batch
    assert not parsed.is_special
    assert parsed.raw_episode == expected_ep
    assert parsed.revision == expected_rev


@pytest.mark.parametrize(
    "title",
    [
        "【喵萌奶茶屋】★01月新番★[葬送的芙莉莲 / Sousou no Frieren][29-38][BDRip][1080p][简日双语]",
        "[LoliHouse] 葬送的芙莉莲 / Sousou no Frieren [01-28 合集][BDRip 1080p HEVC-10bit FLAC]",
        "[ANi] 某番剧 全12集 1080p",
        "[SubGroup] Anime Title S01 Batch 1080p",
        "[SubGroup] Anime Title 01~12 [WEB-DL]",
    ],
)
def test_batch_detection(title: str) -> None:
    assert is_batch_title(title) is True
    parsed = parse_episode(title)
    assert parsed is not None and parsed.is_batch


@pytest.mark.parametrize(
    "title",
    [
        "[LoliHouse] 某番剧 - 12.5 [WebRip 1080p]",
        "[喵萌奶茶屋][某番剧][SP01][1080p][简日双语]",
        "[SubGroup] Anime Title OVA 1080p",
        "[SubGroup] 某番剧 总集篇 [1080p]",
        "[SubGroup] Anime Title NCOP [1080p]",
    ],
)
def test_special_detection(title: str) -> None:
    assert is_special_title(title) is True
    parsed = parse_episode(title)
    assert parsed is not None and parsed.is_special


def test_unparseable_returns_none() -> None:
    assert parse_episode("[SubGroup] 葬送的芙莉莲 1080p HEVC 2026") is None
    assert parse_episode("") is None


def test_extract_subgroup() -> None:
    assert extract_subgroup("【喵萌奶茶屋】番名 [01]") == "喵萌奶茶屋"
    assert extract_subgroup("[LoliHouse] 番名 - 01") == "LoliHouse"
    assert extract_subgroup("无括号标题 - 01") == ""


def test_keyword_word_boundary_and_or() -> None:
    # 英文短词按词边界，避免误伤
    assert keyword_matches("[Sub] Achtung - 01 [1080p]", "CHT") is False
    assert keyword_matches("[Sub] Title - 01 [CHT][1080p]", "CHT") is True
    assert keyword_matches("[Sub] Title - 01 [720p]", "720p") is True
    assert keyword_matches("[Sub] Title - 01 [1080p]", "720p") is False
    # 多选一
    assert keyword_matches("[Sub] Title - 01 [CHS]", "简日|CHS") is True
    assert keyword_matches("[Sub] Title - 01 [CHT]", "简日|CHS") is False
    # 中文子串
    assert keyword_matches("【喵萌奶茶屋】[番名][01][繁日双语]", "繁日") is True


def test_check_keywords_rules() -> None:
    assert check_keywords(
        "[LoliHouse] 番名 - 01 [1080p][简日]",
        include_keywords=["简日|CHS", "1080p"],
        exclude_keywords=["720p", "CHT"],
    ) is None
    reason = check_keywords(
        "[LoliHouse] 番名 - 01 [720p][简日]",
        include_keywords=["1080p"],
        exclude_keywords=["720p"],
    )
    assert reason and "720p" in reason


def test_exclude_keyword_token_matching_no_substring_false_positive() -> None:
    # 繁日 / 繁体 不再误杀 简繁日内封字幕 / 简繁日内封 / 简繁体内封
    assert (
        exclude_keyword_matches(
            "[喵萌奶茶屋&LoliHouse] 番名 - 09 [WebRip 1080p HEVC-10bit AAC][简繁日内封字幕]",
            "繁日",
        )
        is False
    )
    assert (
        exclude_keyword_matches(
            "[NEST] 番名 - 09 [CR WEB-DL 1080p AVC AAC][简繁日内封]",
            "繁日",
        )
        is False
    )
    assert exclude_keyword_matches("[Sub] 番名 - 01 [1080p][简繁体内封]", "繁体") is False
    # 真正繁体源仍准确排除
    assert exclude_keyword_matches("【喵萌奶茶屋】★10月新番★[番名][09][1080p][繁日双语]", "繁日") is True
    assert exclude_keyword_matches("[Sub] 番名 - 01 [1080p][繁日]", "繁日") is True
    assert exclude_keyword_matches("[Sub] 番名 - 01 [1080p][繁日内嵌]", "繁日") is True
    assert exclude_keyword_matches("[Sub] 番名 - 01 [1080p繁日]", "繁日") is True
    assert exclude_keyword_matches("[Sub] 番名 - 01 [1080p][繁体内嵌]", "繁体") is True
    assert exclude_keyword_matches("[Sub] 番名 - 01 [1080p][繁体中文]", "繁体") is True
    # 英文排除词：CHT 命中 [CHT]/[1080p_CHT]/[CHT].mp4，不误杀 [CHS&CHT] 和 Achtung
    assert exclude_keyword_matches("[Skymoon-Raws] 番名 - 09 [ViuTV][WEB-DL][CHT][1080p]", "CHT") is True
    assert exclude_keyword_matches("[Sub] 番名 - 01 [1080p_CHT]", "CHT") is True
    assert exclude_keyword_matches("[Sub] 番名 - 01 [CHT.mp4]", "CHT") is True
    assert exclude_keyword_matches("[Sub] 番名 - 01 [1080p][CHS&CHT]", "CHT") is False
    assert exclude_keyword_matches("[Sub] Achtung - 01 [1080p]", "CHT") is False
    # 合集与显式带括号词元、| 或语法
    assert exclude_keyword_matches("[Sub] 番名 [01-12合集][1080p]", "合集") is True
    assert exclude_keyword_matches("[Skymoon-Raws] 番名 - 01 [1080p]", "[Skymoon-Raws]") is True
    assert exclude_keyword_matches("[Sub] 番名 - 01 [简繁日内封字幕]", "繁日|CHT") is False
    assert exclude_keyword_matches("[Sub] 番名 - 01 [繁日双语]", "繁日|CHT") is True
    # 包含词中的显式括号字幕组（如 [Nix-Raws]）保持兼容
    assert (
        check_keywords(
            "[Nix-Raws] 番名 S01E01 [CR WEB-DL 1080p][简繁内封]",
            include_keywords=["[Nix-Raws]"],
            exclude_keywords=["720p", "CHT", "BIG5", "繁日", "繁体", "合集"],
        )
        is None
    )


def test_pick_best_revisions() -> None:
    picked = pick_best_revisions(
        [
            (5, 1, "ep5-v1"),
            (5, 2, "ep5-v2"),
            (6, 1, "ep6-v1"),
            (4, 1, "ep4-v1"),
        ]
    )
    assert [(ep, rev, payload) for ep, rev, payload in picked] == [
        (4, 1, "ep4-v1"),
        (5, 2, "ep5-v2"),
        (6, 1, "ep6-v1"),
    ]
