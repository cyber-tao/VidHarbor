# 系统架构与媒体管线

VidHarbor 采用单进程 Python 3.11+（`FastAPI` + `uvicorn`）与 Vue 3 单页应用架构，底层使用开启 WAL 模式的 SQLite 数据库（`PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA foreign_keys=ON`）。

## 1. 核心模块职责映射 {#module-map}

| 源码路径 | 核心职责 |
| --- | --- |
| `backend/app/main.py` | FastAPI 生命周期管理、启动依赖自检、API 路由挂载与前端构建产物 SPA 回退托管 |
| `backend/app/config.py` | 三层配置合并（`config.toml` < `VIDHARBOR_*` 环境变量 < SQLite `app_settings`）、平台专属 cookies 路径解析与时区校验 |
| `backend/app/db.py` 与 `models.py` | SQLAlchemy 2.0 引擎（`check_same_thread=False`、`busy_timeout=5000`），存储媒体、下载、本地化、上传、榜单缓存、定时任务、Agent 工作流及设置 |
| `backend/app/agent/` 与 `api/agent.py` | MCP 提供选题与制作工具，控制台单独审批。外部 Agent 使用 [运营 Skill](../guide/agent.md) 发起一轮选题，服务端独立推进已提交的工作流。 |
| `backend/app/uploader/` | 解析媒体与字幕、生成元数据、适配平台上传、记录提交回执和待核对状态 |
| `backend/app/downloader/urlnorm.py` | 提取 HTTP(S) 链接并展开支持的抖音、TikTok 短链 |
| `backend/app/downloader/options.py` | `DownloadOptions` 校验、`yt-dlp` 格式选择器拼装（`build_format_selector`）与规范视频 ID 提取（`parse_source_id`、`equivalent_source_ids`） |
| `backend/app/downloader/engine.py` | `TaskQueue` 调度线程、全局与分平台并发控制、下载前去重，以及 `yt-dlp` → Evil0ctal v5 自动切换 |
| `backend/app/downloader/encoders.py` | 运行时解析 `ffmpeg -encoders` 并执行 1 帧 `640x360` 试编码探测（`hevc_nvenc` → `hevc_qsv` → `hevc_amf` → `hevc_videotoolbox` → `libx265`） |
| `backend/app/downloader/postprocess.py` | `ffprobe` 流信息探测、`ensure_mp4` 封装/转码决策、全局 `_Limiter` 转码信号量、文件原子入库回滚与 SRT 转 VTT |
| `backend/app/localization/` | 字幕翻译、语音识别、语音合成的适配器，以及本地音频分离和混音的独立工作线程 |
| `backend/app/charts/` | 四平台榜单适配器（`bilibili.py`、`youtube.py`、`douyin.py`、`tiktok.py`） |
| `backend/app/scheduler.py` | APScheduler 定时任务注册、`claim_run` 单轮互斥锁与去重入队 |
| `frontend/src/` | Vue 3 + Vite + Tailwind CSS + Naive UI + ECharts + Pinia 前端控制台，内置 `i18n.js`（中英双语与深浅双色主题） |

## 2. 双层并发控制与独立转码限流 {#concurrency}

VidHarbor 将网络下载并发与耗时的 CPU/GPU 转码并发完全解耦：

1. **下载调度器（`engine.py` 中的 `TaskQueue._dispatch_loop`）：**
   - 每轮调度动态读取 `download.concurrency`（全局上限，默认 `2`）和 `download.per_platform_concurrency`（单平台上限，默认 `2`）。
   - 若 B站已有 2 个下载任务正在进行，后续 B站任务保持 `pending` 排队，而 YouTube 或 TikTok 任务仍可在全局额度内正常启动。
2. **转码限流器（`postprocess.py` 中的 `_transcode_limiter`）：**
   - 按 `library.transcode_concurrency` 限制下载管线同时执行的 FFmpeg 转码进程数，默认 `1`。
   - **关键设计：** 当 `ensure_mp4` 判定源视频可以直接 **无损封装（`remux`）** 时，完全不占用 `_transcode_limiter` 槽位，直接执行 `ffmpeg -c copy` 秒级完成入库。

## 3. 下载前三级去重与等价 ID 识别 {#deduplication}

系统在三个阶段执行去重（`options.py`、`engine.py`、`postprocess.py`）：

1. **入队去重（`POST /api/tasks` 与 `scheduler.py`）：**
   `dedup_key(platform, url)` 将不同形态的链接归一为 `<platform>:<source_id>`（例如 `https://youtu.be/dQw4w9WgXcQ` 与 `https://www.youtube.com/watch?v=dQw4w9WgXcQ` 均归一为 `youtube:dQw4w9WgXcQ`），已在队列中（`pending` / `running`）的视频不重复建任务。 未识别 ID 时按原始 URL 比对。`b23.tv` 可识别为 B站，但入队前不展开，长短链接可能分别进入队列。
2. **下载前查库（`TaskQueue._run`）：**
   工作线程在调用 `yt-dlp` 前，用已规范化的 URL 通过 `source_id_candidates(platform, url)` 查询 `videos` 表。针对 B站分 P 视频，不带 `p` 的 `BV1xx` 链接会同时匹配库中的 `BV1xx_p1`。匹配到记录且媒体文件可用时，任务直接标记为 `completed` 并关联已有 `video_id`。原媒体文件缺失时可重新下载并修复该记录。
3. **数据库唯一约束兜底（`uq_video_platform_source`）：**
   `videos` 表强制 `(platform, source_id)` 唯一约束。若极端并发下两个相同视频同时完成下载，`ingest()` 捕获冲突后会回滚并清理多余文件，自动收敛到已入库记录。

## 4. `ensure_mp4` 封装与转码决策树 {#ensure-mp4}

```text
下载完成的原始媒体文件 (来自 yt-dlp 或 Evil0ctal)
  │
  ├─► ffprobe JSON 流探测 (检查视频流与音频流)
  │     └── 无视频流？ → 拒绝入库 (纯音频或图集作品不入库)
  │
  ├─► 目标编码 = h265 (默认)
  │     ├── 源视频编码为 hevc / h265？
  │     │     └── 是 → -c:v copy -tag:v hvc1 (无损封装 Remux)
  │     └── 否 → detect_hevc_encoder() → hevc_nvenc / hevc_qsv / hevc_amf / hevc_videotoolbox / libx265 + -tag:v hvc1
  │
  ├─► 目标编码 = h264
  │     ├── 源视频编码为 h264？
  │     │     └── 是 → -c:v copy (无损封装 Remux)
  │     └── 否 → -c:v libx264 -crf 18 -preset medium -pix_fmt yuv420p
  │
  ├─► 音频流处理
  │     ├── 无音频流 → -an
  │     ├── 源音频编码为 aac → -c:a copy
  │     └── 其他音频编码 → -c:a aac -b:a 192k
  │
  └─► 输出：ffmpeg ... -movflags +faststart final.mp4
```

## 5. 字幕翻译与配音 {#video-localization}

从视频详情页为已入库视频提交任务。字幕与配音由独立的后台工作线程处理。每个目标语种在 SQLite 中有一条 `localization_tasks` 记录，同一批任务共享源视频准备结果。

管线优先使用符合条件的下载字幕或内嵌文本字幕，需要时转写源音频。配音使用 MRX 在本机分离对白与背景，将生成的语音和分离出的音乐、音效重新混合，复制原视频流并封装为新的 MP4。所选服务按环节接收所需输入，例如用于转写的源音频、用于翻译和合成的字幕文本，或用于 OpenAI 原声直译的独立对白；OpenAI 原声直译返回的字幕时间为估算值。文本翻译可在翻译阶段记录语言合规建议。工作台修订按需复用已保存的字幕段和音色分配，并生成独立结果。 火山原声参考配音默认允许向模型发送视频抽帧、语音和转写片段，服务设置与单次任务均可关闭视觉分析。

临时文件位于 `<library>/.tmp/localizations/<batch_id>/`。任务完成后，SRT、VTT 及配音 MP4 写入 `<library>/localizations/<video_id>/<batch_id>/<task_id>/`。服务器重启后继续处理排队任务，中断的运行中任务标为失败，可重试。删除视频会移除关联任务记录，选择同时删除文件时也会尝试删除生成产物。

具体选项和接口见[服务配置](./configuration.md#localization-config)及[字幕翻译与配音 API](./api.md#localizations-api)。

### Agent 工作流与记录

`agent_creator_observations` 保存平台返回的创作者 ID，`agent_trend_samples` 保存不同抓取时刻的榜单读数。`agent_workflows` 用唯一请求 ID 关联下载、本地化和上传记录。删除视频后仍保留工作流记录，待审稿缺少素材时只能取消。MCP 默认关闭，启用后定时检查已提交任务，下一轮选题由客户端触发。

## 6. 旧库迁移 {#database-migration}

首次从 `data/vidlib.db` 迁移时，应用在启动阶段创建 SQLite 一致性备份，完成完整性检查后通过硬链接生成 `data/vidharbor.db`。升级前请停止其他写入。数据目录所在的文件系统需支持硬链接，并有足够空间存放副本。

迁移成功后保留原库并写入 `data/vidlib.db.migrated` 标记。若新库丢失，应用会停止启动，避免再次迁移已经过时的旧库。请保留标记并[恢复最新备份](../guide/deployment.md#backup)后再启动。
