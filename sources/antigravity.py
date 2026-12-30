"""Google Antigravity (the agy CLI and the editor) as a trajectory source.

Antigravity keeps one folder per conversation, named by its id, under a
`brain/` directory: ~/.gemini/antigravity-cli/brain/ for the CLI and
~/.gemini/antigravity/brain/ (or antigravity-ide/) for the editor.

- The CLI writes the whole conversation to
  `<id>/.system_generated/logs/transcript_full.jsonl` (transcript.jsonl is
  the same with long fields clipped). One JSON object per step:
  `step_index`, `source` (USER_EXPLICIT / MODEL / SYSTEM), `type`
  (USER_INPUT, PLANNER_RESPONSE, RUN_COMMAND, VIEW_FILE, ...), `status`,
  `created_at`, `content`, `tool_calls` [{name, args}], `thinking`. The
  prompt sits inside <USER_REQUEST>...</USER_REQUEST>.
- The editor's own chat log is an encrypted protobuf, so for an editor-only
  conversation what can be read is its markdown artifacts (task.md,
  implementation_plan.md, walkthrough.md): the plan and what was done.

Beside the transcripts the CLI keeps `history.jsonl`, one line per prompt
typed in its terminal ({display, timestamp, workspace, conversationId, type}),
and `cache/conversation_metadata.json` with each conversation's title. The
history gives the real working folder, and it is also how a person's
conversation is told from an `agy -p` run: print mode appears in neither file.
Without a history entry the folder is inferred from the paths the agent's
tools used. Upgraded installs can hold the same conversation under more than
one brain/ folder, so a conversation is read once, from its fullest copy.

A harness that runs the CLI once per item (an eval or benchmark) leaves many
one-shot conversations, in one folder or in sibling per-item folders, that all
open with the same templated prompt. Those are labeled automated ("batch") and get their own share of the
recent-conversation window, so they can't crowd a person's conversations out
of it.
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import sys
import threading
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Iterable, Iterator
from urllib.parse import unquote, urlparse

from .access import TrajectoryAccessAccount
from .common import (
    append_turn,
    choose_title,
    DiscoverySkip,
    SKIPPED,
    discovery_cache_get,
    discovery_cache_put,
    discovery_cache_signature,
    is_real_user_text,
    iter_bounded_jsonl_lines,
    iter_complete_jsonl_lines,
    make_detailed_summary,
    make_short_summary,
    parse_timestamp,
)
from .models import NormalizedTrajectory, TrajectorySourceAdapter

BRAIN_GLOBS = ("antigravity-cli/brain", "antigravity/brain", "antigravity-ide/brain", "antigravity-backup/brain")
ARTIFACTS = ("task.md", "implementation_plan.md", "walkthrough.md", "proposal.md")
_REQUEST_RE = re.compile(r"<USER_REQUEST>(.*?)</USER_REQUEST>", re.S)
_PATH_ARG_RE = re.compile(r"(?i)(cwd|workdir|directory|dir|path|file|target)")
_UUID_RE = re.compile(r"^[0-9a-fA-F-]{8,}$")
_MODEL_RE = re.compile(r"Model Selection`?\s+from\s+.*?\s+to\s+(.+?)(?:\.\s|\.$|\n|<)|Model Selection[^\n]*?:\s*([^\n<]+)")
# A batch: at least this many one-shot conversations (one prompt, at most
# BATCH_MAX_TURNS turns) under one parent folder that open with the same prompt
# (first BATCH_PROMPT_CHARS characters). The parent, because harnesses give
# each item its own folder (.../run/q492, .../run/q501). On Dec 15 2026 a
# benchmark harness made 3,500 in an evening; counted as a person's they filled
# the whole window, so real conversations idle a few hours were never re-read.
BATCH_MIN_CONVERSATIONS = 20
BATCH_PROMPT_CHARS = 80
BATCH_MAX_TURNS = 3
_STEP_CLOCK_RE = re.compile(r"^(?:Created|Completed) At: .*\n?", re.M)
_index_cache: dict[str, tuple[list, dict]] = {}
# base_dir -> (what one stat per record file and store showed, when the
# transcripts were last counted). Counting lists every conversation folder
# (7,800 in Dec 2026) and was done once per changed transcript.
_index_checked: dict[str, tuple[list, float]] = {}
INDEX_RECHECK_SECONDS = 60.0
# transcript path -> (when, digest) of its first prompt, None when it opens
# with something else. A transcript's first line never changes.
_first_prompt_cache: dict[str, tuple[float, str] | None] = {}
TRANSCRIPT_TAIL = os.path.join(".system_generated", "logs", "transcript_full.jsonl")


def _prompt_digest(text: str) -> str:
    return hashlib.sha1(" ".join(text.split()).encode("utf-8", "replace")).hexdigest()


def _first_prompts(store: str) -> dict[str, list[tuple[float, str]]]:
    """{digest of the first prompt: [(when, conversation id)]}."""
    found: dict[str, list[tuple[float, str]]] = {}
    for path in glob.glob(os.path.join(store, "brain", "*", TRANSCRIPT_TAIL)):
        if path not in _first_prompt_cache:
            try:
                with open(path, encoding="utf-8", errors="replace") as handle:
                    step = json.loads(handle.readline(4_000_000))
            except (OSError, ValueError):
                continue  # gone, or its first line is still being written
            opening = None
            if isinstance(step, dict) and step.get("type") == "USER_INPUT":
                when = parse_timestamp(str(step.get("created_at") or ""))
                if when:
                    opening = (when.timestamp(), _prompt_digest(user_request(str(step.get("content") or ""))))
            _first_prompt_cache[path] = opening
        opening = _first_prompt_cache[path]
        if opening:
            ident = os.path.basename(path[: -len(TRANSCRIPT_TAIL) - 1])
            found.setdefault(opening[1], []).append((opening[0], ident))
    return found


def _match_first_prompt(prompts: dict[str, list[tuple[float, str]]], entry: dict) -> str:
    try:
        when = float(entry.get("timestamp")) / 1000
    except (TypeError, ValueError):
        return ""
    near = [(abs(at - when), ident) for at, ident in prompts.get(_prompt_digest(str(entry.get("display") or "")), [])
            if abs(at - when) <= 120]
    return min(near)[1] if near else ""


def conversation_index(base_dir: str) -> dict:
    """What the CLI records beside its transcripts: {workspaces: {id: folder},
    titles: {id: title}, typed: {ids a person used}, logged: any record found}."""
    stores = sorted(glob.glob(os.path.join(base_dir, "antigravity*")))
    signature = []
    folders = []
    for store in stores:
        for path in (os.path.join(store, "history.jsonl"),
                     os.path.join(store, "cache", "conversation_metadata.json")):
            try:
                stat = os.stat(path)
            except OSError:
                continue
            signature.append((path, stat.st_mtime_ns, stat.st_size))
        try:
            folders.append((store, os.stat(os.path.join(store, "brain")).st_mtime_ns))
        except OSError:
            continue
    cached = _index_cache.get(base_dir)
    checked = _index_checked.get(base_dir)
    quick = signature + folders
    if cached and checked and checked[0] == quick and time.monotonic() - checked[1] < INDEX_RECHECK_SECONDS:
        return cached[1]
    # A folder appears moments before its transcript, so the count still
    # decides; it is only taken again when something moved or a minute passed.
    signature += [(store, len(glob.glob(os.path.join(store, "brain", "*", TRANSCRIPT_TAIL)))) for store in stores]
    _index_checked[base_dir] = (quick, time.monotonic())
    if cached and cached[0] == signature:
        return cached[1]
    index: dict = {"workspaces": {}, "titles": {}, "typed": set(), "by_timestamp": {},
                   "logged": any(len(item) == 3 for item in signature)}
    for store in stores:
        first_prompts = _first_prompts(store)
        for line in iter_bounded_jsonl_lines(os.path.join(store, "history.jsonl")) \
                if os.path.isfile(os.path.join(store, "history.jsonl")) else ():
            try:
                entry = json.loads(line) if line else None
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict) or entry.get("type") == "slash_command":
                continue
            # A new conversation's first prompt is logged before it has an id.
            ident = str(entry.get("conversationId") or "") or _match_first_prompt(first_prompts, entry)
            if ident:
                index["typed"].add(ident)
                index["by_timestamp"][entry.get("timestamp")] = ident
                if entry.get("workspace"):
                    index["workspaces"][ident] = str(entry["workspace"])
        try:
            with open(os.path.join(store, "cache", "conversation_metadata.json"), encoding="utf-8") as handle:
                conversations = json.load(handle).get("conversations") or {}
        except (OSError, ValueError, AttributeError):
            continue
        for ident, record in conversations.items():
            summary = (record or {}).get("summary") or {}
            if record.get("is_internal") or summary.get("Internal"):
                continue
            index["typed"].add(ident)
            if summary.get("Title"):
                index["titles"][ident] = str(summary["Title"])
            uris = summary.get("WorkspaceURIs") or []
            if uris and ident not in index["workspaces"]:
                index["workspaces"][ident] = unquote(urlparse(str(uris[0])).path)
    _index_cache[base_dir] = (signature, index)
    return index


def user_request(content: str) -> str:
    """The prompt the owner typed, without Antigravity's metadata blocks."""
    match = _REQUEST_RE.search(content or "")
    text = match.group(1) if match else (content or "")
    return re.split(r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>", text, maxsplit=1)[0].strip()


def infer_cwd(paths: list[str], command_dirs: list[str]) -> str:
    """The folder the conversation worked in: where its commands ran, else
    the deepest folder holding most of the files it touched."""
    home = os.path.expanduser("~")
    dirs = [d.rstrip("/") for d in command_dirs if d.startswith("/")]
    if dirs:
        return Counter(dirs).most_common(1)[0][0]
    folders = [os.path.dirname(p) for p in paths if p.startswith("/") and "/.gemini/" not in p]
    if not folders:
        return ""
    common = os.path.commonpath(folders)
    if common in ("/", home) or len(set(folders)) == 1:
        # Spread over unrelated places: the folder used most is the best guess.
        common = Counter(folders).most_common(1)[0][0] if common in ("/", home) else common
    return common


def _walk_args(value, out_paths: list[str], out_dirs: list[str], key: str = "") -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            _walk_args(v, out_paths, out_dirs, str(k))
    elif isinstance(value, list):
        for v in value:
            _walk_args(v, out_paths, out_dirs, key)
    elif isinstance(value, str) and value.startswith("/") and "\n" not in value and len(value) < 400:
        if key.lower() in ("cwd", "workdir", "working_directory", "workingdirectory"):
            out_dirs.append(sys.intern(value))
        elif _PATH_ARG_RE.search(key):
            out_paths.append(sys.intern(value))


def conversation_files(base_dir: str) -> dict[str, list[str]]:
    """{conversation id: [its brain/<id> folders]} across every brain/ store."""
    found: dict[str, list[str]] = {}
    for sub in BRAIN_GLOBS:
        for folder in glob.glob(os.path.join(base_dir, sub, "*")):
            ident = os.path.basename(folder)
            if os.path.isdir(folder) and _UUID_RE.match(ident):
                found.setdefault(ident, []).append(folder)
    return found


def best_transcript(folders: list[str]) -> str:
    candidates = []
    for folder in folders:
        logs = os.path.join(folder, ".system_generated", "logs")
        for name in ("transcript_full.jsonl", "transcript.jsonl"):
            path = os.path.join(logs, name)
            if os.path.isfile(path):
                candidates.append((name == "transcript_full.jsonl", os.path.getsize(path), path))
    return max(candidates)[2] if candidates else ""


def batch_key(session: NormalizedTrajectory) -> tuple[str, str] | None:
    """(parent folder, opening prompt) of a one-shot conversation, else None.
    Real work started from one templated prompt (an agent-spawned worker) runs
    many turns, so it never counts."""
    if int(session.metadata.get("human_turns") or 0) > 1 or len(session.turns) > BATCH_MAX_TURNS:
        return None
    first = next((turn.text for turn in session.turns if turn.role == "user"), "")
    prompt = " ".join(first.split())[:BATCH_PROMPT_CHARS]
    if len(prompt) < 20:
        return None
    return os.path.dirname(str(session.metadata.get("cwd") or "").rstrip("/")), prompt


def as_batch(session: NormalizedTrajectory) -> NormalizedTrajectory:
    """The session labeled automated/batch (a copy: the discovery cache keeps
    the original). An already-automated one (e.g. `agy -p`) keeps its label."""
    if session.metadata.get("origin") == "automated":
        return session
    return replace(session, metadata={**session.metadata, "origin": "automated", "origin_detail": "batch"})


# Live transcripts reach 100 MB and dozens grow at once, so discovery keeps its
# fold over each one's lines with the offset of the last complete line, and on
# growth reads only what was appended (as sources/claude.py does). A new inode,
# or a file shorter than the offset, was rewritten: start over.


@dataclass
class _TranscriptScan:
    inode: int = 0
    offset: int = 0
    first_ts: Any = None
    last_ts: Any = None
    turns: list = field(default_factory=list)
    paths: list = field(default_factory=list)
    command_dirs: list = field(default_factory=list)
    human_turns: int = 0
    model: str = ""


_SCANS: dict[str, _TranscriptScan] = {}
_SCANS_MAX = 100_000  # above the number of transcripts, as in common.py
_SCAN_KEEP_SECONDS = 86400.0
_SCAN_LOCK = threading.Lock()  # two lookups can discover at once


def _fold_step(scan: _TranscriptScan, line: str) -> None:
    try:
        step = json.loads(line)
    except json.JSONDecodeError:
        return
    if not isinstance(step, dict):
        return
    ts = parse_timestamp(str(step.get("created_at") or ""))
    ts_text = ts.isoformat() if ts else None
    if ts:
        scan.first_ts = scan.first_ts or ts
        scan.last_ts = ts
    for call in step.get("tool_calls") or []:
        if isinstance(call, dict):
            _walk_args(call.get("args"), scan.paths, scan.command_dirs)
    kind, origin = str(step.get("type") or ""), str(step.get("source") or "")
    content = str(step.get("content") or "")
    if kind == "USER_INPUT":
        found = _MODEL_RE.search(content)
        scan.model = (found.group(1) or found.group(2)).strip() if found else scan.model
        text = user_request(content)
        if text:
            if origin == "USER_EXPLICIT" and is_real_user_text(text):
                scan.human_turns += 1
            append_turn(scan.turns, "user", text, ts_text)
    elif kind == "PLANNER_RESPONSE" and content.strip():
        append_turn(scan.turns, "assistant", content.strip(), ts_text)


def _scan_transcript(path: str) -> _TranscriptScan:
    """A copy of the transcript's fold up to its last complete line. Raises
    OSError if the file is gone."""
    with _SCAN_LOCK:
        try:
            info = os.stat(path)
            scan = _SCANS.get(path)
            if scan is None or scan.inode != info.st_ino or info.st_size < scan.offset:
                scan = _TranscriptScan(inode=int(info.st_ino))
            for line, end in iter_complete_jsonl_lines(path, scan.offset):
                if line is not None:
                    _fold_step(scan, line)
                scan.offset = end
        except OSError:
            _SCANS.pop(path, None)
            raise
        if path not in _SCANS and len(_SCANS) >= _SCANS_MAX:
            for stale in list(_SCANS)[: _SCANS_MAX // 10]:
                _SCANS.pop(stale, None)
        _SCANS[path] = scan
        return replace(scan, turns=list(scan.turns), paths=list(scan.paths), command_dirs=list(scan.command_dirs))


class AntigravitySourceAdapter(TrajectorySourceAdapter):
    def __init__(self, base_dir: str | None = None, *, account: TrajectoryAccessAccount | None = None) -> None:
        account = account or TrajectoryAccessAccount(
            source_name="antigravity", name="default", base_dir=base_dir or "~/.gemini",
        )
        if base_dir is not None:
            account.base_dir = base_dir
        super().__init__(account_name=account.name)
        self.account = account
        self.base_dir = account.expanded_base_dir

    def source_name(self) -> str:
        return "antigravity"

    def discover_sessions(self, max_files: int = 200) -> list[NormalizedTrajectory]:
        policy_key = self.account.policy_cache_key()
        sessions: list[NormalizedTrajectory] = []
        by_recency = []
        for ident, folders in conversation_files(self.base_dir).items():
            transcript = best_transcript(folders)
            path = transcript or max(folders, key=os.path.getmtime)
            try:
                by_recency.append((os.path.getmtime(path), ident, folders, transcript))
            except OSError:
                continue
        by_recency.sort(reverse=True)
        # Each read needs the CLI's records, and checking whether they changed
        # globs every conversation folder; check once per pass, not per read.
        self._pass_index = None
        # max_files bounds a person's conversations; batch runs get a separate
        # share of the same size (see BATCH_MIN_CONVERSATIONS).
        regular = batch_kept = 0
        groups: dict[tuple[str, str], list[int]] = {}
        batches: set[tuple[str, str]] = set()
        for modified, ident, folders, transcript in by_recency:
            if max_files > 0 and regular >= max_files:
                break
            key_path = transcript or folders[0]
            signature = discovery_cache_signature(key_path, policy_key) if transcript else None
            cached = discovery_cache_get(key_path, signature) if signature else None
            if isinstance(cached, DiscoverySkip):
                continue
            if cached is not None:
                session = cached
            else:
                try:
                    session = self._read(ident, folders, transcript)
                except OSError:
                    # Deleted since it was listed: the pulse removes its own
                    # headless conversations when they finish. One vanished
                    # conversation must not fail every lookup in the pass.
                    continue
                if session is None:
                    if signature:
                        discovery_cache_put(key_path, signature, SKIPPED)
                        _SCANS.pop(key_path, None)
                    continue
                if signature:
                    discovery_cache_put(key_path, signature, session)
            if time.time() - modified > _SCAN_KEEP_SECONDS:
                # Not growing any more: the discovery cache answers for it.
                _SCANS.pop(key_path, None)
            key = batch_key(session)
            if key is not None:
                members = groups.setdefault(key, [])
                if key not in batches and len(members) + 1 >= BATCH_MIN_CONVERSATIONS:
                    # Its earlier members were counted as a person's until now.
                    batches.add(key)
                    for position in members:
                        sessions[position] = as_batch(sessions[position])
                    regular -= len(members)
                    batch_kept += len(members)
                if key in batches:
                    if max_files <= 0 or batch_kept < max_files:
                        batch_kept += 1
                        sessions.append(as_batch(session))
                    continue
                members.append(len(sessions))
            regular += 1
            sessions.append(session)
        if batches and self.account.is_origin_excluded("automated", "batch"):
            sessions = [s for s in sessions if s.metadata.get("origin_detail") != "batch"]
        self._pass_index = None
        self._sessions = sorted(sessions, key=lambda s: s.updated_at, reverse=True)
        return self._sessions

    def _read(self, ident: str, folders: list[str], transcript: str) -> NormalizedTrajectory | None:
        turns = []
        first_ts = last_ts = None
        paths: list[str] = []
        command_dirs: list[str] = []
        human_turns = 0
        model = ""
        if transcript:
            scan = _scan_transcript(transcript)
            turns, paths, command_dirs = scan.turns, scan.paths, scan.command_dirs
            first_ts, last_ts = scan.first_ts, scan.last_ts
            human_turns, model = scan.human_turns, scan.model
        else:
            # Editor-only conversation: its plan and walkthrough, oldest first.
            folder = max(folders, key=os.path.getmtime)
            for name in ARTIFACTS:
                path = os.path.join(folder, name)
                if not os.path.isfile(path):
                    continue
                try:
                    with open(path, encoding="utf-8", errors="replace") as handle:
                        text = handle.read().strip()
                    mtime = datetime.fromtimestamp(os.path.getmtime(path), tz=timezone.utc)
                except OSError:
                    continue
                if text:
                    first_ts = min(first_ts, mtime) if first_ts else mtime
                    last_ts = max(last_ts, mtime) if last_ts else mtime
                    append_turn(turns, "assistant", f"[{name}]\n{text}", mtime.isoformat())
                    paths += re.findall(r"(?:file://)?(/(?:Users|home)/[^\s)`'\"]+)", text)
        if not turns or last_ts is None:
            return None
        index = getattr(self, "_pass_index", None)
        if index is None:
            index = conversation_index(self.base_dir)
            self._pass_index = index
        recorded = index["workspaces"].get(ident, "")
        cwd = recorded or infer_cwd(paths, command_dirs)
        if not self.account.include_workdir(cwd or None):
            return None
        session_id = self.account.scoped_session_id(ident)
        if not self.account.include_session(session_id, ident):
            return None
        origin = "interactive" if human_turns or not transcript else "automated"
        origin_detail = "" if origin == "interactive" else "no-user-turns"
        if transcript and "/antigravity-cli/" in transcript and index["logged"] and ident not in index["typed"]:
            # `agy -p`: a script or another agent, not someone at the terminal.
            origin, origin_detail = "automated", "exec"
        if self.account.is_origin_excluded(origin, origin_detail):
            return None
        user_turns = [t.text for t in turns if t.role == "user"]
        assistant_turns = [t.text for t in turns if t.role == "assistant"]
        title = choose_title(index["titles"].get(ident, ""), user_turns, "antigravity conversation")
        return NormalizedTrajectory(
            source_name=self.source_name(),
            session_id=session_id,
            title=title,
            file_path=transcript or folders[0],
            updated_at=last_ts.isoformat(),
            turns=turns,
            short_summary=make_short_summary(title, user_turns, assistant_turns),
            detailed_summary=make_detailed_summary(title, user_turns, assistant_turns),
            metadata={
                "tool": self.source_name(),
                "account": self.account.name,
                "raw_session_id": ident,
                "cwd": cwd,
                "cwd_inferred": not recorded,
                "app": "cli" if transcript and "/antigravity-cli/" in transcript else "editor",
                "transcript": bool(transcript),
                "model": model,
                "origin": origin,
                "origin_detail": origin_detail,
                **({"visibility": "private"} if self.account.is_workdir_private(cwd) else {}),
                "human_turns": human_turns,
            },
        )


def iter_typed_prompts(base_dir: str):
    """(conversation id, timestamp, cwd, prompt) for every prompt the owner
    typed, from the transcripts (for stores with no history.jsonl)."""
    for ident, folders in conversation_files(os.path.expanduser(base_dir)).items():
        transcript = best_transcript(folders)
        if not transcript:
            continue
        for line in iter_bounded_jsonl_lines(transcript):
            try:
                step = json.loads(line) if line else None
            except json.JSONDecodeError:
                continue
            if not isinstance(step, dict) or step.get("type") != "USER_INPUT" or step.get("source") != "USER_EXPLICIT":
                continue
            ts = parse_timestamp(str(step.get("created_at") or ""))
            text = user_request(str(step.get("content") or ""))
            if ts and text:
                yield ident, ts.isoformat(), "", text


def transcript_workdir(path: str, base_dir: str) -> str:
    """The working folder of one transcript, without reading its turns."""
    ident = os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(path))))
    recorded = conversation_index(base_dir)["workspaces"].get(ident)
    if recorded:
        return recorded
    # The clipped copy beside a full transcript is the same conversation.
    full = os.path.join(os.path.dirname(path), "transcript_full.jsonl")
    scan = _scan_transcript(full if os.path.isfile(full) else path)
    return infer_cwd(scan.paths, scan.command_dirs)


def tool_summary(call: dict) -> str:
    """One line per tool call, the way the Claude and Codex readers write them."""
    name = str(call.get("name") or "tool")
    args = call.get("args") if isinstance(call.get("args"), dict) else {}
    if name == "run_command":
        return f"[run_command] {str(args.get('CommandLine') or '')[:1000]}"
    target = args.get("Path") or args.get("AbsolutePath") or args.get("TargetFile")
    if target:
        return f"[{name}] {target}"
    shown = {k: v for k, v in args.items() if k not in ("toolSummary", "WaitMsBeforeAsync")}
    return f"[{name}] {json.dumps(shown, ensure_ascii=False)[:1000]}"


def step_output(content: str) -> str:
    """A tool step's result without the clock lines Antigravity prepends."""
    return _STEP_CLOCK_RE.sub("", content or "").strip()


def read_events(file_path: str) -> list[tuple[str, str, str]]:
    """(role, text, timestamp) with the agent's actions and tool output, as
    the index and session reader want: user, assistant, actions, tool_result.
    An editor-only conversation has just its artifacts."""
    if os.path.isdir(file_path):
        return read_turns(file_path)
    return list(iter_events(iter_bounded_jsonl_lines(file_path)))


def iter_events(lines: Iterable[str | None]) -> Iterator[tuple[str, str, str]]:
    """The events of these transcript lines. Each line stands alone, so the
    index can start from where it last stopped."""
    for line in lines:
        try:
            step = json.loads(line) if line else None
        except json.JSONDecodeError:
            continue
        if not isinstance(step, dict):
            continue
        kind, content = str(step.get("type") or ""), str(step.get("content") or "")
        stamp = str(step.get("created_at") or "")
        if kind == "USER_INPUT":
            text = user_request(content)
            if text:
                yield "user", text, stamp
            continue
        if kind == "PLANNER_RESPONSE":
            if content.strip():
                yield "assistant", content.strip(), stamp
            calls = [tool_summary(c) for c in step.get("tool_calls") or [] if isinstance(c, dict)]
            if calls:
                yield "actions", "\n".join(calls), stamp
            continue
        output = step_output(content)
        if output:
            yield "tool_result", output[:1200], stamp


def read_turns(file_path: str) -> list[tuple[str, str, str]]:
    """(role, text, timestamp) of a transcript or an editor conversation
    folder, for reading one session in full."""
    if os.path.isdir(file_path):
        ident = os.path.basename(file_path.rstrip("/"))
        session = AntigravitySourceAdapter(base_dir="/")._read(ident, [file_path], "")
    else:
        ident = os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(file_path))))
        session = AntigravitySourceAdapter(base_dir="/")._read(ident, [os.path.dirname(file_path)], file_path)
    return [(t.role, t.text, t.timestamp or "") for t in session.turns] if session else []
