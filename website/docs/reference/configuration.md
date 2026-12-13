# Configuration Reference

VidHarbor merges configuration from three layers (lowest to highest priority):

```text
config.toml  <  Environment Variables (VIDHARBOR_<SECTION>__<FIELD>)  <  Web Settings UI (SQLite app_settings)
```

The Web console writes changed fields to SQLite (`app_settings.id = 1`). Restart the process after editing the underlying file, and recreate the container for environment changes. Sending `null` for a field in `PUT /api/settings` removes its database override. Omit a field to leave it unchanged. `localization.volc_voices` replaces the whole mapping. Send `{}` to clear all language overrides or `null` to inherit them.

## 1. Complete `config.toml` Reference {#config-toml}

Copy `config.example.toml` to `config.toml` in the repository root (or `~/.vidharbor/config.toml`). `config.toml` is optional and git-ignored.

For Docker, enable the commented read-only mount in `docker-compose.yml`. If logs flag an unsupported `video_codec` or `hw_encoder` from older settings, correct it at the source using the list below. The Web settings reject unknown values. A recognized hardware encoder that fails its probe still falls back to `libx265`.

| Key | Type | Default | Web Editable | Env Override Variable | Description |
| --- | --- | --- | --- | --- | --- |
| `library.root` | `string` | `""` (`<repo>/library`) | No | `VIDHARBOR_LIBRARY__ROOT` | Absolute or relative path to the video library directory |
| `library.name_template` | `string` | `"{upload_date} - {title} [{id}]"` | No | `VIDHARBOR_LIBRARY__NAME_TEMPLATE` | Filename template under `library/videos/{platform}/{uploader}/`. Tokens: `{platform}`, `{uploader}`, `{upload_date}`, `{title}`, `{id}` |
| `library.video_codec` | `"h265"` \| `"h264"` | `"h265"` | **Yes** | `VIDHARBOR_LIBRARY__VIDEO_CODEC` | Target MP4 video codec (`h265` remuxes HEVC or encodes with `hvc1` tag; `h264` remuxes AVC or encodes `libx264` CRF 18) |
| `library.hw_encoder` | `string` | `"auto"` | **Yes** | `VIDHARBOR_LIBRARY__HW_ENCODER` | HEVC encoder: `auto`, `libx265`, `hevc_nvenc`, `hevc_qsv`, `hevc_amf`, `hevc_videotoolbox` |
| `library.transcode_concurrency` | `int` (`1..8`) | `1` | **Yes** | `VIDHARBOR_LIBRARY__TRANSCODE_CONCURRENCY` | Max simultaneous FFmpeg transcodes (lossless remuxing does not consume a slot) |
| `download.concurrency` | `int` (`1..8`) | `2` | **Yes** | `VIDHARBOR_DOWNLOAD__CONCURRENCY` | Global simultaneous download tasks across all platforms |
| `download.per_platform_concurrency` | `int` (`1..8`) | `2` | **Yes** | `VIDHARBOR_DOWNLOAD__PER_PLATFORM_CONCURRENCY` | Max simultaneous downloads for any single platform |
| `download.sub_langs` | `list[str]` | `["^zh(-CN\|-Hans\|-Hant\|-TW\|-HK)?$", "^en(-US\|-GB)?$"]` | **Yes** | `VIDHARBOR_DOWNLOAD__SUB_LANGS` | `yt-dlp` subtitle language regexes (fetches both manual and auto-generated captions) |
| `download.max_height` | `int` (`0..4320`) | `1080` | **Yes** | `VIDHARBOR_DOWNLOAD__MAX_HEIGHT` | Maximum vertical resolution in pixels (`0` = unlimited) |
| `download.audio_langs` | `list[str]` | `[]` | **Yes** | `VIDHARBOR_DOWNLOAD__AUDIO_LANGS` | Ordered preferred audio track language prefixes (e.g. `["zh", "ja", "en"]`); empty = default/original audio |
| `download.cookies_file` | `string` | `""` | No (server path) | `VIDHARBOR_DOWNLOAD__COOKIES_FILE` | Global fallback Netscape `cookies.txt` path on the server (per-platform `data/cookies/{platform}.txt` takes priority) |
| `download.proxy` | `string` | `""` | **Yes** | `VIDHARBOR_DOWNLOAD__PROXY` | Egress proxy URL (`http://host:port` or `socks5://host:port`) |
| `download.proxy_platforms` | `list[str]` | `[]` | **Yes** | `VIDHARBOR_DOWNLOAD__PROXY_PLATFORMS` | Subset of `["bilibili", "youtube", "tiktok", "douyin"]` routed through `download.proxy` |
| `evil0ctal.enabled` | `bool` | `true` | **Yes** | `VIDHARBOR_EVIL0CTAL__ENABLED` | Enable Evil0ctal v5 fallback for Douyin/TikTok downloads and chart signing |
| `evil0ctal.base_url` | `string` | `"http://127.0.0.1:8000"` | **Yes** | `VIDHARBOR_EVIL0CTAL__BASE_URL` | Base URL of the Evil0ctal v5 service (`http://api:8000` on shared Docker network) |
| `evil0ctal.api_key` | `string` | `""` | **Yes (write-only)** | `VIDHARBOR_EVIL0CTAL__API_KEY` | Evil0ctal v5 API key (`douyin:read` + `tiktok:read`). Never echoed back by `GET /api/settings` |
| `youtube.api_key` | `string` | `""` | **Yes (write-only)** | `VIDHARBOR_YOUTUBE__API_KEY` | YouTube Data API v3 key. Never echoed back by `GET /api/settings` |
| `youtube.region_code` | `string` | `"US"` | **Yes** | `VIDHARBOR_YOUTUBE__REGION_CODE` | ISO 3166-1 alpha-2 region code for YouTube trending charts |
| `server.host` | `string` | `"127.0.0.1"` | No | `VIDHARBOR_SERVER__HOST` | Bind address for bare-metal `python run.py` (Docker always binds `0.0.0.0:8666` inside container) |
| `server.port` | `int` | `8666` | No | `VIDHARBOR_SERVER__PORT` | Bind port for bare-metal `python run.py` |
| `scheduler.timezone` | `string` | `"Asia/Shanghai"` | **Yes** | `VIDHARBOR_SCHEDULER__TIMEZONE` | IANA timezone name used for APScheduler triggers and daily intake statistics |

### Video localization {#localization-config}

Configure `[localization]` in `config.toml` or use **Settings → Subtitles and dubbing**. Environment variable names use `VIDHARBOR_LOCALIZATION__<FIELD>`. The Web settings accept all fields below except `separator_model_path`. The settings API reports the presence of each write-only key through `openai_api_key_set` and `volc_plan_api_key_set`.

| Field | Default and behavior |
| --- | --- |
| `llm_provider`, `asr_provider`, `tts_provider` | `auto` uses Agent Plan when only its key is set, and OpenAI otherwise. Set `openai` or `volc` to choose the provider for a stage. |
| `openai_api_key`, `openai_base_url` | Empty key and `https://api.openai.com/v1`. Supply the HTTP(S) scheme, host, optional port, and API path. Realtime WebSockets use the corresponding WS(S) URL and prefix. |
| `openai_llm_protocol`, `openai_llm_model` | `responses` and `gpt-6-luna`. Set `chat_completions` to use that text translation protocol. |
| `openai_asr_model`, `openai_tts_model`, `openai_voice` | `gpt-transcribe`, `gpt-realtime-2.1-mini`, and `marin`. |
| `openai_interpret_protocol`, `openai_interpret_model`, `openai_chat_audio_model` | Direct speech translation defaults to `realtime_translate` using `gpt-realtime-translate` on the dedicated Realtime Translation WebSocket. Select `chat_audio` for a gateway that supports audio input and output on Chat Completions. It defaults to `gpt-audio-1.5` and uses a fixed synthesized voice. |
| `volc_plan_api_key` | One Agent Plan subscription key shared by text translation, speech recognition, and speech synthesis. |
| `volc_llm_model`, `volc_llm_protocol`, `volc_llm_temperature` | `ark-code-latest`, `chat_completions`, and the model default. `responses` is also selectable. When the selected model supports temperature, set a value from 0 to 2. |
| `volc_voice_match_model`, `volc_vision_model` | Both voice matching and visual speaker analysis default to `doubao-seed-2.1-lite`. |
| `enable_visual_speaker_analysis` | Defaults to `true`. Volcengine source-guided dubbing may send sampled frames, voice excerpts, video title, and transcript excerpts to the model. Disable this setting or send `visual_speaker_analysis: false` on a task to skip frames. On vision failure, the pipeline tries audio and transcript analysis. |
| `volc_asr_model`, `volc_asr_punctuation`, `volc_asr_normalize_numbers`, `volc_asr_smooth` | `doubao-seed-asr-2.0` maps to `volc.seedasr.sauc.duration`. Punctuation and number normalization are enabled and transcript smoothing is disabled by default. |
| `volc_tts_model`, `volc_voice`, `volc_voices` | `doubao-seed-tts-2.0` maps to `seed-tts-2.0`. The default voice is `zh_female_vv_uranus_bigtts`. A matching language voice overrides the default. |
| `volc_tts_speed`, `volc_tts_pitch`, `volc_tts_volume` | Sets the base speed (0.5–2.0×, default 1.0×) and fixed pitch shift (−12 to 12 semitones, default 0). A translated line that exceeds its timing budget can use local pitch-preserving tempo adjustment. Volume (0.5–2.0×, default 1.0×) scales the loudness estimated from the source. |
| `separator_model_path` | Server path to the pinned MRX ONNX model. Leave empty to download and verify it under `data/models/` when dubbing first needs it. |

Enter any model ID supported by your provider or choose a preset. For Volcengine speech models, you can enter a Resource ID available to your Agent Plan account. Save your changes before running a model test. Tests use short built-in samples.

See the [localization API](./api.md#localizations-api) for per-task options and output formats.

### Platform Auto-Upload {#upload-config}

Configure `[upload]` in `config.toml` or under **Settings → Platform Upload & Monitor Settings**. Environment variables use `VIDHARBOR_UPLOAD__<FIELD>`. Bare-metal hosts using YouTube, Douyin, or TikTok uploads should run `uv run playwright install chromium` in `backend/` once (`Dockerfile` installs Chromium by default when `INSTALL_PLAYWRIGHT_BROWSER=true`).

| Field | Default | Description |
| --- | --- | --- |
| `concurrency`, `per_platform_concurrency` | `1`, `1` | Global (`1..4`) and per-platform (`1..2`) simultaneous upload task limits |
| `browser_headless`, `browser_channel` | `true`, `auto` | Playwright headless mode and browser channel (`auto` / `chromium` / `chrome` / `msedge`) |
| `burn_in_font_size`, `burn_in_margin_v` | `22`, `28` | ASS font size and bottom margin (px) for burned-in subtitles |
| `bilibili_default_copyright`, `bilibili_line`, `bilibili_chunk_size_mb` | `2`, `auto`, `5` | Bilibili default copyright (`1` original / `2` repost), UPOS CDN line, and chunk size in MB |
| `default_visibility` | `private` | Default task visibility (`private` / `draft` / `unlisted` / `public`; `private` maps to `draft` on Bilibili) |
| `metadata_prompt_hint` | `""` | Global prompt guidance appended when generating upload metadata with an LLM |
| `enable_youtube_scheduling`, `enable_douyin_scheduling` | `false`, `false` | Enable only after validating the platform's native scheduling flow. |

Check `GET /api/uploads/platforms` for the available options. Scheduled uploads require `scheduled_at` with a time zone, such as `2030-06-30T18:30:00+08:00`. Choose a future date within the platform's allowed window. Scheduling controls publication time. Upload processing may begin immediately.

| Platform | Visibility options | Subtitle options |
| --- | --- | --- |
| Bilibili | Draft (default), public, scheduled (2 hours to 15 days ahead) | Native after approval, burned in, none |
| YouTube | Private (default), unlisted, public, scheduled if enabled | Native, burned in, none |
| Douyin | Private (default), public, draft, scheduled if enabled | Burned in, none |
| TikTok | Private (default), public, draft | Burned in, none |

Enable YouTube and Douyin separately in the upload settings. First verify each platform with an authorized test account and media cleared for public release. Compare the account, video ID, date, time and time zone in the creator dashboard with the intended release. Private or draft checks alone do not verify scheduling.

The browser stops before submission if the scheduling controls cannot be verified. If the platform has already received the request, an unconfirmed receipt requires manual review. Deleting a local record or disabling scheduling does not cancel an existing platform schedule. Manage it in the creator dashboard. Review older queued tasks and reselect the time before retrying.

If an upload shows `needs_review`, check the creator dashboard before taking further action. A draft confirms only that the item is non-public. It does not establish a successful private publication. Check subtitle status separately.

## 2. Docker `.env` Deployment Variables {#docker-env}

The scripts read nonempty process variables before `.env`. The scripts use `GPU` and `WITH_EVIL0CTAL` to choose Compose files. Direct Compose commands use the previously selected files in `COMPOSE_FILE`.

| `.env` Variable | Default | Description |
| --- | --- | --- |
| `PORT` | `8666` | Host port mapped to container port `8666` |
| `BIND_IP` | `0.0.0.0` | Host interface IP (`127.0.0.1` for localhost-only) |
| `TZ` | `Asia/Shanghai` | Container timezone |
| `TOKEN` | *(empty)* | Optional access token mapped to `VIDHARBOR_TOKEN` |
| `MCP_TOKEN` | *(empty)* | Separate bearer token mapped to `VIDHARBOR_MCP_TOKEN`. Requires `TOKEN`. See [Agent setup](../guide/agent.md). |
| `MCP_HOSTS` | *(empty)* | Additional allowed Host headers for `/mcp`, separated by commas. Maps to `VIDHARBOR_MCP_HOSTS`. |
| `GPU` | `auto` | Hardware transcoding mode (`auto`, `nvidia`, `intel`, `cpu`) |
| `WITH_EVIL0CTAL` | `1` | `1` deploys and wires the Evil0ctal v5 stack; `0` skips it |
| `EVIL0CTAL_BASE_URL` | `http://host.docker.internal:8000` (standalone) or `http://api:8000` (with `WITH_EVIL0CTAL=1`) | Mapped to `VIDHARBOR_EVIL0CTAL__BASE_URL` |
| `EVIL0CTAL_API_KEY` | Empty | Maps to `VIDHARBOR_EVIL0CTAL__API_KEY`. For the default managed endpoint, the script can fill a missing key in Web settings. Existing Web overrides take priority. |
| `PROXY` | *(empty)* | Mapped to `VIDHARBOR_DOWNLOAD__PROXY` |
| `PROXY_PLATFORMS` | *(empty)* | JSON array string (e.g. `["youtube","tiktok"]`) mapped to `VIDHARBOR_DOWNLOAD__PROXY_PLATFORMS` |
