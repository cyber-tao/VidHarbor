"""多平台视频自动上传包：注册表与统一入口。"""
from __future__ import annotations

from .base import PlatformUploader
from .bilibili import BilibiliUploader
from .douyin import DouyinUploader
from .tiktok import TikTokUploader
from .youtube import YouTubeUploader

UPLOADERS: dict[str, PlatformUploader] = {
    "bilibili": BilibiliUploader(),
    "youtube": YouTubeUploader(),
    "douyin": DouyinUploader(),
    "tiktok": TikTokUploader(),
}


def get_uploader(platform: str) -> PlatformUploader:
    uploader = UPLOADERS.get(platform)
    if uploader is None:
        raise ValueError(f"Unsupported upload platform: {platform}")
    return uploader
