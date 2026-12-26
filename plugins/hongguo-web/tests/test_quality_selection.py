"""画质选流、去除移动端 ROI 压码标签、下载原流缓存隔离与 BVC2 高画质转码参数测试。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from hongguo_web.engine_runner import find_node_binary

ENGINE_SRC = Path(__file__).resolve().parent.parent / "hongguo_web" / "engine" / "server" / "src"


def _run_node_json(script: str, cwd: Path) -> dict:
    node_bin, _, err = find_node_binary()
    assert node_bin is not None, err
    proc = subprocess.run(
        [node_bin, "-e", script],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_strip_encode_user_tag_preserves_signed_params(tmp_path: Path) -> None:
    app_src = (ENGINE_SRC / "service" / "app-source.js").as_posix()
    res = _run_node_json(
        f"""
        const AppSource = require({json.dumps(app_src)});
        const raw = 'https://vas-lf-x.snssdk.com/video/fplay/1/abc/vid?aid=8662&codec_type=3&encode_user_tag=only_roi_vcube_improve_1&force_fids=NmYwNz&stream_type=encrypt';
        const cleaned = AppSource.stripEncodeUserTag(raw);
        const untouched = AppSource.stripEncodeUserTag('https://vas-lf-x.snssdk.com/video/fplay/1/abc/vid?aid=8662&force_fids=NmYwNz');
        console.log(JSON.stringify({{ cleaned, untouched }}));
        """,
        tmp_path,
    )
    assert "encode_user_tag" not in res["cleaned"]
    assert "force_fids=NmYwNz" in res["cleaned"]
    assert "stream_type=encrypt" in res["cleaned"]
    assert res["untouched"] == "https://vas-lf-x.snssdk.com/video/fplay/1/abc/vid?aid=8662&force_fids=NmYwNz"


def test_select_candidates_prefers_highest_resolution_and_bitrate(tmp_path: Path) -> None:
    app_src = (ENGINE_SRC / "service" / "app-source.js").as_posix()
    res = _run_node_json(
        f"""
        const AppSource = require({json.dumps(app_src)});
        const mk = (def, codec, w, h, br, size) => AppSource.toRow({{
          definition: def, codec_type: codec, vwidth: w, vheight: h,
          real_bitrate: br, size: size, main_url: 'https://v9.qznovelvod.com/' + def + '_' + codec
        }}, null);

        // 1) H.264 720p vs HEVC 1080p：best 必须选 1080p，不能因 H.264 优先而降级到 720p
        const case1 = AppSource.selectCandidates([
          mk('720p', 'h264', 1280, 720, 1200000, 18000000),
          mk('1080p', 'bytevc1', 1920, 1080, 900000, 15000000),
        ], 'best', {{ allowBvc2: true }});

        // 2) 同为 1080p：未压码 H.264 (2987k) 必须压过 ROI 压缩 ByteVC1 (881k)
        const case2 = AppSource.selectCandidates([
          mk('1080p', 'bytevc1', 1920, 1080, 880520, 16494981),
          mk('1080p', 'h264', 1920, 1080, 2986642, 55652350),
          mk('720p', 'h264', 1280, 720, 1355000, 24659000),
        ], 'best', {{ allowBvc2: true }});

        // 3) 显式指定 1080p 但本集最高只有 720p：平滑回落到 720p 而不是空列表报错
        const case3 = AppSource.selectCandidates([
          mk('480p', 'h264', 854, 480, 600000, 8000000),
          mk('720p', 'bytevc1', 1280, 720, 950000, 12000000),
        ], '1080p', {{ allowBvc2: true }});

        // 4) 仅 BVC2 时：浏览器(allowBvc2=false)过滤为空，下载(allowBvc2=true)选最高 1080p
        const case4Browser = AppSource.selectCandidates([
          mk('1080p', 'bytevc2', 1920, 1080, 700000, 11000000),
        ], 'best', {{ allowBvc2: false }});
        const case4Dl = AppSource.selectCandidates([
          mk('720p', 'bytevc2', 1280, 720, 400000, 6000000),
          mk('1080p', 'bytevc2', 1920, 1080, 700000, 11000000),
        ], 'best', {{ allowBvc2: true }});

        console.log(JSON.stringify({{
          c1: case1[0].quality + ':' + case1[0].codec,
          c2: case2[0].quality + ':' + case2[0].codec + ':' + case2[0].bitrate,
          c3: case3[0].quality + ':' + case3[0].codec,
          c4b: case4Browser.length,
          c4d: case4Dl[0].quality + ':' + case4Dl[0].codec,
        }}));
        """,
        tmp_path,
    )
    assert res["c1"] == "1080p:bytevc1"
    assert res["c2"] == "1080p:h264:2986642"
    assert res["c3"] == "720p:bytevc1"
    assert res["c4b"] == 0
    assert res["c4d"] == "1080p:bytevc2"


def test_transcode_high_quality_args_and_download_cache_isolation(tmp_path: Path) -> None:
    tc_src = (ENGINE_SRC / "service" / "transcode.js").as_posix()
    st_src = (ENGINE_SRC / "service" / "stream.js").as_posix()
    dl_src = (ENGINE_SRC / "service" / "download.js").read_text("utf-8")
    res = _run_node_json(
        f"""
        process.env.HONGGUO_STREAM_CACHE = {json.dumps(str(tmp_path / 'cache'))};
        const Transcode = require({json.dumps(tc_src)});
        const Stream = require({json.dumps(st_src)});
        const sw = Transcode.buildTranscodeArgs('libx264', '/in.mp4', '/out.mp4', 10000000, 120);
        const hw = Transcode.buildTranscodeArgs('h264_mediacodec', '/in.mp4', '/out.mp4', 15000000, 120);
        const hwLow = Transcode.buildTranscodeArgs('h264_mediacodec', '/in.mp4', '/out.mp4', 1000000, 120);
        const pBrowser = Stream.cachePaths('12345', 'best', {{}});
        const pDl = Stream.cachePaths('12345', 'best', {{ allowBvc2: true, sourceOriginal: true }});
        console.log(JSON.stringify({{
          swArgs: sw.args,
          hwKbps: hw.kbps,
          hwLowKbps: hwLow.kbps,
          browserPlay: pBrowser.play,
          dlPlay: pDl.play,
        }}));
        """,
        tmp_path,
    )
    # 软编必须使用高质量 CRF 18 + medium（不得退回 CRF 24）
    assert "-crf" in res["swArgs"]
    crf_idx = res["swArgs"].index("-crf")
    assert res["swArgs"][crf_idx + 1] == "18"
    assert res["swArgs"][res["swArgs"].index("-preset") + 1] == "medium"
    # 硬编：15MB / 120s = 1000 kbps VVC → 2.2x = 2200 kbps H.264；极低源码率下限 1500k
    assert res["hwKbps"] == 2200
    assert res["hwLowKbps"] == 1500
    # 下载原流缓存必须与浏览器转码缓存隔离
    assert res["browserPlay"] != res["dlPlay"]
    assert res["dlPlay"].endswith("_source.play.mp4")
    assert "sourceOriginal: true" in dl_src
