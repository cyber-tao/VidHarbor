# REST 与 SSE 接口参考

所有接口由 FastAPI 应用（`backend/app/main.py`，版本 `0.5.0`）提供。API 返回的所有时间字段均为带显式 UTC 偏移量的 ISO-8601 字符串（如 `2026-10-24T02:00:00.000+00:00`）。

## 1. 访问令牌与会话鉴权 (`backend/app/api/access.py`) {#auth-session}

当服务端配置了 `VIDHARBOR_TOKEN`（`.env` 中的 `TOKEN`）时，除 `/api/health` 与 `/api/auth/session` 外的所有 `/api/*` 请求必须携带以下任一凭证：

- 请求头：`X-Vidharbor-Token: <token>`
- 会话 Cookie：`vidharbor_session`（通过 `POST /api/auth/session` 换取）

| 方法与路径 | 是否需鉴权 | 说明 |
| --- | --- | --- |
| `GET /api/health` | 否 | 健康检查，返回 `{"ok": true, "version": "0.5.0"}` |
| `GET /api/auth/session` | 否 | 返回 `{"required": bool, "authenticated": bool}` |
| `POST /api/auth/session` | 否 | 请求体 `{"token": "..."}`，使用 `hmac.compare_digest` 校验并下发 30 天有效期的 `HttpOnly` `vidharbor_session` Cookie |
| `DELETE /api/auth/session` | 否 | 清除 `vidharbor_session` 会话 Cookie |

## 2. 下载任务接口 (`backend/app/api/tasks.py`) {#tasks-api}

| 方法与路径 | 请求体 / 查询参数 | 响应与行为说明 |
| --- | --- | --- |
| `POST /api/tasks` | `{"urls": ["..."], "options": {"max_height": 1080, "codec": "h265", "sub_langs": [...], "audio_langs": [...]}}`（`options` 可选） | 自动从粘贴文本提取 HTTP(S) 链接，与队列中活动任务（`pending` / `running`）去重，返回 `{"tasks": [...], "skipped": int}` |
| `GET /api/tasks` | `?limit=100&schedule_id=0` | 按 `id DESC` 返回任务列表 `{"tasks": [...]}` |
| `DELETE /api/tasks/{task_id}` | — | 若任务处于 `pending` 或 `running` 则发起取消（`{"canceled": true}`）；若已处于终态则删除记录（`{"deleted": true}`） |
| `POST /api/tasks/{task_id}/retry` | — | 重新排队 `failed` 或 `canceled` 任务；进行中任务返回 `400`，若同视频已有其他活动任务在队列则返回 `409` |

## 3. 视频库与标签接口 (`backend/app/api/videos.py`) {#videos-api}

| 方法与路径 | 查询参数 | 响应与行为说明 |
| --- | --- | --- |
| `GET /api/videos` | `q`、`platform`、`tag`（逗号分隔多标签 AND 过滤）、`page`（`1`）、`page_size`（`48`，上限 `200`） | 返回分页结果 `{"total": int, "page": int, "page_size": int, "items": [...]}`，预加载标签与字幕计数（无 N+1 查询，且不加载 `raw_metadata` 大字段） |
| `GET /api/videos/{video_id}` | — | 返回单条视频完整信息、绝对路径 `absolute_path`、`file_exists`、标签列表与字幕列表 |
| `GET /api/videos/{video_id}/file` | 支持 HTTP `Range` 请求头（含 `bytes=start-end` 与后缀 `bytes=-N`） | 流式返回 `.mp4` 视频文件（`206 Partial Content` / `200 OK`） |
| `GET /api/videos/{video_id}/thumbnail` | — | 返回视频缩略图文件；缺失时返回动态生成的 SVG 占位图 |
| `GET /api/videos/{video_id}/subtitles/{sub_id}` | — | 返回原始 `.srt` 字幕全文（`text/plain; charset=utf-8`） |
| `GET /api/videos/{video_id}/subtitles/{sub_id}/vtt` | — | 将 SRT 实时转换为 `text/vtt` 供浏览器 `<track>` 挂载显示 |
| `DELETE /api/videos/{video_id}` | `?delete_files=true` | 删除数据库记录并清理磁盘上的视频、缩略图与字幕文件（含 Windows 文件句柄占用重试机制） |
| `GET /api/tags` | `?platform=` | 返回按视频数量降序排列的标签聚合列表 `{"tags": [{"name": "...", "count": int}]}` |

### 字幕翻译与配音 {#localizations-api}

| 方法与路径 | 响应与行为 |
| --- | --- |
| `GET /api/videos/{video_id}/localizations/source` | 返回源音轨、内嵌文本字幕、服务配置状态和语种能力 |
| `GET /api/videos/{video_id}/localizations` | 返回 `{"tasks": [...]}`，每个目标语种一条记录，已完成记录含产物地址 |
| `POST /api/videos/{video_id}/localizations` | 按 `target_languages` 排队，`mode` 可选 `subtitle`、`dub`、`interpret`。可指定 `audio_stream`、`source_language` 以及 `subtitle_id` 或 `subtitle_stream`。`llm_provider`、`asr_provider` 和 `tts_provider` 可选 `openai` 或 `volc`。`interpret_provider` 选择 OpenAI 原声直译或火山原声参考配音，省略则自动选择。使用已授权的 OpenAI 自定义音色需要 `clone_authorized: true` |
| `DELETE /api/videos/{video_id}/localizations/{task_id}` | 取消排队中或运行中的任务 |
| `POST /api/videos/{video_id}/localizations/{task_id}/retry` | 将失败或取消的任务重新排队。OpenAI 原声直译可通过 `interpret_protocol` 选择 `realtime_translate` 或 `chat_audio` |
| `POST /api/videos/{video_id}/localizations/{task_id}/redub` | 为已完成的火山原声参考配音重新识别说话人，并将新版配音加入队列。可用 `max_speakers` 设置人数上限（1–32） |
| `POST /api/videos/{video_id}/localizations/{task_id}/revise` | 为已完成的结果创建新版本，返回 `202` 及 `batch`、`tasks`。可传按说话人 ID 指定的 `voice_overrides`（支持的火山配音）和／或按字幕段 ID 指定的 `text_overrides`（已有合规替换记录）。保留原结果 |
| `GET /api/videos/{video_id}/localizations/{task_id}/{filename}` | 提供已完成的 MP4、SRT、VTT，支持 Range。加 `?download=true` 按附件下载 |

创建任务时可传 `language_compliance`，例如 `{"audience":"teen","region":"JP"}`，让翻译模型给出措辞替换建议。需提供 `audience`（`all_ages`、`teen` 或 `adult`）、`region`，或同时提供两项。OpenAI 原声直译不支持该选项。工作台的翻译阶段会显示替换及原因；模型审校不等于法律合规判定。

`localization` SSE 事件与任务列表返回相同的单语种任务状态。`fallback_ranges` 记录历史结果或同语种配音中保留原声的区间，每项为 `{start_ms, end_ms}`，单位为毫秒。连续回退的台词间隔不超过 1.2 秒时会连同句间原声合为一个区间。没有区间记录时返回空数组。

## 4. 热门榜单与定时任务 (`charts.py`, `schedules.py`) {#charts-schedules-api}

| 方法与路径 | 参数 / 请求体 | 响应与行为说明 |
| --- | --- | --- |
| `GET /api/charts` | — | 返回支持的平台列表：`bilibili`、`youtube`、`tiktok`、`douyin` |
| `GET /api/charts/{platform}` | `?category=&period=&refresh=false&meta=false` | `meta=true` 时仅返回分类与周期定义；否则返回 30 分钟缓存或实时拉取的榜单数据（失败回退缓存时 `degraded: true`） |
| `GET /api/schedules` | — | 返回全部定时任务及 `next_run_at`、`last_run_at`、`trigger_desc`、`last_result` |
| `POST /api/schedules` | `ScheduleIn` JSON（`name`、`mode`、`at_time`、`weekdays`、`interval_minutes`、`cron`、`selections`、`options`） | 校验榜单可下载性（拒绝 `douyin/hot` 等纯话题榜），写入数据库并注册到 APScheduler |
| `PUT /api/schedules/{id}` | `ScheduleIn` JSON | 更新定时任务配置并重新注册调度器触发器 |
| `POST /api/schedules/{id}/toggle` | — | 切换启用/停用状态 |
| `POST /api/schedules/{id}/run` | — | 立即在后台线程触发一轮运行（若本轮已在运行中则返回 `409`） |
| `DELETE /api/schedules/{id}` | — | 删除定时任务并从调度器移除 |

## 5. 设置、登录管理、统计与 SSE 事件流 (`settings.py`, `auth.py`, `stats.py`, `events.py`) {#system-api}

| 方法与路径 | 说明 |
| --- | --- |
| `GET /api/settings` | 返回当前生效的 `settings`（密钥字段仅返回 `api_key_set: bool`）与系统元信息 `meta`（`library_root`、`hevc_encoder`、`encoders`、`editable`） |
| `PUT /api/settings` | 增量保存设置覆盖项（字段传 `null` 表示删除覆盖项），实时更新转码并发信号量与调度器时区 |
| `POST /api/settings/localization/test` | 使用已保存的设置和内置短样本测试 `provider`（`openai` 或 `volc`）的 `capability`（`llm`、`asr`、`tts`，或仅 OpenAI 支持的 `interpret`）。返回 `ok`、`provider`、`capability`、`model` 和 `detail`。测试 OpenAI 自定义音色需要 `clone_authorized: true`。 |
| `GET /api/auth/cookies` | 返回各平台 cookies 状态（`exists`、`updated_at`、`size`、B站 `nickname`）与支持的浏览器列表 |
| `POST /api/auth/bilibili/qr` | 生成 B站登录二维码（返回 `qrcode_key`、`qr_data_url`、`expires_in: 180`） |
| `GET /api/auth/bilibili/qr/{key}` | 轮询扫码状态（`waiting`、`scanned`、`expired`、`success`），成功时自动保存 `bilibili.txt` |
| `POST /api/auth/cookies/{platform}/upload` | 上传 Netscape 格式 `cookies.txt`（自动按平台域名过滤） |
| `POST /api/auth/cookies/{platform}/import` | 请求体 `{"browser": "firefox", "profile": ""}`，从本机浏览器解密导入 cookies |
| `DELETE /api/auth/cookies/{platform}` | 删除 `data/cookies/{platform}.txt` |
| `GET /api/stats` | 返回视频总数、磁盘总占用、今日新增（按 `scheduler.timezone` 本地日计算）、平台分布与近 14 天入库统计 |
| `GET /api/events` | Server-Sent Events (`text/event-stream`) 实时推送 `hello`、`tasks`、`localization_batches`、`uploads`（初始快照）、`task`、`localization_batch`、`upload`、`log` 与 `stats_dirty` |

## 6. 平台自动上传接口 (`backend/app/api/uploads.py`) {#uploads-api}

| 方法与路径 | 参数 / 请求体 | 响应与行为说明 |
| --- | --- | --- |
| `GET /api/uploads/platforms` | — | 返回 4 平台能力限制、分类目录与当前 Cookies/Playwright 就绪状态；`guarded_visibilities` 列出使用专用草稿操作或在提交前确认已选可见性的非公开模式。 |
| `POST /api/uploads/platforms/{platform}/check` | — | 主动校验平台登录态（B站在线验证并刷新最新分区缓存） |
| `GET /api/uploads/sources/{video_id}` | — | 列出指定视频可用的本地化配音、库内字幕与 LLM 配置状态 |
| `POST /api/uploads/generate-metadata` | `video_id`、`platform`、`language` 等 | 调用已配置 LLM 预览生成平台元数据并按字数/标签上限清洗 |
| `GET /api/uploads` | `status`、`platform`、`video_id`、`q`、`page`、`page_size` | 分页返回上传任务快照与 `active_count` |
| `POST /api/uploads` | `CreateUploadReq` | 创建单平台或全自动多平台批量上传任务（`202`） |
| `GET /api/uploads/{task_id}` | — | 返回单任务全流程阶段时间线、字节进度、告警与步骤截图清单 |
| `PUT /api/uploads/{task_id}` | `UpdateUploadReq` | 修改失败/取消任务的元数据、可见性或字幕模式 |
| `POST /api/uploads/{task_id}/retry` | `{"regenerate_metadata": bool}` | 重新入队失败或已取消任务（`202`） |
| `POST /api/uploads/{task_id}/upload-subtitle` | — | 为已完成 B站稿件单独补传 BCC 外挂字幕 |
| `DELETE /api/uploads/{task_id}` | — | 进行中则取消（`202`），终态则删除记录与步骤截图（`200`） |
| `GET /api/uploads/{task_id}/screenshots/{filename}` | — | 安全读取 Playwright 浏览器步骤截图 PNG |
