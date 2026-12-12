# =============================================================================
# VidHarbor one-click deployment script - Windows PowerShell
#
# Usage:
#   .\deploy.ps1              # deploy / start (incl. Evil0ctal stack + GPU autodetect)
#   .\deploy.ps1 up           # same as above
#   .\deploy.ps1 logs         # show logs (-Follow to tail)
#   .\deploy.ps1 status       # show container status (incl. Evil0ctal)
#   .\deploy.ps1 update       # git pull + rebuild image + restart
#   .\deploy.ps1 restart      # restart
#   .\deploy.ps1 backup       # stop -> archive data\ + library\ to backup\ -> start
#   .\deploy.ps1 down         # stop and remove the containers (incl. Evil0ctal)
#   .\deploy.ps1 buildx <registry/namespace/vidharbor:tag>
#                             # build & push multi-arch image (linux/amd64 + linux/arm64)
#
# .env settings (auto-generated on first run):
#   PORT=8666                # VidHarbor host port
#   TZ=Asia/Shanghai         # container timezone
#   GPU=auto                 # hardware transcode: auto / nvidia / intel / cpu
#   WITH_EVIL0CTAL=1         # deploy the Evil0ctal fallback service with this script (0 = off)
#   EVIL0CTAL_API_KEY=       # paste the API key created in its console (or use VidHarbor Settings)
#   PROXY=                   # egress proxy, e.g. http://host.docker.internal:7890 (empty = off)
#   PROXY_PLATFORMS=         # platforms routed via the proxy, JSON array, e.g. ["youtube","tiktok"]
# =============================================================================
param(
    [Parameter(Position = 0)][string]$Command = "up",
    [Parameter(Position = 1)][string]$BuildxRef = "",
    [switch]$Follow
)

$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

$DTK_DIR = "tools\dtk"

function Info($msg) { Write-Host "[INFO] $msg" -ForegroundColor Green }
function Warn($msg) { Write-Host "[WARN] $msg" -ForegroundColor Yellow }
function Die($msg)  { Write-Host "[ERROR] $msg" -ForegroundColor Red; exit 1 }

function Ensure-Docker {
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
        Die "Docker not found. Install Docker Desktop first: winget install -e --id Docker.DockerDesktop (or https://docker.com), start it, then re-run."
    }
    # PS 5.1: redirecting native stderr under EAP=Stop can throw - always guarded
    $daemonOk = $true
    try { docker info *> $null } catch { $daemonOk = $false }
    if (-not $daemonOk -or $LASTEXITCODE -ne 0) {
        Die "Docker CLI found but the daemon is not running. Start Docker Desktop and re-run."
    }
}

function Compose {
    docker compose @args
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

function Get-EnvValue([string]$key, [string]$def) {
    $override = [Environment]::GetEnvironmentVariable($key)
    if ($override) { return $override }
    if (Test-Path ".env") {
        $m = Select-String -Path ".env" -Encoding UTF8 -Pattern ("^" + $key + "=(.*)$") | Select-Object -Last 1
        if ($m) {
            $v = $m.Matches[0].Groups[1].Value.Trim()
            if ($v -match '^"(.*)"$' -or $v -match "^'(.*)'$") { $v = $Matches[1] }
            if ($v) { return $v }
        }
    }
    return $def
}

function Add-EnvValueIfMissing([string]$key, [string]$value) {
    if (-not (Test-Path ".env") -or -not (Select-String -Path ".env" -Pattern ("^" + $key + "=") -Quiet)) {
        Add-Content ".env" "$key=$value" -Encoding ASCII
    }
}

function Set-EnvValue([string]$key, [string]$value) {
    if (Test-Path ".env") {
        $found = $false
        $lines = Get-Content ".env" -Encoding UTF8 | ForEach-Object {
            if ($_ -match "^$key=") {
                if (-not $found) { $found = $true; "$key=$value" }
            } else { $_ }
        }
        [IO.File]::WriteAllLines((Join-Path $PSScriptRoot '.env'), [string[]]$lines, [Text.UTF8Encoding]::new($false))
        if (-not $found) { Add-Content ".env" "$key=$value" -Encoding ASCII }
    } else {
        Set-Content ".env" "$key=$value" -Encoding ASCII
    }
}

function Ensure-Env {
    if (-not (Test-Path "docker-compose.yml")) {
        Die "docker-compose.yml not found - run this script from the repository root."
    }
    if (-not (Test-Path ".env")) {
        Set-Content ".env" -Encoding ASCII -Value @(
            "# VidHarbor Docker deployment settings (read by docker-compose.yml)",
            "# Host port",
            "PORT=8666",
            "# Container timezone",
            "TZ=Asia/Shanghai",
            "# GPU hardware transcode: auto / nvidia / intel / cpu",
            "GPU=auto",
            "# Deploy the Evil0ctal fallback service with this script (Douyin/TikTok; ~5 GB disk)",
            "WITH_EVIL0CTAL=1",
            "# Paste the API key created in the Evil0ctal console (douyin:read + tiktok:read)",
            "EVIL0CTAL_API_KEY=",
            "# Egress proxy for selected platforms only (Settings page can override);",
            "# a proxy on the host is reached as http://host.docker.internal:7890",
            "PROXY=",
            "# Platforms routed via the proxy (JSON array): youtube/tiktok/bilibili/douyin",
            "PROXY_PLATFORMS=",
            "# Optional access token: when set, every API call needs it (first visit http://<host>:<port>/#token=<token>)",
            "TOKEN=",
            "# Interface the port binds to: 0.0.0.0 = LAN accessible (default), 127.0.0.1 = localhost only",
            "BIND_IP=0.0.0.0"
        )
        Info "Created .env. Edit PORT/TZ/GPU/WITH_EVIL0CTAL, then re-run '.\deploy.ps1 up' to apply."
    }
    $path = Join-Path $PSScriptRoot ".env"
    $content = [IO.File]::ReadAllText($path)
    if ($content -and -not $content.EndsWith("`n")) { [IO.File]::AppendAllText($path, [Environment]::NewLine) }
    Add-EnvValueIfMissing "PORT" "8666"
    Add-EnvValueIfMissing "TZ" "Asia/Shanghai"
    Add-EnvValueIfMissing "GPU" "auto"
    Add-EnvValueIfMissing "WITH_EVIL0CTAL" "1"
    Add-EnvValueIfMissing "EVIL0CTAL_API_KEY" ""
    Add-EnvValueIfMissing "PROXY" ""
    Add-EnvValueIfMissing "PROXY_PLATFORMS" ""
    Add-EnvValueIfMissing "TOKEN" ""
    Add-EnvValueIfMissing "BIND_IP" "0.0.0.0"
}

# --------------------------------------------------------------- GPU / compose ---
function Test-NvidiaRuntime {
    try { return [bool](docker info 2>$null | Select-String -Quiet nvidia) } catch { return $false }
}

function Get-DetectedGpu {
    if (Get-Command nvidia-smi -ErrorAction SilentlyContinue) {
        if (Test-NvidiaRuntime) {
            return "nvidia"
        }
        Warn "NVIDIA driver detected but Docker has no nvidia runtime - enable GPU support in Docker Desktop settings; falling back for this run"
    }
    return "cpu"
}

function Write-ComposeFile([string]$UseDtk) {
    $files = @("docker-compose.yml")
    if ($UseDtk -eq "1") { $files += "docker-compose.evil0ctal.yml" }
    $gpu = Get-EnvValue "GPU" "auto"
    if ($gpu -eq "auto") { $gpu = Get-DetectedGpu }
    switch ($gpu) {
        "nvidia" {
            if (Test-NvidiaRuntime) { $files += "docker-compose.gpu-nvidia.yml" }
            else { Warn "GPU=nvidia but Docker lacks the nvidia runtime - GPU passthrough disabled for this run" }
        }
        "intel" { $files += "docker-compose.gpu-intel.yml" }
        "cpu" { }
        default { Warn "Unknown GPU value: $gpu (auto/nvidia/intel/cpu); treating as cpu" }
    }
    Info "GPU transcode: $gpu | Evil0ctal integration: $(if ($UseDtk -eq '1') {'on'} else {'off'})"
    # Windows compose uses ';' as the COMPOSE_FILE path separator
    Set-EnvValue "COMPOSE_FILE" ($files -join ";")
}

# ------------------------------------------------------------- Evil0ctal (dtk) ---
function Rand-Bytes([int]$n) {
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    $b = New-Object byte[] $n
    $rng.GetBytes($b)
    $rng.Dispose()
    return $b
}
function Rand-Hex([int]$n) { (Rand-Bytes $n | ForEach-Object { $_.ToString("x2") }) -join "" }
function Rand-B64([int]$n) { [Convert]::ToBase64String((Rand-Bytes $n)) }

function Invoke-DtkCompose {
    $previous = $env:COMPOSE_ENV_FILES
    Push-Location $DTK_DIR
    try {
        $env:COMPOSE_ENV_FILES = ".env"
        docker compose -p dtk -f docker/compose.yml @args
    } finally {
        $env:COMPOSE_ENV_FILES = $previous
        Pop-Location
    }
}

function Test-DtkEnabled {
    $value = Get-EnvValue "WITH_EVIL0CTAL" "1"
    if ($value -notin @("0", "1")) { Die "WITH_EVIL0CTAL must be 0 or 1" }
    return $value -eq "1"
}

function Ensure-Dtk {
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) { Die "git not found - cannot deploy Evil0ctal" }
    if (-not (Test-Path "$DTK_DIR\.git")) {
        Info "Cloning Evil0ctal (Douyin_TikTok_Download_API v5) -> $DTK_DIR ..."
        New-Item -ItemType Directory -Force -Path "tools" | Out-Null
        git clone --depth 1 https://github.com/Evil0ctal/Douyin_TikTok_Download_API.git $DTK_DIR
        if ($LASTEXITCODE -ne 0) { Die "Evil0ctal clone failed" }
    }
    if (-not (Test-Path "$DTK_DIR\.env")) {
        $pg = Rand-Hex 24; $pw = Rand-Hex 24
        Set-Content "$DTK_DIR\.env" -Encoding ASCII -Value @(
            "# Generated by deploy.ps1 - back it up; losing DTK_SECRET_KEY makes stored cookies undecryptable",
            "# Prebuilt image from Docker Hub (amd64/arm64); pin a version via DTK_IMAGE_TAG (e.g. 5.1.6)",
            "DTK_IMAGE=evil0ctal/douyin_tiktok_download_api",
            "DTK_IMAGE_TAG=latest",
            "DTK_SECRET_KEY=$(Rand-B64 48)",
            "POSTGRES_PASSWORD=$pg",
            "REDIS_PASSWORD=$pw",
            "DTK_DATABASE_URL=postgresql+asyncpg://dtk:$pg@postgres:5432/dtk",
            "DTK_REDIS_URL=redis://:$pw@redis:6379/0",
            "DTK_BROWSER_RPC_URL=http://browser-rpc:9000"
        )
        Info "Generated $DTK_DIR\.env (random secrets)"
    }
    Info "Starting Evil0ctal stack (api/postgres/redis pull prebuilt images, browser container builds locally; ~10 min first run)..."
    Invoke-DtkCompose --profile browser up -d --build --wait --wait-timeout 300
    if ($LASTEXITCODE -ne 0) {
        Die "Evil0ctal startup failed. Volumes preserved. Inspect docker compose -p dtk -f docker/compose.yml --profile browser logs in tools/dtk, then retry .\deploy.ps1 up."
    }
    Info "Evil0ctal console: http://127.0.0.1:8000"
}

function Get-EnvValueIn([string]$file, [string]$key, [string]$def) {
    if (Test-Path $file) {
        $m = Select-String -Path $file -Pattern ("^" + $key + "=(.*)$") | Select-Object -Last 1
        if ($m) {
            $v = $m.Matches[0].Groups[1].Value.Trim()
            if ($v) { return $v }
        }
    }
    return $def
}

# --- Evil0ctal first-run wizard + API key, fully automatic (no manual console steps) ---
# Returns the API key string, or $null on failure.
function Ensure-DtkApikey {
    $api = "http://127.0.0.1:8000"
    $dtkEnv = "$DTK_DIR\.env"
    $key = Get-EnvValueIn $dtkEnv "DTK_VIDHARBOR_KEY" ""
    if ($key) { return $key }
    $user = Get-EnvValueIn $dtkEnv "DTK_ADMIN_USER" "vidharbor"
    $pass = Get-EnvValueIn $dtkEnv "DTK_ADMIN_PASSWORD" ""
    if (-not $pass) {
        $pass = Rand-Hex 12
        Add-Content $dtkEnv "DTK_ADMIN_USER=$user" -Encoding ASCII
        Add-Content $dtkEnv "DTK_ADMIN_PASSWORD=$pass" -Encoding ASCII
        Info "Evil0ctal admin credentials generated into $dtkEnv"
    }
    try { $status = Invoke-RestMethod -Uri "$api/api/setup/status" -TimeoutSec 5 } catch { $status = $null }
    $initialized = $status -and (($status.data -and $status.data.initialized) -or $status.initialized)
    if (-not $initialized) {
        $logs = Invoke-DtkCompose logs api
        $m = ($logs | Select-String -Pattern 'token=([A-Za-z0-9._-]+)') | Select-Object -Last 1
        if (-not $m) { Warn "No Evil0ctal setup token found - skipping automatic API key"; return $null }
        $token = $m.Matches[0].Groups[1].Value
        try {
            $body = @{ token = $token; username = $user; password = $pass } | ConvertTo-Json
            Invoke-RestMethod -Method Post -Uri "$api/api/setup/init" -ContentType "application/json" -Body $body -TimeoutSec 10 | Out-Null
        } catch {
            Warn "Evil0ctal admin init failed (probably initialized manually with a different password) - skipping automatic API key"
            return $null
        }
        Info "Evil0ctal admin created automatically (user: $user, password in $dtkEnv)"
    }
    $session = New-Object Microsoft.PowerShell.Commands.WebRequestSession
    try {
        $body = @{ username = $user; password = $pass } | ConvertTo-Json
        Invoke-RestMethod -Method Post -Uri "$api/api/v1/auth/login" -WebSession $session -ContentType "application/json" -Body $body -TimeoutSec 10 | Out-Null
    } catch {
        Warn "Evil0ctal console login failed - skipping automatic API key (create one manually in the console)"
        return $null
    }
    try {
        $body = @{ name = "vidharbor"; scopes = @("douyin:read", "tiktok:read") } | ConvertTo-Json
        $resp = Invoke-RestMethod -Method Post -Uri "$api/api/v1/admin/api-keys" -WebSession $session -ContentType "application/json" -Body $body -TimeoutSec 10
        $key = $resp.key
        if (-not $key -and $resp.data) { $key = $resp.data.key }
    } catch {
        Warn "Evil0ctal API key creation failed"
        return $null
    }
    if (-not $key) { Warn "Evil0ctal API key missing in response"; return $null }
    Add-Content $dtkEnv "DTK_VIDHARBOR_KEY=$key" -Encoding ASCII
    Info "Evil0ctal API key created (douyin:read + tiktok:read); only missing keys will be populated"
    return $key
}

function Test-RunningVersion([string]$Mode = "standalone", [string]$Key = "") {
    $version = Select-String -LiteralPath "backend/pyproject.toml" -Pattern '^version = "([^"]+)"'
    if (-not $version) { Die "Cannot read the target version from backend/pyproject.toml" }
    $target = $version.Matches[0].Groups[1].Value
    $Key | docker compose exec -T vidharbor python scripts/verify_deployment.py $target $Mode
    if ($LASTEXITCODE -ne 0) { Die "VidHarbor deployment check failed." }
}

# ------------------------------------------------------------------- commands ---
function Invoke-Up {
    Ensure-Docker; Ensure-Env
    $useDtk = 0
    $mode = "standalone"
    $dtkKey = ""
    $customUrl = Get-EnvValue "EVIL0CTAL_BASE_URL" ""
    if (Test-DtkEnabled) {
        $useDtk = 1
        $mode = "managed"
        Ensure-Dtk
        if (-not $customUrl -and -not (Get-EnvValue "EVIL0CTAL_API_KEY" "")) {
            $dtkKey = Ensure-DtkApikey
        }
    }
    if ($customUrl) { $mode = "external" }
    Write-ComposeFile $useDtk
    Info "Building and starting VidHarbor (first build takes a few minutes: npm + ffmpeg + Python deps)..."
    Compose up -d --build --wait --wait-timeout 120
    Test-RunningVersion $mode $dtkKey
    $port = Get-EnvValue "PORT" "8666"
    Info "Verified running version on host port $port (data persists in .\data and .\library)"
    Compose ps
}

switch ($Command.ToLower()) {
    "up"      { Invoke-Up }
    "down" {
        Ensure-Docker
        Compose down --remove-orphans
        if ((Test-DtkEnabled) -and (Test-Path "$DTK_DIR\docker\compose.yml")) {
            Info "Stopping Evil0ctal ..."
            # --profile browser is required: compose only removes services in active profiles,
            # otherwise the browser container is left behind
            Invoke-DtkCompose --profile browser down --remove-orphans
            if ($LASTEXITCODE -ne 0) { Die "Evil0ctal stop failed" }
        }
        Info "Stopped."
    }
    "restart" {
        Ensure-Docker
        Compose restart
        Compose start --wait --wait-timeout 120 vidharbor
        Test-RunningVersion
        Compose ps
    }
    "status" {
        Ensure-Docker
        Compose ps
        if ((Test-DtkEnabled) -and (Test-Path "$DTK_DIR\docker\compose.yml")) {
            Write-Host "--- Evil0ctal ---"
            Invoke-DtkCompose --profile browser ps
        }
    }
    "logs" {
        Ensure-Docker
        if ($Follow) { Compose logs -f } else { Compose logs --tail=200 }
    }
    "update" {
        Ensure-Docker; Ensure-Env
        if (Test-Path ".git") {
            Info "Pulling latest code..."
            git pull --ff-only
            if ($LASTEXITCODE -ne 0) { Die "git pull failed. Update stopped." }
        }
        if ((Test-DtkEnabled) -and (Test-Path "$DTK_DIR\.git")) {
            Info "Pulling latest Evil0ctal code..."
            git -C $DTK_DIR pull --ff-only
            if ($LASTEXITCODE -ne 0) { Die "Evil0ctal git pull failed. Update stopped." }
        }
        Info "Rebuilding image and restarting..."
        Invoke-Up
    }
    "backup" {
        Ensure-Docker
        $stamp = Get-Date -Format "yyyyMMdd-HHmmss"
        New-Item -ItemType Directory -Force -Path "backup" | Out-Null
        $dest = Join-Path "backup" "vidharbor-$stamp.tar.gz"
        if (Test-Path -LiteralPath $dest) { Die "Backup already exists. Retry later." }
        $partial = "$dest.partial.$([guid]::NewGuid())"
        $running = (Compose ps --status running --services vidharbor) -contains "vidharbor"
        $failed = $false
        try {
            if ($running) {
                Info "Stopping VidHarbor for a consistent SQLite backup."
                docker compose stop vidharbor
                if ($LASTEXITCODE -ne 0) { throw "Could not stop VidHarbor for backup." }
            }
            tar --exclude=library/.tmp -czf $partial data library
            if ($LASTEXITCODE -ne 0) { throw "Archive creation failed." }
            tar -tzf $partial | Out-Null
            if ($LASTEXITCODE -ne 0) { throw "Archive verification failed." }
            Move-Item -LiteralPath $partial -Destination $dest
            Info "Verified backup created: $dest. Restore into an empty directory per the deployment guide."
        } catch {
            Warn "Backup failed. $($_.Exception.Message)"
            $failed = $true
        } finally {
            if ($running) {
                docker compose start --wait --wait-timeout 120 vidharbor
                if ($LASTEXITCODE -ne 0) {
                    Warn "Service recovery failed. Inspect docker compose ps and start VidHarbor manually."
                    $failed = $true
                }
            }
            if (Test-Path -LiteralPath $partial) { Remove-Item -LiteralPath $partial }
        }
        if ($failed) { exit 1 }
    }
    "buildx" {
        Ensure-Docker
        if (-not $BuildxRef) {
            Die "Usage: .\deploy.ps1 buildx <registry/namespace/vidharbor:tag>   e.g. ghcr.io/you/vidharbor:latest"
        }
        try { docker buildx version *> $null } catch { }
        if ($LASTEXITCODE -ne 0) { Die "buildx is required: https://github.com/docker/buildx#installing" }
        Info "Building and pushing multi-arch image linux/amd64,linux/arm64 -> $BuildxRef ..."
        docker buildx build --platform linux/amd64,linux/arm64 -t $BuildxRef --push .
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
    "help" {
        $lines = Get-Content -Path $PSCommandPath
        $end = 1
        for ($i = 1; $i -lt $lines.Count; $i++) {
            if ($lines[$i] -match '^# =====') { $end = $i; break }
        }
        $lines[1..$end] | ForEach-Object { $_ -replace '^# ?', '' }
    }
    default { Die "Unknown command: $Command (see: .\deploy.ps1 help)" }
}
