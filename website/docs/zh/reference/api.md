# REST 与 SSE 接口参考

接口由 `backend/app/main.py` 的 FastAPI 应用提供（版本 `0.7.0`）。任务时间戳使用带时区偏移量的 ISO 8601 格式，如 `2026-10-24T02:00:00.000+00:00`。

## 1. 访问令牌与会话鉴权 (`backend/app/api/access.py`) {#auth-session}

当服务端配置了 `VIDHARBOR_TOKEN`（`.env` 中的 `TOKEN`）时，除 `/api/health` 与 `/api/auth/session` 外的所有 `/api/*` 请求必须携带以下任一凭证：

- 请求头：`X-Vidharbor-Token: <token>`
- 会话 Cookie：`vidharbor_session`（通过 `POST /api/auth/session` 换取）

| 方法与路径 | 是否需鉴权 | 说明 |
| --- | --- | --- |
| `GET /api/health` | 否 | 健康检查，返回 `{"ok": true, "version": "0.7.0"}` |
| `GET /api/auth/session` | 否 | 返回 `{"required": bool, "authenticated": bool}` |
| `POST /api/auth/session` | 否 | 请求体 `{"token":"..."}`。下发 `vidharbor_session` Cookie，设有 `HttpOnly`、`SameSite=Strict`，最长保存 365 天，HTTPS 下附加 `Secure`。服务端更换令牌后原会话失效。 |

## 2. 下载任务接口 (`backend/app/api/tasks.py`) {#tasks-api}

下载任务、本地化批次和上传任务共用删除规则。`?intent=cancel` 请求取消，省略参数时也只尝试取消。只有 `?intent=delete` 才能删除终态记录。状态与操作冲突时返回 `409`，请刷新并确认操作后再发起新请求。

下载任务与视频的删除接口还可传查询参数 `expected_created_at`。将记录的 `created_at` 原值做 URL 编码，保留微秒和时区偏移。时间不匹配时返回 `409`，避免误操作复用同一 ID 的新记录。

| 方法与路径 | 请求体 / 查询参数 | 响应与行为说明 |
| --- | --- | --- |
| `POST /api/tasks` | `{"urls": ["..."], "options": {"max_height": 1080, "codec": "h265", "sub_langs": [...], "audio_langs": [...]}}`（`options` 可选） | 自动从粘贴文本提取 HTTP(S) 链接，与队列中活动任务（`pending` / `running`）去重，返回 `{"tasks": [...], "skipped": int}` |
| `GET /api/tasks` | `schedule_id`、`page`、`page_size`（1–1000）或 `limit`（默认 200） | 按 ID 倒序返回 `tasks`、`total`、`page`、`page_size` 与 `active_count`。`page_size` 优先于 `limit`。 |
| `DELETE /api/tasks/{task_id}` | `intent=cancel` 或 `intent=delete`，可选 `expected_created_at` | 取消活动下载或删除终态记录。删除后会发送包含 `id` 和 `deleted: true` 的 `task` 事件。 |
| `POST /api/tasks/{task_id}/retry` | — | 重新排队 `failed` 或 `canceled` 任务；进行中任务返回 `400`，若同视频已有其他活动任务在队列则返回 `409` |

## 3. 视频库与标签接口 (`backend/app/api/videos.py`) {#videos-api}

| 方法与路径 | 查询参数 | 响应与行为说明 |
| --- | --- | --- |
| `GET /api/videos` | `q`、`platform`、`tag`（逗号分隔多标签 AND 过滤）、`page`（`1`）、`page_size`（`48`，上限 `200`） | 返回分页结果 `{"total": int, "page": int, "page_size": int, "items": [...]}`，预加载标签与字幕计数（无 N+1 查询，且不加载 `raw_metadata` 大字段） |
| `GET /api/videos/{video_id}` | — | 返回单条视频完整信息、绝对路径 `absolute_path`、`file_exists`、标签列表与字幕列表 |
| `GET /api/videos/{video_id}/file` | 支持 HTTP `Range` 请求头（含 `bytes=start-end` 与后缀 `bytes=-N`） | 流式返回 `.mp4` 视频文件（`206 Partial Content` / `200 OK`） |
| `GET /api/videos/{video_id}/thumbnail` | — | 返回本地缩略图，缺失时返回 `404`。 |
| `GET /api/videos/{video_id}/subtitles/{sub_id}` | — | 返回原始 `.srt` 字幕全文（`text/plain; charset=utf-8`） |
| `GET /api/videos/{video_id}/subtitles/{sub_id}/vtt` | — | 将 SRT 实时转换为 `text/vtt` 供浏览器 `<track>` 挂载显示 |
| `DELETE /api/videos/{video_id}` | `delete_files` 默认 `true`，可选 `expected_created_at` | 有本地化、上传或补传任务正在使用视频时返回 `409`。清理失败会返回 `deleted: false` 和 `files_failed`，保留视频记录以便重试，已删除的文件不会回滚。 |
| `GET /api/tags` | `?platform=` | 返回按视频数量降序排列的标签聚合列表 `{"tags": [{"name": "...", "count": int}]}` |

### 字幕翻译与配音 {#localizations-api}

| 方法与路径 | 响应与行为 |
| --- | --- |
| `GET /api/videos/{video_id}/localizations/source` | 返回音轨、内嵌文本字幕、库内字幕 `subtitles`、服务能力与 `visual_speaker_analysis` 默认值。 |
| `GET /api/videos/{video_id}/localizations` | 返回 `{"tasks": [...]}`，每个目标语种一条记录，已完成记录含产物地址 |
| `POST /api/videos/{video_id}/localizations` | 按 `target_languages` 排队，`mode` 可选 `subtitle`、`dub`、`interpret`。可指定 `audio_stream`、`source_language` 以及 `subtitle_id` 或 `subtitle_stream`。`llm_provider`、`asr_provider` 和 `tts_provider` 可选 `openai` 或 `volc`。`interpret_provider` 选择 OpenAI 原声直译或火山原声参考配音，省略则自动选择。使用已授权的 OpenAI 自定义音色需要 `clone_authorized: true` |
| `DELETE /api/videos/{video_id}/localizations/{task_id}` | 取消排队中或运行中的任务 |
| `POST /api/videos/{video_id}/localizations/{task_id}/retry` | 将失败或取消的任务重新排队。OpenAI 原声直译可通过 `interpret_protocol` 选择 `realtime_translate` 或 `chat_audio` |
| `POST /api/videos/{video_id}/localizations/{task_id}/redub` | 为已完成的火山原声参考配音重新识别说话人，并将新版配音加入队列。可用 `max_speakers` 设置人数上限（1–32） |
| `POST /api/videos/{video_id}/localizations/{task_id}/revise` | 为已完成的结果创建新版本，返回 `202` 及 `batch`、`tasks`。可传按说话人 ID 指定的 `voice_overrides`（支持的火山配音）和／或按字幕段 ID 指定的 `text_overrides`（已有合规替换记录）。保留原结果 |
| `GET /api/videos/{video_id}/localizations/{task_id}/{filename}` | 提供已完成的 MP4、SRT、VTT，支持 Range。加 `?download=true` 按附件下载 |
| `DELETE /api/videos/{video_id}/localizations/{task_id}/result` | 删除已完成的单语种结果。正在使用的结果返回 `409`，延迟清理会返回 `cleanup_pending: true`。 |
| `GET /api/localizations` | 按 `status`、`video_id`、`q`、`page` 和 `page_size` 筛选，返回 `batches`、`total`、`active_count` 和分页信息。 |
| `POST /api/localizations` | 请求体包含 `video_id` 和单视频接口的本地化选项。返回 `202`、`batch` 和 `tasks`。 |
| `GET /api/localizations/{batch_id}` | 返回批次及单语种任务，支持直接打开批次详情。 |
| `DELETE /api/localizations/{batch_id}` | `intent=cancel` 取消活动批次，`intent=delete` 删除已结束的批次及结果。结果被占用时返回 `409`。 |
| `POST /api/localizations/{batch_id}/retry` | 仅重新排队该批次内失败或已取消的语种。 |
| `GET /api/localizations/{batch_id}/stages/{stage}` | 获取共享准备阶段详情、可用性及预览链接。 |
| `GET /api/localizations/{batch_id}/languages/{task_id}/stages/{stage}` | 获取单语种阶段详情、错误和可用的输出。 |
| `GET /api/localizations/{batch_id}/shared/{asset_path}` | 读取共享素材，如源字幕、声音样本和角色预览帧。 |

火山原声参考配音可在创建时传 `visual_speaker_analysis: false` 关闭抽帧。默认行为、发往模型的内容和回退方式见[本地化配置](./configuration.md#localization-config)。

创建任务时可传 `language_compliance`，例如 `{"audience":"teen","region":"JP"}`，让翻译模型给出措辞替换建议。需提供 `audience`（`all_ages`、`teen` 或 `adult`）、`region`，或同时提供两项。OpenAI 原声直译不支持该选项。工作台的翻译阶段会显示替换及原因；模型审校不等于法律合规判定。

`localization` SSE 事件与任务列表返回相同的单语种任务状态。`fallback_ranges` 记录历史结果或同语种配音中保留原声的区间，每项为 `{start_ms, end_ms}`，单位为毫秒。连续回退的台词间隔不超过 1.2 秒时会连同句间原声合为一个区间。没有区间记录时返回空数组。

## 4. 热门榜单与定时任务 (`charts.py`, `schedules.py`) {#charts-schedules-api}

| 方法与路径 | 参数 / 请求体 | 响应与行为说明 |
| --- | --- | --- |
| `GET /api/charts` | — | 返回支持的平台列表：`bilibili`、`youtube`、`tiktok`、`douyin` |
| `GET /api/charts/{platform}` | `?category=&period=&refresh=false&meta=false` | `meta=true` 仅返回分类和周期。缓存有效期 30 分钟。通过 `degraded` 和 `message` 查看请求失败或 YouTube 周期筛选限制。 |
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
| `GET /api/settings/localization/volc-voices` | 返回火山音色目录。 |
| `POST /api/settings/localization/test` | `provider` 取 `openai` 或 `volc`，`capability` 可选 `llm`、`asr`、`tts` 或 `interpret`。仅 `volc` 支持 `vision`。火山 `interpret` 测试音色匹配和合成。OpenAI 自定义音色需 `clone_authorized: true`。测试使用内置样本和已保存的服务凭据。 |
| `GET /api/auth/cookies` | 返回各平台的 `nickname`、`browser_profile`、`browser_login_supported` 等状态以及支持的浏览器列表。 |
| `POST /api/auth/browser-login/{platform}` | 启动 YouTube、抖音或 TikTok 交互登录。 |
| `GET /api/auth/browser-login/{platform}` | 轮询会话状态及控制台内的登录画面。 |
| `POST /api/auth/browser-login/{platform}/refresh` | 刷新活动登录页面。 |
| `POST /api/auth/browser-login/{platform}/action` | 发送 `click`、`drag`、`key`、`text` 或 `scroll`，指针坐标使用 0 至 1 的比例。 |
| `DELETE /api/auth/browser-login/{platform}` | 取消当前登录会话，保留已保存的账号。 |
| `POST /api/auth/bilibili/qr` | 生成 B站登录二维码（返回 `qrcode_key`、`qr_data_url`、`expires_in: 180`） |
| `GET /api/auth/bilibili/qr/{key}` | 轮询扫码状态（`waiting`、`scanned`、`expired`、`success`），成功时自动保存 `bilibili.txt` |
| `POST /api/auth/cookies/{platform}/upload` | 上传 Netscape 格式 `cookies.txt`（自动按平台域名过滤） |
| `POST /api/auth/cookies/{platform}/import` | 请求体 `{"browser": "firefox", "profile": ""}`，从本机浏览器解密导入 cookies |
| `DELETE /api/auth/cookies/{platform}` | 删除对应平台的 Cookies 和浏览器档案。账号被占用时返回 `409`，已有档案时上传或导入也会返回 `409`。 |
| `GET /api/stats` | 返回视频数量、存储用量及近 14 天入库统计。`active_counts` 统计所有页中的 `downloads`、`localizations`（批次）和 `uploads` 活跃数量。 |
| `GET /api/events` | Server-Sent Events (`text/event-stream`) 实时推送 `hello`、`tasks`、`localization_batches`、`uploads`（初始快照）、`task`、`localization`、`localization_batch`、`upload`、`log` 与 `stats_dirty` |

## 6. 平台自动上传接口 (`backend/app/api/uploads.py`) {#uploads-api}

创建上传时，可将预览素材的 `video.created_at` 原值传给 `expected_video_created_at`。若视频已被同编号的新素材替换，服务端返回 `409`。

平台就绪信息包含 `account_revision`。单平台创建或重试时可在请求体传入该值，批量创建时可在各目标的 `platform_overrides[platform]` 中分别传入。账号已切换时返回 `409`，请刷新就绪信息并重新确认目标账号。

上传快照包含 `account_revision`、`execution_id` 以及精确到微秒的时间戳。为防止旧页面误操作，可将快照中的 `updated_at` 和 `execution_id` 原值分别作为 `expected_updated_at` 和 `expected_execution_id` 传回。编辑、重试时放入 JSON 请求体，取消、删除、补传字幕时放入查询参数。任一值不匹配时返回 `409`，请刷新任务后再操作。

| 方法与路径 | 参数 / 请求体 | 响应与行为说明 |
| --- | --- | --- |
| `GET /api/uploads/platforms` | — | 返回四平台能力、分类、登录就绪状态和账号版本。`agent_enabled` 决定是否显示 Agent 待审稿入口。`guarded_visibilities` 列出使用专用草稿操作或在提交前确认可见性的非公开模式。 |
| `POST /api/uploads/platforms/{platform}/check` | — | 主动校验平台登录态（B站在线验证并刷新最新分区缓存） |
| `GET /api/uploads/sources/{video_id}` | — | 列出指定视频可用的本地化配音、库内字幕与 LLM 配置状态 |
| `POST /api/uploads/generate-metadata` | `video_id`、`platform`、`language` 等 | 调用已配置 LLM 预览生成平台元数据并按字数/标签上限清洗 |
| `GET /api/uploads` | `status`、`platform`、`video_id`、`q`、`page`、`page_size` | 分页返回上传任务快照与 `active_count` |
| `POST /api/uploads` | `CreateUploadReq` | 单平台或多平台入队（`202`）。可以在顶层或 `platform_overrides` 中按平台传 `visibility` 和带时区的 `scheduled_at`。非法组合返回 `422`。 |
| `GET /api/uploads/{task_id}` | — | 返回单任务全流程阶段时间线、字节进度、告警与步骤截图清单 |
| `PUT /api/uploads/{task_id}` | `UpdateUploadReq` | 仅可编辑尚未向平台提交的失败或取消任务，旧定时任务需重新确认时间。 |
| `POST /api/uploads/{task_id}/retry` | `{"regenerate_metadata": bool}` | 确认未提交的失败或取消任务可重新排队（`202`），已提交或结果待核对时返回 `409`。 |
| `POST /api/uploads/{task_id}/upload-subtitle` | — | 仅为 `can_retry_subtitle` 为真的哔哩哔哩正式稿件补传 BCC。草稿不支持。 |
| `DELETE /api/uploads/{task_id}` | `intent=cancel` 或 `intent=delete` | 提交前取消（`202`）或删除终态本地记录及截图（`200`）。状态冲突或仍在补传时返回 `409`。 |
| `GET /api/uploads/{task_id}/screenshots/{filename}` | `execution_id` | 使用快照中带执行标识的地址读取 PNG。旧执行标识返回 `404`。 |

入队前请核对[各平台选项](./configuration.md#upload-config)。YouTube 和抖音定时时间需精确到整分钟。`submission_state` 取 `not_submitted`、`uncertain` 或 `confirmed`。操作前检查 `can_cancel`、`can_edit` 和 `can_retry`。`needs_review` 为真时，请到创作者后台核对。提交结果不明时禁止直接重试。`schedule_verified` 表示排期是否核实。`subtitle_status` 独立报告 `none`、`pending`、`deferred`、`confirmed`、`failed` 或 `uncertain`。


## 7. Agent 工作流审核 {#agent-workflows}

仅在启用 [MCP 与运营策略](../guide/agent.md) 后可用。下列接口使用控制台令牌或会话。MCP 客户端单独向 `/mcp` 发送带专用 Bearer 令牌的 Streamable HTTP 请求，无法调用控制台的审批接口。

| 方法与路径 | 参数 | 行为 |
| --- | --- | --- |
| `GET /api/agent/workflows` | 可选 `status`、`limit`（1–100，默认 30） | 最近创建的工作流摘要，`pending_review` 表示尚未上传的本地待审稿。 |
| `GET /api/agent/workflows/{workflow_id}` | — | 查看计划、账号版本、下载、配音、预览路径和各平台回执。 |
| `POST /api/agent/workflows/{workflow_id}/approve` | `{"expected_updated_at":"<详情中的 updated_at 原值>"}` | 放行后创建真实上传任务，返回 202。账号、状态或版本变化时返回 409。 |
| `POST /api/agent/workflows/{workflow_id}/cancel` | — | 在放行前停止流程，保留已有素材和产物。放行后需在上传中心单独处理。 |
