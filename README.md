# VidHarbor · 影坞

**English** · [简体中文](README.zh-CN.md) · [Documentation site](https://cyber-tao.github.io/VidHarbor/)

VidHarbor is a self-hosted video library for **YouTube, Bilibili, TikTok, and Douyin**. Paste share links or schedule downloads, then find and play your videos in a searchable local MP4 library. The same console can translate subtitles and create multilingual dubs.

![VidHarbor dashboard showing library statistics, quick downloads, and recent tasks](website/docs/public/screenshots/dashboard-en-dark.png)

## Features

- **[Codex video operations](website/docs/guide/agent.md)**. Use the bundled `vidharbor-operator` Skill and opt-in MCP server to find archive clips related to current trends, check rights, produce localized drafts, and review them before upload. Automatic release requires an explicit source, account, and visibility grant.

- **Download and automate:** Paste links or app share text, batch-download from trending charts, and schedule recurring downloads. VidHarbor checks recognized video IDs against the library before downloading.
- **Organize and play:** Save videos as H.265 or H.264 MP4, remuxing when possible and using hardware encoding when available. Search the library, filter by tags, and switch subtitle tracks in the player.
- **[Translate and dub](#subtitle-translation-and-dubbing):** Create subtitles and dubs in multiple languages, review translated wording, and adjust individual voices in supported dubs.
- **Auto-upload & monitoring:** Reuse imported platform cookies and your configured LLM to generate platform- and language-specific titles, categories, descriptions, and tags, attach native or burned-in subtitles, and monitor uploads across Bilibili, YouTube, Douyin, and TikTok.

## Quick start

Install Git and Docker with Compose v2, then run:

```bash
git clone https://github.com/cyber-tao/VidHarbor.git
cd VidHarbor
./deploy.sh
```

On Windows PowerShell, replace the last line with `.\deploy.ps1`. Open <http://127.0.0.1:8666>, paste a video link into **Quick Download**, and find the completed video in **Video Library**.

- Docker publishes port `8666` on all interfaces without authentication by default. Set `TOKEN` in `.env` before exposing the service to an untrusted network, or set `BIND_IP=127.0.0.1` for local-only access.
- Keep `./data` (database and cookies) and `./library` (video files) when upgrading. For a smaller setup, set `WITH_EVIL0CTAL=0` to skip the optional Douyin/TikTok fallback stack.
- `up` waits for a healthy container and checks the running version. `update` also updates managed Evil0ctal by default. Review [backup and restore](website/docs/guide/deployment.md#backup) before upgrading.
- For installation without Docker on Windows, Linux, or macOS, see [bare-metal setup](website/docs/guide/quickstart.md#bare-metal-start).

## Subtitle Translation and Dubbing

Configure OpenAI or Volcengine in **Settings → Subtitles and dubbing**, then create a task from a library video. Choose one or more target languages and a mode: **translate subtitles**, **dub from subtitles**, or **translate original speech**. Compare the original and dubbed audio in the player, and export SRT, VTT, or a dubbed MP4, depending on the mode.

- **Change a speaker’s voice:** Open **Matching voices** on a supported Volcengine source-guided dub, select a different voice for that speaker, and create a new version. The previous result stays available.
- **Visual analysis** is on by default. Volcengine source-guided dubbing may send sampled frames, voice excerpts, and transcripts to the model. Turn off frame sampling in Settings or on a single task.
- **Review wording:** Optionally enable **Language compliance adaptation** for an audience or target region. Review suggested replacements in **Translating subtitles**, edit them, and save a new version. This option is not available for OpenAI direct speech translation and does not guarantee legal compliance.

<details>
<summary>See the workbench with sample data</summary>

![Voice matching with a draft change for one speaker](website/docs/public/screenshots/localization-voices-en-dark.png)

![Translation stage showing replacement reasons and editing controls](website/docs/public/screenshots/localization-compliance-en-dark.png)

</details>

[Workbench guide](website/docs/guide/quickstart.md#localization) · [Provider settings](website/docs/reference/configuration.md#localization-config)

## Multi-Platform Auto-Upload & Monitoring

Use **Settings → Login Management** to sign in with a browser or import cookies. Create uploads from **Uploads**, video details, or a completed localization task. Check the selected account and visibility for every target.

- Bilibili uses HTTP UPOS and BCC. YouTube, Douyin, and TikTok use Playwright. Docker installs Chromium by default. For bare metal, see [configuration](website/docs/reference/configuration.md#upload-config).
- Bilibili and YouTube default to native subtitles when available. Douyin and TikTok support burned-in subtitles or no subtitles. Bilibili drafts defer native subtitles until after publication and approval.
- Preview metadata or generate it for several platforms at once. Bilibili defaults to draft. YouTube, Douyin, and TikTok default to private. All support public posting. Douyin and TikTok also support drafts, and YouTube supports unlisted videos.
- Bilibili supports scheduling. YouTube and Douyin scheduling are disabled by default. Check [availability and timing](website/docs/reference/configuration.md#upload-config) before enabling them. If submission is uncertain, inspect the creator dashboard before taking further action.

## More documentation

- [Docker, GPU, access control, and backups](website/docs/guide/deployment.md)
- [Charts and schedules](website/docs/guide/charts-and-schedules.md) · [Sign-in and cookies](website/docs/guide/cookies-and-auth.md)
- [Configuration](website/docs/reference/configuration.md) · [REST API and SSE](website/docs/reference/api.md) · [Architecture](website/docs/reference/architecture.md) · [Benchmarks and verification](website/docs/reference/evidence.md)
