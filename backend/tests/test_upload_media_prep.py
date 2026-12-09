"""媒体封装、SRT→ASS 样式转换、Windows 路径安全硬字幕烧录与 H.264 兼容转码测试。"""
from __future__ import annotations

from pathlib import Path
from threading import Event

import pytest

from app.config import Settings, UploadCfg
from app.uploader import media_prep
from app.uploader.base import UploadError

SAMPLE_SRT = "1\n00:00:01,000 --> 00:00:03,500\nHello {world}\nSecond line\n"


class TestSrtToAss:
    def test_generates_landscape_and_portrait_playres(self):
        ass_land = media_prep.srt_to_ass(SAMPLE_SRT, font_size=24, margin_v=30, width=1920, height=1080)
        assert "PlayResX: 1280" in ass_land
        assert "PlayResY: 720" in ass_land
        assert r"Hello \{world\}\NSecond line" in ass_land

        ass_port = media_prep.srt_to_ass(SAMPLE_SRT, font_size=22, margin_v=28, width=1080, height=1920)
        assert "PlayResX: 720" in ass_port
        assert "PlayResY: 1280" in ass_port

    def test_invalid_srt_raises_upload_error(self):
        with pytest.raises(UploadError) as exc_info:
            media_prep.srt_to_ass("no timestamps here", font_size=22, margin_v=28)
        assert exc_info.value.code == "invalid_media"


class TestPrepareMedia:
    def test_burn_in_uses_ascii_cwd_filter_and_transcodes(self, tmp_path, monkeypatch):
        src = tmp_path / "source.mp4"
        src.write_bytes(b"fake-mp4")
        cover = tmp_path / "thumb.jpg"
        cover.write_bytes(b"jpg-bytes")
        work_dir = tmp_path / "work"

        captured: dict = {}

        monkeypatch.setattr(media_prep, "run_ffprobe", lambda p: {
            "streams": [{"codec_type": "video", "codec_name": "hevc", "width": 1920, "height": 1080},
                        {"codec_type": "audio", "codec_name": "aac"}],
            "format": {"duration": "10.0"},
        })

        def fake_progress(cmd, *, cwd, duration_ms, timeout, cancel, on_progress=None):
            captured["cmd"] = cmd
            captured["cwd"] = cwd
            if on_progress:
                on_progress(0.5)
            # 写出 tmp_mp4 模拟 ffmpeg 产物
            Path(cmd[-1]).write_bytes(b"burned-mp4")

        monkeypatch.setattr(media_prep, "_run_ffmpeg_progress", fake_progress)

        res = media_prep.prepare_media(
            source_video=src,
            source_subtitle_text=SAMPLE_SRT,
            source_cover=cover,
            subtitle_mode="burn_in",
            platform="douyin",
            work_dir=work_dir,
            settings=Settings(upload=UploadCfg(burn_in_font_size=24, burn_in_margin_v=32)),
            cancel=Event(),
        )
        assert res.burned_in is True
        assert res.transcoded is True
        assert res.video_path == work_dir / "prepared.mp4"
        assert (work_dir / "sub.ass").is_file()
        assert captured["cwd"] == work_dir
        assert "ass=sub.ass" in captured["cmd"]
        assert res.cover_path == work_dir / "cover.jpg"

    def test_hevc_for_douyin_without_subtitles_still_transcodes_to_h264(self, tmp_path, monkeypatch):
        src = tmp_path / "hevc.mp4"
        src.write_bytes(b"hevc")
        work_dir = tmp_path / "work2"

        monkeypatch.setattr(media_prep, "run_ffprobe", lambda p: {
            "streams": [{"codec_type": "video", "codec_name": "hevc", "width": 1080, "height": 1920}],
            "format": {"duration": "8.0"},
        })

        def fake_progress(cmd, *, cwd, duration_ms, timeout, cancel, on_progress=None):
            Path(cmd[-1]).write_bytes(b"h264-mp4")

        monkeypatch.setattr(media_prep, "_run_ffmpeg_progress", fake_progress)
        monkeypatch.setattr(media_prep.loc_media, "extract_video_frame", lambda *a, **kw: None)

        res = media_prep.prepare_media(
            source_video=src,
            source_subtitle_text="",
            source_cover=None,
            subtitle_mode="none",
            platform="tiktok",
            work_dir=work_dir,
            settings=Settings(),
            cancel=Event(),
        )
        assert res.transcoded is True
        assert res.burned_in is False
        assert res.video_codec == "h264"

    def test_native_subtitle_zero_copy_for_bilibili(self, tmp_path, monkeypatch):
        src = tmp_path / "video.mp4"
        src.write_bytes(b"mp4")
        cover = tmp_path / "cover.jpg"
        cover.write_bytes(b"cover")
        work_dir = tmp_path / "work3"

        monkeypatch.setattr(media_prep, "run_ffprobe", lambda p: {
            "streams": [{"codec_type": "video", "codec_name": "hevc", "width": 1920, "height": 1080}],
            "format": {"duration": "5.0"},
        })
        monkeypatch.setattr(
            media_prep,
            "_run_ffmpeg_progress",
            lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not transcode for bilibili native")),
        )

        res = media_prep.prepare_media(
            source_video=src,
            source_subtitle_text=SAMPLE_SRT,
            source_cover=cover,
            subtitle_mode="native",
            platform="bilibili",
            work_dir=work_dir,
            settings=Settings(),
            cancel=Event(),
        )
        assert res.transcoded is False
        assert res.video_path == src
        assert res.subtitle_path == work_dir / "subtitles.srt"
        assert "Hello {world}" in res.subtitle_path.read_text(encoding="utf-8")
