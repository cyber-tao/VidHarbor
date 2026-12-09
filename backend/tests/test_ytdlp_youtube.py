"""yt-dlp YouTube JS 运行时探测与 cookies 失效/SABR 自动回退测试。"""
from __future__ import annotations

import yt_dlp

from app.config import DownloadCfg, Settings
from app.downloader import ytdlp as ytdlp_mod


class TestJsRuntimeDetection:
    def test_detect_js_runtimes_maps_available_binaries(self, monkeypatch):
        mapping = {
            "deno": None,
            "node": r"C:\node\node.exe",
            "bun": r"C:\bun\bun.exe",
            "quickjs": None,
            "qjs": r"C:\qjs\qjs.exe",
        }
        monkeypatch.setattr(ytdlp_mod.shutil, "which", lambda cmd: mapping.get(cmd))
        res = ytdlp_mod._detect_js_runtimes()
        assert res == {
            "node": {"path": r"C:\node\node.exe"},
            "bun": {"path": r"C:\bun\bun.exe"},
            "quickjs": {"path": r"C:\qjs\qjs.exe"},
        }


class TestYoutubeCookieFallback:
    def test_retries_without_cookies_on_reload_error_and_clears_partial_files(self, tmp_path, monkeypatch):
        cookie_file = tmp_path / "youtube.txt"
        cookie_file.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
        temp_dir = tmp_path / "dl"
        media_file = temp_dir / "JoN45Vqz6F8.mp4"

        monkeypatch.setattr(ytdlp_mod, "_detect_js_runtimes", lambda: {"node": {"path": "node"}})
        calls: list[dict] = []

        class FakeYDL:
            def __init__(self, opts):
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def extract_info(self, url, download=True):
                calls.append(dict(self.opts))
                if "cookiefile" in self.opts:
                    (temp_dir / "stale.part").write_bytes(b"partial")
                    raise yt_dlp.utils.DownloadError("ERROR: [youtube] JoN45Vqz6F8: The page needs to be reloaded.")
                assert not (temp_dir / "stale.part").exists()
                media_file.write_bytes(b"mp4-bytes")
                return {
                    "id": "JoN45Vqz6F8",
                    "requested_downloads": [{"filepath": str(media_file)}],
                }

        monkeypatch.setattr(ytdlp_mod.yt_dlp, "YoutubeDL", FakeYDL)
        settings = Settings(download=DownloadCfg(cookies_file=str(cookie_file)))
        res = ytdlp_mod.ytdlp_download(
            "https://www.youtube.com/watch?v=JoN45Vqz6F8",
            settings,
            temp_dir,
            platform="youtube",
        )
        assert res.ok is True
        assert len(calls) == 2
        assert "cookiefile" in calls[0]
        assert calls[0]["js_runtimes"] == {"node": {"path": "node"}}
        assert "cookiefile" not in calls[1]

    def test_does_not_fallback_on_bot_or_private_errors(self, tmp_path, monkeypatch):
        cookie_file = tmp_path / "youtube.txt"
        cookie_file.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
        temp_dir = tmp_path / "dl2"
        calls: list[dict] = []

        class FakeYDL:
            def __init__(self, opts):
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def extract_info(self, url, download=True):
                calls.append(dict(self.opts))
                raise yt_dlp.utils.DownloadError("ERROR: [youtube] xyz: Sign in to confirm you're not a bot")

        monkeypatch.setattr(ytdlp_mod.yt_dlp, "YoutubeDL", FakeYDL)
        settings = Settings(download=DownloadCfg(cookies_file=str(cookie_file)))
        res = ytdlp_mod.ytdlp_download(
            "https://www.youtube.com/watch?v=xyz",
            settings,
            temp_dir,
            platform="youtube",
        )
        assert res.ok is False
        assert len(calls) == 1
        assert "Sign in to confirm" in res.error
