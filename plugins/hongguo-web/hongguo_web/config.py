"""红果短剧插件配置模型（渲染到 MovieClaw 插件详情设置页）。"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

_DEVICE_ID_RE = re.compile(r"^\d{10,20}$")

DOWNLOAD_TARGET_APP_PICKER = "跟随插件页动态目录选择（可任选全部媒体库）"
DOWNLOAD_TARGET_AUTO_TV = "自动匹配短剧媒体库（红果 / 短剧 / 漫剧）"
DOWNLOAD_TARGET_PLUGIN_DIR = "插件私有目录（downloads/）"
DOWNLOAD_TARGET_CUSTOM = "使用下方手动填写的绝对路径"

DownloadTargetMode = Literal[
    "跟随插件页动态目录选择（可任选全部媒体库）",
    "自动匹配短剧媒体库（红果 / 短剧 / 漫剧）",
    "插件私有目录（downloads/）",
    "使用下方手动填写的绝对路径",
]


class Settings(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    default_quality: Literal["best", "1080p", "720p", "540p", "480p", "360p"] = Field(
        default="best",
        title="默认在线播放清晰度",
        description=(
            "在线流式播放与预热未显式指定清晰度时使用的档位；best 优先取 1080p 及最高可用码率"
            "（自动跳过移动端低码率 ROI 压缩流）。后台下载任务始终优先原流最高画质直通落盘，不受低清晰度播放档位降级影响。"
        ),
    )
    cache_max_files: int = Field(
        default=30,
        ge=0,
        le=500,
        title="解密视频缓存文件上限",
        description="保留在缓存目录中的已解密分集 mp4 文件数上限，超出后按最旧修改时间淘汰；设为 0 表示不限制。",
    )
    download_concurrency: int = Field(
        default=2,
        ge=1,
        le=8,
        title="批量下载并发集数",
        description="同时下载并解密的分集数量（1～8）。解密较占 CPU，建议保持 2 左右以免影响在线播放。",
    )
    download_target: DownloadTargetMode = Field(
        default=DOWNLOAD_TARGET_APP_PICKER,
        title="下载保存位置",
        description=(
            "控制下载剧集的落盘位置（宿主静态设置表单不支持动态查询媒体库列表）："
            "「自动匹配短剧媒体库」自动写入名称含红果/短剧/漫剧的可写剧集库（免填路径）；"
            "「跟随插件页动态目录选择」可在插件目录设置页（/apps/hongguo-web/settings.html）或下载弹层中从全部已授权媒体库下拉任选；"
            "「插件私有目录」保存到插件 downloads/；"
            "「使用下方手动填写的绝对路径」严格按下方路径落盘。"
        ),
    )
    download_dir: str = Field(
        default="",
        title="手动指定下载目录（绝对路径，可选）",
        description=(
            "仅当上方选择「使用下方手动填写的绝对路径」，或「跟随插件页动态目录选择」且尚未在插件页切换目录时生效。"
            "隔离模式下需该目录已登记为 MovieClaw 媒体库根目录或导入目录（并批准 library/staging 读写权限）；"
            "不可用时会明确报错，绝不静默落回插件目录。"
        ),
    )
    generate_media_metadata: bool = Field(
        default=True,
        title="下载自动生成海报与 NFO（媒体库刮削）",
        description=(
            "开启后，下载完成的剧集自动按 MovieClaw / Kodi 电视剧目录结构落盘"
            "（剧名 (年份)/Season 01/剧名 - S01E01.mp4），并下载剧集海报（poster.jpg）"
            "与生成 tvshow.nfo / 每集 .nfo，供 MovieClaw 媒体库直接扫描展示。"
        ),
    )
    throttle_ms: int = Field(
        default=260,
        ge=0,
        le=5000,
        title="上游请求节流间隔（毫秒）",
        description="同一上游接口两次请求的最小间隔，用于降低风控风险；默认 260 毫秒。",
    )
    transcode: Literal["auto", "on", "off"] = Field(
        default="auto",
        title="ByteVC2 (VVC) 浏览器播放转码",
        description=(
            "仅在网页在线播放遇到上游仅提供 ByteVC2 片源时启用高画质转码（CRF 18）："
            "auto=检测到 ffmpeg 自动开启，on=强制开启，off=关闭。"
            "下载任务始终原流直通落盘（不经降质转码）。"
        ),
    )
    ffmpeg_path: str = Field(
        default="",
        title="FFmpeg 路径（可选）",
        description="仅用于 ByteVC2 转码（需 FFmpeg 7.0+）。留空时自动从系统 PATH 查找。",
    )
    device_id: str = Field(
        default="",
        title="固定设备 ID（可选）",
        description="10～20 位纯数字。留空时自动生成并持久化保存在插件数据中；多实例部署时可手动指定不同值避免撞号。",
    )
    node_path: str = Field(
        default="",
        title="Node.js 可执行文件路径（可选）",
        description="需 Node.js >= 18。留空时自动从系统 PATH 及常见路径查找（MovieClaw 官方镜像内置 /usr/local/bin/node）。",
    )

    @field_validator("device_id", mode="before")
    @classmethod
    def _validate_device_id(cls, value: str | None) -> str:
        raw = str(value or "").strip()
        if not raw:
            return ""
        if not _DEVICE_ID_RE.match(raw):
            raise ValueError("设备 ID 必须是 10～20 位纯数字，或留空自动生成")
        return raw

    @field_validator("download_dir", "ffmpeg_path", "node_path", mode="before")
    @classmethod
    def _strip_paths(cls, value: str | None) -> str:
        return str(value or "").strip()
