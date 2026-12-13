from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, field
from typing import Any

from .access import TrajectoryAccessAccount, discover_claude_metadata
from .common import (
    append_turn,
    choose_title,
    DiscoverySkip,
    SKIPPED,
    SKIPPED_COUNTED,
    discovery_cache_get,
    discovery_cache_put,
    discovery_cache_signature,
    is_real_user_text,
    iter_complete_jsonl_lines,
    make_detailed_summary,
    make_short_summary,
    parse_timestamp,
    recent_files,
)
from .models import NormalizedTrajectory, TrajectorySourceAdapter
from .origin import classify_claude_origin_detailed, parse_agent_marker


# A live transcript grows every few minutes and some reach a gigabyte; parsing
# each one from byte 0 whenever it changed was most of every refresh (80 CPU-s
# a pass, ~2.7M JSON lines). Discovery is a fold over the lines, so keep the
# fold per file (keyed by inode) with the offset of its last complete line,
# and on growth read only what was appended. A new inode, or a file shorter
# than the saved offset, means it was replaced or rewritten: start over.


@dataclass
class _TranscriptScan:
    inode: int = 0
    offset: int = 0
    first_ts: Any = None
    last_ts: Any = None
    slug: str = ""
    cwd: Any = None
    entrypoints: list = field(default_factory=list)
    turns: list = field(default_factory=list)
    sidechain: bool = False
    human_turns: int = 0
    agent_marker: Any = None


_TRANSCRIPT_SCANS: dict[str, _TranscriptScan] = {}
_TRANSCRIPT_SCANS_MAX = 6000
# Two lookups (the request path's and the index's) can discover at once; a
# scan must not be folded by both.
_TRANSCRIPT_SCAN_LOCK = threading.Lock()


def _fold_transcript_line(scan: _TranscriptScan, line: str) -> None:
    try:
        entry = json.loads(line)
    except json.JSONDecodeError:
        return
    if not isinstance(entry, dict):
        return
    if entry.get("isSidechain") or entry.get("agentId"):
        # subagent transcript lines (these claim entrypoint "cli")
        scan.sidechain = True
    etype = entry.get("type")
    ts = parse_timestamp(entry.get("timestamp", ""))
    ts_text = ts.isoformat() if ts else None
    if ts:
        scan.first_ts = ts if scan.first_ts is None else scan.first_ts
        scan.last_ts = ts
    scan.slug = scan.slug or entry.get("slug", "")
    scan.cwd = entry.get("cwd") or scan.cwd
    entrypoint = str(entry.get("entrypoint") or "").strip()
    if entrypoint and entrypoint not in scan.entrypoints:
        scan.entrypoints.append(entrypoint)

    if etype == "assistant":
        message = entry.get("message", {})
        texts = []
        for block in message.get("content", []) if isinstance(message, dict) else []:
            if isinstance(block, dict) and block.get("type") == "text":
                texts.append(block.get("text", ""))
        if texts:
            append_turn(scan.turns, "assistant", "\n".join(texts), ts_text)
        return

    if etype == "user":
        message = entry.get("message", {})
        content = message.get("content", "") if isinstance(message, dict) else ""
        text = ""
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    text = block.get("text", "")
                    break
                if isinstance(block, str):
                    text = block
                    break
        if scan.agent_marker is None:
            scan.agent_marker = parse_agent_marker(text)
        # a *genuine* typed turn: not a tool result / meta /
        # sidechain line, and not injected boilerplate
        has_tool_result = isinstance(content, list) and any(
            isinstance(block, dict) and block.get("type") == "tool_result"
            for block in content
        )
        if (
            not has_tool_result
            and not entry.get("isSidechain")
            and not entry.get("isMeta")
            and str(entry.get("userType") or "external") == "external"
            and is_real_user_text(text)
            and not text.strip().startswith("Caveat:")
        ):
            scan.human_turns += 1
        append_turn(scan.turns, "user", text, ts_text)


def _scan_transcript(path: str, discovered_cwd: Any, discovered_entrypoints: list[str]) -> _TranscriptScan | None:
    """The transcript folded to its last complete line, reading only what was
    appended since the last call. None if the file is gone."""
    try:
        info = os.stat(path)
    except OSError:
        return None
    with _TRANSCRIPT_SCAN_LOCK:
        scan = _TRANSCRIPT_SCANS.get(path)
        if scan is None or scan.inode != info.st_ino or info.st_size < scan.offset:
            scan = _TranscriptScan(inode=int(info.st_ino), cwd=discovered_cwd,
                                   entrypoints=list(discovered_entrypoints))
        try:
            for line, end in iter_complete_jsonl_lines(path, scan.offset):
                if line is not None:
                    _fold_transcript_line(scan, line)
                scan.offset = end
        except OSError:
            _TRANSCRIPT_SCANS.pop(path, None)
            return None
        if path not in _TRANSCRIPT_SCANS and len(_TRANSCRIPT_SCANS) >= _TRANSCRIPT_SCANS_MAX:
            for stale in list(_TRANSCRIPT_SCANS)[: _TRANSCRIPT_SCANS_MAX // 10]:
                _TRANSCRIPT_SCANS.pop(stale, None)
        _TRANSCRIPT_SCANS[path] = scan
        return scan


class ClaudeSourceAdapter(TrajectorySourceAdapter):
    def __init__(
        self,
        base_dir: str | None = None,
        *,
        account: TrajectoryAccessAccount | None = None,
    ) -> None:
        account = account or TrajectoryAccessAccount(
            source_name="claude",
            name="default",
            base_dir=base_dir or "~/.claude/projects",
        )
        if base_dir is not None:
            account.base_dir = base_dir
        super().__init__(account_name=account.name)
        self.account = account
        self.base_dir = account.expanded_base_dir

    def source_name(self) -> str:
        return "claude"

    def discover_sessions(self, max_files: int = 200) -> list[NormalizedTrajectory]:
        patterns = [os.path.join(self.base_dir, "*", "*.jsonl")]
        # Fill the recency window with files that can actually be indexed.
        # Capping raw files first lets excluded transcripts crowd allowed
        # sessions out of the window — e.g. hundreds of autocomplete scratch
        # sessions under /private/var/folders pushed real, weeks-old sessions
        # past the cap so they were never scanned. The policy check only reads
        # each file's head, so filter first, then cap on what survives.
        policy_key = self.account.policy_cache_key()
        files: list[tuple[str, str | None, list[str], Any]] = []
        sessions: list[NormalizedTrajectory] = []
        kept = 0
        for path in recent_files(patterns, 0):
            if f"{os.sep}subagents{os.sep}" in path:
                continue  # spawned-subagent transcript, never a user session
            signature = discovery_cache_signature(path, policy_key)
            cached = discovery_cache_get(path, signature)
            if isinstance(cached, DiscoverySkip):
                if cached.counted:
                    kept += 1
                    if max_files > 0 and kept >= max_files:
                        break
                continue
            if cached is not None:
                sessions.append(cached)
                kept += 1
                if max_files > 0 and kept >= max_files:
                    break
                continue
            try:
                _, discovered_cwd, discovered_entrypoints = discover_claude_metadata(path)
            except OSError:
                continue
            if not self.account.include_workdir(discovered_cwd) or not self.account.include_entrypoints(
                discovered_entrypoints
            ):
                discovery_cache_put(path, signature, SKIPPED)
                continue
            files.append((path, discovered_cwd, discovered_entrypoints, signature))
            kept += 1
            if max_files > 0 and kept >= max_files:
                break

        for path, discovered_cwd, discovered_entrypoints, signature in files:
            # The stat taken before parsing: if the file grows mid-parse, the
            # next pass sees a new signature and folds in what was appended.
            scan = _scan_transcript(path, discovered_cwd, discovered_entrypoints)
            if scan is None:
                continue
            # Copies: the scan keeps folding as the file grows, and a session
            # handed out must not change under its holder.
            turns = list(scan.turns)
            entrypoints = list(scan.entrypoints)
            cwd = scan.cwd
            first_ts, last_ts, slug = scan.first_ts, scan.last_ts, scan.slug
            sidechain, human_turns, agent_marker = scan.sidechain, scan.human_turns, scan.agent_marker

            user_turns = [turn.text for turn in turns if turn.role == "user"]
            assistant_turns = [turn.text for turn in turns if turn.role == "assistant"]
            updated_at = last_ts or first_ts
            raw_session_id = os.path.basename(path).replace(".jsonl", "")
            session_id = self.account.scoped_session_id(raw_session_id)
            if (
                not user_turns
                or not self.account.include_workdir(cwd)
                or not self.account.include_entrypoints(entrypoints)
                or updated_at is None
                or not self.account.include_session(session_id, raw_session_id)
            ):
                discovery_cache_put(path, signature, SKIPPED_COUNTED)
                continue
            origin, origin_detail = classify_claude_origin_detailed(
                entrypoints, sidechain=sidechain, human_turns=human_turns, cwd=cwd,
                agent_marker=agent_marker,
            )
            if self.account.is_origin_excluded(origin, origin_detail):
                discovery_cache_put(path, signature, SKIPPED_COUNTED)
                continue
            title = choose_title(slug, user_turns, "claude session")
            session = NormalizedTrajectory(
                    source_name=self.source_name(),
                    session_id=session_id,
                    title=title,
                    file_path=path,
                    updated_at=updated_at.isoformat(),
                    turns=turns,
                    short_summary=make_short_summary(title, user_turns, assistant_turns),
                    detailed_summary=make_detailed_summary(title, user_turns, assistant_turns),
                    metadata={
                        "tool": self.source_name(),
                        "account": self.account.name,
                        "raw_session_id": raw_session_id,
                        "cwd": cwd,
                        "entrypoints": entrypoints,
                        "origin": origin,
                        "origin_detail": origin_detail,
                        **({"visibility": "private"} if self.account.is_workdir_private(cwd) else {}),
                        "human_turns": human_turns,
                    },
                )
            discovery_cache_put(path, signature, session)
            sessions.append(session)

        self._sessions = sorted(sessions, key=lambda session: session.updated_at, reverse=True)
        return self._sessions
