# Architecture & Media Pipeline

VidHarbor is a single-process Python 3.11+ (`FastAPI` + `uvicorn`) and Vue 3 SPA system backed by SQLite in WAL mode (`PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA foreign_keys=ON`).

## 1. Repository & Module Map {#module-map}

| Path | Responsibility |
| --- | --- |
| `backend/app/main.py` | FastAPI lifespan management, startup dependency self-checks, API router registration, and static SPA fallback |
| `backend/app/config.py` | Three-tier settings resolution (`config.toml` < `VIDHARBOR_*` env vars < SQLite `app_settings`), cookie file resolution, and timezone parsing |
| `backend/app/db.py` & `models.py` | SQLAlchemy 2.0 engine (`check_same_thread=False`, `busy_timeout=5000`) and tables for videos, subtitles, tags, download tasks, localization tasks, chart caches, schedules, and settings |
| `backend/app/downloader/urlnorm.py` | HTTP(S) URL extraction from messy share text and short-link expansion (`v.douyin.com`, `vm.tiktok.com`, `vt.tiktok.com`, `b23.tv`) |
| `backend/app/downloader/options.py` | `DownloadOptions` validation, format selector synthesis (`build_format_selector`), and canonical ID extraction (`extract_source_id`, `equivalent_source_ids`) |
| `backend/app/downloader/engine.py` | `TaskQueue` dispatcher thread, global and per-platform concurrency enforcement, pre-download deduplication, and `yt-dlp` → Evil0ctal v5 fallback |
| `backend/app/downloader/encoders.py` | Runtime `ffmpeg -encoders` parsing and 1-frame `640x360` hardware probe (`hevc_nvenc` → `hevc_qsv` → `hevc_amf` → `hevc_videotoolbox` → `libx265`) |
| `backend/app/downloader/postprocess.py` | `ffprobe` stream inspection, `ensure_mp4` remux/transcode pipeline, global `_Limiter` transcode semaphore, atomic file move + rollback, and SRT-to-VTT conversion |
| `backend/app/localization/` | Independent worker and provider adapters for subtitle translation, transcription, speech synthesis, and local audio separation and mixing |
| `backend/app/charts/` | Platform chart providers (`bilibili.py`, `youtube.py`, `douyin.py`, `tiktok.py`) |
| `backend/app/scheduler.py` | APScheduler job registration, single-flight `claim_run`, and deduplicated task creation |
| `frontend/src/` | Vue 3 + Vite + Tailwind CSS + Naive UI + ECharts + Pinia SPA with `i18n.js` (EN / 简体中文, Dark / Light theme) |

## 2. Two-Level Concurrency & Transcode Limiting {#concurrency}

VidHarbor separates network download concurrency from CPU/GPU transcode concurrency:

1. **Download Dispatcher (`TaskQueue._dispatch_loop` in `engine.py`):**
   - Reads `download.concurrency` (global cap, default `2`) and `download.per_platform_concurrency` (per-platform cap, default `2`) dynamically on every scheduling cycle.
   - If Bilibili has 2 active downloads, additional Bilibili tasks wait in `pending` while YouTube or TikTok tasks continue to dispatch up to the global limit.
2. **Transcode Limiter (`_transcode_limiter` in `postprocess.py`):**
   - Limits simultaneous download-pipeline transcodes through `library.transcode_concurrency` (default `1`).
   - **Crucial design detail:** When `ensure_mp4` determines that a downloaded file can be **losslessly remuxed** (`need_transcode == False`), it bypasses `_transcode_limiter` entirely and runs `ffmpeg -c copy` immediately. Only actual re-encoding jobs acquire a transcode slot.

## 3. Pre-Download Deduplication & Equivalent IDs {#deduplication}

Deduplication happens at three boundaries (`options.py`, `engine.py`, `postprocess.py`):

1. **Queue submission (`POST /api/tasks` & `scheduler.py`):**
   `dedup_key(platform, url)` normalizes the URL into `<platform>:<source_id>` (for example, `https://youtu.be/dQw4w9WgXcQ` and `https://www.youtube.com/watch?v=dQw4w9WgXcQ` both resolve to `youtube:dQw4w9WgXcQ`). Tasks already in `pending` or `running` with the same key are skipped immediately.
2. **Pre-download library check (`TaskQueue._run`):**
   Before invoking `yt-dlp`, the worker queries `videos` using `source_id_candidates(platform, url)` on the normalized URL. For Bilibili, a bare URL `BV1xx` also matches `BV1xx_p1` (the ID `yt-dlp` assigns to multi-part videos). If it finds a matching record, the task completes (`progress = 1.0`, `stage = "done"`) and links to it.
3. **Database uniqueness backstop (`uq_video_platform_source`):**
   The `videos` table enforces `UniqueConstraint("platform", "source_id")`. If two concurrent downloads of the same video race to completion, `ingest()` catches the constraint conflict, rolls back the duplicate file move, and links the task to the winning `Video` row.

## 4. `ensure_mp4` Decision Tree {#ensure-mp4}

```text
Input media file (from yt-dlp or Evil0ctal)
  │
  ├─► ffprobe JSON inspection (video stream + audio stream)
  │     └── No video stream? → Reject (audio-only / photo posts not indexed)
  │
  ├─► Target = h265 (default)
  │     ├── Source vcodec in (hevc, h265)?
  │     │     └── YES → -c:v copy -tag:v hvc1 (Lossless Remux)
  │     └── NO  → detect_hevc_encoder() → hevc_nvenc / hevc_qsv / hevc_amf / hevc_videotoolbox / libx265 + -tag:v hvc1
  │
  ├─► Target = h264
  │     ├── Source vcodec == h264?
  │     │     └── YES → -c:v copy (Lossless Remux)
  │     └── NO  → -c:v libx264 -crf 18 -preset medium -pix_fmt yuv420p
  │
  ├─► Audio stream check
  │     ├── No audio stream → -an
  │     ├── Source acodec == aac → -c:a copy
  │     └── Otherwise → -c:a aac -b:a 192k
  │
  └─► Output: ffmpeg ... -movflags +faststart final.mp4
```

## 5. Video localization {#video-localization}

Video details can queue a batch for a library video. One background worker handles localization independently of downloads. SQLite stores a `localization_tasks` row per target language, and the batch shares source preparation across its languages.

The pipeline uses eligible downloaded or embedded text subtitles first and transcribes source audio when needed. Dubbing separates dialogue and background locally with MRX, combines synthesized speech with the estimated music and effects, and copies the video stream into a new MP4. The configured services receive only the input needed for each step, such as audio for transcription, text cues for translation and synthesis, or separated dialogue for OpenAI direct speech translation, which estimates subtitle timing. Text-based translation can record language compliance suggestions in the translation stage. Workbench revisions reuse saved cues and voice assignments where applicable and write a separate result.

Batch scratch files live under `<library>/.tmp/localizations/<batch_id>/`. Completed SRT, VTT, and optional dubbed MP4 files are published under `<library>/localizations/<video_id>/<batch_id>/<task_id>/`. Pending tasks survive a restart, and interrupted running tasks become failed and can be retried. Deleting a video removes its localization records and attempts to remove its generated files when file deletion is requested.

See [provider settings](./configuration.md#localization-config) and the [localization API](./api.md#localizations-api).
