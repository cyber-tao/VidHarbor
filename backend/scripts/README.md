# 跨平台实机验收

只在专用测试实例运行。本流程会新建下载和翻译任务，使用实例配置的翻译与配音服务；指定 `--upload` 后，才会向已配置的测试账号写入草稿或私密作品。不会自动公开发布、删除或重试上传。

准备一份本地 JSON 文件，每个平台指定一条含清晰人声、允许翻译和再上传的短视频。中国大陆平台使用中文样片，海外平台使用英文样片。`credit` 会作为上传简介的一部分，请写明出处及适用许可，不要放凭证、令牌或账号备注。

```json
{
  "youtube": {"url": "https://www.youtube.com/watch?v=VIDEO_ID", "credit": "Author, title, license"},
  "bilibili": {"url": "https://www.bilibili.com/video/BV_ID/", "credit": "作者、标题、许可"},
  "douyin": {"url": "https://www.douyin.com/video/VIDEO_ID", "credit": "作者、标题、许可"},
  "tiktok": {"url": "https://www.tiktok.com/@creator/video/VIDEO_ID", "credit": "Author, title, license"}
}
```

在 `backend/` 执行（需已安装 Chrome）：

```sh
uv run --locked python -m scripts.cross_platform_smoke --base-url http://127.0.0.1:8667 \
  --fixtures ../data/e2e-fixtures.json --output ../data/e2e-run-01 --upload
```

- 默认路线为 YouTube ↔ 哔哩哔哩、抖音 ↔ TikTok。用 `--all-pairs` 运行全部 12 个方向，或重复指定 `--route youtube:bilibili` 选择子集。一次运行中，同一个来源只下载和配音一次。
- 启用实例鉴权时，通过本地环境变量 `VIDHARBOR_SMOKE_TOKEN` 提供访问令牌；脚本只接受回环地址，上传前会拒绝未声明可见性保护的旧服务。哔哩哔哩使用草稿，抖音、YouTube 和 TikTok 使用仅自己可见。
- `events.jsonl` 保存任务 ID、阶段、相关服务日志和上传回执；PNG 保存页面、配音字幕预览和平台步骤。脚本在实例所在工作树运行时，会只读核对创作者后台。YouTube 核验需要已导入能进入 Studio 的频道会话，并使用可见的 Chrome；若 Studio 提示浏览器不受支持，可在桌面测试实例暂时关闭 `upload.browser_headless`。若作品仍为 YouTube 草稿，脚本会单独记录实际状态为 `draft`，不会当成已私密保存。没有平台侧证据时标为待核验。
- 退出码：`0` 为所选检查全部完成，`1` 为路线失败，`2`（同时见 `summary.platform_review_pending`）为上传已完成但仍缺平台侧核验。不要在提交超时或结果不明时直接重跑；先用任务 ID 和唯一标题查是否已经生成作品。
