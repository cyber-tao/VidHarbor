# REST & SSE API Reference

FastAPI serves these endpoints from `backend/app/main.py` (version `0.7.0`). Task timestamps use ISO 8601 with an explicit offset, such as `2026-10-24T02:00:00.000+00:00`.

## 1. Authentication & Session (`backend/app/api/access.py`) {#auth-session}

When `VIDHARBOR_TOKEN` (`TOKEN` in `.env`) is set, every `/api/*` endpoint except `/api/health` and `/api/auth/session` requires either:

- Header: `X-Vidharbor-Token: <token>`
- Cookie: `vidharbor_session` (obtained via `POST /api/auth/session`)

| Method & Path | Auth Required | Description |
| --- | --- | --- |
| `GET /api/health` | No | Returns `{"ok": true, "version": "0.7.0"}` |
| `GET /api/auth/session` | No | Returns `{"required": bool, "authenticated": bool}` |
| `POST /api/auth/session` | No | Submit `{"token":"..."}` to get the `vidharbor_session` cookie with `HttpOnly`, `SameSite=Strict`, a 365-day maximum age, and `Secure` over HTTPS. Changing the server token invalidates old cookies. |

## 2. Download Tasks (`backend/app/api/tasks.py`) {#tasks-api}

Downloads, localization batches, and uploads share a deletion rule. `?intent=cancel` requests cancellation and is the default if omitted. Only `?intent=delete` removes a finished record. A conflicting state returns `409`. Refresh the task and confirm the intended action before sending a new request.

For download tasks and videos, optionally send the record's exact `created_at` as the URL-encoded query parameter `expected_created_at`. Keep the microseconds and offset. A mismatch returns `409` to protect a newer record that reused the same ID.

| Method & Path | Request Body / Query | Response & Behavior |
| --- | --- | --- |
| `POST /api/tasks` | `{"urls": ["..."], "options": {"max_height": 1080, "codec": "h265", "sub_langs": [...], "audio_langs": [...]}}` (`options` is optional) | Extracts HTTP(S) URLs from raw share text, deduplicates against active queue (`pending` / `running`), creates `DownloadTask` rows, and returns `{"tasks": [...], "skipped": int}` |
| `GET /api/tasks` | `schedule_id`, `page`, `page_size` (1–1000) or `limit` (default 200) | Returns `tasks` newest first, `total`, `page`, `page_size` and `active_count`. `page_size` takes priority over `limit`. |
| `DELETE /api/tasks/{task_id}` | `intent=cancel` or `intent=delete`, optional `expected_created_at` | Cancel an active download or delete a finished record. Deletion sends a `task` event with `id` and `deleted: true`. |
| `POST /api/tasks/{task_id}/retry` | — | Re-queues a `failed` or `canceled` task. Returns `400` if task is active, or `409` if another active task for the same video is already queued |

## 3. Video Library & Tags (`backend/app/api/videos.py`) {#videos-api}

| Method & Path | Query Parameters | Response & Behavior |
| --- | --- | --- |
| `GET /api/videos` | `q`, `platform`, `tag` (comma-separated AND filter), `page` (`1`), `page_size` (`48`, max `200`) | Returns `{"total": int, "page": int, "page_size": int, "items": [...]}` with preloaded tags and subtitle counts (no N+1 queries) |
| `GET /api/videos/{video_id}` | — | Returns full video metadata, `absolute_path`, `file_exists`, `tags`, and `subtitles` list |
| `GET /api/videos/{video_id}/file` | Supports HTTP `Range` (`bytes=start-end` and `bytes=-suffix`) | Streams the `.mp4` file (`206 Partial Content` / `200 OK`) |
| `GET /api/videos/{video_id}/thumbnail` | — | Return the local thumbnail or `404` if unavailable. |
| `GET /api/videos/{video_id}/subtitles/{sub_id}` | — | Returns raw `.srt` text (`text/plain; charset=utf-8`) |
| `GET /api/videos/{video_id}/subtitles/{sub_id}/vtt` | — | Converts and serves the subtitle track as `text/vtt` for HTML5 `<track>` |
| `DELETE /api/videos/{video_id}` | `delete_files=true` by default, optional `expected_created_at` | Active localization, upload or caption delivery blocks deletion (`409`). Check `deleted` and `files_failed` even on HTTP 200. A cleanup failure preserves the record for retry. Files already removed are not restored. |
| `GET /api/tags` | `?platform=` | Returns aggregated tag counts `{"tags": [{"name": "...", "count": int}]}` |

### Subtitle translation and dubbing {#localizations-api}

| Method & Path | Response & Behavior |
| --- | --- |
| `GET /api/videos/{video_id}/localizations/source` | List audio and embedded text streams, library `subtitles`, provider capabilities and the default `visual_speaker_analysis` value. |
| `GET /api/videos/{video_id}/localizations` | Returns `{"tasks": [...]}` with one result per language and URLs for completed artifacts |
| `POST /api/videos/{video_id}/localizations` | Queues `target_languages` in `subtitle`, `dub`, or `interpret` mode. Optional source selections: `audio_stream`, `source_language`, and either `subtitle_id` or `subtitle_stream`. `llm_provider`, `asr_provider`, and `tts_provider` select `openai` or `volc`. `interpret_provider` selects OpenAI direct speech translation or Volcengine source-guided dubbing; omit it for automatic selection. An authorized OpenAI custom voice requires `clone_authorized: true` |
| `DELETE /api/videos/{video_id}/localizations/{task_id}` | Cancels a queued or running task |
| `POST /api/videos/{video_id}/localizations/{task_id}/retry` | Requeues a failed or canceled task. For OpenAI direct speech translation, `interpret_protocol` can select `realtime_translate` or `chat_audio` |
| `POST /api/videos/{video_id}/localizations/{task_id}/redub` | Queues a new Volcengine dub by re-identifying speakers in a completed source-guided dub. Optional `max_speakers` sets an upper bound (1–32) |
| `POST /api/videos/{video_id}/localizations/{task_id}/revise` | Queues a new version of a completed result, returning `202` with `batch` and `tasks`. Send `voice_overrides` keyed by speaker ID for supported Volcengine dubs, `text_overrides` keyed by cue ID for recorded compliance replacements, or both. The original result is kept |
| `GET /api/videos/{video_id}/localizations/{task_id}/{filename}` | Serves completed MP4, SRT, or VTT artifacts with Range support. Add `?download=true` for an attachment |
| `DELETE /api/videos/{video_id}/localizations/{task_id}/result` | Delete a completed language result. A result in use returns `409`. Deferred cleanup returns `cleanup_pending: true`. |
| `GET /api/localizations` | Filter by `status`, `video_id`, `q`, `page`, and `page_size`. Returns `batches`, `total`, `active_count`, and pagination. |
| `POST /api/localizations` | Supply `video_id` and the per-video localization options. Returns `202` with `batch` and `tasks`. |
| `GET /api/localizations/{batch_id}` | Fetch one batch and its language tasks directly. |
| `DELETE /api/localizations/{batch_id}` | Use `intent=cancel` on active batches or `intent=delete` on finished batches and results. Results in use return `409`. |
| `POST /api/localizations/{batch_id}/retry` | Requeue only failed or canceled languages in this batch. |
| `GET /api/localizations/{batch_id}/stages/{stage}` | Fetch shared stage details, availability, and previews. |
| `GET /api/localizations/{batch_id}/languages/{task_id}/stages/{stage}` | Fetch language-specific progress, errors, and available outputs. |
| `GET /api/localizations/{batch_id}/shared/{asset_path}` | Serve shared assets such as source subtitles, speaker samples, and preview frames. |

For Volcengine source-guided dubbing, set `visual_speaker_analysis: false` on creation to disable frame sampling. See [localization settings](./configuration.md#localization-config) for defaults, data sent to providers, and fallback behavior.

To ask the translation model to suggest wording changes, include `language_compliance` on creation, for example `{"audience":"teen","region":"JP"}`. Supply `audience` (`all_ages`, `teen`, or `adult`), `region`, or both. OpenAI direct speech translation does not support this option. The translation stage in the workbench shows replacements and their reasons; the model's review is not a legal determination.

The `localization` SSE event carries the same per-language state as the task list. `fallback_ranges` lists the intervals with original dialogue in older results or same-language dubs as `{start_ms, end_ms}` entries. Consecutive restored lines up to 1.2 seconds apart share one interval so the original sound continues between them. Results without recorded intervals return an empty array.

## 4. Trending Charts & Schedules (`charts.py`, `schedules.py`) {#charts-schedules-api}

| Method & Path | Parameters / Body | Response & Behavior |
| --- | --- | --- |
| `GET /api/charts` | — | Lists supported platforms: `bilibili`, `youtube`, `tiktok`, `douyin` |
| `GET /api/charts/{platform}` | `?category=&period=&refresh=false&meta=false` | `meta=true` returns categories and periods. Cached results expire after 30 minutes. Check `degraded` and `message` for fetch errors and YouTube period limitations. |
| `GET /api/schedules` | — | Lists all schedules with `next_run_at`, `last_run_at`, `trigger_desc`, and `last_result` |
| `POST /api/schedules` | `ScheduleIn` JSON (`name`, `mode`, `at_time`, `weekdays`, `interval_minutes`, `cron`, `selections`, `options`) | Validates selections (rejects non-downloadable topic boards like `douyin/hot`), saves to SQLite, and registers with APScheduler |
| `PUT /api/schedules/{id}` | `ScheduleIn` JSON | Updates schedule and re-registers APScheduler job |
| `POST /api/schedules/{id}/toggle` | — | Toggles `enabled` state |
| `POST /api/schedules/{id}/run` | — | Triggers an immediate background run (`409` if already running) |
| `DELETE /api/schedules/{id}` | — | Removes schedule from SQLite and APScheduler |

## 5. Settings, Cookies, Stats & Live SSE (`settings.py`, `auth.py`, `stats.py`, `events.py`) {#system-api}

| Method & Path | Description |
| --- | --- |
| `GET /api/settings` | Returns effective `settings` (with `api_key_set: bool` instead of secret values) and `meta` (`library_root`, `hevc_encoder`, `encoders`, `editable`) |
| `PUT /api/settings` | Applies partial settings overrides to SQLite (`null` removes an override), updates transcode concurrency and scheduler timezone live |
| `GET /api/settings/localization/volc-voices` | Return the Volcengine voice catalog. |
| `POST /api/settings/localization/test` | Test `llm`, `asr`, `tts`, or `interpret` with `provider` set to `openai` or `volc`. Only `volc` supports `vision`. Volcengine `interpret` checks voice matching and synthesis. A custom OpenAI voice requires `clone_authorized: true`. Tests use built-in samples and saved service credentials. |
| `GET /api/auth/cookies` | Return per-platform status including `nickname`, `browser_profile`, `browser_login_supported`, and supported browsers. |
| `POST /api/auth/browser-login/{platform}` | Start an interactive login for YouTube, Douyin, or TikTok. |
| `GET /api/auth/browser-login/{platform}` | Poll session status and the embedded view. |
| `POST /api/auth/browser-login/{platform}/refresh` | Reload the active login page. |
| `POST /api/auth/browser-login/{platform}/action` | Send a `click`, `drag`, `key`, `text`, or `scroll` action. Pointer coordinates are fractions from 0 to 1. |
| `DELETE /api/auth/browser-login/{platform}` | Cancel this login session without removing the saved account. |
| `POST /api/auth/bilibili/qr` | Generates a Bilibili login QR code (`qrcode_key`, `qr_data_url`, `expires_in: 180`) |
| `GET /api/auth/bilibili/qr/{key}` | Polls QR login status (`waiting`, `scanned`, `expired`, `success`) and saves `bilibili.txt` on success |
| `POST /api/auth/cookies/{platform}/upload` | Multipart `file` upload of Netscape `cookies.txt` (filtered by platform domain) |
| `POST /api/auth/cookies/{platform}/import` | Body `{"browser": "firefox", "profile": ""}` — imports cookies from local browser |
| `DELETE /api/auth/cookies/{platform}` | Remove stored platform cookies and browser profile. Changes while busy return `409`. Import and upload also return `409` if a profile already exists. |
| `GET /api/stats` | Library counts, storage and 14-day intake. `active_counts` reports `downloads`, `localizations` (batches), and `uploads` across all pages. |
| `GET /api/events` | Server-Sent Events (`text/event-stream`) emitting `hello`, `tasks`, `localization_batches`, `uploads` (initial snapshots), `task`, `localization`, `localization_batch`, `upload`, `log`, and `stats_dirty` |

## 6. Platform Auto-Upload (`backend/app/api/uploads.py`) {#uploads-api}

When creating an upload, pass the previewed video's exact `video.created_at` as the optional `expected_video_created_at`. If a different video has reused the ID, the server returns `409`.

Platform readiness includes `account_revision`. Pass it in the request body for a single upload or retry, or under `platform_overrides[platform]` for each batch target. If the account changed, the request returns `409`. Refresh readiness and confirm the target account.

Upload snapshots include `account_revision`, `execution_id`, and microsecond timestamps. To guard against stale actions, pass the snapshot's `updated_at` as `expected_updated_at` and `execution_id` as `expected_execution_id`. These optional fields belong in the JSON body for edits and retries, or in the query string for deletion, cancellation, and subtitle delivery. A mismatch returns `409`. Reload the task before acting again.

| Method & Path | Parameters / Body | Response & Behavior |
| --- | --- | --- |
| `GET /api/uploads/platforms` | — | Returns capabilities, categories, account readiness and revisions. `agent_enabled` controls the Agent reviews entry. `guarded_visibilities` lists non-public modes with a draft action or visibility check before posting. |
| `POST /api/uploads/platforms/{platform}/check` | — | Verifies login state (checks Bilibili session live and refreshes category cache) |
| `GET /api/uploads/sources/{video_id}` | — | Lists available dubbed tracks, subtitles, and LLM readiness for a library video |
| `POST /api/uploads/generate-metadata` | `video_id`, `platform`, `language`, etc. | Generates and sanitizes platform-specific title, category, description, and tags with the configured LLM |
| `GET /api/uploads` | `status`, `platform`, `video_id`, `q`, `page`, `page_size` | Paginated upload task snapshots and `active_count` |
| `POST /api/uploads` | `CreateUploadReq` | Queue one or several targets (`202`). Set `visibility` and a time-zone-aware `scheduled_at` at the top level or per platform under `platform_overrides`. Invalid combinations return `422`. |
| `GET /api/uploads/{task_id}` | — | Returns full stage timeline, byte progress, warnings, and step screenshots |
| `PUT /api/uploads/{task_id}` | `UpdateUploadReq` | Edit failed or canceled attempts only before submission. Reconfirm dates for legacy scheduled tasks. |
| `POST /api/uploads/{task_id}/retry` | `{"regenerate_metadata": bool}` | Requeue failed or canceled attempts before submission (`202`). Submitted or uncertain attempts return `409`. |
| `POST /api/uploads/{task_id}/upload-subtitle` | — | Retry BCC for eligible Bilibili submissions with `can_retry_subtitle`. Drafts are ineligible. |
| `DELETE /api/uploads/{task_id}` | `intent=cancel` or `intent=delete` | Cancel before submission (`202`) or delete a finished local record and its screenshots (`200`). A conflicting state or ongoing caption delivery returns `409`. |
| `GET /api/uploads/{task_id}/screenshots/{filename}` | `execution_id` | Use the snapshot URL including its attempt identifier. An old attempt returns `404`. |

Check [platform options](./configuration.md#upload-config) before queueing. For YouTube and Douyin, scheduled times must be whole minutes. `submission_state` is `not_submitted`, `uncertain`, or `confirmed`. Use `can_cancel`, `can_edit`, and `can_retry` before each action. If `needs_review` is true, check the creator dashboard. Uncertain submissions cannot be retried automatically. `schedule_verified` tracks schedule confirmation. `subtitle_status` independently reports `none`, `pending`, `deferred`, `confirmed`, `failed`, or `uncertain`.


## 7. Agent workflow review {#agent-workflows}

Available when [MCP is enabled](../guide/agent.md). These routes use console authentication. The Streamable HTTP endpoint at `/mcp` uses its own Bearer token. That token cannot approve a review.

| Method and path | Input | Behavior |
| --- | --- | --- |
| `GET /api/agent/workflows` | Optional `status`, `limit` (1–100, default 30) | Recent workflows, newest first. Filter by `pending_review` for local drafts. |
| `GET /api/agent/workflows/{workflow_id}` | — | Plan, account revisions, queue status, review links and receipts. |
| `POST /api/agent/workflows/{workflow_id}/approve` | `{"expected_updated_at":"<exact updated_at from detail>"}` | Queue actual uploads and return 202. Changed account, state or version returns 409. |
| `POST /api/agent/workflows/{workflow_id}/cancel` | — | Stop before release and keep existing assets. Manage released jobs separately in Uploads. |
