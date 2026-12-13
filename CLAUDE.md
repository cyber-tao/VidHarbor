# VidHarbor

VidHarbor 是自托管的多平台视频库，支持下载、字幕翻译和配音。项目使用 FastAPI、SQLite、Vue 3 和 VitePress。

## 本地开发与验证

- 在 `backend/` 用 `uv sync --locked` 安装，`uv run --locked python run.py` 启动。常规测试用 `uv run --locked --offline pytest`，保持 `CODEX_VIDHARBOR_E2E` 未设置。显式指定该变量会启动两次已登录的 Codex 会话，详见 [Agent 验收](website/docs/zh/guide/agent.md)。测试库与平台请求保持隔离。
- Web 控制台在 `frontend/` 运行 `npm ci`、`npm test` 和 `npm run build`，本地开发使用 `npm run dev`。
- 控制台构建后，在 `backend/` 运行 `uv run --locked python -m playwright install chromium` 准备浏览器，再执行 `uv run --locked --offline python ../frontend/tests/browser.py` 检查离线测试页面。Linux CI 使用 `install --with-deps chromium` 安装运行依赖。
- 文档站：在 `website/` 运行 `npm ci` 和 `npm run build`。对外接口和运行行为变化时，核对中英文 README 和对应的站点文档。

## 目录与发布

- `backend/app/localization/` 实现本地化流水线，`backend/app/agent/` 提供 MCP 和工作流，`.agents/skills/vidharbor-operator/` 指导客户端操作。`backend/tests/` 是后端测试，`frontend/src/` 是控制台，`website/docs/` 是文档站。
- 不提交运行数据、凭证或构建产物。Docker 的 `data/` 和 `library/` 是持久化挂载，不随镜像发布。
- 发版时同步后端、前端、文档站的版本号和锁文件。实例升级后用 `GET /api/health` 核对实际运行版本；Git 标签和镜像构建成功本身不等于部署完成。
- 启动与配置以 [README](README.zh-CN.md) 为准，运维命令见[部署文档](website/docs/zh/guide/deployment.md)。
- `backend/tests/test_contracts.py` 核对中英文 API 清单、配置示例和版本。`test_deploy.py` 仅在临时目录里用命令替身验证部署与备份。真实平台验收另见 [backend/scripts/README.md](backend/scripts/README.md)，需要专用测试实例和单独授权。
