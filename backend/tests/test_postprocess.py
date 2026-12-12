from pathlib import Path

from app.downloader.postprocess import _is_auto, _lang_of, parse_fps, srt_to_vtt


class TestLangOf:
    def test_normal(self):
        assert _lang_of(Path("BV1xx.zh-Hans.srt")) == "zh-Hans"
        assert _lang_of(Path("abc.en.srt")) == "en"

    def test_no_lang(self):
        assert _lang_of(Path("BV1xx.srt")) == "und"

    def test_regex_bounds(self):
        assert _lang_of(Path("video.x.srt")) == "und"
        assert _lang_of(Path("video." + "a" * 20 + ".srt")) == "a" * 20
        assert _lang_of(Path("video." + "a" * 21 + ".srt")) == "und"


class TestIsAuto:
    def test_manual_wins(self):
        info = {"subtitles": {"en": []}, "automatic_captions": {"en": []}}
        assert _is_auto("en", info) is False

    def test_auto_only(self):
        info = {"subtitles": {}, "automatic_captions": {"zh-Hans": []}}
        assert _is_auto("zh-Hans", info) is True
        assert _is_auto("zh", info) is True

    def test_neither(self):
        assert _is_auto("ja", {"subtitles": {}, "automatic_captions": {}}) is False


class TestParseFps:
    def test_fraction(self):
        assert parse_fps("30000/1001") == 29.97

    def test_integer(self):
        assert parse_fps("30/1") == 30.0

    def test_garbage(self):
        assert parse_fps(None) == 0.0
        assert parse_fps("N/A") == 0.0


class TestSrtToVtt:
    def test_conversion(self):
        srt = "1\n00:00:01,000 --> 00:00:02,500\n你好\n"
        vtt = srt_to_vtt(srt)
        assert vtt.startswith("WEBVTT")
        assert "00:00:01.000 --> 00:00:02.500" in vtt
        assert "," not in vtt.split("-->")[1].split("\n")[0]


class TestTranscodeTimeout:
    """转码超时按片长放宽：固定 2 小时会让慢 CPU 上的长视频白跑两小时后失败。"""

    def test_scales_with_duration(self):
        from app.downloader.postprocess import transcode_timeout

        assert transcode_timeout({"format": {"duration": "60.5"}}) == 7200  # 短片保底
        assert transcode_timeout({"format": {"duration": "10800"}}) == 108000  # 3 小时片长
        assert transcode_timeout({"format": {"duration": "N/A"}}) == 7200
        assert transcode_timeout({}) == 7200

    def test_ensure_mp4_passes_scaled_timeout(self, monkeypatch, tmp_path):
        from app.downloader import encoders
        from app.downloader import postprocess as pp

        probe = {"streams": [{"codec_type": "video", "codec_name": "h264"},
                             {"codec_type": "audio", "codec_name": "aac"}],
                 "format": {"duration": "10800"}}
        seen = {}

        def fake_ffmpeg(cmd, cancel=None, timeout=7200):
            seen["timeout"] = timeout
            open(cmd[-1], "wb").close()

        monkeypatch.setattr(pp, "run_ffprobe", lambda p: probe)
        monkeypatch.setattr(pp, "_run_ffmpeg", fake_ffmpeg)
        monkeypatch.setattr(encoders, "detect_hevc_encoder", lambda pref="auto": "libx265")
        _, action = pp.ensure_mp4(tmp_path / "src.mp4", tmp_path / "out", "h265")
        assert action == "transcode" and seen["timeout"] == 108000


class TestArchivedMetadata:
    def test_drops_transient_download_data(self):
        import json

        from app.downloader.postprocess import archived_metadata

        info = {
            "id": "x", "title": "T", "tags": ["a"], "chapters": [{"title": "c"}],
            "formats": [{"url": "https://cdn.example/x?sig=1"}] * 50,
            "automatic_captions": {"en": [{"url": "https://cdn.example/sub"}]},
            "requested_downloads": [{"filepath": "/tmp/x.mp4"}],
            "http_headers": {"User-Agent": "x"}, "url": "https://cdn.example/x?sig=1",
            "_type": "video", "_version": {"version": "2026.08.19"},
        }
        kept = json.loads(archived_metadata(info))
        assert kept == {"id": "x", "title": "T", "tags": ["a"], "chapters": [{"title": "c"}]}


class TestIngestRecovery:
    """入库提交失败（并发撞唯一约束）：回收已移动文件，关联抢先入库的条目。"""

    def test_conflict_rolls_back_files_and_links_existing(self, monkeypatch, tmp_path, library_file):
        from app.config import get_settings
        from app.db import get_sessionmaker
        from app.downloader import postprocess as pp
        from app.downloader.ytdlp import RawDownload
        from app.models import DownloadTask, Video

        settings = get_settings()
        sm = get_sessionmaker()

        def fake_ensure_mp4(src, out_dir, *a, **k):
            # 模拟并发赢家：转码期间另一任务抢先入库同 platform+source_id
            out_dir.mkdir(parents=True, exist_ok=True)
            f = out_dir / "final.mp4"
            f.write_bytes(b"x" * 8)
            with sm() as s:
                s.add(Video(platform="bilibili", source_id="sid-dup", video_path=library_file))
                s.commit()
            return f, "remux"

        monkeypatch.setattr(pp, "ensure_mp4", fake_ensure_mp4)
        monkeypatch.setattr(pp, "run_ffprobe", lambda p: {"streams": [], "format": {}})

        raw = RawDownload(ok=True, info={"id": "sid-dup", "title": "T", "uploader": "UP"},
                          media_path=tmp_path / "src.mp4", temp_dir=tmp_path)
        task = DownloadTask(url="https://www.bilibili.com/video/BV1xx411c7mD",
                            platform="bilibili")
        with sm() as session:
            video, created = pp.ingest(raw, task, session, settings)
            assert created is False
            assert video.source_id == "sid-dup"
        # 不留孤儿文件：库目录中的产物已被回收
        assert not (settings.videos_dir / "bilibili" / "UP").exists()

    def test_single_part_p1_id_links_existing_entry(self, monkeypatch, tmp_path, library_file):
        """同一单 P 视频先以 BVxxx 入库，再经 ?p=1 链接下载得到 BVxxx_p1：关联已有条目，不重复入库。"""
        from app.config import get_settings
        from app.db import get_sessionmaker
        from app.downloader import postprocess as pp
        from app.downloader.ytdlp import RawDownload
        from app.models import DownloadTask, Video

        def must_not_postprocess(*a, **k):
            raise AssertionError("已在库中的视频不应再做后处理")

        monkeypatch.setattr(pp, "ensure_mp4", must_not_postprocess)
        sm = get_sessionmaker()
        with sm() as s:
            existing = Video(platform="bilibili", source_id="BV1EQUIV0001", video_path=library_file)
            s.add(existing)
            s.commit()
            vid = existing.id
        raw = RawDownload(ok=True, info={"id": "BV1EQUIV0001_p1", "title": "T"},
                          media_path=tmp_path / "x.mp4", temp_dir=tmp_path)
        task = DownloadTask(url="https://www.bilibili.com/video/BV1EQUIV0001?p=1", platform="bilibili")
        try:
            with sm() as session:
                video, created = pp.ingest(raw, task, session, get_settings())
                assert created is False and video.id == vid
        finally:
            with sm() as s:
                s.delete(s.get(Video, vid))
                s.commit()


def test_ingest_reserves_entire_bundle_and_repairs_missing_media(tmp_path, monkeypatch):
    from app.config import Settings
    from app.db import get_sessionmaker
    from app.downloader import postprocess as pp
    from app.downloader.ytdlp import RawDownload
    from app.models import DownloadTask, Video

    settings = Settings(library={"root": str(tmp_path), "name_template": "{title}"})
    monkeypatch.setattr(pp, "ensure_mp4", lambda source, *args, **kw: (source, "remux"))
    monkeypatch.setattr(pp, "run_ffprobe", lambda _: {})
    task = DownloadTask(url="example", platform="youtube")

    def run(session, name, value):
        source = tmp_path / f"{name}-{value}.mp4"
        source.write_bytes(value.encode())
        sub = source.with_suffix(".en.srt")
        sub.write_text(value, encoding="utf8")
        raw = RawDownload(ok=True, media_path=source, temp_dir=tmp_path, subtitle_files=[sub],
                          info={"id": name, "title": "Shared", "uploader": "UP", "tags": [name]})
        return pp.ingest(raw, task, session, settings)[0]

    with get_sessionmaker()() as session:
        first = run(session, "first", "original")
        first_path = tmp_path / first.video_path
        assert first_path.read_bytes() == b"original"
        first_path.unlink()
        second = run(session, "second", "other")
        assert first.video_path != second.video_path
        assert not first_path.exists()
        assert (tmp_path / second.video_path).read_bytes() == b"other"
        sid = first.subtitles[0].id
        repaired = run(session, "first", "recovered")
        assert repaired.id == first.id
        assert (tmp_path / repaired.video_path).read_bytes() == b"recovered"
        assert (repaired.subtitles[0].id, repaired.subtitles[0].content) == (sid, "original")
        assert repaired.tags[0].name == "first"
        assert session.query(Video).filter_by(video_path=repaired.video_path).count() == 1
        session.delete(first)
        session.delete(second)
        session.commit()


def test_rollback_does_not_own_an_existing_file(tmp_path):
    import pytest
    from app.downloader.postprocess import _install_file

    source = tmp_path / "new"
    target = tmp_path / "existing"
    source.write_bytes(b"new")
    target.write_bytes(b"winner")
    owned = []
    with pytest.raises(FileExistsError):
        _install_file(source, target, owned)
    assert owned == [] and target.read_bytes() == b"winner"
