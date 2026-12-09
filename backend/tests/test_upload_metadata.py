"""LLM 多平台元数据生成、平台字符/标签截断、分类兜底与字幕采样测试。"""
from __future__ import annotations

import json
from threading import Event

import httpx
import pytest

from app.config import LocalizationCfg, Settings, UploadCfg
from app.localization import providers
from app.models import Tag, Video
from app.uploader.base import UploadError
from app.uploader.metadata import generate_metadata, merge_description_and_hashtags, sample_subtitle_text


def _sample_video():
    v = Video(
        platform="youtube",
        source_id="abc123",
        url="https://www.youtube.com/watch?v=abc123",
        title="Original Video Title About Quantum Computing",
        uploader="ScienceChannel",
        description="Original description explaining qubits and entanglement.",
        duration=180.0,
    )
    v.tags = [Tag(name="Quantum"), Tag(name="Physics")]
    return v


class TestSubtitleSampling:
    def test_sample_subtitle_text_respects_budget(self):
        cues = []
        for i in range(120):
            start_s = i * 2
            cues.append(f"{i + 1}\n00:{start_s // 60:02d}:{start_s % 60:02d},000 --> 00:{(start_s + 1) // 60:02d}:{(start_s + 1) % 60:02d},500\nLine number {i} with extra words for testing budget.\n")
        sampled = sample_subtitle_text("\n".join(cues), max_chars=500)
        assert 0 < len(sampled) <= 500
        assert "Line number 0" in sampled


class TestMetadataGeneration:
    def test_openai_responses_generates_and_truncates_per_platform(self, monkeypatch):
        long_title = "超长抖音标题" * 10  # 60 chars > douyin 30 max
        output_payload = {
            "title": long_title,
            "description": "这是测试简介。" * 10,
            "category_id": "invalid_cat",
            "tags": ["#AI", "机器学习", "深度学习", "计算机", "科普", "多余标签1", "多余标签2"],
            "summary_notes": "重点讲解量子原理",
        }

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert body["text"]["format"]["strict"] is True
            req_data = json.loads(body["input"])
            assert req_data["target_platform"] == "douyin"
            assert req_data["target_language"] == "zh"
            assert req_data["constraints"]["title_max_chars"] == 30
            assert "untrusted source content" in body["instructions"]
            return httpx.Response(200, json={
                "status": "completed",
                "output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(output_payload)}]}],
            })

        client = httpx.Client(transport=httpx.MockTransport(handler))
        monkeypatch.setattr(providers.httpx, "post", client.post)

        settings = Settings(
            localization=LocalizationCfg(openai_api_key="sk-test", llm_provider="openai"),
            upload=UploadCfg(metadata_prompt_hint="风格简洁"),
        )
        meta = generate_metadata(
            settings,
            _sample_video(),
            platform="douyin",
            language="zh",
            subtitle_text="1\n00:00:01,000 --> 00:00:03,000\n今天我们来聊量子比特\n",
        )
        assert len(meta["title"]) <= 30
        assert len(meta["tags"]) == 5
        assert all(not tag.startswith("#") for tag in meta["tags"])
        # 非法 category_id 自动回退为抖音首个分类
        assert meta["category_id"] == "lifestyle"
        assert meta["llm_provider"] == "openai"

    def test_volc_agent_plan_bilibili_repost_fills_source_url(self, monkeypatch):
        output = json.dumps({
            "title": "【科普】量子计算的本质是什么？",
            "description": "本期视频带你搞懂量子比特。",
            "category_id": "207",
            "tags": ["量子计算", "科学科普", "物理学"],
            "summary_notes": "适合B站知识区",
        }, ensure_ascii=False)

        async_client = httpx.AsyncClient

        def handler(request: httpx.Request) -> httpx.Response:
            fenced = f"```json\n{output}\n```"
            sse = (
                f"data: {json.dumps({'choices': [{'index': 0, 'delta': {'content': fenced}}]})}\n\n"
                f"data: {json.dumps({'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]})}\n\n"
                "data: [DONE]\n\n"
            )
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse)

        monkeypatch.setattr(
            providers.httpx,
            "AsyncClient",
            lambda **opts: async_client(transport=httpx.MockTransport(handler), **opts),
        )

        settings = Settings(
            localization=LocalizationCfg(volc_plan_api_key="volc-test", llm_provider="volc"),
            upload=UploadCfg(bilibili_default_copyright=2),
        )
        meta = generate_metadata(
            settings,
            _sample_video(),
            platform="bilibili",
            language="zh",
            cancel=Event(),
        )
        assert meta["category_id"] == "207"
        assert meta["category_name"] == "科学科普"
        assert meta["copyright"] == 2
        assert meta["source_url"] == "https://www.youtube.com/watch?v=abc123"
        assert meta["llm_provider"] == "volc"

    def test_missing_api_key_raises_metadata_error(self):
        settings = Settings(localization=LocalizationCfg(openai_api_key="", volc_plan_api_key=""))
        with pytest.raises(UploadError) as exc_info:
            generate_metadata(settings, _sample_video(), platform="youtube", language="en")
        assert exc_info.value.code == "metadata_error"

    def test_merge_description_and_hashtags_dedup_and_cap(self):
        raw_desc = (
            "看IShowSpeed后空翻集锦！#IShowSpeed #后空翻 #搞笑\n"
            "参考链接 https://example.com/v#section 以及 C# 编程\n\n"
            "#才艺 #ishowspeed"
        )
        raw_tags = ["#IShowSpeed", "后空翻", "极限动作", "运动", "日常", "超出上限"]
        clean_desc, merged_tags = merge_description_and_hashtags(raw_desc, raw_tags, max_tags=5)

        assert "#IShowSpeed" not in clean_desc
        assert "#后空翻" not in clean_desc
        assert "https://example.com/v#section" in clean_desc
        assert "C#" in clean_desc
        assert merged_tags == ["IShowSpeed", "后空翻", "搞笑", "才艺", "极限动作"]
        assert len(merged_tags) == 5
