#!/usr/bin/env bash
# =============================================================================
# VidHarbor (影坞) 一键部署脚本 — Linux / macOS / WSL / Git Bash
#
# 用法:
#   ./deploy.sh              # 部署/启动（含 Evil0ctal 兜底栈 + GPU 自动探测）
#   ./deploy.sh up           # 同上
#   ./deploy.sh logs         # 查看日志（-f 跟随）
#   ./deploy.sh status       # 查看运行状态（含 Evil0ctal）
#   ./deploy.sh update       # git pull + 重建镜像并重启
#   ./deploy.sh restart      # 重启
#   ./deploy.sh backup       # 停止→打包 data/ library/ 到 backup/→重启
#   ./deploy.sh down         # 停止并移除容器（含 Evil0ctal）
#   ./deploy.sh buildx <registry/namespace/vidharbor:tag>
#                            # 构建并推送多架构镜像（linux/amd64 + linux/arm64）
#
# .env 可调项（首次运行自动生成）:
#   PORT=8666                # VidHarbor 宿主端口
#   TZ=Asia/Shanghai         # 容器时区
#   GPU=auto                 # 硬件转码: auto / nvidia / intel / cpu
#   WITH_EVIL0CTAL=1         # 是否随脚本部署 Evil0ctal 兜底服务（0 = 关闭）
#   EVIL0CTAL_API_KEY=       # 一般留空：脚本会自动创建并同步 Key；手动填写则视为手动管理
#   PROXY=                   # 出口代理（如 http://host.docker.internal:7890；留空=不用）
#   PROXY_PLATFORMS=         # 走代理的平台，JSON 数组（如 ["youtube","tiktok"]；设置页可覆盖）
# =============================================================================
set -euo pipefail

APP_NAME="VidHarbor"
BASE_COMPOSE_FILE="docker-compose.yml"
umask 077
DEFAULT_PORT=8666
DTK_DIR="tools/dtk"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# ---------------------------------------------------------------- 输出工具 ---
info()  { printf '\033[1;32m[INFO]\033[0m %s\n' "$*"; }
warn()  { printf '\033[1;33m[WARN]\033[0m %s\n' "$*" >&2; }
error() { printf '\033[1;31m[ERROR]\033[0m %s\n' "$*" >&2; }
die()   { error "$*"; exit 1; }

os_kind() {
  case "$(uname -s)" in
    Linux*)  [[ -f /proc/version ]] && grep -qi microsoft /proc/version && echo "wsl" || echo "linux" ;;
    Darwin*) echo "macos" ;;
    MINGW*|MSYS*|CYGWIN*) echo "gitbash" ;;
    *) echo "unknown" ;;
  esac
}

# ------------------------------------------------------------ Docker 检查 ---
ensure_docker() {
  if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
    return 0
  fi

  if command -v docker >/dev/null 2>&1; then
    die "检测到 docker 命令但守护进程未运行，请先启动 Docker（Linux: sudo systemctl start docker；Docker Desktop 请打开应用）"
  fi

  local kind; kind="$(os_kind)"
  case "$kind" in
    linux|wsl)
      info "未检测到 Docker，可以自动安装（官方 get.docker.com 脚本，需要 root/sudo）"
      local reply="n"
      if [[ -t 0 ]]; then
        read -r -p "现在安装 Docker? [y/N] " reply || true
      fi
      if [[ "${reply#[Yy]}" != "$reply" ]]; then
        local sudo_cmd=""
        [[ $EUID -ne 0 ]] && sudo_cmd="sudo"
        if command -v curl >/dev/null 2>&1; then
          curl -fsSL https://get.docker.com | $sudo_cmd sh
        else
          wget -qO- https://get.docker.com | $sudo_cmd sh
        fi
        $sudo_cmd systemctl enable --now docker 2>/dev/null || true
        # WSL + Docker Desktop 集成场景：安装后守护进程可能在 Windows 侧
        command -v docker >/dev/null 2>&1 || die "Docker 安装失败，请手动安装: https://docs.docker.com/engine/install/"
        docker info >/dev/null 2>&1 || die "Docker 已安装但守护进程未运行（WSL 请确认 Docker Desktop 的 WSL 集成已开启）"
        info "Docker 安装完成: $(docker --version)"
      else
        die "请先安装 Docker: https://docs.docker.com/engine/install/"
      fi
      ;;
    macos)
      die "未检测到 Docker。请安装 Docker Desktop（brew install --cask docker 或 https://docker.com）后重试"
      ;;
    gitbash)
      die "未检测到 Docker。请安装 Docker Desktop: winget install -e --id Docker.DockerDesktop （或 https://docker.com）后重试"
      ;;
    *)
      die "未检测到 Docker，请手动安装: https://docs.docker.com/engine/install/"
      ;;
  esac
}

# 与 GPU、依赖栈以及健康检查统一使用 Compose v2。
compose() { docker compose "$@"; }

# ------------------------------------------------------------------- .env ---
env_val() {
  local key="$1" def="${2:-}" val file="${3:-.env}"
  if [[ "$file" == .env && -n "${!key:-}" ]]; then
    printf '%s' "${!key}"
    return
  fi
  val="$(sed -n "s/^${key}=//p" "$file" 2>/dev/null | tail -1 | tr -d '\r' || true)"
  if [[ "$val" == \"*\" || "$val" == \'*\' ]]; then
    val="${val:1:${#val}-2}"
  fi
  printf '%s' "${val:-$def}"
}

ensure_env() {
  if [[ ! -f "$BASE_COMPOSE_FILE" ]]; then
    die "未找到 $BASE_COMPOSE_FILE —— 请在仓库根目录运行本脚本"
  fi
  if [[ ! -f .env ]]; then
    cat > .env <<EOF
# VidHarbor Docker 部署配置（docker-compose.yml 读取，deploy.sh 也会补全缺失项）
# 宿主机访问端口
PORT=$DEFAULT_PORT
# 容器时区（影响日志与界面时间显示；定时任务时区在设置页配置）
TZ=Asia/Shanghai
# GPU 硬件转码: auto(自动探测) / nvidia / intel / cpu
GPU=auto
# 是否随脚本部署 Evil0ctal 兜底服务（抖音/TikTok；磁盘约 5GB，首次构建约 10 分钟）
WITH_EVIL0CTAL=1
# 一般留空：部署脚本会自动完成向导、创建并同步 API Key；手动填写则视为手动管理
EVIL0CTAL_API_KEY=
# 出口代理（只对 PROXY_PLATFORMS 列出的平台生效；留空=不用；设置页可覆盖）
# 宿主机代理在容器内的地址形如 http://host.docker.internal:7890
PROXY=
# 走代理的平台（JSON 数组）：["youtube","tiktok","bilibili","douyin"] 任选
PROXY_PLATFORMS=
# 可选访问令牌：设置后所有 API 需带令牌（浏览器首次访问 http://<host>:<port>/#token=<令牌>）
TOKEN=
# 端口绑定的网卡地址：默认 0.0.0.0（局域网可访问）；仅本机访问设 127.0.0.1
BIND_IP=0.0.0.0
EOF
    info "已生成 .env（可编辑 PORT/TZ/GPU/WITH_EVIL0CTAL 后重新 ./deploy.sh up）"
  fi
  # 编辑器可能没有在最后一行写入换行符。
  if [[ -s .env && -n "$(tail -c 1 .env)" ]]; then printf '\n' >> .env; fi
  # 旧版 .env 缺失的键自动补全
  grep -q '^PORT=' .env              || echo "PORT=$DEFAULT_PORT" >> .env
  grep -q '^TZ=' .env                || echo "TZ=Asia/Shanghai" >> .env
  grep -q '^GPU=' .env               || echo "GPU=auto" >> .env
  grep -q '^WITH_EVIL0CTAL=' .env    || echo "WITH_EVIL0CTAL=1" >> .env
  grep -q '^EVIL0CTAL_API_KEY=' .env || echo "EVIL0CTAL_API_KEY=" >> .env
  grep -q '^PROXY=' .env           || echo "PROXY=" >> .env
  grep -q '^PROXY_PLATFORMS=' .env || echo "PROXY_PLATFORMS=" >> .env
  grep -q '^TOKEN=' .env           || echo "TOKEN=" >> .env
  grep -q '^BIND_IP=' .env         || echo "BIND_IP=0.0.0.0" >> .env
}

current_port() { env_val PORT "$DEFAULT_PORT"; }
use_dtk() {
  case "$(env_val WITH_EVIL0CTAL 1)" in
    1) return 0 ;;
    0) return 1 ;;
    *) die "WITH_EVIL0CTAL 必须是 0 或 1" ;;
  esac
}

check_running_version() {
  local target mode="${1:-standalone}"
  target="$(sed -n 's/^version = "\([^"]*\)".*/\1/p' backend/pyproject.toml)"
  [[ -n "$target" ]] || die "无法从 backend/pyproject.toml 读取版本号"
  # 在容器内访问健康接口，避免宿主机代理、绑定地址或端口干扰。
  printf '%s\n' "${DTK_API_KEY:-}" | compose exec -T vidharbor python scripts/verify_deployment.py "$target" "$mode"
}

# ------------------------------------------------------- GPU 与 compose 组合 ---
docker_has_nvidia_runtime() {
  docker info 2>/dev/null | grep -qi nvidia
}

detect_gpu() {
  if command -v nvidia-smi >/dev/null 2>&1; then
    if docker_has_nvidia_runtime; then
      echo "nvidia"; return
    fi
    warn "检测到 NVIDIA 驱动但 Docker 缺少 nvidia 运行时，本次回退 CPU 转码"
  fi
  if [[ -e /dev/dri ]]; then
    echo "intel"; return
  fi
  echo "cpu"
}

# 根据 .env 与探测结果维护 COMPOSE_FILE（Windows 用 ; 分隔，其余平台用 :）
write_compose_file() {
  local use_dtk="${1:-1}" sep files=() gpu line
  sep=":"
  [[ "$(os_kind)" == "gitbash" ]] && sep=";"
  files=("$BASE_COMPOSE_FILE")
  [[ "$use_dtk" == "1" ]] && files+=("docker-compose.evil0ctal.yml")
  gpu="$(env_val GPU auto)"
  [[ "$gpu" == "auto" ]] && gpu="$(detect_gpu)"
  case "$gpu" in
    nvidia)
      if docker_has_nvidia_runtime; then
        files+=("docker-compose.gpu-nvidia.yml")
      else
        warn "GPU=nvidia 但 Docker 缺少 nvidia 运行时，本次不启用 GPU 直通"
      fi
      ;;
    intel) files+=("docker-compose.gpu-intel.yml") ;;
    cpu)   ;;
    *)     warn "未知 GPU 值: $gpu（可选 auto/nvidia/intel/cpu），按 cpu 处理" ;;
  esac
  info "GPU 转码: $gpu | Evil0ctal 集成: $([[ $use_dtk == 1 ]] && echo 开 || echo 关)"
  line="$(IFS="$sep"; echo "${files[*]}")"
  if grep -q '^COMPOSE_FILE=' .env 2>/dev/null; then
    local updated
    updated="$(mktemp .env.XXXXXX)"
    if ! sed "s|^COMPOSE_FILE=.*|COMPOSE_FILE=$line|" .env > "$updated" || ! mv "$updated" .env; then
      rm -f "$updated"
      die "无法更新 .env 中的 COMPOSE_FILE"
    fi
  else
    printf '\n# 由 deploy.sh 自动维护（override 文件组合）\nCOMPOSE_FILE=%s\n' "$line" >> .env
  fi
}

# -------------------------------------------------------- Evil0ctal (dtk) ---
rand_hex() {
  if command -v openssl >/dev/null 2>&1; then openssl rand -hex "$1"
  else od -An -N"$1" -tx1 /dev/urandom | tr -d ' \n'; fi
}
rand_b64() {
  if command -v openssl >/dev/null 2>&1; then openssl rand -base64 "$1"
  else head -c "$1" /dev/urandom | base64; fi
}

dtk_compose() {
  ( cd "$DTK_DIR" && COMPOSE_ENV_FILES=.env docker compose -p dtk -f docker/compose.yml "$@" )
}

ensure_dtk() {
  command -v git >/dev/null 2>&1 || die "未找到 git，无法部署 Evil0ctal"
  if [[ ! -d "$DTK_DIR/.git" ]]; then
    info "克隆 Evil0ctal (Douyin_TikTok_Download_API v5) → $DTK_DIR ..."
    mkdir -p tools
    git clone --depth 1 https://github.com/Evil0ctal/Douyin_TikTok_Download_API.git "$DTK_DIR" \
      || die "克隆 Evil0ctal 失败"
  fi
  if [[ ! -f "$DTK_DIR/.env" ]]; then
    local pg pw
    pg="$(rand_hex 24)"; pw="$(rand_hex 24)"
    cat > "$DTK_DIR/.env" <<EOF
# 由 deploy.sh 生成 —— 请备份；DTK_SECRET_KEY 丢失后已存 cookies/凭据将无法解密
# 使用 Docker Hub 预构建镜像（amd64/arm64）；固定版本改 DTK_IMAGE_TAG（如 5.1.6）
DTK_IMAGE=evil0ctal/douyin_tiktok_download_api
DTK_IMAGE_TAG=latest
DTK_SECRET_KEY=$(rand_b64 48)
POSTGRES_PASSWORD=$pg
REDIS_PASSWORD=$pw
DTK_DATABASE_URL=postgresql+asyncpg://dtk:$pg@postgres:5432/dtk
DTK_REDIS_URL=redis://:$pw@redis:6379/0
# 浏览器容器（抖音/TikTok 身份铸造必需）的 RPC 地址
DTK_BROWSER_RPC_URL=http://browser-rpc:9000
EOF
    info "已生成 $DTK_DIR/.env（随机密钥）"
  fi
  info "启动 Evil0ctal 栈（api/postgres/redis 拉预构建镜像，浏览器容器本地构建；首次约 10 分钟）..."
  if ! dtk_compose --profile browser up -d --build --wait --wait-timeout 300; then
    die "Evil0ctal 启动失败，已保留数据卷。检查 tools/dtk 下 docker compose -p dtk -f docker/compose.yml --profile browser logs，修复后重试 ./deploy.sh up"
  fi
  info "Evil0ctal 控制台 http://127.0.0.1:8000（管理员凭据见 $DTK_DIR/.env）"
}

dtk_down() {
  if [[ -d "$DTK_DIR/docker" ]]; then
    info "停止 Evil0ctal ..."
    # 必须带 --profile browser：compose 只清理当前启用 profile 的服务，否则浏览器容器会残留
    dtk_compose --profile browser down --remove-orphans
  fi
}

# —— Evil0ctal 首次向导 + API Key 全自动配置（无需打开控制台手工操作）——
# 结果写入全局变量 DTK_API_KEY（为空即失败）；日志走 stdout，不能靠命令替换取值
ensure_dtk_apikey() {
  DTK_API_KEY=""
  local api="http://127.0.0.1:8000" user pass token status key
  key="$(env_val DTK_VIDHARBOR_KEY '' "$DTK_DIR/.env")"
  if [[ -n "$key" ]]; then
    DTK_API_KEY="$key"
    return 0
  fi
  # 管理员凭据：生成一次即存 .env（与栈内其他密钥同级）
  user="$(env_val DTK_ADMIN_USER vidharbor "$DTK_DIR/.env")"
  pass="$(env_val DTK_ADMIN_PASSWORD '' "$DTK_DIR/.env")"
  if [[ -z "$pass" ]]; then
    pass="$(rand_hex 12)"
    { printf 'DTK_ADMIN_USER=%s\n' "$user"; printf 'DTK_ADMIN_PASSWORD=%s\n' "$pass"; } >> "$DTK_DIR/.env"
    chmod 600 "$DTK_DIR/.env"
  fi
  status="$(curl -sf --max-time 15 --noproxy 127.0.0.1 "$api/api/setup/status" 2>/dev/null || true)"
  if [[ "$status" != *'"initialized":true'* ]]; then
    token="$( (cd "$DTK_DIR" && COMPOSE_ENV_FILES=.env docker compose -p dtk -f docker/compose.yml logs api 2>/dev/null) \
      | grep -oE 'token=[A-Za-z0-9._-]+' | tail -1 | cut -d= -f2 || true)"
    if [[ -z "$token" ]]; then
      warn "未取得 Evil0ctal setup token，跳过 API Key 自动配置"
      return 1
    fi
    if ! curl -sf --max-time 15 --noproxy 127.0.0.1 -X POST "$api/api/setup/init" -H 'content-type: application/json' \
         -d "{\"token\":\"$token\",\"username\":\"$user\",\"password\":\"$pass\"}" 2>/dev/null | grep -q '"username"'; then
      warn "Evil0ctal 管理员初始化失败（可能已被人工完成过向导，密码非脚本生成）——跳过 API Key 自动配置"
      return 1
    fi
    info "已自动创建 Evil0ctal 管理员（用户名 $user，密码在 $DTK_DIR/.env）"
  fi
  local cookies
  cookies="$(mktemp "$DTK_DIR/.cookies.XXXXXX")" || return 1
  if ! curl -sf --max-time 15 --noproxy 127.0.0.1 -c "$cookies" -X POST "$api/api/v1/auth/login" -H 'content-type: application/json' \
       -d "{\"username\":\"$user\",\"password\":\"$pass\"}" 2>/dev/null | grep -q '"username"'; then
    rm -f "$cookies"
    warn "登录 Evil0ctal 控制台失败 —— 跳过 API Key 自动配置（可稍后手动在控制台创建）"
    return 1
  fi
  key="$(curl -sf --max-time 15 --noproxy 127.0.0.1 -b "$cookies" -X POST "$api/api/v1/admin/api-keys" -H 'content-type: application/json' \
       -d '{"name":"vidharbor","scopes":["douyin:read","tiktok:read"]}' 2>/dev/null \
       | grep -oE '"key": *"[^"]+"' | head -1 | sed 's/.*: *"//;s/"$//' || true)"
  rm -f "$cookies"
  if [[ -z "$key" ]]; then
    warn "创建 Evil0ctal API Key 失败"
    return 1
  fi
  printf 'DTK_VIDHARBOR_KEY=%s\n' "$key" >> "$DTK_DIR/.env"
  chmod 600 "$DTK_DIR/.env"
  info "已创建 Evil0ctal API Key（douyin:read + tiktok:read），仅在未配置密钥时自动写入"
  DTK_API_KEY="$key"
}

# ---------------------------------------------------------------- 命令 ---
cmd_up() {
  ensure_docker
  ensure_env
  local managed=0 mode=standalone custom_url
  DTK_API_KEY=""
  custom_url="$(env_val EVIL0CTAL_BASE_URL '')"
  if use_dtk; then
    managed=1
    mode=managed
    ensure_dtk
    if [[ -z "$custom_url" && -z "$(env_val EVIL0CTAL_API_KEY '')" ]]; then
      ensure_dtk_apikey || warn "未获得自动密钥，将检查 VidHarbor 现有配置"
    fi
  fi
  [[ -z "$custom_url" ]] || mode=external
  write_compose_file "$managed"
  info "构建并启动 $APP_NAME（首次构建需数分钟：npm + ffmpeg + Python 依赖）..."
  compose up -d --build --wait --wait-timeout 120
  check_running_version "$mode"
  info "已核验运行版本，宿主机端口 $(current_port)（数据保存在 ./data 与 ./library）"
  compose ps
}

cmd_down() {
  ensure_docker
  compose down --remove-orphans
  if use_dtk; then dtk_down; fi
  info "已停止"
}
cmd_restart() {
  ensure_docker
  compose restart
  compose start --wait --wait-timeout 120 vidharbor
  check_running_version
  compose ps
}
cmd_status() {
  ensure_docker
  compose ps
  if use_dtk && [[ -d "$DTK_DIR/docker" ]]; then
    echo "--- Evil0ctal ---"
    dtk_compose --profile browser ps
  fi
}

cmd_logs() {
  ensure_docker
  if [[ "${1:-}" == "-f" || "${1:-}" == "--follow" ]]; then
    compose logs -f
  else
    compose logs --tail=200
  fi
}

cmd_update() {
  ensure_docker
  ensure_env
  if [[ -e .git ]]; then
    info "拉取最新代码..."
    git pull --ff-only || die "git pull 失败，已停止更新"
  fi
  if use_dtk && [[ -d "$DTK_DIR/.git" ]]; then
    info "拉取 Evil0ctal 最新代码..."
    ( cd "$DTK_DIR" && git pull --ff-only ) || die "Evil0ctal git pull 失败，已停止更新"
  fi
  info "重建镜像并重启..."
  cmd_up
}

cmd_backup() (
  ensure_docker
  local running partial dest
  running="$(compose ps --status running --services vidharbor)"
  running="${running%$'\r'}"
  mkdir -p backup
  dest="backup/vidharbor-$(date +%Y%m%d-%H%M%S).tar.gz"
  [[ ! -e "$dest" ]] || die "备份已存在，请稍后重试"
  partial="$(mktemp "$dest.partial.XXXXXX")"
  finish_backup() {
    local rc=$?
    trap - EXIT
    rm -f "$partial" || rc=1
    if [[ "$running" == vidharbor ]]; then
      if ! compose start --wait --wait-timeout 120 vidharbor; then
        error "恢复服务失败，请检查 docker compose ps 并手动 start"
        rc=1
      fi
    fi
    exit "$rc"
  }
  trap finish_backup EXIT
  if [[ "$running" == vidharbor ]]; then
    info "暂停 VidHarbor 以保证 SQLite 备份一致性"
    compose stop vidharbor
  fi
  tar --exclude='library/.tmp' -czf "$partial" data library || die "备份打包失败"
  tar -tzf "$partial" >/dev/null || die "备份校验失败"
  mv "$partial" "$dest"
  info "归档已校验并保存至 $dest，请按部署指南在空目录中恢复"
)

cmd_buildx() {
  ensure_docker
  local ref="${1:-}"
  [[ -z "$ref" ]] && die "用法: ./deploy.sh buildx <registry/namespace/vidharbor:tag>   例: ghcr.io/you/vidharbor:latest"
  docker buildx version >/dev/null 2>&1 || die "需要 buildx: https://github.com/docker/buildx#installing"
  info "构建并推送多架构镜像 linux/amd64,linux/arm64 → $ref ..."
  docker buildx build --platform linux/amd64,linux/arm64 -t "$ref" --push .
}

cmd_help() {
  local end
  end="$(grep -n '^# ====' "$0" | sed -n 2p | cut -d: -f1)"
  sed -n "2,${end}p" "$0" | sed 's/^# \{0,1\}//'
}

case "${1:-up}" in
  up)       shift 2>/dev/null || true; cmd_up "$@" ;;
  down)     cmd_down ;;
  restart)  cmd_restart ;;
  status)   cmd_status ;;
  logs)     shift 2>/dev/null || true; cmd_logs "$@" ;;
  update)   cmd_update ;;
  backup)   cmd_backup ;;
  buildx)   shift; cmd_buildx "$@" ;;
  help|-h|--help) cmd_help ;;
  *) die "未知命令: $1（./deploy.sh help 查看用法）" ;;
esac
