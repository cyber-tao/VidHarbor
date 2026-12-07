<div align="center">

# VidHarbor · 影坞

**自托管多平台视频库，支持字幕翻译与配音。**

[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Vue 3](https://img.shields.io/badge/Vue-3-4FC08D?logo=vuedotjs&logoColor=white)](https://vuejs.org/)
[![yt-dlp](https://img.shields.io/badge/engine-yt--dlp-FF0000?logo=youtube&logoColor=white)](https://github.com/yt-dlp/yt-dlp)
[![Docker](https://img.shields.io/badge/deploy-Docker-2496ED?logo=docker&logoColor=white)]()
[![License](https://img.shields.io/badge/license-TBD-gray)]()

[English](README.md) · **简体中文** · [项目文档网站](https://cyber-tao.github.io/VidHarbor/zh/)

</div>

---

VidHarbor（影坞）下载 **YouTube / 哔哩哔哩 / TikTok / 抖音** 视频，统一转为 MP4
（H.265/H.264 + AAC + faststart，硬件编码优先），以规范命名存入本地视频库；元数据与
字幕全部入库（SQLite），并提供带仪表盘、热门榜单（分类×时间段）、定时任务、登录管理
（B站扫码）、设置中心和翻译配音工作台的 Web 控制台。支持 **Windows / Linux / macOS**，
可裸机运行，也可 **Docker** 部署（x86-64 / ARM64）。

![翻译配音工作台的匹配音色阶段，显示两位说话人及换声草稿](website/docs/public/screenshots/localization-voices-zh-dark.png)

*本文界面配图使用示例数据。*

| 模块 | 说明 |
|---|---|
| **浏览器** | Vue 3 + Tailwind + Naive UI + ECharts。仪表盘、热门榜单（分类 × 时间段，批量下载）、任务、视频库（标签筛选）、定时任务、设置（登录管理 / 扫码）、日志抽屉。经 REST + SSE 连接后端 |
| **FastAPI** | uvicorn，单 worker |
| **下载队列** | 线程池，按平台限流<br>• yt-dlp 主引擎：清晰度 / 字幕 / 音轨，下载前去重，失败自动切换<br>• 文案清洗：从分享文案提取链接，展开短链（v.douyin / vm.tiktok）<br>• Evil0ctal v5 兜底：抖音 / TikTok 无水印直链 |
| **后处理** | ffprobe → remux（`-c copy`）或 HEVC 转码（硬件优先：NVENC / QSV / AMF / VideoToolbox）→ 规范命名 |
| **榜单服务** | B站官方 API（综合 / 三日 / 周榜 / 每周必看 / 入站必刷）、YouTube（官方 API 或搜索）、抖音热搜与关键词搜索、TikTok 标签 |
| **定时任务** | APScheduler，多榜单组合，自动跳过库中已有 |
| **登录管理** | B站扫码登录、浏览器 cookies 导入、上传 cookies.txt |
| **SQLite（WAL）** | videos、subtitles、tags、tasks、charts_cache、schedules、app_settings |

## ✨ 功能

- **[翻译配音](#字幕翻译与配音)**：一次生成多个目标语种的翻译字幕或配音，也可直接处理原声对白。支持审校替换措辞，在兼容的火山配音任务中按说话人换音色，并保留原结果。
- **仪表盘**：视频总数、存储占用、今日新增、平台分布、近 14 天入库趋势、最近任务、快速粘贴下载（可选清晰度/字幕/音轨）
- **热门榜单（分类 × 时间段）**：B站（全站+8 分区，综合/三日榜/周榜 + 每周必看/入站必刷）、YouTube（今日/本周/本月 × 6 分类 + 自定义关键词）、TikTok（热门标签 + 自定义标签）、抖音（热搜榜，实时 + 关键词搜索）；卡片多选 → **批量下载**（下载前可选清晰度/编码/字幕/音轨语言）
- **任务页**：实时进度条（下载速度/剩余时间/阶段：下载→合并→转码→完成）、失败原因、选项徽标、取消/重试/删除；重复 URL 自动秒完成（已在库）
- **视频库**：缩略图网格、平台筛选、全文搜索、**标签聚合筛选**（多选=同时满足，来自视频标签自动聚合）；详情页内置播放器 + **字幕轨选择**、**存储绝对路径一键复制**、技术信息、字幕查看、删除；标签可点击跳转筛选
- **定时任务**：每天/每周/间隔/Cron 触发；一个任务可组合多个榜单选择（平台×分类×周期×TopN）；到点自动抓取入库，**库中已有的视频自动跳过**；支持立即运行、启停、上次结果统计。抖音热搜榜的条目是话题而不是视频，不能加入定时任务，请改用抖音关键词搜索
- **设置页**：界面语言（`English` / `简体中文`）与深浅主题（`深色` / `浅色`，侧边栏底部亦可一键切换）、下载默认（清晰度/字幕语言/音轨语言）、编码（H.265/H.264、硬件编码器探测展示）、**登录管理**（B站扫码登录；各平台浏览器导入/上传 cookies.txt）、抖音兜底、存储路径展示复制、时区
- **日志抽屉**：底部全局可折叠终端，实时滚动全部下载/转码/榜单/定时任务日志，支持暂停滚动与清空
- **统一 MP4**：目标编码 H.265（默认）时优先抓取源站 HEVC 流直接封装（免转码、`hvc1` tag），非 HEVC 源按探测到的硬件编码器（NVENC/QSV/AMF/VideoToolbox）转码，无硬件回退 `libx265 CRF24`；也可切回 H.264（remux 优先，转码 `libx264 CRF18`）；全部 `+faststart`
- **规范命名**：`library/videos/{platform}/{uploader}/{YYYYMMDD} - {title} [{id}].mp4`（模板可改，跨平台非法字符自动清洗）；字幕 SRT 与视频同目录同名存放，方便任何播放器自动加载
- **字幕入库**：手动+自动字幕（默认 `zh.* en.*`，可改），SRT 全文存数据库，前端可转 VTT 挂载到 `<track>`
- **音轨语言**：多音轨视频按语言偏好只下载一条首选音轨（如 `zh, ja, en`）
- **去重**：URL 可解析出视频 ID 时下载前直接跳过（不浪费带宽）；入库按平台+ID 唯一约束兜底

## 🖼️ Web 控制台界面预览（中英双语 & 深浅双色主题）

Web 控制台原生支持 **English / 简体中文** 双语与 **深色（Dark）/ 浅色（Light）** 主题（可在左侧边栏底部工具栏或「设置」页面一键切换）：

| 热门榜单（分类 × 时间周期） | 视频库与多标签聚合筛选 |
|---|---|
| ![热门榜单](website/docs/public/screenshots/charts-zh-dark.png) | ![视频库](website/docs/public/screenshots/library-zh-dark.png) |
| **定时任务（APScheduler 多榜单组合）** | **设置中心（中文浅色主题）** |
| ![定时任务](website/docs/public/screenshots/schedules-zh-dark.png) | ![设置中心浅色主题](website/docs/public/screenshots/settings-zh-light.png) |

## ⚡ 核心工作流与后处理实测

### 1. 从杂乱 App 分享口令到规范化本地视频库

直接将手机 App 分享口令或多平台视频链接粘贴到 **快速下载** 或 **下载任务** 输入框：

```text
# 输入：App 分享文案（混杂推广词与短链）+ 多平台链接
7.43 复制打开抖音，看看【极客工坊的作品】万兆家庭影音库理线实录 https://v.douyin.com/iY8xYz1/
https://youtu.be/dQw4w9WgXcQ
https://www.bilibili.com/video/BV1GJ411x7h7
```

VidHarbor 自动提取链接、展开 `v.douyin.com` / `vm.tiktok.com` / `b23.tv` 短链、在调用 `yt-dlp` 前比对活动队列与 SQLite `videos` 表去重，并输出规范命名的视频、封面与同名 SRT 字幕：

```text
library/videos/
├── bilibili/索尼音乐中国/
│   ├── 20191231 - 【官方 MV】Never Gonna Give You Up - Rick Astley [BV1GJ411x7h7].mp4
│   ├── 20191231 - 【官方 MV】Never Gonna Give You Up - Rick Astley [BV1GJ411x7h7].jpg
│   └── 20191231 - 【官方 MV】Never Gonna Give You Up - Rick Astley [BV1GJ411x7h7].en-US.srt
└── douyin/GeekWorkshop/
    ├── 20261018 - 10GbE Home Media Library Cabling & Silent Cooling Walkthrough [742700192831].mp4
    └── 20261018 - 10GbE Home Media Library Cabling & Silent Cooling Walkthrough [742700192831].jpg
```

### 2. 无损优先 `ensure_mp4` 封装管线（实测对比）

网络下载并发（`download.concurrency` / `download.per_platform_concurrency`）与 FFmpeg 转码并发（`library.transcode_concurrency`）通过独立信号量隔离。当目标编码为 `h265`（默认）且源流已是 HEVC+AAC 时，直接执行无损封装而不占用转码槽位：

| 后处理路径（5.0 秒 1080p@30fps + AAC → MP4 `+faststart`, FFmpeg 9.0） | 动作 | 5 次采样中位耗时 | 速度对比与说明 |
|---|---|---|---|
| **HEVC 源流 → 无损 Remux** (`-c:v copy -tag:v hvc1 -c:a copy`) | `remux` | **`525.8 ms`** (±4.2 ms) | **快 3.9 倍**（耗时减少 74.1%），零画质损耗，不占用全局转码并发槽位 |
| **H.264 源流 → 软件转码** (`libx265 -crf 24 -preset medium -tag:v hvc1`) | `transcode` | `2033.2 ms` (±1.3 ms) | 仅当源流非 HEVC 且未探测到可用硬件编码器（`hevc_nvenc` / `hevc_qsv` / `hevc_amf` / `hevc_videotoolbox`）时回退使用 |

*（原始测试数据与复现命令见 [`website/docs/public/evidence/postprocess-benchmark.json`](website/docs/public/evidence/postprocess-benchmark.json)。）*

## 🚀 快速开始

最快的途径是 **Docker**（下一节）。裸机运行需要：**Python 3.11+**、
[uv](https://docs.astral.sh/uv/)、**Node 18+**、**ffmpeg**（含 ffprobe）。

### Docker（一条命令，跨平台）

适用于 Linux / macOS / Windows，x86-64 与 ARM64 —— 只需装好 Docker：

```bash
./deploy.sh          # Linux / macOS / WSL / Git Bash（或 bash deploy.sh）
.\deploy.ps1         # Windows PowerShell
# 手动等价命令：docker compose up -d --build
```

脚本会检查 Docker/Compose（Linux 下可代为安装 Docker）、生成 `.env`（端口/时区/GPU/
Evil0ctal 开关），默认同时部署 **Evil0ctal 兜底服务**，然后构建多阶段镜像（Vue 前端
构建 → FastAPI + ffmpeg 运行时）并启动全部服务。打开 <http://127.0.0.1:8666>。

**Evil0ctal 兜底（抖音/TikTok）** —— `WITH_EVIL0CTAL=1`（默认）时脚本会克隆
[Douyin_TikTok_Download_API](https://github.com/Evil0ctal/Douyin_TikTok_Download_API) v5
到 `tools/dtk`，生成随机密钥并启动其栈（postgres/redis/api 用预构建镜像，浏览器容器
本地构建；首次约 10 分钟、约 5GB）。**首次初始化向导、创建 API Key
（douyin:read + tiktok:read）并接入 VidHarbor 设置全部自动完成，无需打开控制台手动
操作**。VidHarbor 自动通过共享 docker 网络指向它（`http://api:8000`）。控制台账号密码
存于 `tools/dtk/.env`（服务器上打开控制台建议走 SSH 隧道）。设 `WITH_EVIL0CTAL=0`
可完全跳过该栈；在 `.env` 手动填 `EVIL0CTAL_API_KEY` 则切换为手动 Key 管理。

**GPU 硬件转码** —— 在 `.env` 里设置 `GPU=`：

| 取值 | 编码器 | 要求 |
|---|---|---|
| `nvidia` | `hevc_nvenc` | NVIDIA 驱动 + [nvidia-container-toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)（Windows Docker Desktop ≥ 4.29 自动支持，需启用 `video` 驱动能力） |
| `intel` | `hevc_qsv` | Linux 宿主机 + Intel 核显（直通 `/dev/dri`） |
| `auto` | 自动探测 | `nvidia-smi` 且 docker nvidia 运行时可用 → nvidia；有 `/dev/dri` → intel；否则 CPU |
| `cpu` | `libx265` | 无（回退） |

应用运行时会自行探测并试编码（`hw_encoder=auto`），无需其他配置。AMD 显卡注意：镜像
内置的 Debian ffmpeg 不含 AMF 编码器，AMD 会回退 CPU 转码。

**访问控制（暴露到局域网/公网时建议开启）** —— 默认无鉴权，端口绑定 `0.0.0.0`（局域网
可达）。若部署环境不完全可信，在 `.env` 设置：

```bash
TOKEN=<随机长字符串>    # 设置后除 /api/health 与登录接口外，所有 API 需携带令牌
BIND_IP=127.0.0.1       # 端口只绑定本机（默认 0.0.0.0）
```

设置 `TOKEN` 后，浏览器首次访问 `http://<host>:8666/#token=<令牌>`（或在页面弹出的输入框
里填写令牌）即可——浏览器用它换取 HttpOnly 会话 Cookie，之后令牌不会再出现在 URL 和服务器
访问日志里；程序化调用使用 `X-Vidharbor-Token` 请求头（不再接受 `?token=`，见下文「升级说明」）。

- 数据落在绑定挂载目录，与裸机安装完全一致：`./data`（SQLite 库、cookies）与
  `./library`（视频）
- `config.toml` 可选（绝大多数设置在 Web 设置页即可修改）；容器配置也可用
  `VIDHARBOR_<section>__<field>` 环境变量注入，优先级：`config.toml` < 环境变量 <
  设置页。容器内 `[server]` 固定绑定 `0.0.0.0:8666` —— 改**宿主**端口请用 `.env` 的 `PORT`
- 手动部署在宿主机上的 Evil0ctal（非脚本部署）：`.env` 里设
  `EVIL0CTAL_BASE_URL=http://host.docker.internal:8000`
- 日常管理：`./deploy.sh logs | status | update | backup | down | restart`；
  构建并推送多架构镜像（`linux/amd64` + `linux/arm64`）：
  `./deploy.sh buildx <registry/image:tag>`

### Windows

```powershell
# 1. ffmpeg（已装可跳过）
winget install Gyan.FFmpeg

# 2. 后端依赖 + 前端构建
cd backend; uv sync
cd ..\frontend; npm install; npm run build

# 3. 启动（读取 config.toml 的 [server]，默认 127.0.0.1:8666）
cd ..\backend
uv run python run.py
```

### Linux (Debian/Ubuntu)

```bash
sudo apt update && sudo apt install -y ffmpeg  # 或静态构建: https://johnvansickle.com/ffmpeg/
curl -LsSf https://astral.sh/uv/install.sh | sh
cd vidharbor/backend && uv sync
cd ../frontend && npm install && npm run build
cd ../backend && uv run python run.py
```

### macOS

```bash
brew install ffmpeg uv
cd vidharbor/backend && uv sync
cd ../frontend && npm install && npm run build
cd ../backend && uv run python run.py
```

打开 <http://127.0.0.1:8666>。

> **定时任务注意**：调度器随应用启动，请保持**单 worker** 运行（默认 `run.py`/`uvicorn`
> 均为单 worker）；多 worker 会导致定时任务重复触发。

### 开发模式

```bash
# 后端（自动重载；优雅关闭上限避免未断开的 SSE 连接卡住重载）
cd backend && uv run uvicorn app.main:app --reload --timeout-graceful-shutdown 5

# 前端（Vite 开发服务器，自动代理 /api）
cd frontend && npm run dev

# 项目文档网站（VitePress，英文 /VidHarbor/，中文 /VidHarbor/zh/）
cd website && npm ci && npm run dev
```

### 项目网站与 GitHub Pages 部署

项目网站位于 `website/`（VitePress 1.6.4），构建产物输出至 `website/dist`，通过 `.github/workflows/deploy-pages.yml` 在 `master` 分支推送或手动触发时发布至 `https://cyber-tao.github.io/VidHarbor/`：

```bash
cd website && npm ci && npm run build && npm run preview
```

仓库首次启用 GitHub Pages 的一次性设置步骤：

1. 在 GitHub 仓库进入 **Settings → Pages → Build and deployment → Source**，选择 **GitHub Actions**。
2. 确认仓库/组织策略允许运行 GitHub Actions 及官方 `actions/*`，且 `github-pages` 环境保护规则允许 `master` 分支部署。
3. 推送提交至 `master` 分支（或在 Actions 页面手动点击 **Run workflow** 执行 `.github/workflows/deploy-pages.yml`）。若使用自定义域名，请在仓库 Pages 设置中绑定域名并完成 DNS 与 HTTPS 配置。

运行测试 —— pytest 用例覆盖命名清洗/字幕解析/榜单服务/格式选择器/选项解析/编码器探测/
cookies 导入/访问控制/设置/任务队列与定时任务（去重、并发、关闭）/API 冒烟：

```bash
cd backend && uv run pytest
```

### 开机自启（可选）

Linux systemd（用户级服务）：

```ini
# ~/.config/systemd/user/vidharbor.service
[Unit]
Description=VidHarbor
After=network.target

[Service]
WorkingDirectory=%h/vidharbor/backend
ExecStart=%h/.local/bin/uv run python run.py
Restart=on-failure

[Install]
WantedBy=default.target
```

`systemctl --user enable --now vidharbor`。macOS 用 launchd 的 `RunAtLoad` 同理。

## ⚙️ 配置（可选）

复制 `config.example.toml` 为 `config.toml`（全部配置项与默认值以它为准）；标注 **[Web]**
的字段也可在 Web「设置」页修改（存数据库，优先生效）：

| 配置 | 说明 |
|---|---|
| `library.root` | 视频库根目录（默认 `<项目>/library`） |
| `library.name_template` | 命名模板，字段：`platform uploader upload_date title id` |
| `library.video_codec` [Web] | 入库目标编码 `h265`(默认)/`h264` |
| `library.hw_encoder` [Web] | HEVC 编码器 `auto`(硬件优先)/`libx265`/`hevc_nvenc` 等 |
| `library.transcode_concurrency` [Web] | 同时转码任务数（默认 1，超出排队；remux 不占槽位） |
| `download.concurrency` [Web] | 同时下载任务数（默认 2，保存后即时生效） |
| `download.per_platform_concurrency` [Web] | 同一平台同时下载数上限（默认 2，防风控/限速） |
| `download.max_height` [Web] | 最高分辨率（默认 1080，0=不限） |
| `download.sub_langs` [Web] | 字幕语言（yt-dlp 正则） |
| `download.audio_langs` [Web] | 音轨语言偏好（按顺序，空=原声） |
| `download.cookies_file` | 全局兜底 cookies.txt（服务器上的文件路径，不能在 Web 端修改；平台专属 cookies 见登录管理） |
| `download.proxy` [Web] | 出口代理（`http://host:port` / `socks5://host:port`），用于下载、榜单请求与短链展开 |
| `download.proxy_platforms` [Web] | 走代理的平台（`bilibili` / `youtube` / `tiktok` / `douyin`） |
| `evil0ctal.*` [Web] | 抖音/TikTok 兜底服务（启用开关 + 地址 + API key） |
| `youtube.api_key` [Web] | YouTube Data API v3 密钥（配置后榜单优先走官方 API） |
| `youtube.region_code` [Web] | YouTube 榜单地区代码（US / JP / TW / HK 等） |
| `server.host` / `server.port` | 监听地址（默认 `127.0.0.1:8666`） |
| `scheduler.timezone` [Web] | 定时任务时区（IANA 名称，默认 Asia/Shanghai） |

设置页只保存你改动过的字段，其余字段继续跟随 `config.toml` / 环境变量。API Key 只写不读：
保存后不会再回传到浏览器（页面只显示是否已设置），可在设置页清除。

### 字幕翻译与配音

在「设置 → 字幕与配音」配置服务，再到视频详情页手动新建任务。可一次选择多个目标语种，生成翻译字幕、按字幕配音或原声传译。已有字幕优先用于翻译，缺少可用源字幕时调用 ASR。详情页可切换原声和 AI 配音，并下载 SRT、VTT 和配音 MP4。

任务面板显示当前阶段、耗时和实际完成的量，例如已处理音频秒数、已翻译字幕段数或已匹配说话人数。展开任务详情可查看复用的步骤和失败环节。原声参考配音完成后可查看每位说话人使用的音色。

跨语种配音优先使用自然语速。台词较长时会利用下一句前的空档，并在需要时精简措辞或对同一次合成的录音保音高调速，最高为该录音语速的 1.35 倍。相邻台词必要时顺延，译字幕跟随实际配音时间。整片仍容纳不下时，任务会报出缺少的时间。历史成片和同语种配音如有保留原声的段落，任务结果会列出对应时间。SRT 和 VTT 提供译文字幕。

已完成的任务可点击「删除结果」，移除该版本生成的文件。配音版本包含 MP4 和该任务生成的所有字幕。原始视频、原有字幕和其他版本会保留。

模型可选择预置值，也可自行输入。保存设置后，可分别测试各模型。测试向所选服务发送内置短样本，并显示请求是否成功。

- **OpenAI** 支持字幕翻译、ASR、按字幕配音和原声传译。Base URL 默认为 `https://api.openai.com/v1`，可填写兼容服务的完整 API 前缀。字幕翻译可选 Responses API 或 Chat Completions API。原声传译可用专用 Realtime Translate WebSocket，或使用固定合成音色的 Chat Audio。
- **火山 Agent Plan** 的字幕翻译、豆包 ASR 2.0、TTS 2.0 和原声参考配音共用一个套餐密钥。字幕翻译调用 `/api/plan/v3`，默认使用 `ark-code-latest`。可配置翻译模型、协议和温度，以及识别格式和合成参数。在「语音合成 → 浏览官方音色」按名称、ID 或语种查找公开音色，可设为默认音色或指定语种的音色。也可自行填写音色 ID。TTS 测试会使用所保存音色支持的语种。 [套餐模型与使用范围](https://docs.volcengine.com/docs/ark/agent-plan-personal-plan-overview?lang=zh) · [TTS 2.0 官方音色](https://docs.volcengine.com/docs/doubao-voice/tone-list-3?lang=zh) · [配置示例](config.example.toml)

选择「原声传译」后，可切换火山原声参考配音或 OpenAI 原声直译。字幕翻译、识别和合成均选用火山时，默认使用火山，其余情况默认使用 OpenAI。API 可省略 `interpret_provider` 以自动选择，也可明确传入 `volc` 或 `openai`。指定 `volc` 时，未指定的环节使用 Agent Plan，显式冲突的选择会被拒绝。

火山原声参考配音启用 ASR 说话人识别时，超过 10 分钟的视频按约 5 分钟一段转写。阶段检查器显示已保存的段数和当前重试。中断后点击「重试」，可复用已分离的音轨和仍有效的分段转写。短视频仍用单会话；串行分段减少的是失败后的返工，不会加快单次成功的识别。

VidHarbor 先对原声对白按说话人分组，再为每位说话人选一个目标语种音色。分段识别和重配音使用本地 CAMPPlus 声纹，从全片抽样找出稳定的说话人，再按同一套声纹模板标注对白，不把零散片段当成新身份。证据不足的短句优先沿用邻近已确认的音色。单会话路径仍可用逐词时间戳核对换人位置；识别标签不足时可用 `doubao-seed-2.1-lite` 对代表性片段分组。本地声纹模型约 27 MB，单会话精确对齐另外使用约 6 MB 的分割模型。为目标语种指定的音色优先生效，自定义 TTS 资源使用配置的音色。 [豆包说话人分离](https://docs.volcengine.com/docs/doubao-voice/speaker-separation?lang=zh) · [Sherpa-ONNX 说话人分离](https://k2-fsa.github.io/sherpa/onnx/speaker-diarization/index.html)

如果只想更换某位说话人的音色，请在工作台打开已完成的火山原声参考任务的「匹配音色」，为该说话人选择兼容音色，再点击「生成新版本」。其他说话人的音色、全局设置和原有结果都保留。历史任务只有在原说话人归属可验证时才支持换音色。「重新识别说话人」是独立操作：它复用已有识别字幕和译文，但重新分组并自动匹配音色。该操作的接口为 `POST /api/videos/{video_id}/localizations/{task_id}/redub`，可用 `{"max_speakers": 4}` 设置说话人数量上限（1–32，并非固定人数）。

新建任务时，「语言合规适配」默认关闭。开启后选择受众分级（全年龄、青少年或成人）、填写目标国家／地区，或同时设置两项。同一批次的各目标语种共用这些条件，也可用于同语种字幕或配音。模型按受众及地区的法规、习俗给出措辞建议；结果不是法律意见，也不保证合规。OpenAI 原声直译不经过文本审校，不支持此选项。

在工作台的「翻译字幕」阶段可筛选合规替换，查看原文、原译文、替换建议和原因。修改替换文本或恢复模型建议后，点击「生成新版本」。字幕修订只重新导出 SRT 和 VTT；配音修订沿用已保存的台词和音色，仅应用选定的改动，不重新识别、翻译或匹配。已审校或人工编辑的台词不会为贴合时长而被缩写，也不会回退到原声对白。若仍无法放入视频，新任务会报错，原版本不变。创建接口可传 `language_compliance`（例如 `{"audience":"teen","region":"JP"}`）。修订接口 `POST /api/videos/{video_id}/localizations/{task_id}/revise` 接受按说话人 ID 指定的 `voice_overrides` 和／或按字幕段 ID 指定的 `text_overrides`。

![翻译字幕阶段显示受众与地区、合规替换记录及译文编辑入口](website/docs/public/screenshots/localization-compliance-zh-dark.png)

保存后，点击「音色匹配模型 → 测试」，用内置短样本检查选音色和语音合成。也可请求 `POST /api/settings/localization/test`，传入 `{"provider":"volc","capability":"interpret"}`。

配音在本机分离对白、音乐和环境音，只把任务所需的原声对白或文本发送到选择的服务。首次配音下载并校验约 31 MB 的 MRX ONNX 模型。离线部署可预先放置[固定版本权重](https://huggingface.co/audiojs/mrx/resolve/dedc823a0bea2ed085d19e8b7f32589d35169ee8/mrx.int8.onnx)，并在服务器配置 `[localization].separator_model_path`。复杂混音可能残留少量原对白，OpenAI 原声直译的字幕时间为估算值。

Intel Mac 上的本地配音使用 Python 3.11–3.13，需 macOS 13 或以上。Docker 使用 ONNX Runtime 的 Linux 包。

[火山 Agent Plan 语音接口及示例](https://docs.volcengine.com/docs/ark/agent-plan-personal-voice-model?lang=zh) · [OpenAI 原声传译示例](https://developers.openai.com/cookbook/examples/voice_solutions/realtime_translation_guide)

### 登录管理（cookies）

Web「设置 → 登录管理」为每个平台维护独立 cookies（`data/cookies/{platform}.txt`，优先于全局 `cookies_file`）：

- **B站**：点击「扫码登录」弹出二维码，手机 B站 App 扫码确认即自动获取登录态（每周必看榜单、1080P+、字幕需要）
- **YouTube / TikTok / 抖音**：三种方式任选
  1. **从浏览器导入**：先在本机浏览器登录对应网站，再选浏览器一键导入（服务端解密读取；Linux 需系统密钥环可用且浏览器未加主密码，Safari 仅 macOS）。服务端读取的是它所在机器上的浏览器资料，因此只适用于裸机部署、且浏览器与服务在同一台电脑上；Docker 部署请用方式 2
  2. **上传 cookies.txt**：浏览器装 [Get cookies.txt LOCALLY](https://chromewebstore.google.com/detail/get-cookiestxt-locally/cclelndahbckbenkjhflpdbgdldlbecc) 扩展导出后上传
  3. 打开登录页手动登录后回到 1/2

各平台为什么需要登录态：**YouTube** 高清画质/PO Token 校验、部分视频需要登录；**B站**
1080P+ 与**字幕**必须登录才能拿到；**TikTok** 标签榜需要 cookies + Evil0ctal 签名服务
（单视频下载一般不受影响）。

### 抖音 / TikTok 兜底引擎（Evil0ctal v5）

yt-dlp 的抖音支持目前被 `a_bogus` 签名要求挡住（2026-10 实测）。失败时 VidHarbor 会
自动切换到 [Evil0ctal/Douyin_TikTok_Download_API](https://github.com/Evil0ctal/Douyin_TikTok_Download_API)
v5 的本地部署（无水印直链，同时兜底 TikTok）。

**Docker 部署无需手动操作** —— 部署脚本会自动克隆并启动该栈、自动接线（见上文
Docker 章节）。以下为裸机安装的手动步骤：

```bash
# 完整 docker-compose 栈（首次约 10 分钟，约 5GB 磁盘 / 8GB 内存）
git clone https://github.com/Evil0ctal/Douyin_TikTok_Download_API.git tools/dtk
cd tools/dtk
# 按 documents/zh/01-quickstart.md 写 .env（DTK_SECRET_KEY / POSTGRES_PASSWORD /
#   REDIS_PASSWORD / DTK_DATABASE_URL / DTK_REDIS_URL，加预构建 DTK_IMAGE=evil0ctal/
#   douyin_tiktok_download_api），然后：
COMPOSE_ENV_FILES=.env docker compose -p dtk -f docker/compose.yml \
  --profile browser up -d --build --wait
COMPOSE_ENV_FILES=.env docker compose -p dtk -f docker/compose.yml logs api   # 拿 /setup?token=
```

初始化向导（浏览器打开 setup 链接）：创建管理员 → 跳过代理 → 铸造 douyin 身份（TikTok
身份会自动补充）→ 冒烟测试。然后在控制台 `/api-keys` 创建密钥（勾选 `douyin:read` +
`tiktok:read`），填进 VidHarbor 设置页「兜底引擎」卡片。

- 服务地址默认 `http://127.0.0.1:8000`，API Key 在 VidHarbor 设置页或 `config.toml` `[evil0ctal]` 配置
- 服务未启动不影响其他平台；抖音/TikTok 任务失败时会明确提示
- 服务自身的身份池耗尽时，去其控制台 `/identities` 铸造身份或开启自动补充
- 图集作品暂不支持；分享文案（乱码+短链）粘贴即可，VidHarbor 自动提取链接并展开短链

## 📊 榜单数据源与时间段说明（2026-10 实测）

各平台时间维度不同，前端按平台动态渲染周期选项：

| 平台 | 时间段 | 数据源 | 状态 |
|---|---|---|---|
| B站 | 综合（全站+分区）/ 三日榜 / 周榜（分区）| `ranking/v2` + `ranking/region?day=3\|7`（日榜/月榜官方接口已失效）；另有「每周必看」（需扫码登录）与「入站必刷」 | ✅ 稳定 |
| YouTube | 今日 / 本周 / 本月 | 配置 API key 走官方 Data API v3（热门榜；播客/关键词走按播放量排序的搜索）；无 key 或失败时走 InnerTube 搜索（按相关度排序，再按发布时间过滤周期），最后回退 yt-dlp 提取搜索结果（不按周期过滤） | ✅ 稳定 |
| 抖音 | 实时（无周期）+ 关键词搜索 | 热搜：官方接口（子榜参数已被抖音忽略，仅单一榜单）；搜索：点击热搜词或输入关键词 → 官方搜索接口（应用内抖音 cookies + Evil0ctal `/tools/sign` 签名）返回真实视频，可勾选批量下载 | ✅ 搜索需 cookies + 签名服务 |
| TikTok | 不限（无周期）| 无公开榜单；热门/自定义标签页官方接口（应用内 TikTok cookies + Evil0ctal `/tools/sign` 原生签名 X-Bogus/X-Gnarly），返回真实视频可勾选批量下载 | ✅ 需 cookies + 签名服务 |

榜单缓存 30 分钟（按 平台+分类+周期）；拉取失败自动回退缓存并显示降级横幅，不影响其他功能。

## 📁 目录结构

```
vidharbor/
├── backend/
│   ├── app/
│   │   ├── api/            # REST 接口: tasks / videos / charts / schedules /
│   │   │                   # settings / auth / events(SSE) / stats
│   │   ├── auth/           # B站扫码登录、浏览器 cookies 导入与解密
│   │   ├── charts/         # 榜单服务: bilibili / youtube / douyin / tiktok
│   │   ├── downloader/     # engine(队列) / ytdlp / evil0ctal / options /
│   │   │                   # encoders / postprocess / urlnorm
│   │   ├── scheduler.py    # APScheduler 定时下载
│   │   └── …               # config / db / models / events / logging / naming
│   ├── tests/              # pytest 用例
│   └── run.py              # 跨平台启动入口
├── frontend/               # Vue 3 + Vite + Tailwind + Naive UI + ECharts + Pinia（中英双语/深浅主题）
├── website/                # VitePress 双语项目文档网站（构建产物输出至 website/dist）
├── .github/workflows/      # deploy-pages.yml（master 分支 GitHub Pages 自动部署）
├── config.example.toml     # 复制为 config.toml（git 忽略）
├── Dockerfile              # 多阶段镜像：前端构建 + FastAPI/ffmpeg 运行时
├── docker-compose.yml      # Docker 部署（绑定挂载 ./data 与 ./library）
├── deploy.sh / deploy.ps1  # 一键部署：Linux/macOS/WSL/Git Bash | Windows PowerShell
├── data/                   # 运行时: SQLite 数据库 / cookies（git 忽略）
├── library/                # 本地视频库（git 忽略）
└── tools/                  # Evil0ctal 兜底服务本地克隆目录（git 忽略）
```

## 🔄 升级说明（v0.5.0）

本地化工作台新增逐个说话人换音色和可选的语言合规适配。修订会生成新结果，不覆盖原有版本。历史火山原声参考配音仅在原说话人归属可验证时支持换音色。详见[字幕翻译与配音](#字幕翻译与配音)。

## 🔄 升级说明（v0.4.0）

在「设置 → 字幕与配音」配置服务后，可从视频详情页为已入库的视频创建翻译和配音任务。生成的字幕和配音 MP4 保存在视频库中，可在详情页切换播放或下载。

## 🔄 升级说明（v0.3.0）

Web 界面与部署脚本已同步更新；只有直接调用 HTTP API 的脚本需要调整：

- **访问令牌**：不再接受 `?token=` 查询参数，请改用 `X-Vidharbor-Token` 请求头；旧的
  `/?token=…` 书签在浏览器首次访问时仍然有效。
- **`PUT /api/settings`** 只保存请求体里出现的字段；值为 `null` 表示删除已保存的覆盖项
  （该字段回落到 `config.toml` / 环境变量）。
- **`GET /api/settings`** 不再返回 API Key，改为返回 `api_key_set: true/false`。
- **`GET /api/stats`** 不再包含 `recent_tasks`，请改用 `GET /api/tasks`。
- **时间字段**：API 返回的时间现在带明确的 UTC 偏移（`2026-10-22T08:00:00.000+00:00`），
  以前是不带时区的 UTC 字符串。

## ❓ 常见问题

- **网页里 H.265 视频无法播放**：浏览器 HEVC 支持取决于系统/硬件（Safari 原生支持；Chrome/Edge 依赖硬件解码）。库中文件本身可用任意本地播放器（VLC/potplayer/IINA）播放；需要网页播放请把设置切到 H.264（新下载生效）
- **YouTube 下载失败/只有低清晰度**：升级 yt-dlp（`uv sync --upgrade-package yt-dlp`）+ 在登录管理导入 cookies；YouTube 反爬变化快
- **B站字幕下载不到 / 每周必看榜单打不开**：需要 B站登录态，设置页扫码登录
- **「从浏览器导入」失败**：确认浏览器已登录该网站；Linux 需密钥环可用（`secretstorage`）；加了主密码的浏览器无法解密；Docker 容器里没有浏览器，无法使用该方式，请上传 cookies.txt
- **抖音任务失败且提示兜底服务不可达**：按上文启动 Evil0ctal（含浏览器容器），并在设置页确认地址与 API key
- **定时任务没跑**：确认任务「启用」、看日志抽屉与任务页（含 ⏱ 徽标的即来自定时任务）；多 worker 部署会重复触发，请单 worker
- **手动放置的文件**：直接放入 `library/videos/<平台>/<作者>/` 不会被识别，需通过任务下载入库
