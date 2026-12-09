# VidHarbor · 影坞

[English](README.md) · **简体中文** · [文档站](https://cyber-tao.github.io/VidHarbor/zh/)

VidHarbor 是自托管的多平台视频库，支持 **YouTube、哔哩哔哩、TikTok 和抖音**。粘贴分享口令或设置定时下载，即可在本地检索和播放统一入库的 MP4 视频，也可在同一控制台翻译字幕和制作多语种配音。

![影坞仪表盘，展示视频库统计、快速下载和最近任务](website/docs/public/screenshots/dashboard-zh-dark.png)

## 主要功能

- **采集与追更**：粘贴链接或 App 分享口令，从热门榜单批量下载，或设置定时任务。已入库的视频会自动跳过。
- **入库与播放**：统一保存为 H.265 或 H.264 MP4，能无损封装时优先封装，需要转码时优先使用可用的硬件编码器。支持库内搜索、标签筛选和播放器字幕切换。
- **[翻译配音](#字幕翻译与配音)**：生成多语种字幕和配音，审校替换措辞，并在支持的配音任务中按说话人调整音色。
- **平台自动上传与监控**：使用已导入的平台 Cookies，调用配置好的 LLM 生成对应平台与语种的标题、分类、描述和标签，支持外挂或烧录硬字幕，将视频自动上传到哔哩哔哩、YouTube、抖音与 TikTok 并全流程监控。

## 快速开始

安装 Git、Docker 和 Compose v2 后，执行：

```bash
git clone https://github.com/cyber-tao/VidHarbor.git
cd VidHarbor
./deploy.sh
```

Windows PowerShell 将最后一行替换为 `.\deploy.ps1`。打开 <http://127.0.0.1:8666>，在「快速下载」粘贴视频链接。下载完成后，可在「视频库」中找到并播放该视频。

- Docker 默认在所有网卡开放 `8666` 端口，且不启用鉴权。对不可信网络开放前，请在 `.env` 中设置 `TOKEN`；只需本机访问时，可设置 `BIND_IP=127.0.0.1`。
- 升级时保留 `./data`（数据库和 cookies）和 `./library`（视频文件）。若不需要抖音和 TikTok 的兜底服务，可设置 `WITH_EVIL0CTAL=0` 跳过部署。
- 如需在 Windows、Linux 或 macOS 上直接运行，参见[裸机安装](website/docs/zh/guide/quickstart.md#bare-metal-start)。

## 字幕翻译与配音

在「设置 → 字幕与配音」配置 OpenAI 或火山服务，再从已入库视频创建任务。可选择多个目标语种，以及「翻译字幕」「按字幕配音」或「原声传译」。播放器可对比原声和配音；按任务类型可导出 SRT、VTT 或配音 MP4。

- **按说话人换音色**：打开支持修订的火山原声参考配音，在「匹配音色」为指定说话人换音色并生成新版本，原结果仍保留。
- **语言合规审校**：可按受众或地区开启「语言合规适配」，在「翻译字幕」查看替换理由、修改译文并生成新版本。OpenAI 原声直译不支持此选项，模型建议也不保证法律合规。

<details>
<summary>查看使用示例数据拍摄的翻译配音工作台</summary>

![匹配音色阶段显示说话人及换声草稿](website/docs/public/screenshots/localization-voices-zh-dark.png)

![翻译字幕阶段显示替换原因和译文编辑入口](website/docs/public/screenshots/localization-compliance-zh-dark.png)

</details>

[工作台操作指南](website/docs/zh/guide/quickstart.md#localization) · [服务配置](website/docs/zh/reference/configuration.md#localization-config)

## 平台自动上传与监控

在「设置 → 登录管理」导入目标平台 Cookies 后，可在「平台上传」工作台、视频详情页或翻译配音页发起上传：

- **双引擎多平台**：哔哩哔哩走原生 HTTP UPOS 分片直传与 BCC 外挂字幕接口；YouTube、抖音与 TikTok 通过 Playwright 浏览器自动化注入 Cookies 上传并回传每一步截图（本机或容器部署需先安装 Chromium，见 `Dockerfile` 与[配置参考](website/docs/zh/reference/configuration.md#upload-config)）。
- **字幕交付策略**：YouTube 与 B站默认挂载原生外挂字幕，抖音与 TikTok 默认使用 FFmpeg 烧录硬字幕；所有平台均可在创建任务时按需切换。
- **LLM 元数据与安全默认**：支持先调 LLM 预览微调后再提交，或一次性勾选多个平台全自动生成并上传；默认以「草稿 / 私密仅自己可见」保存，避免误发公开。

## 更多文档

- [Docker 部署、GPU、访问控制与备份](website/docs/zh/guide/deployment.md)
- [热门榜单与定时任务](website/docs/zh/guide/charts-and-schedules.md) · [登录与 Cookies](website/docs/zh/guide/cookies-and-auth.md)
- [配置参考](website/docs/zh/reference/configuration.md) · [REST API 与 SSE](website/docs/zh/reference/api.md) · [系统架构](website/docs/zh/reference/architecture.md) · [实测与验证](website/docs/zh/reference/evidence.md)
