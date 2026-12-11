"""Video validation shared by the ranking and local cache."""

import asyncio
import json
import re
import shutil
import unicodedata

YT_ID = re.compile(r"[A-Za-z0-9_-]{11}")


class TrailerError(Exception):
    pass


def tokens(title):
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", title).casefold()))


async def probe(path):
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise TrailerError("宿主缺少 FFprobe，无法验证预告片")
    proc = await asyncio.create_subprocess_exec(
        ffprobe,
        "-protocol_whitelist",
        "file",
        "-f",
        "mov",
        "-v",
        "error",
        "-show_entries",
        "format=duration,format_name:stream=codec_type,codec_name,width,height",
        "-of",
        "json",
        str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(15):
            output, _ = await proc.communicate()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode:
        raise TrailerError("FFprobe 无法读取预告片")
    info = json.loads(output)
    fmt = info.get("format", {})
    streams = info.get("streams", [])
    if "mp4" not in fmt.get("format_name", "").split(","):
        raise TrailerError("候选不是浏览器可播放的 MP4")
    video = next((s for s in streams if s["codec_type"] == "video"), {})
    if video.get("codec_name") != "h264" or video.get("height", 0) < 480:
        raise TrailerError("候选没有达到 480p 的 H.264 视频流")
    if any(s["codec_name"] != "aac" for s in streams if s["codec_type"] == "audio"):
        raise TrailerError("候选含有浏览器不支持的音轨")
    return video["width"], video["height"]
