# Codex and VidHarbor MCP workflows

Find leads in a destination market and search for recent or archival material in the source language. Codex compares candidates and writes platform-specific copy. VidHarbor checks grants and limits, runs downloads and localization, holds drafts for review, and tracks upload receipts.

## Connect a client

1. Set distinct console and MCP credentials. Use at least 32 printable ASCII characters without spaces for the MCP token. Generate each secret separately with `python -c "import secrets; print(secrets.token_urlsafe(32))"`. Keep them out of Git and prompts.
   - **Compose**. Set `TOKEN` and `MCP_TOKEN` in `.env`. From the configured project directory run `docker compose up -d --no-deps --wait vidharbor` to apply environment changes. Add `--build` when upgrading from source. A container restart alone keeps the original environment.
   - **Bare installation**. Set `VIDHARBOR_TOKEN` and `VIDHARBOR_MCP_TOKEN` and restart the server.
2. Connect to `http://127.0.0.1:8666/mcp` using Streamable HTTP. The endpoint defaults to loopback Host headers and clients without an Origin. For remote access use a trusted HTTPS reverse proxy, restrict network access, and add the forwarded Host including any non-default port to `MCP_HOSTS` in Compose or `VIDHARBOR_MCP_HOSTS` on bare metal. Separate multiple hosts with commas. The endpoint stays disabled unless both credentials are configured.
3. Give the client process only the MCP credential using the environment variable `VIDHARBOR_MCP_TOKEN`. Add this entry to your trusted [Codex MCP configuration](https://developers.openai.com/codex/mcp/), adjusting the URL if needed.

```toml
[mcp_servers.vidharbor]
url = "http://127.0.0.1:8666/mcp"
bearer_token_env_var = "VIDHARBOR_MCP_TOKEN"
tool_timeout_sec = 120
default_tools_approval_mode = "writes"
```

4. Run Codex from the repository, or copy the entire `.agents/skills/vidharbor-operator` directory into `.agents/skills/` in a dedicated operating workspace. For production, keep the client separate from server files, admin credentials and the policy. Start a new session, check `/mcp`, then invoke the [Skill](https://developers.openai.com/codex/skills/).

> Use $vidharbor-operator to find a personality trending on Douyin, search YouTube for recent and classic clips in the original language, and shortlist candidates with sources, selection evidence and grant status. Research only.

For the reverse direction, use YouTube trends and Chinese aliases to search Bilibili or Douyin. TikTok takes a single tag. Year and channel filters require a YouTube Data API key. Fallback sources may be relevance-ranked and cannot establish an all-time global ranking. Charts have a 30-minute cache. History covers 14 days of distinct, non-degraded observations requested by the agent. One observation cannot establish growth.

## Rights and spending

Without `data/agent-policy.json`, clients can research public results but cannot start production. Copy `agent-policy.example.json` from the repository root to this location. Remove unused examples and replace the intentionally expired placeholders. The server reads the file on each operation and rejects invalid policies. Verify permission to translate, dub, process through configured providers and distribute the material before granting access. A grant records the owner's decision.

- **Video grants** use the exact `source` from `search_videos` as keys under `grants`. Accepted formats are `youtube:VIDEO_ID`, `bilibili:BV_ID`, `douyin:NUMERIC_ID` and `tiktok:NUMERIC_ID`.
- **Creator grants** under `creator_grants` accept `youtube:UC_CHANNEL_ID` and `bilibili:NUMERIC_UID`. Restrict them to covered catalogs. A non-degraded provider observation within 24 hours is required, and the imported creator ID must match. YouTube requires official Data API results. A video-specific grant takes precedence even when expired.
- **Scope** requires `expires_at` with a time zone, target `languages`, `modes` and `platforms`. Choose `subtitle`, `dub` or `interpret`. Configured providers can process audio and text. The workflow disables visual frame sampling and never confirms custom voice cloning consent. It stops if required captions are missing.
- **Data sharing** is opt-in for library search (`share_library`) and reading translated text (`share_transcript` per grant). Candidate metadata, grant scope, workflow copy and status are visible to the connected agent. Use trusted clients.
- **Rolling 24-hour limits** cover workflow starts (`daily_workflows`), released platforms (`daily_uploads`) and media entering localization (`daily_media_seconds`). Optional `fen_per_minute`, `daily_cost_fen` and per-plan `max_cost_fen` use CNY fen. A monetary limit requires an estimated rate. Estimates round up to whole fen using media duration after import. Rates in the example are illustrative. This excludes Codex and search usage and cannot cap a provider invoice.
- **Revocation** can stop future handoffs. In-flight requests, model calls or downloads may still finish. Manage released upload jobs in the console.

## Produce and review

> Use $vidharbor-operator to create a Chinese dub and captions for one authorized classic clip for Bilibili. Cap the estimate at CNY 10 and wait for local review. Do not upload.

Use `preview_workflow` for validation, then `create_workflow` with the same `plan` and a unique `request_id`. Substitute your own granted source for the example ID.

```json
{
  "request_id": "harbour-en-01",
  "plan": {
    "source": "bilibili:BV1234567890",
    "topic": "Bell restoration",
    "target_language": "en",
    "mode": "dub",
    "max_cost_fen": 1000,
    "publication_policy": "require_review",
    "targets": [
      {"platform": "youtube", "title": "How the harbour bell was restored", "visibility": "private", "subtitle_mode": "native", "tags": ["Restoration"]}
    ]
  }
}
```

One plan covers one source and one language, with multiple distinct platforms. After a timeout check `list_workflows`. Repeating an identical ID and plan returns the original record. The server checks active workflows every three seconds, continues after Codex disconnects and reconciles queue records after a restart. Check failed jobs before starting new work.

- At `pending_review`, go to **Uploads → Agent reviews**. Check source, captions, audio, account, visibility and timing, then approve or cancel. Approval starts real platform uploads. Defaults are draft for Bilibili and private elsewhere. Both send files to the platform.
- Automatic release requires `auto_publish` in the plan and a matching entry under the grant's `auto_publish` for each platform, for example `{"youtube":{"visibility":"private","account_revision":"REPLACE_WITH_32_HEX_DIGITS"}}`. The owner can read the current revision from `readiness` in `GET /api/uploads/platforms`. Sign in again for a `legacy` revision. Scheduled releases require a supported platform, `scheduled` visibility and a timezone-aware `scheduled_at` before the grant expires. Fallback audio or estimated timing triggers local review.
- At `completed`, check each platform's visibility, schedule and caption status. For `needs_review` or `uncertain` check the creator console before any further action. Duplicate checks use platform IDs, target language and destination. Edited copies with other IDs need editorial review.
- The agent can only cancel before release. See the [owner API](../reference/api.md#agent-workflows).

## Recurring runs and acceptance testing

One Skill invocation runs one sweep. The host can schedule additional invocations. Use [codex exec](https://developers.openai.com/codex/noninteractive/) for read-only research. Non-interactive sessions may cancel writes that require confirmation. Give dedicated unattended clients permission only for the intended tools. Server-side grants and limits still apply.

For an opt-in test using two real Codex sessions, install FFmpeg and FFprobe, sign in to Codex CLI, and verify `codex --version`. Run this in PowerShell from `backend`. If your default launcher fails, substitute the path to a working executable. These sessions consume Codex usage.

```powershell
$previous = $env:CODEX_VIDHARBOR_E2E
try {
    $env:CODEX_VIDHARBOR_E2E = (Get-Command codex).Source
    uv run --locked pytest -q -s tests/test_agent.py::test_codex_operator
} finally { $env:CODEX_VIDHARBOR_E2E = $previous }
```

The test sends synthetic scenarios to Codex and uses a temporary database, loopback server and test tokens. Providers for charts, downloads, translation, speech and uploads are replaced. MCP, ingestion, FFmpeg mixing and export run locally. Only the test client's creation tool receives a per-run approval. The test requires zero uploads. Ordinary pytest runs skip both external sessions.
