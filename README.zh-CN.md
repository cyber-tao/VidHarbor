# VidHarbor · 影坞

[English](README.md) · **简体中文** · [文档站](https://cyber-tao.github.io/VidHarbor/zh/)

VidHarbor 是自托管的多平台视频库，支持 **YouTube、哔哩哔哩、TikTok 和抖音**。粘贴分享口令或设置定时下载，即可在本地检索和播放统一入库的 MP4 视频，也可在同一控制台翻译字幕和制作多语种配音。

![影坞仪表盘，展示视频库统计、快速下载和最近任务](website/docs/public/screenshots/dashboard-zh-dark.png)

## 主要功能

- **[Codex 热点运营](website/docs/zh/guide/agent.md)**。搭配 `vidharbor-operator` Skill 和内置 MCP 服务，按目标市场的热点寻找跨语言素材，为已授权的视频制作字幕、配音和本地待审稿。默认关闭，可按来源、账号和发布方式单独授权自动投稿。

- **采集与追更**：粘贴链接或 App 分享口令，从热门榜单批量下载，或设置定时任务。可识别视频 ID 时，下载前会检查是否已入库。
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
- `up` 会等待容器就绪并核对运行版本。`update` 默认也更新托管的 Evil0ctal。升级前请先阅读[备份与恢复说明](website/docs/zh/guide/deployment.md#backup)。
- 如需在 Windows、Linux 或 macOS 上直接运行，参见[裸机安装](website/docs/zh/guide/quickstart.md#bare-metal-start)。

## 字幕翻译与配音

在「设置 → 字幕与配音」配置 OpenAI 或火山服务，再从已入库视频创建任务。可选择多个目标语种，以及「翻译字幕」「按字幕配音」或「原声传译」。播放器可对比原声和配音；按任务类型可导出 SRT、VTT 或配音 MP4。

- **按说话人换音色**：打开支持修订的火山原声参考配音，在「匹配音色」为指定说话人换音色并生成新版本，原结果仍保留。
- **视觉辅助分析**默认开启。火山原声参考配音可能将说话时刻的视频帧、语音片段及转写文本发送给模型。可在服务设置或单次任务中关闭抽帧。
- **语言合规审校**：可按受众或地区开启「语言合规适配」，在「翻译字幕」查看替换理由、修改译文并生成新版本。OpenAI 原声直译不支持此选项，模型建议也不保证法律合规。

<details>
<summary>查看使用示例数据拍摄的翻译配音工作台</summary>

![匹配音色阶段显示说话人及换声草稿](website/docs/public/screenshots/localization-voices-zh-dark.png)

![翻译字幕阶段显示替换原因和译文编辑入口](website/docs/public/screenshots/localization-compliance-zh-dark.png)

</details>

[工作台操作指南](website/docs/zh/guide/quickstart.md#localization) · [服务配置](website/docs/zh/reference/configuration.md#localization-config)

## 平台自动上传与监控

在「设置 → 登录管理」通过浏览器登录或导入 Cookies，即可在「平台上传」、视频详情或已完成的翻译配音任务中创建上传。提交前请核对每个目标平台的账号和可见性。

- 哔哩哔哩使用 HTTP UPOS 与 BCC。YouTube、抖音与 TikTok 使用 Playwright。Docker 镜像默认安装 Chromium，裸机安装步骤见[配置参考](website/docs/zh/reference/configuration.md#upload-config)。
- 有字幕时，哔哩哔哩与 YouTube 默认使用原生字幕，抖音与 TikTok 支持烧录或不加字幕。哔哩哔哩草稿需等正式投稿并过审后再挂载原生字幕。
- 可预览元数据或一次为多个平台生成。哔哩哔哩默认草稿，YouTube、抖音与 TikTok 默认私密。四个平台均支持公开发布，抖音与 TikTok 也支持草稿，YouTube 支持不公开列出。
- 哔哩哔哩支持定时发布，YouTube 和抖音的定时功能默认关闭。开启前请核对[平台能力与时间限制](website/docs/zh/reference/configuration.md#upload-config)。提交结果不明时先到创作者后台核对，避免重复发布。

## 更多文档

- [Docker 部署、GPU、访问控制与备份](website/docs/zh/guide/deployment.md)
- [热门榜单与定时任务](website/docs/zh/guide/charts-and-schedules.md) · [登录与 Cookies](website/docs/zh/guide/cookies-and-auth.md)
- [配置参考](website/docs/zh/reference/configuration.md) · [REST API 与 SSE](website/docs/zh/reference/api.md) · [系统架构](website/docs/zh/reference/architecture.md) · [实测与验证](website/docs/zh/reference/evidence.md)
