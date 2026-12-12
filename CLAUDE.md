# VidHarbor

VidHarbor 是自托管的多平台视频库，支持下载、字幕翻译和配音。项目使用 FastAPI、SQLite、Vue 3 和 VitePress。

## 本地开发与验证

- 后端：在 `backend/` 运行 `uv sync --locked`；用 `uv run python run.py` 启动，`uv run --locked pytest` 运行测试。测试使用隔离的数据库；验证外部服务集成时使用测试替身，不使用真实凭证。
- Web 控制台在 `frontend/` 运行 `npm ci`、`npm test` 和 `npm run build`，本地开发使用 `npm run dev`。
- 控制台构建后，在 `backend/` 运行 `uv run --locked python -m playwright install chromium` 准备浏览器，再执行 `uv run --locked --offline python ../frontend/tests/browser.py` 检查离线测试页面。Linux CI 使用 `install --with-deps chromium` 安装运行依赖。
- 文档站：在 `website/` 运行 `npm ci` 和 `npm run build`。对外接口和运行行为变化时，核对中英文 README 和对应的站点文档。

## 目录与发布

- `backend/app/localization/` 实现本地化流水线，`backend/tests/` 包含后端回归测试。`frontend/src/` 是控制台源码，`website/docs/` 是站点源码。
- 不提交运行数据、凭证或构建产物。Docker 的 `data/` 和 `library/` 是持久化挂载，不随镜像发布。
- 发版时同步后端、前端、文档站的版本号和锁文件。实例升级后用 `GET /api/health` 核对实际运行版本；Git 标签和镜像构建成功本身不等于部署完成。
- 启动与配置以 [README](README.zh-CN.md) 为准，运维命令见[部署文档](website/docs/zh/guide/deployment.md)。
- `backend/tests/test_contracts.py` 核对中英文 API 清单、配置示例和版本。`test_deploy.py` 仅在临时目录里用命令替身验证部署与备份。真实平台验收另见 [backend/scripts/README.md](backend/scripts/README.md)，需要专用测试实例和单独授权。
