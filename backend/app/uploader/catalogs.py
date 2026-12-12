"""各平台上传能力矩阵、字段约束与分类/分区目录管理。"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from ..config import Settings
from .base import PlatformCapabilities

log = logging.getLogger("vidharbor.uploader.catalogs")

PLATFORM_CAPABILITIES: dict[str, PlatformCapabilities] = {
    "bilibili": PlatformCapabilities(
        platform="bilibili",
        engine="bilibili_http",
        visibilities=("draft", "public", "scheduled"),
        default_visibility="draft",
        subtitle_modes=("native", "burn_in", "none"),
        default_subtitle_mode="native",
        title_max_len=80,
        description_max_len=2000,
        max_tags=10,
        tag_max_len=20,
        tags_total_max_len=None,
        cover_max_bytes=5 * 1024 * 1024,
        supports_cover=True,
        supports_categories=True,
        supports_native_subtitle=True,
        requires_h264=False,
        supports_copyright=True,
    ),
    "youtube": PlatformCapabilities(
        platform="youtube",
        engine="playwright",
        visibilities=("private", "unlisted", "public"),
        default_visibility="private",
        subtitle_modes=("native", "burn_in", "none"),
        default_subtitle_mode="native",
        title_max_len=100,
        description_max_len=5000,
        max_tags=15,
        tag_max_len=30,
        tags_total_max_len=500,
        cover_max_bytes=2 * 1024 * 1024,
        supports_cover=True,
        supports_categories=True,
        supports_native_subtitle=True,
        requires_h264=False,
        supports_copyright=False,
    ),
    "douyin": PlatformCapabilities(
        platform="douyin",
        engine="playwright",
        visibilities=("private", "public", "draft"),
        default_visibility="private",
        subtitle_modes=("burn_in", "none"),
        default_subtitle_mode="burn_in",
        title_max_len=30,
        description_max_len=1000,
        max_tags=5,
        tag_max_len=20,
        tags_total_max_len=None,
        cover_max_bytes=5 * 1024 * 1024,
        supports_cover=True,
        supports_categories=True,
        supports_native_subtitle=False,
        requires_h264=True,
        supports_copyright=False,
    ),
    "tiktok": PlatformCapabilities(
        platform="tiktok",
        engine="playwright",
        visibilities=("private", "public", "draft"),
        default_visibility="private",
        subtitle_modes=("burn_in", "none"),
        default_subtitle_mode="burn_in",
        title_max_len=100,
        description_max_len=2200,
        max_tags=8,
        tag_max_len=30,
        tags_total_max_len=None,
        cover_max_bytes=5 * 1024 * 1024,
        supports_cover=False,
        supports_categories=True,
        supports_native_subtitle=False,
        requires_h264=True,
        supports_copyright=False,
    ),
}

BILIBILI_DEFAULT_CATEGORIES: list[dict[str, str]] = [
    {"id": "21", "name": "日常", "name_zh": "日常", "name_en": "Daily Life", "parent": "生活"},
    {"id": "138", "name": "搞笑", "name_zh": "搞笑", "name_en": "Comedy", "parent": "生活"},
    {"id": "207", "name": "科学科普", "name_zh": "科学科普", "name_en": "Science", "parent": "知识"},
    {"id": "208", "name": "社科·法律·心理", "name_zh": "社科·法律·心理", "name_en": "Social Science", "parent": "知识"},
    {"id": "209", "name": "人文历史", "name_zh": "人文历史", "name_en": "Humanities & History", "parent": "知识"},
    {"id": "201", "name": "财经商业", "name_zh": "财经商业", "name_en": "Finance & Business", "parent": "知识"},
    {"id": "124", "name": "校园学习", "name_zh": "校园学习", "name_en": "Education & Study", "parent": "知识"},
    {"id": "228", "name": "野生技术协会", "name_zh": "野生技术协会", "name_en": "DIY Tech", "parent": "知识"},
    {"id": "95", "name": "数码", "name_zh": "数码", "name_en": "Digital & Gadgets", "parent": "科技"},
    {"id": "230", "name": "软件应用", "name_zh": "软件应用", "name_en": "Software & Apps", "parent": "科技"},
    {"id": "231", "name": "计算机技术", "name_zh": "计算机技术", "name_en": "Computer Tech", "parent": "科技"},
    {"id": "232", "name": "科工机械", "name_zh": "科工机械", "name_en": "Engineering", "parent": "科技"},
    {"id": "17", "name": "单机游戏", "name_zh": "单机游戏", "name_en": "PC/Console Games", "parent": "游戏"},
    {"id": "171", "name": "电子竞技", "name_zh": "电子竞技", "name_en": "Esports", "parent": "游戏"},
    {"id": "172", "name": "手机游戏", "name_zh": "手机游戏", "name_en": "Mobile Games", "parent": "游戏"},
    {"id": "4", "name": "动画综合", "name_zh": "动画综合", "name_en": "Animation", "parent": "动画"},
    {"id": "28", "name": "原创音乐", "name_zh": "原创音乐", "name_en": "Original Music", "parent": "音乐"},
    {"id": "130", "name": "音乐综合", "name_zh": "音乐综合", "name_en": "Music", "parent": "音乐"},
    {"id": "182", "name": "影视杂谈", "name_zh": "影视杂谈", "name_en": "Film Commentary", "parent": "影视"},
    {"id": "183", "name": "影视剪辑", "name_zh": "影视剪辑", "name_en": "Film Editing", "parent": "影视"},
    {"id": "212", "name": "美食制作", "name_zh": "美食制作", "name_en": "Cooking", "parent": "美食"},
    {"id": "217", "name": "动物综合", "name_zh": "动物综合", "name_en": "Animals", "parent": "动物圈"},
    {"id": "235", "name": "汽车综合", "name_zh": "汽车综合", "name_en": "Automotive", "parent": "汽车"},
    {"id": "164", "name": "健身", "name_zh": "健身", "name_en": "Fitness", "parent": "运动"},
    {"id": "250", "name": "出行", "name_zh": "出行", "name_en": "Travel", "parent": "生活"},
]

YOUTUBE_CATEGORIES: list[dict[str, str]] = [
    {"id": "22", "name": "People & Blogs", "name_zh": "人物与博客", "name_en": "People & Blogs"},
    {"id": "27", "name": "Education", "name_zh": "教育", "name_en": "Education"},
    {"id": "28", "name": "Science & Technology", "name_zh": "科学与技术", "name_en": "Science & Technology"},
    {"id": "24", "name": "Entertainment", "name_zh": "娱乐", "name_en": "Entertainment"},
    {"id": "26", "name": "Howto & Style", "name_zh": "DIY 与生活时尚", "name_en": "Howto & Style"},
    {"id": "20", "name": "Gaming", "name_zh": "游戏", "name_en": "Gaming"},
    {"id": "1", "name": "Film & Animation", "name_zh": "电影与动画", "name_en": "Film & Animation"},
    {"id": "10", "name": "Music", "name_zh": "音乐", "name_en": "Music"},
    {"id": "23", "name": "Comedy", "name_zh": "喜剧", "name_en": "Comedy"},
    {"id": "25", "name": "News & Politics", "name_zh": "新闻与政治", "name_en": "News & Politics"},
    {"id": "19", "name": "Travel & Events", "name_zh": "旅游与活动", "name_en": "Travel & Events"},
    {"id": "17", "name": "Sports", "name_zh": "体育", "name_en": "Sports"},
    {"id": "15", "name": "Pets & Animals", "name_zh": "宠物与动物", "name_en": "Pets & Animals"},
    {"id": "2", "name": "Autos & Vehicles", "name_zh": "汽车", "name_en": "Autos & Vehicles"},
    {"id": "29", "name": "Nonprofits & Activism", "name_zh": "非营利组织与公益", "name_en": "Nonprofits & Activism"},
]

DOUYIN_CATEGORIES: list[dict[str, str]] = [
    {"id": "lifestyle", "name": "生活日常", "name_zh": "生活日常", "name_en": "Lifestyle"},
    {"id": "knowledge", "name": "知识科普", "name_zh": "知识科普", "name_en": "Knowledge & Science"},
    {"id": "tech", "name": "科技数码", "name_zh": "科技数码", "name_en": "Tech & Digital"},
    {"id": "entertainment", "name": "影视娱乐", "name_zh": "影视娱乐", "name_en": "Entertainment"},
    {"id": "gaming", "name": "游戏", "name_zh": "游戏", "name_en": "Gaming"},
    {"id": "food", "name": "美食", "name_zh": "美食", "name_en": "Food"},
    {"id": "music", "name": "音乐", "name_zh": "音乐", "name_en": "Music"},
    {"id": "travel", "name": "旅行", "name_zh": "旅行", "name_en": "Travel"},
    {"id": "sports", "name": "体育运动", "name_zh": "体育运动", "name_en": "Sports"},
    {"id": "comedy", "name": "搞笑", "name_zh": "搞笑", "name_en": "Comedy"},
    {"id": "finance", "name": "财经职场", "name_zh": "财经职场", "name_en": "Finance & Career"},
    {"id": "auto", "name": "汽车", "name_zh": "汽车", "name_en": "Automotive"},
]

TIKTOK_CATEGORIES: list[dict[str, str]] = [
    {"id": "entertainment", "name": "Entertainment", "name_zh": "娱乐", "name_en": "Entertainment"},
    {"id": "education", "name": "Education", "name_zh": "教育科普", "name_en": "Education"},
    {"id": "science_tech", "name": "Science & Tech", "name_zh": "科技数码", "name_en": "Science & Tech"},
    {"id": "lifestyle", "name": "Lifestyle", "name_zh": "日常生活", "name_en": "Lifestyle"},
    {"id": "comedy", "name": "Comedy", "name_zh": "搞笑喜剧", "name_en": "Comedy"},
    {"id": "gaming", "name": "Gaming", "name_zh": "游戏", "name_en": "Gaming"},
    {"id": "music", "name": "Music", "name_zh": "音乐", "name_en": "Music"},
    {"id": "food", "name": "Food & Drink", "name_zh": "美食饮品", "name_en": "Food & Drink"},
    {"id": "travel", "name": "Travel", "name_zh": "旅行", "name_en": "Travel"},
    {"id": "sports", "name": "Sports & Fitness", "name_zh": "运动健身", "name_en": "Sports & Fitness"},
    {"id": "auto", "name": "Automotive", "name_zh": "汽车", "name_en": "Automotive"},
    {"id": "news", "name": "News & Commentary", "name_zh": "新闻评论", "name_en": "News & Commentary"},
]


def get_capabilities(platform: str) -> PlatformCapabilities:
    if platform not in PLATFORM_CAPABILITIES:
        raise ValueError(f"Unsupported upload platform: {platform}")
    return PLATFORM_CAPABILITIES[platform]


def default_visibility_for(platform: str, settings: Settings) -> str:
    cap = get_capabilities(platform)
    configured = settings.upload.default_visibility
    if configured in cap.visibilities:
        return configured
    if platform == "bilibili" and configured == "private":
        return "draft"
    return cap.default_visibility


def available_visibilities(platform: str, settings: Settings) -> tuple[str, ...]:
    modes = get_capabilities(platform).visibilities
    if ((platform == "youtube" and settings.upload.enable_youtube_scheduling)
            or (platform == "douyin" and settings.upload.enable_douyin_scheduling)):
        return (*modes, "scheduled")
    return modes


def _bilibili_cache_path(settings: Settings) -> Path:
    return settings.uploads_dir / "bilibili_categories.json"


def save_bilibili_categories_cache(settings: Settings, typelist: list[dict[str, Any]]) -> list[dict[str, str]]:
    """将 member.bilibili.com/x/vupre/web/archive/pre 返回的分区树扁平化后缓存到本地。"""
    flat: list[dict[str, str]] = []
    seen: set[str] = set()
    for parent in typelist or []:
        parent_name = str(parent.get("name") or "").strip()
        children = parent.get("children") or []
        if not children and parent.get("id"):
            children = [parent]
        for child in children:
            cid = str(child.get("id") or "").strip()
            cname = str(child.get("name") or "").strip()
            if not cid or not cname or cid in seen:
                continue
            seen.add(cid)
            flat.append({
                "id": cid,
                "name": cname,
                "name_zh": cname,
                "name_en": cname,
                "parent": parent_name,
            })
    if not flat:
        return list(BILIBILI_DEFAULT_CATEGORIES)
    cache_path = _bilibili_cache_path(settings)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(flat, ensure_ascii=False, indent=2), encoding="utf-8")
    return flat


def get_categories(settings: Settings, platform: str) -> list[dict[str, str]]:
    if platform == "bilibili":
        cache_path = _bilibili_cache_path(settings)
        if cache_path.is_file():
            try:
                loaded = json.loads(cache_path.read_text(encoding="utf-8"))
                if isinstance(loaded, list) and loaded:
                    return [dict(item) for item in loaded if isinstance(item, dict) and item.get("id")]
            except (OSError, ValueError):
                pass
        return [dict(item) for item in BILIBILI_DEFAULT_CATEGORIES]
    if platform == "youtube":
        return [dict(item) for item in YOUTUBE_CATEGORIES]
    if platform == "douyin":
        return [dict(item) for item in DOUYIN_CATEGORIES]
    if platform == "tiktok":
        return [dict(item) for item in TIKTOK_CATEGORIES]
    raise ValueError(f"Unsupported upload platform: {platform}")


# These modes use a dedicated draft action or verify the selected visibility before posting.
_GUARDED_VISIBILITIES = {
    "bilibili": ("draft",),
    "youtube": ("private", "unlisted"),
    "douyin": ("draft", "private"),
    "tiktok": ("draft", "private"),
}


def capabilities_dict(settings: Settings, platform: str) -> dict[str, Any]:
    cap = get_capabilities(platform)
    return {
        "platform": cap.platform,
        "engine": cap.engine,
        "visibilities": list(available_visibilities(platform, settings)),
        "guarded_visibilities": list(_GUARDED_VISIBILITIES[platform]),
        "default_visibility": default_visibility_for(platform, settings),
        "default_copyright": settings.upload.bilibili_default_copyright if cap.supports_copyright else None,
        "subtitle_modes": list(cap.subtitle_modes),
        "default_subtitle_mode": cap.default_subtitle_mode,
        "title_max_len": cap.title_max_len,
        "description_max_len": cap.description_max_len,
        "max_tags": cap.max_tags,
        "tag_max_len": cap.tag_max_len,
        "tags_total_max_len": cap.tags_total_max_len,
        "cover_max_bytes": cap.cover_max_bytes,
        "supports_cover": cap.supports_cover,
        "supports_categories": cap.supports_categories,
        "supports_native_subtitle": cap.supports_native_subtitle,
        "requires_h264": cap.requires_h264,
        "supports_copyright": cap.supports_copyright,
        "categories": get_categories(settings, platform),
    }
