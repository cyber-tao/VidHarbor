# Codex 热点运营与 MCP

在目标市场发现热点，去来源市场找近期内容和经典旧片。Codex 负责关联人物、跨语言检索、比较选题和撰写投稿文案。VidHarbor 按所有者配置检查授权和用量，下载入库、翻译配音、生成本地待审稿并跟踪投稿。

## 连接 Codex

1. 为控制台和 MCP 设置不同的令牌。MCP 令牌至少 32 个可打印 ASCII 字符，不含空格。可分别用 `python -c "import secrets; print(secrets.token_urlsafe(32))"` 生成。不要把令牌提交到 Git 或写进对话。
   - **Docker Compose**。在 `.env` 设置 `TOKEN` 和 `MCP_TOKEN`。在已配置的项目目录运行 `docker compose up -d --no-deps --wait vidharbor` 使环境变量生效。若同时升级源码，加上 `--build`。仅重启容器会保留旧环境变量。
   - **裸机**。设置环境变量 `VIDHARBOR_TOKEN` 和 `VIDHARBOR_MCP_TOKEN`，然后重启服务。
2. 本机连接使用 `http://127.0.0.1:8666/mcp`，传输为 Streamable HTTP。默认仅接受回环 Host 和无 Origin 的客户端请求。跨机器时使用可信的 HTTPS 反向代理。在 Compose 的 `MCP_HOSTS` 或裸机的 `VIDHARBOR_MCP_HOSTS` 添加代理转发的 Host，含非默认端口，多个用逗号分隔。限制访问来源。单独的管理令牌和 MCP 令牌缺一不可。
3. 仅把 MCP 令牌提供给客户端进程的 `VIDHARBOR_MCP_TOKEN` 环境变量。按 [Codex MCP 说明](https://developers.openai.com/codex/mcp/) 把下面的配置加入受信任的客户端配置，按需调整地址。

```toml
[mcp_servers.vidharbor]
url = "http://127.0.0.1:8666/mcp"
bearer_token_env_var = "VIDHARBOR_MCP_TOKEN"
tool_timeout_sec = 120
default_tools_approval_mode = "writes"
```

4. 在仓库根目录启动 Codex，或将本仓库的 `.agents/skills/vidharbor-operator` 整个目录复制到独立操作工作区的 `.agents/skills/`。生产环境建议使用独立的客户端工作区，不给 Agent 服务端文件、数据库、策略或控制台凭证的写入权限。重新打开会话，确认 `/mcp` 列出了 VidHarbor，再通过 [Skill](https://developers.openai.com/codex/skills/) 发起一次选题。

> 使用 $vidharbor-operator，从抖音热搜中找有海外关联的人物，检索 YouTube 最近一周的视频和不限年份的经典片段。列出来源、热度依据、授权状态和推荐理由，只选题。

反向运营时可让 Codex 查看 YouTube 热门，按中文别名搜索 B 站或抖音，为获授权的素材制作 YouTube 英文稿。TikTok 支持单标签检索。只有配置了 YouTube Data API 密钥才能限定频道或年份。一般搜索可回退到按相关度返回的候选，无法保证全网播放量排名。热榜默认缓存 30 分钟。历史记录只来自 Agent 实际观察的非降级榜单，保留 14 天，单次读数无法说明增长速度。

## 配置授权与限额

没有 `data/agent-policy.json` 时可以调研公开榜单，不会创建制作任务。将仓库根目录的 `agent-policy.example.json` 复制到该位置并修改。示例故意使用已过期的占位授权，删除不需要的示例条目。配置保存在服务端，每次操作重新读取，格式错误会阻止新操作。所有者应先核实素材、配音、外部处理和分发许可。配置仅记录已有权限，系统不会替你取得授权。

- `grants` 的键为 `youtube:视频ID`、`bilibili:BV号`、`douyin:数字ID` 或 `tiktok:数字ID`。以 `search_videos` 返回的 `source` 为准。
- `creator_grants` 的键为 `youtube:UC开头的频道ID` 或 `bilibili:数字UID`。只在创作者已授权相关内容时使用。需要最近 24 小时内从非降级榜单或检索得到的稳定 ID，YouTube 需要官方 Data API。入库后再次核对创作者 ID。单条授权优先，即使过期也不会回退到创作者授权。
- 每项都要指定有时区的 `expires_at`、目标 `languages`、`modes` 和 `platforms`。模式为 `subtitle`（翻译字幕）、`dub`（字幕与配音）或 `interpret`（原声传译）。按现有服务配置处理音频与文本，Agent 流程关闭视觉抽帧，不代替说话人确认克隆音色。原声传译若未生成可发布字幕，工作流会停止。
- `share_library` 开启后允许搜索本地视频标题和作者。单项 `share_transcript` 开启后允许 Agent 分段读取对应工作流的译文。默认都关闭。MCP 会向所用的 Agent 返回候选信息、授权范围、工作流文案和状态，请使用可信客户端。
- `daily_workflows`、`daily_uploads`、`daily_media_seconds` 分别限制滚动 24 小时内创建的工作流、放行的目标平台数、进入制作的媒体秒数。可选费率 `fen_per_minute` 和预算 `daily_cost_fen` 单位是人民币分，按时长向上取整到分。示例数字仅用于演示。单条上限使用 `max_cost_fen`。设置金额上限必须配置费率。新素材入库后再按实际时长校验，超限不进入翻译配音。估算不等于供应商实际账单，不包含 Codex 或搜索费用。
- 修改文件可以停止后续步骤。进行中的下载、模型调用和已发出的请求可能仍会完成。已放行的上传任务请在上传中心单独处理。

## 制作与审核

> 使用 $vidharbor-operator，为已获授权的候选制作一条 B 站中文配音稿，保留中文字幕，单条估算上限 10 元。等待本地待审，不上传。

`preview_workflow` 校验计划，`create_workflow` 接收同一个 `plan` 和唯一的 `request_id`。例如，以下请求需先用自己的已授权来源替换示例 ID。

```json
{
  "request_id": "harbour-zh-01",
  "plan": {
    "source": "youtube:fixture0001",
    "topic": "海港乐队巡演",
    "target_language": "zh",
    "mode": "dub",
    "max_cost_fen": 1000,
    "publication_policy": "require_review",
    "targets": [
      {"platform": "bilibili", "title": "海港乐队首次码头演出回顾", "visibility": "draft", "subtitle_mode": "native", "tags": ["音乐"]}
    ]
  }
}
```

一次计划处理一个来源和一种目标语言，可组合不同平台。请求超时先查 `list_workflows`，相同 ID 和计划重试只返回原记录。服务端每 3 秒检查活动任务。退出 Codex 后已提交的任务仍继续，服务重启后会对照原队列状态。已经中断的任务可能被标记失败，请核对后再操作。

- `pending_review` 为本地待审。打开 **平台上传 → Agent 待审稿**，核对原作、字幕、音频、账号、可见性和发布时间，批准或取消。批准后才创建真实上传任务。B 站默认草稿，其他平台默认私密。草稿和私密稿也会上传文件。
- `auto_publish` 需要计划明确指定，并在来源授权的 `auto_publish` 里配置每个目标。例如 `{"bilibili":{"visibility":"draft","account_revision":"填入当前32位账号版本"}}`。账号版本由所有者通过 `GET /api/uploads/platforms` 的 `readiness` 获取。旧版 `legacy` 账号须重新登录后才能自动放行。定时稿指定 `visibility: scheduled` 和带时区的 `scheduled_at`，时间须在授权到期前。检测到原声回退或估算时间轴时仍需人工审核。
- `completed` 表示上传队列已完成。查看各平台可见性、排期和字幕回执。遇到 `needs_review` 或 `uncertain`，先到创作者后台核对，禁止直接重投。查重依据来源平台、视频 ID、语言和目标平台，不识别经过剪辑的跨平台相似画面。
- MCP 仅可取消尚未放行的流程。管理接口见 [工作流审核](../reference/api.md#agent-workflows)。

## 定时运营与验收

Skill 每次执行一轮，持续选题需要宿主按计划启动 Agent。可在已配置好的环境中用 [codex exec](https://developers.openai.com/codex/noninteractive/) 验证只读选题。需要交互确认的写操作可能被非交互运行取消。专用无人值守客户端应只为已授权的工具设置许可，服务端仍执行授权和预算检查。不要给日常客户端放开所有写操作。

双向隔离验收需要 FFmpeg、FFprobe 和已登录的 Codex CLI。先运行 `codex --version`，若默认命令不可用，改用可运行的可执行文件绝对路径。在 `backend` 下通过 PowerShell 运行以下命令，会消耗两次 Codex 会话的用量。

```powershell
$previous = $env:CODEX_VIDHARBOR_E2E
try {
    $env:CODEX_VIDHARBOR_E2E = (Get-Command codex).Source
    uv run --locked pytest -q -s tests/test_agent.py::test_codex_operator
} finally { $env:CODEX_VIDHARBOR_E2E = $previous }
```

此验收只向 Codex 发送合成场景，使用独立临时库、临时令牌和回环端口。榜单、下载来源、翻译、语音合成和平台请求使用测试替身，实际运行 MCP、入库、FFmpeg 混音导出和审核流程。测试只给临时客户端的建单工具配置许可，要求零上传。默认 `pytest` 跳过这两个外部会话。
