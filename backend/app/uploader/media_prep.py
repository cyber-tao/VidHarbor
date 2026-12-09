"""媒体与字幕资产解析、ASS 硬字幕烧录（Windows 路径安全）、H.264 兼容转码与封面归一化。"""
from __future__ import annotations

import logging
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path

from ..config import Settings
from ..downloader.postprocess import _first_stream, _run_ffmpeg, _transcode_limiter, run_ffprobe, transcode_timeout
from ..localization import media as loc_media
from ..localization.pipeline import safe_media_path
from ..localization.timeline import format_subtitles, parse_subtitles
from ..localization.worker import artifact_dir
from ..models import LocalizationTask, Subtitle, Video
from .base import PreparedMedia, UploadCancelled, UploadError
from .catalogs import get_capabilities

log = logging.getLogger("vidharbor.uploader.media_prep")


def _safe_optional_file(root: Path, relative_path: str) -> Path | None:
    if not relative_path:
        return None
    try:
        return safe_media_path(root, relative_path)
    except (ValueError, OSError):
        return None


def resolve_upload_assets(
    settings: Settings,
    session,
    video: Video,
    *,
    localization_task_id: int | None,
    subtitle_id: int | None,
    video_source: str,
    subtitle_source: str,
    subtitle_mode: str,
    language: str,
) -> tuple[Path, Path | None, str, Path | None]:
    """解析上传所需的视频、字幕（路径与文本）及封面，严格校验位于 library_root 内。"""
    loc_task: LocalizationTask | None = None
    if localization_task_id is not None:
        loc_task = session.get(LocalizationTask, localization_task_id)
        if loc_task is None or loc_task.video_id != video.id or loc_task.status == "deleted":
            raise UploadError("invalid_media", "选择的本地化任务不存在或不属于该视频")

    if video_source == "localized_dub":
        if loc_task is None:
            raise UploadError("invalid_media", "选择本地化配音视频时必须指定本地化任务")
        if loc_task.status != "completed":
            raise UploadError("invalid_media", "所选本地化任务尚未完成，无法上传配音视频")
        dub_path = artifact_dir(settings, loc_task) / "dub.mp4"
        try:
            rel_dub = str(dub_path.relative_to(settings.library_root))
        except ValueError as exc:
            raise UploadError("invalid_media", "本地化配音文件路径越界") from exc
        try:
            source_video = safe_media_path(settings.library_root, rel_dub)
        except (ValueError, OSError) as exc:
            raise UploadError("invalid_media", "本地化配音视频文件不存在（该任务可能仅生成了字幕）") from exc
    else:
        try:
            source_video = safe_media_path(settings.library_root, video.video_path)
        except (ValueError, OSError) as exc:
            raise UploadError("invalid_media", "原视频文件缺失或不可用") from exc

    subtitle_path: Path | None = None
    subtitle_text = ""

    if subtitle_source == "localized" and loc_task is not None:
        if loc_task.status != "completed":
            raise UploadError("invalid_media", "所选本地化字幕任务尚未完成")
        srt_candidate = artifact_dir(settings, loc_task) / "subtitles.srt"
        try:
            rel_srt = str(srt_candidate.relative_to(settings.library_root))
            subtitle_path = safe_media_path(settings.library_root, rel_srt)
            subtitle_text = subtitle_path.read_text(encoding="utf-8", errors="replace")
        except (ValueError, OSError) as exc:
            if subtitle_mode in ("native", "burn_in"):
                raise UploadError("invalid_media", "未找到所选本地化任务的 SRT 字幕文件") from exc
    elif subtitle_source == "library" and subtitle_id is not None:
        sub_row = session.get(Subtitle, subtitle_id)
        if sub_row is None or sub_row.video_id != video.id:
            raise UploadError("invalid_media", "所选库内字幕不存在或不属于该视频")
        if sub_row.file_path:
            subtitle_path = _safe_optional_file(settings.library_root, sub_row.file_path)
        subtitle_text = (sub_row.content or "").strip()
        if not subtitle_text and subtitle_path is not None:
            subtitle_text = subtitle_path.read_text(encoding="utf-8", errors="replace")
    elif subtitle_source != "none":
        # 自动回退匹配同语言库内字幕，方便预览与 LLM 生成
        if loc_task is not None and loc_task.status == "completed":
            srt_candidate = artifact_dir(settings, loc_task) / "subtitles.srt"
            try:
                rel_srt = str(srt_candidate.relative_to(settings.library_root))
                subtitle_path = safe_media_path(settings.library_root, rel_srt)
                subtitle_text = subtitle_path.read_text(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass
        if not subtitle_text and video.subtitles:
            norm_lang = (language or "").lower().split("-", 1)[0]
            matched = next(
                (s for s in video.subtitles if (s.lang or "").lower().split("-", 1)[0] == norm_lang),
                video.subtitles[0],
            )
            subtitle_text = (matched.content or "").strip()
            if matched.file_path:
                subtitle_path = _safe_optional_file(settings.library_root, matched.file_path)

    if subtitle_mode in ("native", "burn_in") and not subtitle_text.strip():
        raise UploadError("invalid_media", "当前字幕模式需要可用字幕内容，请先选择字幕或切换为「无字幕」")

    cover_path = _safe_optional_file(settings.library_root, video.thumbnail_path)
    return source_video, subtitle_path, subtitle_text, cover_path


def _ass_timestamp(ms: int) -> str:
    cs_total = max(0, int(round(ms / 10)))
    secs, cs = divmod(cs_total, 100)
    mins, secs = divmod(secs, 60)
    hours, mins = divmod(mins, 60)
    return f"{hours}:{mins:02d}:{secs:02d}.{cs:02d}"


def _escape_ass_text(text: str) -> str:
    escaped = text.replace("\\", r"\\").replace("{", r"\{").replace("}", r"\}")
    lines = [line.strip() for line in escaped.splitlines() if line.strip()]
    return r"\N".join(lines)


def srt_to_ass(
    srt_text: str,
    *,
    font_size: int = 22,
    margin_v: int = 28,
    width: int = 1920,
    height: int = 1080,
) -> str:
    """将 SRT 文本转换为兼容中日韩字体的 ASS 字幕，支持横屏与竖屏比例自适应。"""
    cues = parse_subtitles(srt_text, 24 * 3600 * 1000)
    if not cues:
        raise UploadError("invalid_media", "字幕内容为空或格式无效，无法压制硬字幕")

    w = max(1, int(width or 1920))
    h = max(1, int(height or 1080))
    if h > w:
        play_x = 720
        play_y = max(720, round(720 * h / w))
    else:
        play_y = 720
        play_x = max(720, round(720 * w / h))

    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {play_x}\n"
        f"PlayResY: {play_y}\n"
        "ScaledBorderAndShadow: yes\n"
        "WrapStyle: 0\n"
        "\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Default,Noto Sans CJK SC,{int(font_size)},&H00FFFFFF,&H000000FF,&H00000000,&H66000000,"
        f"0,0,0,0,100,100,0,0,1,2.2,0.8,2,28,28,{int(margin_v)},1\n"
        "\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    events = []
    for cue in cues:
        dialogue = _escape_ass_text(cue["text"])
        if not dialogue:
            continue
        start = _ass_timestamp(cue["start_ms"])
        end = _ass_timestamp(cue["end_ms"])
        events.append(f"Dialogue: 0,{start},{end},Default,,0,0,0,,{dialogue}")
    if not events:
        raise UploadError("invalid_media", "字幕内容为空，无法生成硬字幕轨道")
    return header + "\n".join(events) + "\n"


def _run_ffmpeg_progress(
    cmd: list[str],
    *,
    cwd: Path,
    duration_ms: int,
    timeout: int,
    cancel: threading.Event,
    on_progress: Callable[[float], None] | None = None,
) -> None:
    """运行带 `-progress pipe:1` 的 ffmpeg 子进程，流式解析 out_time_ms 并支持即时取消。"""
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as errf:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=errf,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        start = time.monotonic()
        assert proc.stdout is not None
        try:
            while True:
                if cancel.is_set():
                    proc.kill()
                    proc.wait()
                    raise UploadCancelled()
                if time.monotonic() - start > timeout:
                    proc.kill()
                    proc.wait()
                    raise RuntimeError(f"ffmpeg 处理超时（>{timeout}s）")
                line = proc.stdout.readline()
                if not line:
                    if proc.poll() is not None:
                        break
                    time.sleep(0.1)
                    continue
                if duration_ms > 0 and line.startswith(("out_time_us=", "out_time_ms=")):
                    _, _, val = line.strip().partition("=")
                    try:
                        micros = int(val)
                        # ffmpeg `-progress` 输出的 out_time_ms 实际单位是微秒
                        frac = max(0.0, min(0.99, micros / (duration_ms * 1000.0)))
                        if on_progress is not None:
                            on_progress(frac)
                    except ValueError:
                        pass
            code = proc.wait()
        except BaseException:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            raise
        errf.seek(0)
        err = errf.read()
    if code != 0:
        raise UploadError("invalid_media", f"ffmpeg 封装失败: {err.strip()[-800:]}")


def _prepare_cover(
    *,
    source_cover: Path | None,
    video_path: Path,
    duration_ms: int,
    max_bytes: int,
    work_dir: Path,
    cancel: threading.Event,
) -> Path | None:
    out_cover = work_dir / "cover.jpg"
    if source_cover is not None and source_cover.is_file():
        if source_cover.suffix.lower() in (".jpg", ".jpeg") and source_cover.stat().st_size <= max_bytes:
            shutil.copy2(source_cover, out_cover)
            return out_cover
        for quality in (3, 5, 8, 12):
            tmp = work_dir / ".cover.tmp.jpg"
            tmp.unlink(missing_ok=True)
            _run_ffmpeg([
                "ffmpeg", "-nostdin", "-hide_banner", "-y", "-loglevel", "error",
                "-i", str(source_cover), "-frames:v", "1",
                "-vf", "scale='min(1280,iw)':-2", "-q:v", str(quality), str(tmp),
            ], cancel=cancel)
            if tmp.is_file() and tmp.stat().st_size <= max_bytes:
                tmp.replace(out_cover)
                return out_cover
            if tmp.is_file() and quality == 12:
                tmp.replace(out_cover)
                return out_cover
    stamp_ms = max(500, int(duration_ms * 0.15)) if duration_ms > 1000 else 0
    try:
        loc_media.extract_video_frame(video_path, stamp_ms, out_cover, cancel, width=1280, quality=4)
        return out_cover if out_cover.is_file() else None
    except UploadCancelled:
        raise
    except Exception as exc:  # noqa: BLE001
        log.warning("自动提取视频封面失败（跳过封面）: %s", exc)
        return None


def prepare_media(
    *,
    source_video: Path,
    source_subtitle_text: str,
    source_cover: Path | None,
    subtitle_mode: str,
    platform: str,
    work_dir: Path,
    settings: Settings,
    cancel: threading.Event,
    on_progress: Callable[[float], None] | None = None,
) -> PreparedMedia:
    """准备最终待上传的 MP4 视频、外挂字幕文件与封面图片。"""
    if cancel.is_set():
        raise UploadCancelled()

    cap = get_capabilities(platform)
    probe = run_ffprobe(source_video)
    v_stream = _first_stream(probe, "video")
    a_stream = _first_stream(probe, "audio")
    if v_stream is None:
        raise UploadError("invalid_media", "源文件中没有视频流")

    video_codec = str(v_stream.get("codec_name") or "").lower()
    width = int(v_stream.get("width") or 1920)
    height = int(v_stream.get("height") or 1080)
    try:
        duration_sec = float((probe.get("format") or {}).get("duration") or v_stream.get("duration") or 0)
    except (TypeError, ValueError):
        duration_sec = 0.0
    duration_ms = max(0, round(duration_sec * 1000))

    work_dir.mkdir(parents=True, exist_ok=True)
    need_burn = subtitle_mode == "burn_in" and bool(source_subtitle_text.strip())
    need_h264 = cap.requires_h264 and video_codec not in ("h264", "avc1")

    prepared_video = source_video
    transcoded = False
    burned_in = False

    if need_burn or need_h264:
        out_mp4 = work_dir / "prepared.mp4"
        tmp_mp4 = work_dir / ".prepared.tmp.mp4"
        tmp_mp4.unlink(missing_ok=True)

        cmd = [
            "ffmpeg", "-nostdin", "-hide_banner", "-y", "-loglevel", "error",
            "-i", str(source_video.resolve()),
        ]
        if need_burn:
            ass_text = srt_to_ass(
                source_subtitle_text,
                font_size=settings.upload.burn_in_font_size,
                margin_v=settings.upload.burn_in_margin_v,
                width=width,
                height=height,
            )
            # 在 work_dir 下使用纯 ASCII 短文件名，避免 Windows 盘符冒号破坏 ffmpeg ass 滤镜解析
            (work_dir / "sub.ass").write_text(ass_text, encoding="utf-8")
            cmd += ["-vf", "ass=sub.ass"]
            burned_in = True

        cmd += ["-c:v", "libx264", "-crf", "18", "-preset", "medium", "-pix_fmt", "yuv420p"]
        if a_stream is None:
            cmd += ["-an"]
        elif str(a_stream.get("codec_name") or "").lower() == "aac":
            cmd += ["-c:a", "copy"]
        else:
            cmd += ["-c:a", "aac", "-b:a", "192k"]

        cmd += ["-movflags", "+faststart", "-progress", "pipe:1", str(tmp_mp4.resolve())]

        with _transcode_limiter.slot(cancel=cancel):
            _run_ffmpeg_progress(
                cmd,
                cwd=work_dir,
                duration_ms=duration_ms,
                timeout=transcode_timeout(probe),
                cancel=cancel,
                on_progress=on_progress,
            )
        if not tmp_mp4.is_file():
            raise UploadError("invalid_media", "ffmpeg 未生成目标 MP4 文件")
        tmp_mp4.replace(out_mp4)
        prepared_video = out_mp4
        transcoded = True
        video_codec = "h264"

    subtitle_path: Path | None = None
    if subtitle_mode == "native" and source_subtitle_text.strip():
        cues = parse_subtitles(source_subtitle_text, max(duration_ms, 24 * 3600 * 1000))
        normalized_srt = format_subtitles(cues, vtt=False) if cues else source_subtitle_text.strip() + "\n"
        subtitle_path = work_dir / "subtitles.srt"
        subtitle_path.write_text(normalized_srt, encoding="utf-8")

    cover_path = None
    if cap.supports_cover:
        cover_path = _prepare_cover(
            source_cover=source_cover,
            video_path=prepared_video,
            duration_ms=duration_ms,
            max_bytes=cap.cover_max_bytes,
            work_dir=work_dir,
            cancel=cancel,
        )

    if on_progress is not None:
        on_progress(1.0)

    return PreparedMedia(
        video_path=prepared_video,
        subtitle_path=subtitle_path,
        subtitle_text=source_subtitle_text,
        cover_path=cover_path,
        video_codec=video_codec,
        duration_ms=duration_ms,
        width=width,
        height=height,
        transcoded=transcoded,
        burned_in=burned_in,
    )
