# granola-sync

Pulls meeting notes + transcripts from [Granola.ai](https://www.granola.ai/) via the [public API](https://docs.granola.ai/introduction) and writes one markdown file per meeting into an Obsidian `raw/` directory. Designed to be invoked hourly via cron (or on demand).

Default destination: `/Users/claudius/github/memex/raw/granola/`

## How it works

- Direct calls to `https://public-api.granola.ai/v1/` via `httpx` — no third-party client.
- Personal access token (`grn_...`) read from `.env` as `GRANOLA_API_TOKEN`.
- `GET /v1/notes` paginated via `cursor` / `hasMore` to enumerate every note the token can see.
- `GET /v1/notes/{note_id}?include=transcript` for full content of any note flagged stale.
- Local `.state.json` keyed on `note_id → updated_at`; only fetches full payloads for notes whose `updated_at` changed.
- One file per note, name `YYYY-MM-DD-<title-slug>-<id10>.md`. Renames cleanly if a title changes.

## Setup

Requires Python 3.11+ and [`uv`](https://docs.astral.sh/uv/).

1. Create your personal API token in Granola (Settings → Developer; requires Business or Enterprise plan).
2. Put it in `.env` next to this script:
   ```sh
   echo 'GRANOLA_API_TOKEN=grn_yourkeyhere' > .env
   ```
   `.env` is gitignored.
3. Install deps:
   ```sh
   uv sync
   ```

## Usage

```sh
uv run sync.py                  # incremental sync (default)
uv run sync.py --full           # ignore state, re-sync everything
uv run sync.py --dry-run        # show what would change, no writes
uv run sync.py --limit 5        # cap stale-note count (smoke testing)
uv run sync.py --raw-dir /alt   # write somewhere other than the default
```

Override the destination with `GRANOLA_RAW_DIR` if you don't want to pass `--raw-dir`.

## Hourly cron

```cron
0 * * * * cd /Users/claudius/github/granola-sync && /opt/homebrew/bin/uv run sync.py >> "$HOME/Library/Logs/granola-sync.log" 2>&1
```

Edit with `crontab -e`. Adjust the `uv` path to whatever `which uv` reports.

### launchd alternative (more macOS-native)

Drop at `~/Library/LaunchAgents/com.claudius.granola-sync.plist`, then `launchctl load ~/Library/LaunchAgents/com.claudius.granola-sync.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.claudius.granola-sync</string>
  <key>WorkingDirectory</key><string>/Users/claudius/github/granola-sync</string>
  <key>ProgramArguments</key>
  <array>
    <string>/opt/homebrew/bin/uv</string>
    <string>run</string>
    <string>sync.py</string>
  </array>
  <key>StartInterval</key><integer>3600</integer>
  <key>StandardOutPath</key><string>/Users/claudius/Library/Logs/granola-sync.log</string>
  <key>StandardErrorPath</key><string>/Users/claudius/Library/Logs/granola-sync.log</string>
</dict>
</plist>
```

## Output format

```markdown
---
note_id: "not_..."
title: "Sprint Planning"
created_at: "2026-05-13T15:00:00.000Z"
updated_at: "2026-05-13T16:02:11.000Z"
synced_at: "2026-05-14T18:00:01+00:00"
source: granola
web_url: "https://notes.granola.ai/d/<uuid>"
owner_name: "Matt Berg"
owner_email: "mberg@ona.io"
calendar_event_title: "Sprint Planning"
calendar_start: "..."
calendar_end: "..."
attendees:
  - name: "Jane Doe"
    email: "jane@example.com"
tags: [meeting, granola]
---

# Sprint Planning

## Summary
<summary_markdown from Granola — bullets + headings>

## Transcript
[15:00:03] (microphone) Hey, thanks for joining...
[15:00:05] (microphone) ...
```

## Notes & caveats

- **Personal API keys require Business or Enterprise plans**, per the Granola docs.
- **Only notes with a generated AI summary and transcript appear in `/v1/notes`** — unprocessed or partial notes won't show up.
- **Rate limits:** 5 req/sec sustained, 25 in any 5-second window. The script keeps concurrency at 3 so we stay comfortably under.
- **Raw layer is normally immutable**, but `raw/granola/` is owned by this sync — it's safe to overwrite files here on every run.
- **Deleted Granola notes are not pruned** — a `--prune` flag is a future addition if it becomes annoying.
