# Docker, GPU & Evil0ctal Deployment

VidHarbor includes cross-platform deployment scripts (`deploy.sh` for Linux/macOS/WSL/Git Bash and `deploy.ps1` for Windows PowerShell) that compose `docker-compose.yml` with optional GPU and Evil0ctal fallback overrides.

## 1. Deploy Script Subcommands {#subcommands}

Both `./deploy.sh` and `.\deploy.ps1` accept the same operational subcommands:

| Command | Action |
| --- | --- |
| `./deploy.sh` (or `up`) | Check Docker, generate `.env`, provision Evil0ctal if enabled, build and start VidHarbor |
| `./deploy.sh status` | List containers and published ports, including managed Evil0ctal if enabled |
| `./deploy.sh logs` | Show the last 200 lines. Follow with `logs -f` or PowerShell `logs -Follow` |
| `./deploy.sh restart` | Restart the VidHarbor service container |
| `./deploy.sh update` | Fast-forward the project and enabled managed Evil0ctal checkouts. Stop on pull failure, otherwise rebuild and verify |
| `./deploy.sh backup` | Archive `data/` and `library/` under `backup/`, excluding `library/.tmp/` |
| `./deploy.sh down` | Stop and remove containers (`vidharbor` and `dtk` stack if managed) while keeping `./data` and `./library` |
| `./deploy.sh buildx <image:tag>` | Build and push a multi-architecture image (`linux/amd64` + `linux/arm64`) |

Use Docker Compose v2 with support for `up --wait` and `start --wait`. The deployment scripts wait for managed containers and check the running VidHarbor version against `backend/pyproject.toml` using `/api/health` inside the container. A failed deployment exits nonzero. Inspect `status` and `logs` before retrying. A failed check does not roll back an image or configuration change.

### Backup and restore {#backup}

Before [migrating a legacy database](../reference/architecture.md#database-migration), confirm that the `data/` filesystem supports hard links. If `data/vidlib.db.migrated` exists but `data/vidharbor.db` is missing, restore the current database from backup. Removing the marker could bring back obsolete records.

1. Let jobs finish. Check free space for the entire library, since compressed video may shrink very little. Run `./deploy.sh backup` or `.\deploy.ps1 backup`. The script stops VidHarbor only if running, verifies the archive listing, and tries to restore its previous running state even after an error. A failed archive or failed restart returns a nonzero exit code. If restart fails, inspect `docker compose ps` and logs before running `docker compose start vidharbor`.
2. Protect the archive like a credential. It contains SQLite settings and keys, cookies, browser profiles, screenshots, and media. Back up `.env`, `config.toml`, any custom storage outside the default mounts, and Evil0ctal's `tools/dtk/.env` and service volumes separately. The archive excludes transient media work, so retries may repeat processing.
3. Stop VidHarbor and preserve the existing data. In a **new, empty directory**, inspect the trusted backup with `tar -tzf <archive>` and extract with `tar -xzf <archive>`. Check both folders before connecting them to the matching application version. Restore the separate configuration and any required external services. On startup, verify health, library counts, and playback before retiring the old copy. Pending tasks may resume when the service starts.

## 2. Hardware-Accelerated GPU Transcoding {#gpu-transcoding}

Set `GPU=` in `.env` before running `./deploy.sh` or `.\deploy.ps1`:

| `.env` `GPU` Value | Compose Override File | FFmpeg Encoder | Host Requirements |
| --- | --- | --- | --- |
| `auto` (default) | Auto-detected | `hevc_nvenc` → `hevc_qsv` → `libx265` | Uses NVIDIA runtime if `nvidia-smi` succeeds, else `/dev/dri` on Linux, else CPU |
| `nvidia` | `docker-compose.gpu-nvidia.yml` | `hevc_nvenc` | NVIDIA GPU driver + `nvidia-container-toolkit` (or Windows Docker Desktop ≥ 4.29; the compose override sets `NVIDIA_DRIVER_CAPABILITIES: compute,utility,video`) |
| `intel` | `docker-compose.gpu-intel.yml` | `hevc_qsv` | Linux host with Intel iGPU (`/dev/dri` device passthrough) |
| `cpu` | None | `libx265` | No GPU required |

When loading Settings or first selecting an encoder, `backend/app/downloader/encoders.py` runs a 1-frame `640x360` test encode (`_test_encode`) against each candidate encoder to confirm the driver is actually functional before selecting it.

::: warning AMD GPUs in Docker
The Debian Bookworm `ffmpeg` package inside the container does not bundle the proprietary AMD AMF runtime, so AMD GPUs inside Docker fall back to `libx265`. On bare-metal Windows, `hevc_amf` is probed and supported when available in your `ffmpeg` build.
:::

## 3. Evil0ctal v5 Fallback Engine (Douyin & TikTok) {#evil0ctal}

Douyin's web APIs enforce `a_bogus` request signatures that frequently block `yt-dlp`. VidHarbor integrates with a local deployment of [Evil0ctal/Douyin_TikTok_Download_API](https://github.com/Evil0ctal/Douyin_TikTok_Download_API) v5 for both:

1. **Watermark-free video download fallback** when `yt-dlp` fails on Douyin or TikTok URLs.
2. **Native request signing (`/tools/sign`)** for Douyin keyword video search (`a_bogus`) and TikTok hashtag charts (`X-Bogus` / `X-Gnarly`).

### Automatic Docker Provisioning (`WITH_EVIL0CTAL=1`)

When `WITH_EVIL0CTAL=1` (the default in `.env`), `./deploy.sh` / `.\deploy.ps1`:

- Clones `Evil0ctal/Douyin_TikTok_Download_API` into `tools/dtk`.
- Generates random credentials in `tools/dtk/.env` and starts the upstream Compose stack with `--profile browser`. The services depend on the Evil0ctal version.
- With no explicit URL or key, the scripts attempt initial setup and create a scoped `douyin:read` + `tiktok:read` key. The shared Compose network supplies `http://api:8000`. The scripts fill only a missing key for this managed address.

The process environment takes priority over `.env`. Set `WITH_EVIL0CTAL=0` to skip managing the stack, including updates and shutdowns. This setting leaves existing containers running and does not switch off the application's fallback setting. Set `EVIL0CTAL_BASE_URL` and `EVIL0CTAL_API_KEY` for a separate instance.

Existing Web settings take precedence. If the effective URL conflicts with the managed or explicitly configured endpoint, deployment verification fails without overwriting the saved URL. Check the address and key together. To remove a known obsolete override, send `{"evil0ctal":{"base_url":null,"api_key":null}}` to `PUT /api/settings` after configuring the intended credentials. A managed startup failure preserves volumes. Inspect `docker compose -p dtk -f docker/compose.yml --profile browser logs` inside `tools/dtk` and retry `up` after resolving the error.

### Bare-Metal or External Evil0ctal Instance

If you run VidHarbor bare-metal or host Evil0ctal separately:

```bash
git clone https://github.com/Evil0ctal/Douyin_TikTok_Download_API.git tools/dtk
cd tools/dtk
# Create .env per Evil0ctal quickstart, then start with the browser profile:
COMPOSE_ENV_FILES=.env docker compose -p dtk -f docker/compose.yml \
  --profile browser up -d --build --wait
```

Then open **Settings → Douyin / TikTok Fallback Engine (Evil0ctal v5)** in the VidHarbor web console, set Base URL (`http://127.0.0.1:8000` on bare metal, or `http://host.docker.internal:8000` from Docker), and paste your `dtk_...` API key.

## 4. Access Control (`TOKEN` & `BIND_IP`) {#access-control}

By default, Docker binds `0.0.0.0:8666` with authentication disabled for local homelab convenience. When exposing VidHarbor on an untrusted LAN or reverse proxy, configure `.env`:

```ini
# Require authentication for all /api/* endpoints except /api/health and /api/auth/session
TOKEN=replace-with-a-long-random-secret

# Optional: bind only to localhost (e.g. behind a local reverse proxy or SSH tunnel)
BIND_IP=127.0.0.1
PORT=8666
```

### How Browser & API Token Authentication Works

- **Browser users:** Open `http://<host>:8666/#token=<TOKEN>` once (or type the token into the modal prompt). The URL hash fragment `#token=...` is never sent in HTTP requests or logged in server access logs; the frontend exchanges it via `POST /api/auth/session` for an `HttpOnly`, `SameSite=Strict` signed session cookie (`vidharbor_session`, 365-day max age) and strips the hash from the address bar.
- **Programmatic API clients:** Send the `X-Vidharbor-Token: <TOKEN>` request header on every API call. (`?token=` query parameters are rejected in `v0.3.0` to prevent token leakage in logs.)
