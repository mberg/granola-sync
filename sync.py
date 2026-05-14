"""Sync Granola.ai meeting notes + transcripts to an Obsidian raw/ directory.

Uses the official Granola Public API (https://public-api.granola.ai/v1/) with a
personal access token (Bearer auth). The token lives in `.env` next to this
script as `GRANOLA_API_TOKEN=grn_...`.

Run:
    uv run sync.py               # incremental sync (default)
    uv run sync.py --full        # ignore local state, resync everything
    uv run sync.py --dry-run     # show what would change, no writes
    uv run sync.py --limit 5     # process at most N notes (for testing)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv


API_BASE = "https://public-api.granola.ai/v1"
DEFAULT_RAW_DIR = Path("/Users/claudius/github/memex/raw/granola")
STATE_FILE = Path(__file__).resolve().parent / ".state.json"

# Granola limits: 5 req/sec sustained, 25 in 5sec burst. Stay well under.
CONCURRENCY = 3
HTTP_TIMEOUT_S = 60.0

load_dotenv(Path(__file__).resolve().parent / ".env")


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------


@dataclass
class State:
    """{ note_id: { "updated_at": str, "filename": str } }"""

    notes: dict[str, dict[str, str]]

    @classmethod
    def load(cls, path: Path) -> "State":
        if not path.exists():
            return cls(notes={})
        try:
            data = json.loads(path.read_text())
        except json.JSONDecodeError:
            print(f"[warn] {path} corrupt; starting fresh", file=sys.stderr)
            return cls(notes={})
        return cls(notes=data.get("notes", {}))

    def save(self, path: Path) -> None:
        path.write_text(json.dumps({"notes": self.notes}, indent=2, sort_keys=True))


# ---------------------------------------------------------------------------
# API client
# ---------------------------------------------------------------------------


class GranolaAPI:
    def __init__(self, token: str, client: httpx.AsyncClient):
        self._client = client
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }

    async def list_notes(self) -> list[dict[str, Any]]:
        """Page through /v1/notes and return every note summary."""
        results: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            params = {"cursor": cursor} if cursor else None
            r = await self._client.get(
                f"{API_BASE}/notes", headers=self._headers, params=params
            )
            r.raise_for_status()
            body = r.json()
            results.extend(body.get("notes") or [])
            if not body.get("hasMore"):
                break
            cursor = body.get("cursor")
            if not cursor:
                break
        return results

    async def get_note(self, note_id: str) -> dict[str, Any]:
        r = await self._client.get(
            f"{API_BASE}/notes/{note_id}",
            headers=self._headers,
            params={"include": "transcript"},
        )
        r.raise_for_status()
        return r.json()


# ---------------------------------------------------------------------------
# Filename + frontmatter helpers
# ---------------------------------------------------------------------------

_SLUG_STRIP = re.compile(r"[^a-z0-9]+")


def slugify(title: str | None, max_len: int = 60) -> str:
    if not title:
        return "untitled"
    s = _SLUG_STRIP.sub("-", title.lower()).strip("-")
    return s[:max_len].rstrip("-") or "untitled"


def date_prefix(created_at: str | None) -> str:
    return (created_at or "0000-00-00")[:10]


def filename_for(note: dict[str, Any]) -> str:
    suffix = note["id"].removeprefix("not_")[:10]
    return f"{date_prefix(note.get('created_at'))}-{slugify(note.get('title'))}-{suffix}.md"


def yaml_escape(value: str) -> str:
    """Always-quote YAML scalar — safe for any string."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def render_attendees(attendees: list[dict[str, Any]] | None) -> str:
    if not attendees:
        return "attendees: []"
    lines = ["attendees:"]
    for p in attendees:
        name = (p.get("name") or "").strip()
        email = (p.get("email") or "").strip()
        lines.append(f"  - name: {yaml_escape(name)}")
        if email:
            lines.append(f"    email: {yaml_escape(email)}")
    return "\n".join(lines)


def render_transcript(segments: list[dict[str, Any]] | None) -> str:
    if not segments:
        return "*(no transcript)*"
    out: list[str] = []
    for seg in segments:
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        # Trim ISO start to HH:MM:SS for readability; full timestamp in raw is preserved
        # only via the source markdown (we drop ms / TZ here).
        st = (seg.get("start_time") or "")[11:19]
        speaker = seg.get("speaker") or {}
        source = speaker.get("source") or ""
        label = speaker.get("diarization_label") or ""
        speaker_str = label or source
        prefix = f"[{st}]" if st else ""
        if speaker_str:
            prefix = f"{prefix} ({speaker_str})".strip()
        out.append(f"{prefix} {text}".strip())
    return "\n".join(out) or "*(no transcript)*"


def render_markdown(note: dict[str, Any], synced_at: str) -> str:
    title = (note.get("title") or "(untitled)").strip()
    owner = note.get("owner") or {}
    cal = note.get("calendar_event") or {}

    fm: list[str] = [
        "---",
        f"note_id: {yaml_escape(note['id'])}",
        f"title: {yaml_escape(title)}",
        f"created_at: {yaml_escape(note.get('created_at') or '')}",
        f"updated_at: {yaml_escape(note.get('updated_at') or '')}",
        f"synced_at: {yaml_escape(synced_at)}",
        "source: granola",
    ]
    if note.get("web_url"):
        fm.append(f"web_url: {yaml_escape(note['web_url'])}")
    if owner.get("name"):
        fm.append(f"owner_name: {yaml_escape(owner['name'])}")
    if owner.get("email"):
        fm.append(f"owner_email: {yaml_escape(owner['email'])}")
    if cal.get("event_title"):
        fm.append(f"calendar_event_title: {yaml_escape(cal['event_title'])}")
    if cal.get("scheduled_start_time"):
        fm.append(f"calendar_start: {yaml_escape(cal['scheduled_start_time'])}")
    if cal.get("scheduled_end_time"):
        fm.append(f"calendar_end: {yaml_escape(cal['scheduled_end_time'])}")
    fm.append(render_attendees(note.get("attendees")))
    fm.append("tags: [meeting, granola]")
    fm.append("---")

    body: list[str] = ["", f"# {title}", ""]
    summary_md = (note.get("summary_markdown") or note.get("summary_text") or "").strip()
    if summary_md:
        body += ["## Summary", "", summary_md, ""]
    body += ["## Transcript", "", render_transcript(note.get("transcript")), ""]
    return "\n".join(fm) + "\n" + "\n".join(body)


# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------


def is_stale(summary: dict[str, Any], state: State, full: bool) -> bool:
    if full:
        return True
    prev = state.notes.get(summary["id"])
    if prev is None:
        return True
    return prev.get("updated_at") != summary.get("updated_at")


async def sync_one(
    api: GranolaAPI,
    summary: dict[str, Any],
    state: State,
    raw_dir: Path,
    synced_at: str,
    dry_run: bool,
    sem: asyncio.Semaphore,
) -> str:
    target_name = filename_for(summary)
    if dry_run:
        action = "create" if summary["id"] not in state.notes else "update"
        return f"{action} {target_name}"

    async with sem:
        full = await api.get_note(summary["id"])

    target_path = raw_dir / target_name
    target_path.write_text(render_markdown(full, synced_at))

    prev = state.notes.get(summary["id"])
    if prev and prev.get("filename") and prev["filename"] != target_name:
        old = raw_dir / prev["filename"]
        if old.exists():
            old.unlink()

    state.notes[summary["id"]] = {
        "updated_at": summary.get("updated_at") or "",
        "filename": target_name,
    }
    return f"wrote {target_name}"


async def run(
    raw_dir: Path,
    state_path: Path,
    full: bool,
    dry_run: bool,
    limit: int | None,
) -> int:
    token = os.environ.get("GRANOLA_API_TOKEN")
    if not token:
        print(
            "[error] GRANOLA_API_TOKEN not set. Put it in .env next to sync.py "
            "as GRANOLA_API_TOKEN=grn_...",
            file=sys.stderr,
        )
        return 2

    raw_dir.mkdir(parents=True, exist_ok=True)
    state = State.load(state_path)
    synced_at = datetime.now(timezone.utc).isoformat()

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_S) as client:
        api = GranolaAPI(token, client)

        try:
            summaries = await api.list_notes()
        except httpx.HTTPStatusError as e:
            print(
                f"[error] list /v1/notes failed: HTTP {e.response.status_code} {e.response.text[:200]}",
                file=sys.stderr,
            )
            return 3

        stale = [s for s in summaries if is_stale(s, state, full)]
        if limit is not None:
            stale = stale[:limit]
        print(f"[info] {len(summaries)} notes total; {len(stale)} need sync")

        if not stale:
            state.save(state_path)
            return 0

        sem = asyncio.Semaphore(CONCURRENCY)
        results = await asyncio.gather(
            *(
                sync_one(api, s, state, raw_dir, synced_at, dry_run, sem)
                for s in stale
            ),
            return_exceptions=True,
        )

        ok = 0
        for s, r in zip(stale, results):
            if isinstance(r, Exception):
                print(f"  [error] {s['id']}: {r}", file=sys.stderr)
            else:
                print(f"  {r}")
                ok += 1
        print(f"[info] {ok}/{len(stale)} succeeded")

    if not dry_run:
        state.save(state_path)
    return 0 if ok == len(stale) else 1


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--raw-dir",
        type=Path,
        default=Path(os.environ.get("GRANOLA_RAW_DIR", DEFAULT_RAW_DIR)),
        help=f"Destination directory (default: {DEFAULT_RAW_DIR})",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=STATE_FILE,
        help=f"State file path (default: {STATE_FILE})",
    )
    parser.add_argument("--full", action="store_true", help="Ignore state; resync all.")
    parser.add_argument("--dry-run", action="store_true", help="Preview only.")
    parser.add_argument("--limit", type=int, default=None, help="Cap stale-note count.")
    args = parser.parse_args()

    return asyncio.run(
        run(
            raw_dir=args.raw_dir,
            state_path=args.state_file,
            full=args.full,
            dry_run=args.dry_run,
            limit=args.limit,
        )
    )


if __name__ == "__main__":
    sys.exit(main())
