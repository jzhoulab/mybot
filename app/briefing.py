"""Daily "pulse": ideas and overlooked things, written for the owner.

The owner already gets per-session status elsewhere, so this deliberately does
NOT recap sessions. It reads mainly what the OWNER typed (their own voice,
filtered from tool-injected and automated prompts), then: a scout picks article
topics and candidate overlooked items; writers research and write short plain-
language articles; a checker keeps only overlooked items that are really still
open; an editor assembles; a verifier fact- and jargon-checks.

(Original design notes below describe the plumbing, which is unchanged.)

Daily chief-of-staff briefing.

Every morning (BRIEFING_TIME, local) mybot reads what happened since the last
briefing and writes the owner a short, prioritized briefing: what matters
today, commitments and loose ends, risks, and ideas worth acting on — each item
grounded in their own sessions, with outside research where it helps.

One model turn cannot do this well, so it is a pipeline of agents:

  1. gather      (no LLM)  typed prompts + changed sessions in the window, a
                           7-day backdrop, and the open loops the previous
                           briefing handed forward
  2. plan        (fast)    group the activity into a few workstreams
  3. analysts    (deep)    one agent per workstream, in parallel: reads the
                           real transcripts through the mybot tools, may search
                           the web, reports status / open loops / risks
  4. chief of staff (deepest) synthesizes, prioritizes, researches further
  5. verifier    (deep)    re-checks every claim against the evidence and
                           drops or softens what it cannot support

Output goes to state/briefings/<date>.md (+ .json with every stage), a menu
app chat thread (so the owner can ask follow-ups in place), the owner's
Discord DM session, and an outbox the Discord bridge delivers from.
"""

from __future__ import annotations

import json
import os
import shutil
import re
import shlex
import sqlite3
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app import pulse_figures
from app.logging_setup import get_logger

if TYPE_CHECKING:  # pragma: no cover
    from app.server import AppState

log = get_logger("mybot.briefing", "briefing.log")

THREAD_PREFIX = "menuapp-briefing-"


def _env(name: str, default: str) -> str:
    return (os.environ.get(name) or default).strip()


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _local_now() -> datetime:
    return datetime.now().astimezone()


def _fmt_local(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone().strftime("%a %H:%M")
    except ValueError:
        return iso[:16]


# How mybot's messages into hop sessions are tagged: hop starts each with
# [mybot], and its Answers view keeps them apart from what the owner typed.
HOP_APP = "mybot"

ENGINE_LABELS = {"claude": "Claude", "gpt": "GPT", "antigravity": "Antigravity"}
# The hop agent each engine's follow-ups open in.
ENGINE_AGENTS = {"claude": "claude", "gpt": "codex", "antigravity": "antigravity"}


def engine_agent(engine: str) -> str:
    return ENGINE_AGENTS.get(engine, "claude")


class BriefingRunner:
    def __init__(self, state: "AppState", engine: str = "claude") -> None:
        self.state = state
        self.engine = engine
        # Claude keeps the original file names; other engines add a suffix.
        self.suffix = "" if engine == "claude" else f".{engine}"
        self.enabled = _env_bool("BRIEFING_ENABLED", True)
        self.at = _env("BRIEFING_TIME", "08:00")
        self.analyst_effort = _env("BRIEFING_ANALYST_EFFORT", "xhigh")
        self.chief_effort = _env("BRIEFING_CHIEF_EFFORT", "max")
        self.verify_effort = _env("BRIEFING_VERIFY_EFFORT", "high")
        self.planner_effort = _env("BRIEFING_PLANNER_EFFORT", "medium")
        # Each engine uses its strongest model by default.
        self.model = {
            "gpt": lambda: _env("BRIEFING_GPT_MODEL", "gpt-6-astra"),
            "antigravity": lambda: _env("BRIEFING_ANTIGRAVITY_MODEL", "gemini-4-neon"),
        }.get(engine, lambda: _env("BRIEFING_MODEL", "fable"))()
        # Antigravity runs every stage at one effort: Neon at its top, xhigh,
        # by default (BRIEFING_ANTIGRAVITY_EFFORT overrides it).
        self.antigravity_effort = _env("BRIEFING_ANTIGRAVITY_EFFORT", "xhigh") if engine == "antigravity" else ""
        self.web_research = _env_bool("BRIEFING_WEB_RESEARCH", True)
        self.max_workstreams = int(_env("BRIEFING_MAX_WORKSTREAMS", "6"))
        self.parallel = int(_env("BRIEFING_PARALLEL_ANALYSTS", "3"))
        self.retrieval_budget = _env("BRIEFING_RETRIEVAL_BUDGET_SECONDS", "900")
        self.agent_timeout = int(_env("BRIEFING_AGENT_TIMEOUT_SECONDS", "2700"))
        self.discord_dm = _env_bool("BRIEFING_DISCORD_DM", True)
        # Items whose work is open in a live hop session go straight there.
        self.auto_send = _env_bool("BRIEFING_AUTO_SEND", True)
        self.dir = Path(state.config.state_dir) / "briefings"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.outbox_path = Path(state.config.state_dir) / "outbox.jsonl"
        # Figures the writers draw (see app/pulse_figures.py), per pulse run.
        self.figures_enabled = _env_bool("BRIEFING_FIGURES", True)
        self.figures_root = self.dir / "figures"
        self._figure_run = ""
        self._figure_dest: Path | None = None
        self._figure_python = ""
        self._lock = threading.Lock()
        self.status: dict[str, Any] = {"running": False, "stage": "", "started_at": "", "last": None}

    # ---------------------------------------------------------------- schedule

    def start_scheduler(self) -> None:
        if not self.enabled:
            log.info("daily briefing disabled (BRIEFING_ENABLED=false)")
            return

        def loop() -> None:
            while True:
                try:
                    if self._due():
                        self.run()
                except Exception:  # pragma: no cover - keep the scheduler alive
                    log.warning("briefing scheduler error:\n%s", traceback.format_exc())
                time.sleep(120)

        threading.Thread(target=loop, name="daily-briefing", daemon=True).start()
        log.info("daily briefing scheduled for %s local", self.at)

    def _due(self) -> bool:
        now = _local_now()
        try:
            hour, minute = (int(part) for part in self.at.split(":", 1))
        except ValueError:
            hour, minute = 8, 0
        if (now.hour, now.minute) < (hour, minute):
            return False
        # Once per local day; a laptop asleep at the scheduled time catches up
        # on wake. A failed run is retried on the next tick only after an hour.
        if (self.dir / f"{now.date().isoformat()}{self.suffix}.md").exists():
            return False
        failed = self.dir / f"{now.date().isoformat()}{self.suffix}.failed"
        if failed.exists() and time.time() - failed.stat().st_mtime < 3600:
            return False
        return not self.status["running"]

    # --------------------------------------------------------------------- run

    def run(self, *, force: bool = False) -> dict[str, Any]:
        if not self._lock.acquire(blocking=False):
            return {"ok": False, "error": "a briefing is already running", "status": self.status}
        day = _local_now().date().isoformat()
        started = time.time()
        record: dict[str, Any] = {"date": day, "started_at": datetime.now(timezone.utc).isoformat()}
        try:
            self.status.update(running=True, started_at=record["started_at"], stage="gather")
            self._prepare_figures(f"{day}{self.suffix}", self.figures_root / f"{day}{self.suffix}")
            evidence = self.gather()
            record["evidence"] = {k: v for k, v in evidence.items() if k != "previous"}
            if not evidence["recent_prompts"] and not evidence["backdrop_prompts"] and not force:
                text = self._quiet_day_note(evidence)
            else:
                self.status["stage"] = "scout"
                scout = self.scout(evidence)
                record["scout"] = scout
                self.status["stage"] = "articles + overlooked checks"
                with ThreadPoolExecutor(max_workers=max(1, self.parallel)) as pool:
                    articles_future = pool.submit(self.write_articles, evidence, scout)
                    overlooked_future = pool.submit(self.check_overlooked, evidence, scout)
                    articles = articles_future.result()
                    try:
                        overlooked = overlooked_future.result()
                    except Exception as exc:
                        # The articles alone still make a pulse.
                        if not articles:
                            raise
                        log.warning("pulse overlooked check failed; going on without it: %s", exc)
                        overlooked = ""
                record["articles"] = articles
                record["overlooked"] = overlooked
                self.status["stage"] = "editor"
                draft = self.edit(evidence, articles, overlooked)
                record["draft"] = draft
                self.status["stage"] = "verify"
                text = self.verify(evidence, draft)
                if self._figure_dest:
                    text = pulse_figures.prune(text, self._figure_dest)
            text, carry = self._split_carry(text)
            record["carry"] = carry
            record["open_loops"] = carry.get("overlooked", []) if isinstance(carry, dict) else []
            record["topics"] = carry.get("topics", []) if isinstance(carry, dict) else []
            record["briefing"] = text
            self.status["stage"] = "follow-up actions"
            record["sections"] = self.structure(text)
            record["actions"] = self.make_actions(evidence, record["sections"])
            if self.auto_send:
                self.status["stage"] = "send to hop sessions"
                record["sent"] = self.send_to_live_sessions(day, record["actions"])
            record["seconds"] = round(time.time() - started, 1)
            self._write(day, text, record)
            # deliver() reads the follow-ups from this file: write it first.
            (self.dir / f"{day}{self.suffix}.json").write_text(json.dumps(record, indent=1, default=str))
            self.status["stage"] = "deliver"
            record["delivered"] = self.deliver(day, text)
            (self.dir / f"{day}{self.suffix}.json").write_text(json.dumps(record, indent=1, default=str))
            try:
                publish_for_hop(getattr(self.state, "briefings", {}) or {self.engine: self})
            except Exception as exc:  # pragma: no cover - phone copy is best-effort
                log.warning("could not publish pulse for hop: %s", exc)
            (self.dir / f"{day}{self.suffix}.failed").unlink(missing_ok=True)
            self.status["last"] = {"date": day, "ok": True, "seconds": record["seconds"]}
            log.info("daily briefing %s written in %.0fs", day, record["seconds"])
            return {"ok": True, "date": day, "seconds": record["seconds"], "path": str(self.dir / f"{day}{self.suffix}.md")}
        except Exception as exc:
            (self.dir / f"{day}{self.suffix}.failed").write_text(traceback.format_exc())
            self.status["last"] = {"date": day, "ok": False, "error": str(exc)}
            log.warning("daily briefing failed: %s", exc)
            return {"ok": False, "error": str(exc)}
        finally:
            self.status.update(running=False, stage="")
            self._lock.release()

    # ------------------------------------------------------------------ gather

    def _previous(self, limit: int = 5) -> list[dict[str, Any]]:
        out = []
        for path in sorted(self.dir.glob(f"????-??-??{self.suffix}.json"), reverse=True)[:limit]:
            try:
                data = json.loads(path.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            out.append(
                {
                    "date": data.get("date"),
                    "started_at": data.get("started_at"),
                    "briefing": str(data.get("briefing") or "")[:5000],
                    "open_loops": data.get("open_loops") or [],
                    "topics": data.get("topics") or [],
                }
            )
        return out

    # Prompts that tools inject on the owner's behalf (handoffs, reconnects,
    # plan executions, pasted dumps) are not how the owner talks; they would
    # drown the owner's own voice, which is the briefing's primary signal.
    _INJECTED = re.compile(
        r"^(Read the ENTIRE file|You are driving a Nebula notebook|We were disconnected|"
        r"Implement the following plan|<!--\s*agent-session|In notebook /|Continue from where|"
        r"\[Pasted text|Caveat: The messages below|<command-name>|<local-command|"
        r"This session is being continued|Summarize prior conversation|\[Agent-driver|"
        r"Reply with exactly|Review expected|You are (an?|the) [a-z -]*agent\b|"
        r".*\bcontinue authorized\b)",
        re.I,
    )

    _ACKS = {"sure", "ok", "okay", "yes", "y", "proceed", "continue", "go ahead", "go", "thanks",
             "thank you", "do it", "yes please", "sounds good", "please proceed", "great", "lgtm"}

    def _owner_voice(self, text: str) -> bool:
        text = text.strip()
        if len(text) < 4 or len(text) > 1500:
            return False
        if text.lower().strip(" .!") in self._ACKS:
            return False
        if text.startswith("/") and " " not in text:
            return False
        return not self._INJECTED.match(text)

    def gather(self) -> dict[str, Any]:
        previous = self._previous()
        now = datetime.now(timezone.utc)
        # One shared window across engines (anchored on the latest run of ANY
        # engine) so side-by-side pulses are comparable.
        # Only pulses from PREVIOUS days anchor the window: a same-morning run
        # (the other engine, or this one before a restart) must not shrink it
        # to minutes. And always look back at least BRIEFING_MIN_LOOKBACK_HOURS
        # so a quiet evening or a re-run still has material.
        today = _local_now().date().isoformat()
        anchors = []
        for path in self.dir.glob("????-??-??*.json"):
            if path.name[:10] >= today:
                continue
            try:
                anchors.append(str(json.loads(path.read_text()).get("started_at") or ""))
            except (OSError, json.JSONDecodeError):
                continue
        anchors = [a for a in anchors if a]
        min_lookback = (now - timedelta(hours=float(_env("BRIEFING_MIN_LOOKBACK_HOURS", "36")))).isoformat()
        since = min(max(anchors), min_lookback) if anchors else min_lookback
        since = max(since, (now - timedelta(days=4)).isoformat())
        backdrop_since = (now - timedelta(days=14)).isoformat()
        db = self.state.config.trajectory_index_db_path
        recent: list[dict[str, Any]] = []
        backdrop: list[dict[str, Any]] = []
        titles: dict[str, str] = {}
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT source_name, session_id, ts, cwd, text FROM prompt_history WHERE ts >= ? ORDER BY ts",
                (backdrop_since,),
            ).fetchall()
            # Text repeated verbatim many times is a scheduler or driver, not the owner.
            repeats: dict[str, int] = {}
            for row in rows:
                key = str(row["text"] or "").strip()[:200]
                repeats[key] = repeats.get(key, 0) + 1
            session_info: dict[str, tuple[str, str, str]] = {}

            def info(ref: str) -> tuple[str, str, str]:
                if ref not in session_info:
                    one = conn.execute(
                        "SELECT title, cwd, COALESCE(json_extract(metadata_json, '$.origin'), '') "
                        "FROM trajectory_chunks WHERE source_ref = ? LIMIT 1",
                        (ref,),
                    ).fetchone()
                    session_info[ref] = (str(one[0] or ""), str(one[1] or ""), str(one[2] or "")) if one else ("", "", "")
                return session_info[ref]

            for row in rows:
                text = str(row["text"] or "").strip()
                if not self._owner_voice(text) or repeats.get(text[:200], 0) >= 3:
                    continue
                ref = f"{row['source_name']}:{row['session_id']}"
                title, session_cwd, origin = info(ref)
                if origin == "automated":
                    continue
                item = {
                    "source_ref": ref,
                    "ts": row["ts"],
                    "project": self._project_name(str(row["cwd"] or "") or session_cwd),
                    "text": text[:700],
                }
                if row["ts"] >= since:
                    recent.append(item)
                    titles[ref] = title[:100]
                else:
                    backdrop.append(item)
        return {
            "window_start": since,
            "window_end": now.isoformat(),
            "recent_prompts": recent[-350:],
            "backdrop_prompts": backdrop[-500:],
            "session_titles": titles,
            "previous": previous,
            "owner": self._owner_line(),
        }

    @staticmethod
    def _project_name(cwd: str) -> str:
        base = cwd.rstrip("/").rsplit("/", 1)[-1] if cwd else ""
        # ~/.nebula/agent/p-<hex>-<project> mirrors → the project's name.
        return re.sub(r"^p-[0-9a-f]{6}-", "", base) or cwd

    def _owner_line(self) -> str:
        parts = []
        try:
            name = str(self.state.get_owner_identity().get("display_name") or "")
            if name:
                parts.append(f"Name: {name}.")
        except Exception:
            pass
        try:
            profile = self.state.get_owner_profile()
            if profile:
                parts.append(profile)
        except Exception:
            pass
        return "\n".join(parts)[:2500]

    def _voice_digest(self, evidence: dict[str, Any], *, recent: int = 350, backdrop: int = 250) -> str:
        lines = [
            "# What the owner typed — their own words, the primary signal",
            f"## Since the last briefing ({_fmt_local(evidence['window_start'])} → now)",
        ]
        for p in evidence["recent_prompts"][-recent:]:
            title = evidence["session_titles"].get(p["source_ref"], "")
            lines.append(f"- [{_fmt_local(p['ts'])}] ({p['project']}; {p['source_ref']}; “{title[:50]}”) {p['text'][:400]}")
        lines += ["", "## Earlier, last two weeks (background)"]
        for p in evidence["backdrop_prompts"][-backdrop:]:
            lines.append(f"- [{p['ts'][:10]}] ({p['project']}) {p['text'][:240]}")
        if evidence["previous"]:
            lines += ["", "## Already covered by recent briefings (don't repeat)"]
            for prev in evidence["previous"][:5]:
                topics = ", ".join(str(t) for t in prev.get("topics") or [])
                if topics:
                    lines.append(f"- {prev['date']}: articles on {topics}")
                for loop in prev.get("open_loops") or []:
                    item = loop.get("item") if isinstance(loop, dict) else loop
                    lines.append(f"- {prev['date']}: flagged “{str(item)[:160]}”")
        return "\n".join(lines)

    # ------------------------------------------------------------------- agents

    def _agent(self, *, label: str, system: str, message: str, effort: str, tools: bool, web: bool) -> str:
        provider = self.state.provider
        active = provider.active_model()
        model = self.model or active["model"]
        budget_log = self.state.new_retrieval_budget_log_path() if tools else None
        tool_env = (
            self.state.tool_env_for_request(
                actor_id=self.state.config.imported_owner_actor_id,
                memory_scope="private",
                target_user_id=None,
                retrieval_budget_log_path=str(budget_log) if budget_log else None,
                budget_seconds=float(self.retrieval_budget),
            )
            if tools
            else None
        )
        started = time.time()
        if self.engine == "antigravity":
            # No separate system prompt in print mode; web search is built in.
            result = provider.run_antigravity_task(
                prompt=f"{system}\n\n---\n\n{message}",
                tool_env=tool_env,
                model=self.model,
                effort=self.antigravity_effort or effort,
                cwd=self.state.config.codex_cwd,
                timeout=self.agent_timeout,
            )
        elif self.engine == "gpt":
            # Codex has no separate system prompt in exec mode; it always has
            # its (sandboxed) shell, and --search turns on live web search.
            result = provider._run_codex(
                prompt=f"{system}\n\n---\n\n{message}",
                backend_session_id=None,
                tool_env=tool_env,
                model=self.model,
                reasoning_effort=effort,
                search=bool(web and self.web_research),
                timeout=self.agent_timeout,
            )
        else:
            kwargs = dict(
                system_prompt=system,
                message=message,
                effort=effort,
                with_tools=tools,
                extra_tools=["WebSearch", "WebFetch"] if (web and self.web_research) else [],
                tool_env=tool_env,
                timeout=self.agent_timeout,
            )
            try:
                result = provider.run_claude_task(model=model, **kwargs)
            except RuntimeError as exc:
                # A model can run out of plan credits while others still work
                # (Fable did, twice, and the whole pulse failed). Retry on the
                # fallback model rather than skip the day.
                fallback = os.environ.get("BRIEFING_FALLBACK_MODEL", "opus").strip()
                if not fallback or fallback == model or "usage credits" not in str(exc).lower():
                    raise
                log.warning("briefing %s: %s out of credits; retrying on %s", label, model, fallback)
                result = provider.run_claude_task(model=fallback, **kwargs)
        log.info("briefing %s finished in %.0fs", label, time.time() - started)
        return str(result.get("text") or "").strip()

    def _tool_section(self) -> str:
        tool = f"{self.state.config.mybot_tool_python} {self.state.config.mybot_tool_path}"
        web = (
            ("You have WebSearch and WebFetch for real research. Cite URLs." if self.engine == "claude"
             else "You have web search and web page reading for real research. Cite URLs.")
            if self.web_research
            else "You have no web access."
        )
        return (
            "## Tools\n"
            f"`{tool} sql -q \"SELECT ts, cwd, text FROM prompt_history WHERE ...\"` — everything the "
            "owner ever typed (the primary source); "
            f"`{tool} trajectory-search -q \"...\" [--after YYYY-MM-DD]` and "
            f"`{tool} trajectory-read --source-ref REF [--around-event N]` — the full sessions, "
            "agent replies included. Agent output is long and full of terms the agents coined: "
            "open it only to check a specific fact, never as the source of what the owner cares "
            "about. " + web
        )

    _CONSENT = (
        "Context: mybot is the owner's own assistant, running on their own machine. They set "
        "up this daily pulse themselves and asked it to read their own prompt history and "
        "agent sessions; the pulse goes only to them. Reading that history to check the draft "
        "is the job, not an intrusion."
    )

    _AUDIENCE = (
        "The owner already has a separate tool that watches each session and reports job "
        "status and progress. This briefing must NOT recap sessions, runs, metrics or progress. "
        "It exists for what that misses: ideas worth thinking about, and things that slipped "
        "through the cracks across days and projects.\n\n"
        "Write for the owner, not for an agent: plain, well-written English. Use the owner's "
        "own words for their projects (see how they talk in their prompts). Do not use terms "
        "the agents invented (internal run names, stage labels, metric nicknames) unless the "
        "owner uses them too; if a technical term is needed, explain it in a phrase."
    )

    def scout(self, evidence: dict[str, Any]) -> dict[str, Any]:
        system = (
            "You read a researcher's own messages to their AI agents and figure out what is on "
            "their mind. You are the scout for a morning 'pulse' written for them.\n\n"
            + self._AUDIENCE + "\n\nOwner: " + (evidence.get("owner") or "") + "\n\n" + self._tool_section()
        )
        message = (
            self._voice_digest(evidence)
            + "\n\nFrom the owner's OWN words above (use the tools only to clarify), produce JSON "
            "with two lists:\n"
            '"article_topics": 3–5 candidates for a short inspiring article. Each: {"topic": '
            '"...", "why_them": the specific things they said that make this relevant (quote '
            'briefly), "angle": the idea or connection worth exploring — e.g. a method from '
            "another field that fits a problem they keep hitting, a recent paper that changes "
            "how to think about something they asked, a question they raised but never "
            'answered}. Favor ideas, not tasks. Avoid topics already covered recently.\n'
            '"overlooked_candidates": up to 12 things they may have let slip. Each: {"item": '
            'plain one-line description in their words, "evidence": what they said and when '
            '(source_ref), "kind": one of asked-but-never-followed-up | promised-someone | '
            "idea-floated-and-dropped | started-then-abandoned | cross-project-connection | "
            'deadline}. Only things they would plausibly NOT notice by glancing at their '
            "active sessions.\n"
            'Also "vocabulary": 10–25 terms/phrases the owner actually uses for their work, and '
            '"agent_jargon_to_avoid": terms that appear only in agent output.\n'
            "Output ONLY the JSON object."
        )
        text = self._agent(label="scout", system=system, message=message,
                           effort=self.analyst_effort, tools=True, web=False)
        match = re.search(r"\{.*\}", text, re.S)
        try:
            data = json.loads(match.group(0)) if match else {}
        except json.JSONDecodeError:
            data = {}
        return data if isinstance(data, dict) else {}

    def _style_note(self, scout: dict[str, Any]) -> str:
        vocab = ", ".join(str(v) for v in (scout.get("vocabulary") or [])[:25])
        avoid = ", ".join(str(v) for v in (scout.get("agent_jargon_to_avoid") or [])[:25])
        return (
            (f"The owner's own vocabulary: {vocab}.\n" if vocab else "")
            + (f"Agent-coined terms to avoid (or explain): {avoid}.\n" if avoid else "")
        )

    def write_articles(self, evidence: dict[str, Any], scout: dict[str, Any]) -> list[dict[str, Any]]:
        topics = [t for t in scout.get("article_topics") or [] if isinstance(t, dict)][:3]
        if not topics:
            return []
        system = (
            "You write a short, genuinely interesting article for one specific researcher — "
            "like a great science writer who knows exactly what they are working on. You do "
            "real research first (read sources, not just abstracts), then write.\n\n"
            + self._AUDIENCE + "\n" + self._style_note(scout)
            + "\nOwner: " + (evidence.get("owner") or "") + "\n\n" + self._tool_section()
        )

        def one(item: tuple[int, dict[str, Any]]) -> dict[str, Any]:
            index, topic = item
            out_dir = self._figure_work_dir(index)
            message = (
                f"Candidate topic: {json.dumps(topic, ensure_ascii=False)}\n\n"
                "Research it properly (web: papers, docs, talks; their own prompts for what "
                "they actually said). If, after researching, the idea turns out weak, obvious "
                "to them, or not actually connected to their work, reply only with `SKIP: "
                "<reason>`.\n\nOtherwise write the article (350–600 words): a title; open with "
                "the connection to something they said (paraphrase, say roughly when); explain "
                "the idea clearly from first principles; give one or two concrete examples; end "
                "with what they could try or think about, in a sentence or two. Cite sources "
                "inline as links. No bullet-point dumps — prose."
                + (pulse_figures.instructions(self._figure_python, out_dir) if out_dir else "")
            )
            text = self._agent(label=f"article:{str(topic.get('topic'))[:40]}", system=system,
                               message=message, effort=self.chief_effort, tools=True, web=True)
            if out_dir and self._figure_dest:
                text = pulse_figures.collect(text, out_dir, self._figure_dest, f"a{index}")
            else:
                text = pulse_figures.without(text)
            return {"topic": topic.get("topic"), "text": text}

        with ThreadPoolExecutor(max_workers=max(1, self.parallel)) as pool:
            results = list(pool.map(self._survive(one, "article"), enumerate(topics, start=1)))
        return [r for r in results if r and r["text"] and not r["text"].lstrip().upper().startswith("SKIP")]

    @staticmethod
    def _survive(fn: Any, what: str) -> Any:
        """One failed article (a dropped connection, an agent error) drops
        that article, not the whole pulse."""
        def wrapped(item: Any) -> Any:
            try:
                return fn(item)
            except Exception as exc:
                log.warning("pulse %s failed; leaving it out: %s", what, str(exc)[:300])
                return None
        return wrapped

    def check_overlooked(self, evidence: dict[str, Any], scout: dict[str, Any]) -> str:
        candidates = [c for c in scout.get("overlooked_candidates") or [] if isinstance(c, dict)]
        if not candidates:
            return ""
        system = (
            "You check whether things a researcher mentioned really slipped through the cracks. "
            "Be skeptical: most candidates were handled somewhere later.\n\n"
            + self._AUDIENCE + "\n" + self._style_note(scout) + "\n\n" + self._tool_section()
        )
        message = (
            "Candidates:\n" + json.dumps(candidates, ensure_ascii=False, indent=1)
            + "\n\nFor each, look for evidence it was later done, answered, or deliberately "
            "dropped (search their later prompts first, then sessions). Keep only the ones that "
            "still look open and that they would plausibly not notice on their own. For each "
            "keeper write ONE plain line in their words (what, why it may matter), plus a short "
            "pointer they can follow up with (a session ref or the day they mentioned it). No "
            "details beyond that — they will follow up themselves. Output the keepers as a "
            "markdown list, at most 7, most important first."
        )
        return self._agent(label="overlooked", system=system, message=message,
                           effort=self.analyst_effort, tools=True, web=False)

    def edit(self, evidence: dict[str, Any], articles: list[dict[str, Any]], overlooked: str) -> str:
        system = (
            "You are the editor of a one-reader morning pulse. Taste matters: cut anything "
            "generic, anything that recaps their sessions, and any jargon they would not use.\n\n"
            + self._AUDIENCE + "\nOwner: " + (evidence.get("owner") or "")
        )
        previous = "\n\n".join(f"### {p['date']}\n{p['briefing'][:1500]}" for p in evidence["previous"][:2]) or "(none)"
        message = (
            "Articles (pick the best one or two; if none is genuinely good, use none):\n\n"
            + "\n\n---\n\n".join(f"## {a['topic']}\n{a['text']}" for a in articles)
            + "\n\nOverlooked items (already checked):\n" + (overlooked or "(none)")
            + "\n\nRecent briefings, to avoid repeating:\n" + previous
            + "\n\nAssemble today's pulse in EXACTLY this markdown shape (the app parses it):\n"
            "1. One short opening line (no greeting fluff), no heading.\n"
            "2. A line `## You may have overlooked`, then the items as `- ` bullets (at most 7 "
            "one-liners, each with its pointer).\n"
            "3. Each article under its own `## <article title>` heading, lightly edited for "
            "clarity and the owner's vocabulary. Keep every `![caption](figure:…)` line exactly "
            "as written, in its place in its article (drop it only with its article).\n"
            "Then a fenced ```json block: {\"topics\": [article topics used], \"overlooked\": "
            "[{\"item\": ..., \"pointer\": ...}]} so tomorrow can avoid repeats and follow up."
        )
        return self._agent(label="editor", system=system, message=message,
                           effort=self.verify_effort, tools=False, web=False)

    def verify(self, evidence: dict[str, Any], draft: str) -> str:
        system = (
            "You are the last check before a morning pulse reaches its reader.\n\n"
            + self._CONSENT + "\n\n" + self._AUDIENCE + "\n\n" + self._tool_section()
        )
        message = (
            "This draft was written by mybot's own editor from the owner's sessions and the "
            "articles it found; your job is to check it and return the corrected pulse.\n\n"
            "Draft:\n\n" + draft
            + "\n\nCheck: (1) every factual claim about the owner's own work is supported — "
            "verify the overlooked items' pointers quickly with the tools; fix or drop what is "
            "wrong; (2) every external claim matches its cited source; (3) no session-status "
            "recap slipped in; (4) no unexplained agent jargon — rewrite in plain words. Keep "
            "the voice, length and markdown shape (`## You may have overlooked` with `- ` bullets, "
            "then one `## <title>` per article). Keep each `![caption](figure:…)` line unchanged "
            "in its place, unless its caption claims something unsupported — then fix the caption "
            "or drop the line. Output ONLY the final pulse followed by the "
            "```json block."
        )
        for attempt in range(2):
            text = self._agent(label="verifier", system=system, message=message,
                               effort=self.verify_effort, tools=True, web=True)
            if looks_like_pulse(text, draft):
                return strip_preamble(text)
            try:
                (self.dir / "rejected").mkdir(exist_ok=True)
                (self.dir / "rejected" / f"verifier-{int(time.time())}.md").write_text(text or "")
            except OSError:
                pass
            log.warning("pulse verifier returned something that isn't a pulse (%d chars, try %d): %r",
                        len(text or ""), attempt + 1, (text or "")[:200])
        # Better the editor's unverified draft than a refusal or a fragment.
        log.warning("pulse verifier failed twice; delivering the editor's draft unverified")
        return draft


    # ----------------------------------------------------------------- figures

    def _prepare_figures(self, run: str, dest: Path) -> None:
        """Give this run's writers a plotting environment and output folders
        (nothing, if figures are off or the environment can't be made)."""
        self._figure_run, self._figure_dest, self._figure_python = run, None, ""
        if not self.figures_enabled:
            return
        python = pulse_figures.figure_python(self.state.config.codex_cwd)
        if python:
            self._figure_python, self._figure_dest = python, dest

    def _figure_work_dir(self, index: int) -> Path | None:
        if not self._figure_python:
            return None
        return pulse_figures.work_dir(self.state.config.codex_cwd, self._figure_run, index)

    def figure_path(self, date: str, name: str) -> Path | None:
        return pulse_figures.resolve(self.figures_root, f"{date}{self.suffix}", name)

    # ------------------------------------------------------------------ replay

    def reverify(self, day: str) -> dict[str, Any]:
        """Recover a day whose last step went wrong: check its stored draft
        again and finish as the run would have (sections, follow-ups,
        delivery), without redoing the research."""
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day or ""):
            raise ValueError("bad date")
        if not self._lock.acquire(blocking=False):
            return {"ok": False, "error": "a briefing is already running"}
        try:
            path = self.dir / f"{day}{self.suffix}.json"
            record = json.loads(path.read_text())
            draft = str(record.get("draft") or "")
            if not draft:
                return {"ok": False, "error": "no stored draft for that day"}
            evidence = dict(record.get("evidence") or {})
            self.status.update(running=True, stage="verify (recovery)")
            self._figure_dest = self.figures_root / f"{day}{self.suffix}"
            text = pulse_figures.prune(self.verify(evidence, draft), self._figure_dest)
            text, carry = self._split_carry(text)
            record.update(carry=carry, briefing=text,
                          open_loops=carry.get("overlooked", []) if isinstance(carry, dict) else [],
                          topics=carry.get("topics", []) if isinstance(carry, dict) else [])
            self.status["stage"] = "follow-up actions"
            record["sections"] = self.structure(text)
            record["actions"] = self.make_actions(evidence, record["sections"])
            self._write(day, text, record)
            path.write_text(json.dumps(record, indent=1, default=str))
            self.status["stage"] = "deliver"
            record["delivered"] = self.deliver(day, text, revision=f"-r{int(time.time())}")
            record["recovered_at"] = datetime.now(timezone.utc).isoformat()
            path.write_text(json.dumps(record, indent=1, default=str))
            try:
                publish_for_hop(getattr(self.state, "briefings", {}) or {self.engine: self})
            except Exception as exc:  # pragma: no cover
                log.warning("could not publish pulse for hop: %s", exc)
            log.info("pulse %s recovered from its stored draft", day)
            return {"ok": True, "date": day, "chars": len(text)}
        finally:
            self.status.update(running=False, stage="")
            self._lock.release()

    def replay(self, source_date: str, model: str, tag: str = "") -> dict[str, Any]:
        """Re-run the pulse pipeline on a stored evidence snapshot with a given
        model, for side-by-side comparison. Nothing is delivered; output goes
        to briefings/compare/. (Fact checks still read the current index.)"""
        data = json.loads((self.dir / f"{source_date}{self.suffix}.json").read_text())
        evidence = dict(data["evidence"])
        evidence["previous"] = []
        evidence.setdefault("owner", self._owner_line())
        runner = BriefingRunner(self.state, self.engine)
        runner.model = model
        stem = f"{source_date}{self.suffix}.{tag or model}"
        runner._prepare_figures(f"replay-{stem}", self.dir / "compare" / f"{stem}-figures")
        started = time.time()
        scout = runner.scout(evidence)
        with ThreadPoolExecutor(max_workers=2) as pool:
            articles_f = pool.submit(runner.write_articles, evidence, scout)
            overlooked_f = pool.submit(runner.check_overlooked, evidence, scout)
            articles, overlooked = articles_f.result(), overlooked_f.result()
        draft = runner.edit(evidence, articles, overlooked)
        text, carry = self._split_carry(runner.verify(evidence, draft))
        if runner._figure_dest:
            text = pulse_figures.prune(text, runner._figure_dest)
        out_dir = self.dir / "compare"
        out_dir.mkdir(exist_ok=True)
        (out_dir / f"{stem}.md").write_text(
            f"# Replay of {source_date} with {model}\n\n" + text + "\n"
        )
        (out_dir / f"{stem}.json").write_text(json.dumps({
            "source_date": source_date, "model": model, "scout": scout, "articles": articles,
            "overlooked": overlooked, "draft": draft, "briefing": text, "carry": carry,
            "seconds": round(time.time() - started, 1),
        }, indent=1, default=str))
        log.info("replay of %s with %s done in %.0fs", source_date, model, time.time() - started)
        return {"ok": True, "path": str(out_dir / f"{stem}.md")}

    # ------------------------------------------------------- app + follow-ups

    @staticmethod
    def structure(text: str) -> list[dict[str, Any]]:
        """Split the verified pulse into app sections WITHOUT rewording it:
        an intro, the overlooked list (one entry per item), and articles.
        Any heading level starts a new section (models vary between # and
        ##); the overlooked list also ends at a horizontal rule, so bullets
        inside articles never become overlooked items."""
        sections: list[dict[str, Any]] = []
        blocks: list[tuple[str, list[str]]] = [("", [])]
        for line in text.splitlines():
            heading = re.match(r"^\s{0,3}#{1,4}\s+(.*\S)\s*$", line)
            if heading:
                blocks.append((heading.group(1).strip("* ").strip(), []))
            elif re.match(r"^\s*(-{3,}|\*{3,}|_{3,})\s*$", line):
                blocks.append(("", []))
            else:
                blocks[-1][1].append(line)
        for title, lines in blocks:
            body = "\n".join(lines).strip()
            if not title and not body:
                continue
            if "overlook" in title.lower():
                items: list[str] = []
                notes: list[str] = []
                for line in lines:
                    if re.match(r"^\s*[-*]\s+", line):
                        items.append(re.sub(r"^\s*[-*]\s+", "", line).strip())
                    elif items and line.startswith(("  ", "\t")) and line.strip():
                        items[-1] += " " + line.strip()
                    elif line.strip():
                        notes.append(line.strip())
                for index, item in enumerate(items, start=1):
                    sections.append({"kind": "overlooked", "id": f"o{index}", "title": "", "body": item})
                if notes:
                    sections.append({"kind": "note", "title": "", "body": "\n".join(notes)})
            elif title:
                index = sum(1 for sec in sections if sec["kind"] == "article") + 1
                sections.append({"kind": "article", "id": f"a{index}", "title": title, "body": body})
            elif not sections:
                sections.append({"kind": "intro", "title": "", "body": body.strip("*").strip()})
            else:
                sections.append({"kind": "note", "title": "", "body": body})
        return sections

    def make_actions(self, evidence: dict[str, Any], sections: list[dict[str, Any]]) -> list[dict[str, Any]]:
        targets = [sec for sec in sections if sec["kind"] in {"overlooked", "article"}]
        if not targets:
            return []
        system = (
            "You turn items from a researcher's morning pulse into tasks for a capable coding "
            "agent (Claude Code / Codex with shell access and a `mybot` command that searches "
            "the researcher's past sessions). Output ONLY a JSON array."
        )
        listing = "\n\n".join(
            f"[{sec['id']}] ({sec['kind']}) {sec.get('title') or ''}\n{sec['body'][:3000]}" for sec in targets
        )
        live = self._live_hop_sessions_described()
        if live:
            listing += (
                "\n\nLive hop sessions (agent conversations the owner already has open). Prefer "
                "routing each item to the one that owns that work — articles too, when one "
                "project session clearly fits:\n" + live
            )
        message = (
            listing
            + "\n\nFor each item write a follow-up task the owner can launch with one tap. "
            'Each element: {"id": item id, "label": 2–5 word button label, "source_ref": the '
            'main session ref the item points to (e.g. "claude:2099f0a8-…" — copy the full id '
            'if shown, else ""), "hop_session": the name of the live hop session (from the '
            'list) that owns this work, or "" only if none fits, "prompt": the task}. The prompt '
            'must be self-contained (the '
            "agent has not seen the pulse): restate the item in plain words, say how to get "
            "context (`mybot trajectory-read --source-ref REF`, `mybot trajectory-search -q ...`), "
            "and say what to deliver. Overlooked items: find out whether it is really still "
            "open, and if so prepare the next step (a draft message, a command, a short plan). "
            "Articles: assess how the idea applies to the owner's actual code/models and propose "
            "a concrete small experiment. Always: report findings briefly in plain language; do "
            "NOT take irreversible or outward-facing actions (deleting data, messaging people, "
            "launching large jobs, pushing code) without asking first."
        )
        text = self._agent(label="actions", system=system, message=message,
                           effort=self.verify_effort, tools=False, web=False)
        match = re.search(r"\[.*\]", text, re.S)
        try:
            raw = json.loads(match.group(0)) if match else []
        except json.JSONDecodeError:
            raw = []
        by_id = {str(item.get("id")): item for item in raw if isinstance(item, dict)}
        actions = []
        for sec in targets:
            item = by_id.get(sec["id"])
            if not item or not str(item.get("prompt") or "").strip():
                continue
            ref = str(item.get("source_ref") or "")
            if not ref:
                found = re.search(r"\b(claude|codex|antigravity):([0-9a-f]{8}[0-9a-f-]*)", sec["body"])
                if found:
                    ref = f"{found.group(1)}:{found.group(2)}"
            actions.append({
                "hop_session": str(item.get("hop_session") or ""),
                "id": sec["id"],
                "kind": sec["kind"],
                "label": str(item.get("label") or ("Follow up" if sec["kind"] == "overlooked" else "Explore"))[:40],
                "prompt": str(item["prompt"]),
                "source_ref": ref,
                "cwd": self._cwd_for(ref),
                "spawned": None,
            })
        # Where each one goes is part of the pulse, decided now, so every
        # surface (app, phone, Discord, email) shows and sends the same.
        db = self.state.config.trajectory_index_db_path
        sessions = hop_agent_sessions()
        for action in actions:
            action.update(resolve_route(action, sessions, source_session(db, action["source_ref"]),
                                        self.engine, db))
        return actions

    def _live_hop_sessions_described(self) -> str:
        """Live hop agent sessions, each with what its conversation is about
        (title from the index), for the actions agent to route items to."""
        lines = [f"- {s['name']} ({s['agent']}; {s['cwd'] or '?'}): {s['title'] or '(untitled)'}"
                 for s in live_hop_sessions(self.state.config.trajectory_index_db_path)]
        return "\n".join(sorted(set(lines)))

    def _cwd_for(self, source_ref: str) -> str:
        fallback = str(Path.home() / "Code")
        if not source_ref or ":" not in source_ref:
            return fallback
        db = self.state.config.trajectory_index_db_path
        try:
            with sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10) as conn:
                like = source_ref.rstrip("…").rstrip(".") + "%"
                row = conn.execute(
                    "SELECT cwd FROM trajectory_chunks WHERE source_ref LIKE ? LIMIT 1", (like,)
                ).fetchone()
        except sqlite3.Error:
            row = None
        cwd = str(row[0]) if row and row[0] else ""
        # Agent mirror/scratch dirs are not where follow-up work belongs.
        if not cwd or "/.nebula" in cwd or "/.claude/" in cwd or not os.path.isdir(cwd):
            return fallback
        return cwd

    def dates(self) -> list[str]:
        """Days with a pulse from this engine, newest first."""
        return sorted((p.name[:10] for p in self.dir.glob(f"????-??-??{self.suffix}.json")), reverse=True)

    def latest(self, date: str | None = None) -> dict[str, Any] | None:
        """The newest pulse, or the one for `date` (YYYY-MM-DD) when given."""
        if date:
            path = self.dir / f"{date}{self.suffix}.json"
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date) or not path.exists():
                return None
        else:
            paths = sorted(self.dir.glob(f"????-??-??{self.suffix}.json"))
            if not paths:
                return None
            path = paths[-1]
        data = json.loads(path.read_text())
        sections = data.get("sections") or self.structure(str(data.get("briefing") or ""))
        return {
            "engine": self.engine,
            "label": ENGINE_LABELS.get(self.engine, self.engine),
            "date": data.get("date"),
            "title": self._title(str(data.get("date"))),
            "sections": [dict(sec, figures=pulse_figures.figures_in(str(sec.get("body") or ""))) for sec in sections],
            "actions": data.get("actions") or [],
        }

    def _action(self, date: str, action_id: str) -> tuple[Path, dict[str, Any], dict[str, Any]]:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date or ""):
            raise ValueError("bad date")
        path = self.dir / f"{date}{self.suffix}.json"
        data = json.loads(path.read_text())
        action = next((a for a in data.get("actions") or [] if a.get("id") == action_id), None)
        if action is None:
            raise ValueError(f"no action {action_id} for {date}")
        return path, data, action

    def follow_up_plan(self, date: str, action_id: str) -> dict[str, Any]:
        """What a follow-up will do before it's sent: the message, where it
        goes by default, and every other place it could go instead."""
        _, _, action = self._action(date, action_id)
        ref = str(action.get("source_ref") or "")
        source = source_session(self.state.config.trajectory_index_db_path, ref)
        live = live_hop_sessions(self.state.config.trajectory_index_db_path,
                                 [(source["agent"], source["session_id"])] if source else [])
        sessions = {s["conversation"]: s for s in live}
        agent = engine_agent(self.engine)
        options: list[dict[str, Any]] = []
        seen: set[str] = set()
        for s in sorted(live, key=lambda s: (s["name"].lower(), not s["title"])):
            if s["internal_name"] in seen:
                continue
            seen.add(s["internal_name"])
            options.append({
                "id": f"live:{s['internal_name']}", "kind": "live", "label": s["name"],
                "detail": " · ".join(x for x in (s["agent"], _short_path(s["cwd"]), s["title"]) if x),
                "agent_permitted": s["agent_permitted"],
            })
        source_live = hop_target_for(ref, sessions) if ref else None
        if source and not source_live:
            options.append({
                "id": f"resume:{source['agent']}:{source['session_id']}", "kind": "resume",
                "label": f"Reopen {source['agent']} {source['session_id'][:8]}",
                "detail": " · ".join(x for x in (_short_path(source["cwd"]), _session_title(
                    self.state.config.trajectory_index_db_path, source)) if x),
            })
        cwd = (source or {}).get("cwd") or action.get("cwd") or str(Path.home() / "Code")
        options.append({"id": "new", "kind": "new", "label": f"New {agent} session",
                        "detail": _short_path(cwd), "cwd": cwd})
        route = resolve_route(action, sessions, source, self.engine, self.state.config.trajectory_index_db_path)
        return {
            "ok": True, "id": action_id, "label": action.get("label") or "Follow up",
            "prompt": str(action.get("prompt_edited") or action.get("prompt") or ""),
            "default": route["target"], "destination": route["destination"],
            "options": options, "spawned": action.get("spawned"),
            "source_ref": ref,
            # A live session gets one line pointing at the task file (Enter
            # submits, so the text itself can't be typed in multi-line).
            "live_message": pulse_message(date, str(action.get("label") or "Follow up"),
                                          PULSE_TASK_DIR / f"{date}-{self.engine}-{action_id}.md"),
        }

    def follow_up(self, date: str, action_id: str, *, prompt: str | None = None,
                  target: str | None = None) -> dict[str, Any]:
        """Launch the item's follow-up as an agent in hop (the owner watches
        and steers it there). Returns immediately; the agent works on.
        `prompt` replaces the task text; `target` picks where it goes
        ("live:<hop internal name>", "resume:<agent>:<session id>", "new");
        without them, the defaults the plan shows."""
        path, data, action = self._action(date, action_id)
        if action.get("spawned") and target is None and prompt is None:
            return {"ok": True, "already": True, **action["spawned"]}
        if prompt is not None and prompt.strip():
            action["prompt_edited"] = prompt.strip()
        if target is not None:
            # The owner's choice becomes the item's route everywhere.
            action["target"] = target
        path.write_text(json.dumps(data, indent=1, default=str))
        text = str(action.get("prompt_edited") or action.get("prompt") or "")
        task_path = PULSE_TASK_DIR / f"{date}-{self.engine}-{action_id}.md"
        PULSE_TASK_DIR.mkdir(parents=True, exist_ok=True)
        # Always the current text: the owner may have just edited it.
        task_path.write_text(f"(Follow-up launched from mybot's morning pulse, {date}.)\n\n{text}\n")
        live = hop_agent_sessions()
        db = self.state.config.trajectory_index_db_path
        own = source_session(db, str(action.get("source_ref") or ""))
        route = resolve_route(action, live, own, self.engine, db)
        if target is None:
            target = route["target"]
        elif route["target"] == target:
            action["destination"] = route["destination"]
            path.write_text(json.dumps(data, indent=1, default=str))
        kind, _, rest = target.partition(":")
        if kind not in {"live", "resume", "new"}:
            raise ValueError(f"unknown target {target!r}")
        hop_target = next((t for t in live.values() if t["internal_name"] == rest), None) if kind == "live" else None
        if kind == "live" and hop_target is None:
            raise ValueError("that hop session isn't live any more")
        if hop_target:
            message = pulse_message(date, str(action.get("label") or "Follow up"), task_path)
            sent = self._send_to_session(hop_target["internal_name"], message)
            if sent.get("ok"):
                action["spawned"] = {"terminal": hop_target["name"], "terminal_id": hop_target["internal_name"],
                                     "session": hop_target["internal_name"], "routed": "existing",
                                     "at": datetime.now(timezone.utc).isoformat()}
                path.write_text(json.dumps(data, indent=1, default=str))
                return {"ok": True, **action["spawned"]}
            # hop refuses agent input into sessions the owner hasn't opened to
            # agents. Don't fall back to a new agent: hand the owner the line.
            return {"ok": False, "needs_owner_send": True, "target": hop_target["name"],
                    "message": message,
                    "error": f"hop won't let agents type into “{hop_target['name']}”. "
                             "The message is ready to paste there."}
        agent = engine_agent(self.engine)
        name = f"pulse-{date[5:].replace('-', '')}-{self.engine}-{action_id}"
        source = source_session(db, rest) if kind == "resume" else None
        if kind == "resume" and source is None:
            raise ValueError(f"can't find the session {rest}")
        if source:
            name = resumed_session_name(source)
        spec: dict[str, Any] = {"name": name, "agent": agent, "cwd": action.get("cwd") or str(Path.home() / "Code")}
        if source is None and kind == "new":
            # A fresh agent: give it a name of its own, even after a resend.
            name = spec["name"] = f"{name}-{int(time.time()) % 100000}" if action.get("spawned") else name
        # Not open in hop: reopen the item's own conversation, so the
        # follow-up lands in the exact session it's about.
        if source:
            spec.update({"agent": "custom", "command": _resume_command(source), "cwd": source["cwd"] or spec["cwd"]})
        spawn = self._hopa(["tool", "hopx_spawn_agent", json.dumps(spec)], timeout=180)
        if not spawn.get("ok"):
            raise RuntimeError(f"hop spawn failed: {spawn}")
        terminal = str(spawn.get("terminal_id") or name)
        # Tagged, as hop asks of words no person typed: it starts with [mybot].
        first = f"[{HOP_APP}] Follow-up launched from mybot's morning pulse, {date}.\n\n" + text
        sent = self._hopa(["tool", "hopx_send_and_wait", json.dumps({
            "terminal_id": terminal, "data": first, "press_enter": True, "wait": False,
        })], timeout=60)
        if not sent.get("ok"):
            raise RuntimeError(f"hop send failed: {sent}")
        action["spawned"] = {
            "terminal": name, "terminal_id": terminal, "session": spawn.get("sessionName"),
            "routed": "resumed" if source else "new",
            "resumes": f"{source['agent']}:{source['session_id']}" if source else "",
            "at": datetime.now(timezone.utc).isoformat(),
        }
        path.write_text(json.dumps(data, indent=1, default=str))
        log.info("pulse follow-up %s/%s spawned in hop as %s", date, action_id, name)
        return {"ok": True, **action["spawned"]}

    def send_to_live_sessions(self, date: str, actions: list[dict[str, Any]]) -> dict[str, Any]:
        """Send each item whose route is a live hop session straight to it,
        one message per session. Items for a closed conversation or a new
        agent stay one tap away: opening those means starting agents."""
        live = hop_agent_sessions()
        rooms = {t["internal_name"]: t for t in live.values()}
        groups: dict[str, list[dict[str, Any]]] = {}
        for action in actions:
            kind, _, rest = str(action.get("target") or "").partition(":")
            if kind == "live" and rest in rooms and rooms[rest].get("agent_permitted") and not action.get("spawned"):
                groups.setdefault(rest, []).append(action)
        PULSE_TASK_DIR.mkdir(parents=True, exist_ok=True)
        sent: dict[str, Any] = {}
        for internal, items in groups.items():
            paths = []
            for action in items:
                task_path = PULSE_TASK_DIR / f"{date}-{self.engine}-{action['id']}.md"
                task_path.write_text(f"(Follow-up from mybot's morning pulse, {date}.)\n\n{action.get('prompt') or ''}\n")
                paths.append((str(action.get("label") or "Follow up"), task_path))
            message = pulse_message(date, paths[0][0], paths[0][1]) if len(paths) == 1 else pulse_batch_message(date, paths)
            result = self._send_to_session(internal, message)
            name = rooms[internal]["name"]
            if not result.get("ok"):
                log.warning("pulse %s: could not send to hop session %s: %s", date, name, result)
                sent[name] = {"ok": False, "items": [a["id"] for a in items]}
                continue
            at = datetime.now(timezone.utc).isoformat()
            for action in items:
                action["spawned"] = {"terminal": name, "terminal_id": internal, "session": internal,
                                     "routed": "existing", "auto": True, "at": at}
            sent[name] = {"ok": True, "items": [a["id"] for a in items]}
        if sent:
            log.info("pulse %s: sent items straight to hop sessions %s", date, sorted(sent))
        return sent

    def _send_to_session(self, internal: str, message: str) -> dict[str, Any]:
        """Message the agent in a live hop session. `hop send` types it now if
        the agent is free, else when its turn ends, and starts it with
        [mybot] so no one takes it for the owner's own words."""
        return self._hop_send(internal, message)

    @staticmethod
    def _hop_send(session: str, message: str) -> dict[str, Any]:
        import subprocess

        hop = os.environ.get("HOP_COMMAND") or "hop"
        # Not as a session (see _hopa): hop then labels it with --app.
        env = {k: v for k, v in os.environ.items() if k not in ("HOP_SESSION", "HOP_TERMINAL_ID")}
        try:
            proc = subprocess.run([hop, "send", "--app", HOP_APP, session, message], capture_output=True,
                                  text=True, timeout=60, env=env, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"ok": False, "error": str(exc)}
        said = re.sub(r"\x1b\[[0-9;]*m", "", f"{proc.stdout or ''}{proc.stderr or ''}").strip()
        if proc.returncode == 0:
            return {"ok": True, "status": said[:300]}
        return {"ok": False, "error": said[:500] or f"hop send exited {proc.returncode}"}

    @staticmethod
    def _hopa(args: list[str], *, timeout: int) -> dict[str, Any]:
        import subprocess

        hopa = os.environ.get("HOPA_COMMAND") or "hopa"
        # The server is not a hop session, even when it was started from one
        # (a deploy run inside hop): with HOP_SESSION set, hop labels each
        # message as from that session's agent and points replies there.
        env = {k: v for k, v in os.environ.items() if k not in ("HOP_SESSION", "HOP_TERMINAL_ID")}
        proc = subprocess.run(
            [hopa, *args, "--cli-timeout", str(timeout * 1000)],
            capture_output=True, text=True, timeout=timeout + 15, env=env,
        )
        try:
            return json.loads(proc.stdout or "{}")
        except json.JSONDecodeError:
            return {"ok": False, "error": (proc.stdout or proc.stderr)[:500]}

    # ----------------------------------------------------------------- outputs

    @staticmethod
    def _split_carry(text: str) -> tuple[str, Any]:
        match = None
        for match in re.finditer(r"```json\s*(.*?)```", text, re.S):
            pass
        if not match:
            return text.strip(), {}
        try:
            carry = json.loads(match.group(1))
        except json.JSONDecodeError:
            carry = {}
        body = (text[: match.start()] + text[match.end():]).strip()
        return body, carry if isinstance(carry, (dict, list)) else {}

    def _quiet_day_note(self, evidence: dict[str, Any]) -> str:
        return "**Quiet stretch** — nothing new from you since the last pulse.\n\n```json\n{}\n```"

    def _write(self, day: str, text: str, record: dict[str, Any]) -> None:
        header = f"# {self._title(day, long=True)}\n\n"
        (self.dir / f"{day}{self.suffix}.md").write_text(header + text + "\n")

    def _title(self, day: str, *, long: bool = False) -> str:
        when = datetime.fromisoformat(day).strftime("%A %b %-d" if long else "%a %b %-d")
        label = "" if self.engine == "claude" else f" ({ENGINE_LABELS.get(self.engine, self.engine)})"
        return f"Morning pulse{label} — {when}"

    def deliver(self, day: str, text: str, revision: str = "") -> dict[str, Any]:
        owner = self.state.config.imported_owner_actor_id
        title = self._title(day)
        sessions = self.state.sessions
        delivered: dict[str, Any] = {}
        try:
            follow_ups = follow_ups_text(json.loads((self.dir / f"{day}{self.suffix}.json").read_text()).get("actions") or [])
        except (OSError, ValueError):
            follow_ups = ""
        # A menu-app thread: shows up in Ask history; follow-ups continue in place.
        thread = f"{THREAD_PREFIX}{day.replace('-', '')}{self.suffix.replace('.', '-')}"
        sessions.append_message(thread, owner, "user", title, {"kind": "briefing"})
        sessions.append_message(thread, owner, "assistant", pulse_figures.as_captions(text), {"kind": "briefing"})
        delivered["thread"] = thread
        if self.discord_dm and owner.isdigit():
            # Also seed the owner's DM conversation so a reply there has the
            # briefing as context; the bridge picks the text up from the outbox.
            try:
                active, _ = sessions.resolve_active_session(f"discord-dm-user-{owner}", idle_seconds=None)
                sessions.append_message(active, owner, "assistant",
                                        f"**{title}**\n\n{pulse_figures.as_captions(text)}{follow_ups}", {"kind": "briefing"})
            except Exception as exc:  # pragma: no cover
                log.warning("could not seed DM session: %s", exc)
            with self.outbox_path.open("a") as handle:
                handle.write(json.dumps({
                    "id": f"briefing-{day}{self.suffix}{revision}",
                    "platform": "discord",
                    "target_user_id": owner,
                    "text": f"**{title}**\n\n{text}",
                    # The bridge attaches each figure where its line is.
                    "figures": {
                        fig["name"]: str(path)
                        for fig in pulse_figures.figures_in(text)
                        if (path := self.figure_path(day, fig["name"]))
                    },
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }) + "\n")
                if follow_ups:
                    handle.write(json.dumps({
                        "id": f"briefing-{day}{self.suffix}{revision}-followups",
                        "platform": "discord",
                        "target_user_id": owner,
                        "text": follow_ups.strip(),
                        "created_at": datetime.now(timezone.utc).isoformat(),
                    }) + "\n")
            delivered["discord"] = "queued"
        mail = getattr(self.state, "email_bridge", None)
        if mail and _env_bool("BRIEFING_EMAIL", False):
            images = {
                fig["name"]: path for fig in pulse_figures.figures_in(text)
                if (path := self.figure_path(day, fig["name"]))
            }
            delivered["email"] = "sent" if mail.send_to_owner(title, text + follow_ups, images) else "failed"
        return delivered

    # ------------------------------------------------------------------ outbox

    def outbox_pending(self, platform: str) -> list[dict[str, Any]]:
        acked = self._acked_ids()
        out = []
        if not self.outbox_path.exists():
            return out
        for line in self.outbox_path.read_text().splitlines():
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if item.get("platform") == platform and item.get("id") not in acked:
                out.append(item)
        return out

    def outbox_ack(self, item_id: str, channel_id: str = "") -> bool:
        """Record delivery; returns True when the owner's DM channel changed."""
        with (self.outbox_path.with_suffix(".acked")).open("a") as handle:
            handle.write(item_id + "\n")
        if not channel_id.isdigit() or discord_dm_channel(self.state) == channel_id:
            return False
        _dm_channel_path(self.state).write_text(json.dumps({"channel_id": channel_id}))
        return True

    def _acked_ids(self) -> set[str]:
        path = self.outbox_path.with_suffix(".acked")
        if not path.exists():
            return set()
        return {line.strip() for line in path.read_text().splitlines() if line.strip()}


# ------------------------------------------------------------- hop (phone)

# The hop daemon serves files under /assets/ to its logged-in clients; the
# hop iOS app already reads digest.json from there with its session cookie.
# Write pulse.json beside it (to every candidate root, as digest.mjs does:
# the daemon rebuilds the dev dist and wipes it) so the phone shows the pulse
# natively with no new endpoint and no mybot port exposed.
HOP_ASSET_ROOTS = [
    Path.home() / "Code/hop2/hay/apps/web/dist/assets",
    Path.home() / "Code/hop2/hay-web/assets",
]


def hop_asset_roots() -> list[Path]:
    """Where hop serves /assets/ from on this machine: MYBOT_HOP_ASSETS
    (colon-separated), else beside the installed `hop` (an npm install
    serves <package>/hay-web; a checkout, its web build too), plus the
    development checkout. Only folders that exist."""
    found: list[Path] = []
    override = os.environ.get("MYBOT_HOP_ASSETS", "").strip()
    if override:
        found = [Path(p).expanduser() for p in override.split(":") if p]
    else:
        exe = shutil.which("hop")
        if exe:
            pkg = Path(os.path.realpath(exe)).parent
            found += [pkg / "hay-web/assets", pkg / "hay/apps/web/dist/assets"]
        found += HOP_ASSET_ROOTS
    out: list[Path] = []
    for root in found:
        if root.is_dir() and root.resolve() not in {r.resolve() for r in out}:
            out.append(root)
    return out
PULSE_TASK_DIR = Path.home() / ".mybot" / "pulse-tasks"


def source_session(db_path: str | Path, source_ref: str) -> dict[str, Any] | None:
    """The pulse item's own conversation, resolvable from an abbreviated ref
    ("claude:2099f0a8…"): {agent, session_id, cwd, env} — enough to resume it
    exactly where it was, with the CLI home it lives under."""
    source, _, ident = (source_ref or "").partition(":")
    ident = ident.rstrip("…. ").lower()
    if source not in ("claude", "codex", "antigravity") or len(ident) < 8 or not re.fullmatch(r"[0-9a-f-]+", ident):
        return None
    try:
        with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30) as conn:
            # A range on source_ref ("<source>:<session id>"), which leads the
            # covering index; by session_id it walks the whole index, for every
            # pulse item, every five minutes.
            row = conn.execute(
                "SELECT session_id, file_path, cwd FROM trajectory_chunks "
                "WHERE source_ref >= ? AND source_ref < ? ORDER BY updated_at DESC LIMIT 1",
                (f"{source}:{ident}", f"{source}:{ident}g"),
            ).fetchone()
    except sqlite3.Error:
        return None
    if not row:
        return None
    session_id, file_path, cwd = str(row[0]), Path(str(row[1] or "")), str(row[2] or "")
    if source == "antigravity" and not file_path.is_file():
        return None  # an editor-only conversation: agy has no step log to resume
    # The conversation's own cwd, from its transcript (Claude resumes a
    # session only from the folder it was recorded in).
    try:
        with file_path.open() as handle:
            for _, line in zip(range(60), handle):
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                payload = rec.get("payload") if isinstance(rec, dict) else None
                found = (rec.get("cwd") if isinstance(rec, dict) else "") or \
                    (payload.get("cwd") if isinstance(payload, dict) else "")
                if found:
                    cwd = str(found)
                    break
    except OSError:
        pass
    # Which CLI home it lives under (~/.claude_fable, a second CODEX_HOME …).
    env = {}
    parts = file_path.parts
    if source == "claude" and "projects" in parts:
        home = Path(*parts[: parts.index("projects")])
        if home != Path.home() / ".claude":
            env["CLAUDE_CONFIG_DIR"] = str(home)
    if source == "codex":
        for marker in ("sessions", "archived_sessions"):
            if marker in parts:
                home = Path(*parts[: parts.index(marker)])
                if home != Path.home() / ".codex":
                    env["CODEX_HOME"] = str(home)
                break
    return {"agent": source, "session_id": session_id, "cwd": cwd if Path(cwd).is_dir() else "", "env": env}


def resumed_session_name(session: dict[str, Any]) -> str:
    return f"resume-{session['agent']}-{session['session_id'][:8]}"


def _resume_command(session: dict[str, Any], prompt: str = "") -> str:
    """Reopen that exact conversation (with `prompt` as the next turn)."""
    env = "".join(f"{k}={shlex.quote(v)} " for k, v in sorted(session["env"].items()))
    sid = shlex.quote(session["session_id"])
    if session["agent"] == "codex":
        cmd = f"{env}command codex --dangerously-bypass-approvals-and-sandbox resume {sid}"
    elif session["agent"] == "antigravity":
        cmd = f"{env}command agy --conversation {sid} --dangerously-skip-permissions"
    else:
        cmd = f"{env}command claude --resume {sid} --permission-mode bypassPermissions"
    return f"{cmd} {prompt}" if prompt else cmd


def _launch_command(engine: str, task_path: Path) -> str:
    # The phone creates a hop session in the item's folder and types this
    # one line. The task itself lives in a file, so nothing long or quoted
    # crosses the terminal. `command` bypasses shell wrappers/functions.
    if engine == "antigravity":
        return f"command agy --dangerously-skip-permissions -i=\"$(cat '{task_path}')\""
    if engine == "gpt":
        return f"command codex --dangerously-bypass-approvals-and-sandbox \"$(cat '{task_path}')\""
    return f"command claude --permission-mode bypassPermissions \"$(cat '{task_path}')\""


def _dm_channel_path(state: Any) -> Path:
    return Path(state.config.state_dir) / "discord_dm.json"


def discord_dm_channel(state: Any) -> str:
    try:
        return str(json.loads(_dm_channel_path(state).read_text()).get("channel_id") or "")
    except (OSError, ValueError, AttributeError):
        return ""


HOP_HISTORY_DAYS = 14


HOP_FIGURE_DIR = "pulse-figures"


def _hop_sections(engine: str, latest: dict[str, Any], figure_path: Any = None,
                  copies: dict[str, Path] | None = None) -> list[dict[str, Any]]:
    """The pulse's sections for hop. The body keeps each figure as its
    italic caption (what text-only surfaces show); a figure hop can serve
    also gets `src`, under /assets/pulse-figures/, and the file to copy
    there is noted in `copies` (published path -> PNG)."""
    out = []
    for sec in latest.get("sections") or []:
        body = str(sec.get("body") or "")
        figures = []
        for fig in pulse_figures.figures_in(body):
            entry = {"caption": fig["caption"], "name": fig["name"]}
            path = figure_path(str(latest.get("date") or ""), fig["name"]) if figure_path else None
            if path is not None and copies is not None:
                rel = f"{HOP_FIGURE_DIR}/{latest.get('date')}-{engine}/{fig['name']}"
                copies[rel] = Path(path)
                entry["src"] = f"/assets/{rel}"
            figures.append(entry)
        out.append(dict(sec, body=pulse_figures.as_captions(body), figures=figures))
    return out


def _publish_figures(root: Path, copies: dict[str, Path]) -> None:
    """Copy the figures the feed names under `root`, and drop the ones it
    no longer names (days that aged out of the feed)."""
    base = root / HOP_FIGURE_DIR
    for rel, src in copies.items():
        dest = root / rel
        try:
            if dest.exists() and dest.stat().st_size == src.stat().st_size:
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name("." + dest.name + ".tmp")
            shutil.copyfile(src, tmp)
            os.chmod(tmp, 0o600)
            os.replace(tmp, dest)
        except OSError as exc:
            log.warning("pulse figure %s not published: %s", rel, exc)
    if not base.is_dir():
        return
    keep = {root / rel for rel in copies}
    for path in base.glob("*/*"):
        if path.is_file() and path not in keep:
            path.unlink(missing_ok=True)
    for folder in base.iterdir():
        if folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()


def _hop_pulse(engine: str, latest: dict[str, Any], sessions: dict[str, dict[str, Any]],
              db_path: str | Path | None = None, figure_path: Any = None,
              copies: dict[str, Path] | None = None) -> dict[str, Any]:
    """One engine's pulse as the phone reads it, with launchable follow-ups."""
    actions = []
    for action in latest.get("actions") or []:
        stem = f"{latest['date']}-{engine}-{action['id']}"
        task_path = PULSE_TASK_DIR / f"{stem}.md"
        text =str(action.get("prompt_edited") or action.get("prompt") or "")
        task_path.write_text(f"(Follow-up launched from mybot's morning pulse, {latest['date']}.)\n\n{text}\n")
        source = source_session(db_path, str(action.get("source_ref") or "")) if db_path else None
        route = resolve_route(action, sessions, source, engine, db_path)
        entry = {
            "id": action["id"],
            "label": action.get("label") or "Follow up",
            "cwd": action.get("cwd") or str(Path.home() / "Code"),
            "session_name": f"pulse-{latest['date'][5:].replace('-', '')}-{engine}-{action['id']}",
            "command": _launch_command(engine, task_path),
            # What is sent and where — the same as the app and Discord show.
            "prompt": text,
            "target": route["target"],
            "destination": route["destination"],
            "sent_to": (action.get("spawned") or {}).get("terminal") or "",
        }
        kind, _, rest = route["target"].partition(":")
        resume = source if kind == "resume" and source and rest.endswith(source["session_id"]) else (
            source_session(db_path, rest) if kind == "resume" and db_path else None)
        if resume or (kind == "live" and source):
            # Not open in hop (or it closes before the tap): reopen the
            # conversation in one hop session per conversation.
            resume = resume or source
            entry["command"] = _resume_command(resume, f"\"$(cat '{task_path}')\"")
            entry["cwd"] = resume["cwd"] or entry["cwd"]
            entry["resumes"] = f"{resume['agent']}:{resume['session_id']}"
            entry["session_name"] = resumed_session_name(resume)
        target = next((t for t in sessions.values() if t["internal_name"] == rest), None) if kind == "live" else None
        if target:
            entry["target_internal_name"] = target["internal_name"]
            entry["target_name"] = target["name"]
            entry["message"] = pulse_message(latest["date"], entry["label"], task_path)
        actions.append(entry)
    return {
        "engine": engine,
        "label": latest.get("label") or engine,
        "date": latest.get("date"),
        "title": latest.get("title"),
        # Text-only readers see a figure as its caption; hop's web app
        # draws the image from `figures[].src`.
        "sections": _hop_sections(engine, latest, figure_path, copies),
        "actions": actions,
    }


def publish_for_hop(runners: dict[str, "BriefingRunner"]) -> dict[str, Any]:
    roots = hop_asset_roots()
    if not roots:
        return {"ok": False, "error": "no hop asset directory found"}
    PULSE_TASK_DIR.mkdir(parents=True, exist_ok=True)
    sessions = hop_agent_sessions()
    # Two weeks of pulses so the phone can page back through earlier days;
    # "pulses" stays the newest day (what older builds read).
    dates = sorted({d for runner in runners.values() for d in runner.dates()}, reverse=True)[:HOP_HISTORY_DAYS]
    days = []
    copies: dict[str, Path] = {}
    for date in dates:
        day_pulses = []
        for engine, runner in runners.items():
            try:
                pulse = runner.latest(date)
            except (OSError, ValueError):
                pulse = None
            if pulse:
                db_path = getattr(getattr(runner.state, "config", None), "trajectory_index_db_path", None)
                day_pulses.append(_hop_pulse(engine, pulse, sessions, db_path,
                                             getattr(runner, "figure_path", None), copies))
        if day_pulses:
            days.append({"date": date, "pulses": day_pulses})
    pulses = days[0]["pulses"] if days else []
    feed: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "pulses": pulses,
        "history": days[1:],
    }
    # "Discuss" on the phone opens the owner's DM with mybot, where each
    # pulse is already part of the conversation.
    channel = next((discord_dm_channel(r.state) for r in runners.values()), "")
    if channel:
        feed["discuss_url"] = f"https://discord.com/channels/@me/{channel}"
    payload = json.dumps(feed, ensure_ascii=False)
    written = []
    for root in roots:
        _publish_figures(root, copies)
        target = root / "pulse.json"
        tmp = root / ".pulse.json.tmp"
        tmp.write_text(payload)
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
        written.append(str(target))
    return {"ok": True, "pulses": len(pulses), "written": written}


def hop_agent_sessions() -> dict[str, dict[str, Any]]:
    """Map agent conversation ids (Claude session uuid / Codex thread id /
    Antigravity conversation id) to the live hop session hosting them. Claude
    and Antigravity: hop's own claude-sessions records (.json, .agy). Codex:
    the codex process's HOP_SESSION environment plus the thread id it was
    resumed with (or the rollout file it has open)."""
    import subprocess

    try:
        proc = subprocess.run(["hopa", "sessions", "--json"], capture_output=True, text=True, timeout=30)
        listing = json.loads(proc.stdout or "[]")
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return {}
    items = listing if isinstance(listing, list) else (listing.get("sessions") or [])
    live = {
        str(s.get("internalName")): s for s in items
        if s.get("live") and s.get("agent") in ("claude", "codex", "antigravity")
    }
    out: dict[str, dict[str, Any]] = {}

    def add(conversation: str, internal: str) -> None:
        s = live.get(internal)
        if s and conversation:
            out[conversation] = {
                "internal_name": internal,
                "name": str(s.get("name") or internal),
                "agent": s.get("agent"),
                "agent_permitted": bool(s.get("agentPermitted")),
            }

    records = Path.home() / ".hop2" / "claude-sessions"
    # A room can hold both records: only the one for the agent now running
    # there names the conversation that is live.
    for suffix, agent in (("json", "claude"), ("agy", "antigravity")):
        for path in records.glob(f"*.{suffix}"):
            if (live.get(path.stem) or {}).get("agent") != agent:
                continue
            try:
                add(str(json.loads(path.read_text()).get("sessionId") or ""), path.stem)
            except (OSError, json.JSONDecodeError):
                continue
    try:
        ps = subprocess.run(["ps", "eww", "-axo", "pid=,command="], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        ps = None
    uuid_re = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
    for line in (ps.stdout.splitlines() if ps else []):
        # A claude that hop forked runs `--resume <source> --fork-session`
        # (and "codex" turns up in any environment): it is a NEW conversation,
        # not the source's. Read as codex's `resume <id>`, it took over the
        # source's conversation, and every pulse item about the source went
        # to the fork instead.
        if "codex" not in line or "HOP_SESSION=" not in line or "--fork-session" in line:
            continue
        hop = re.search(r"\bHOP_SESSION=(\S+)", line)
        resumed = re.search(r"(?<![\w-])resume\s+'?(" + uuid_re.pattern + r")", line)
        if hop and resumed:
            add(resumed.group(1), hop.group(1))
    return out


def live_hop_sessions(db_path: str | Path | None,
                      also: list[tuple[str, str]] = ()) -> list[dict[str, Any]]:
    """Live hop agent sessions with what each conversation is about:
    [{conversation, internal_name, name, agent, agent_permitted, title, cwd}].
    `also` names other conversations whose titles to look up in the same pass."""
    sessions = hop_agent_sessions()
    known = session_titles(db_path, [(str(t.get("agent") or ""), c) for c, t in sessions.items()] + list(also))
    return [{"conversation": conversation, **target,
             **dict(zip(("title", "cwd"), known.get((str(target.get("agent") or ""), conversation), ("", ""))))}
            for conversation, target in sessions.items()]


_TITLE_TTL = 600.0
_title_cache: dict[tuple[str, str], tuple[float, tuple[str, str]]] = {}
_title_lock = threading.Lock()


def session_titles(db_path: str | Path | None,
                   keys: list[tuple[str, str]]) -> dict[tuple[str, str], tuple[str, str]]:
    """{(agent, session id): (title, cwd)} from each conversation's newest
    chunk. The index has no session_id index, so this is one pass over the
    covering catalog index for all of them (not one scan each), and answers
    are kept for a few minutes: titles change slowly."""
    now = time.monotonic()
    out: dict[tuple[str, str], tuple[str, str]] = {}
    with _title_lock:
        for key in keys:
            hit = _title_cache.get(key)
            if hit and now - hit[0] < _TITLE_TTL:
                out[key] = hit[1]
    missing = sorted({k for k in keys if k not in out and k[1]})
    if not missing or not db_path:
        return out
    ids = sorted({sid for _, sid in missing})
    found: dict[tuple[str, str], tuple[str, str]] = {}
    try:
        with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10) as conn:
            rows = conn.execute(
                "SELECT source_name, session_id, MAX(updated_at), rowid FROM trajectory_chunks "
                "INDEXED BY idx_trajectory_chunks_catalog "
                f"WHERE session_id IN ({','.join('?' * len(ids))}) GROUP BY source_name, session_id",
                ids,
            ).fetchall()
            for source, sid, _, rowid in rows:
                row = conn.execute("SELECT title, cwd FROM trajectory_chunks WHERE rowid = ?", (rowid,)).fetchone()
                if row:
                    found[(str(source), str(sid))] = (str(row[0] or "")[:90], str(row[1] or ""))
    except sqlite3.Error:
        return out
    with _title_lock:
        for key in missing:
            _title_cache[key] = (now, found.get(key, ("", "")))
    out.update({k: found.get(k, ("", "")) for k in missing})
    return out


def _session_title(db_path: str | Path, source: dict[str, Any]) -> str:
    key = (str(source["agent"]), str(source["session_id"]))
    return session_titles(db_path, [key]).get(key, ("", ""))[0]


def _short_path(path: str) -> str:
    home = str(Path.home())
    return ("~" + path[len(home):]) if path and path.startswith(home) else (path or "")


def strip_preamble(text: str) -> str:
    """Drop an agent's opening narration ("I have everything verified.
    Writing the corrected pulse.") before the pulse itself."""
    parts = (text or "").lstrip().split("\n\n", 1)
    if len(parts) == 2 and len(parts[0]) < 200 and re.match(
            r"(?i)(i have|i've|i'll|i will|let me|now|writing|here is|here's|all (claims|pointers))", parts[0]):
        return parts[1]
    return text


def looks_like_pulse(text: str, draft: str) -> bool:
    """A checked pulse keeps the draft's shape: its sections, and most of its
    length (the verifier fixes or drops claims, it doesn't rewrite the whole)."""
    body = re.split(r"\n```json", text or "", maxsplit=1)[0]
    sections = len(re.findall(r"(?m)^## ", body))
    wanted = len(re.findall(r"(?m)^## ", re.split(r"\n```json", draft or "", maxsplit=1)[0]))
    return bool(body.strip()) and sections >= max(1, wanted - 1) and len(body) >= 0.4 * len(draft or "")


def resolve_route(action: dict[str, Any], sessions: dict[str, dict[str, Any]],
                  source: dict[str, Any] | None, engine: str,
                  db_path: str | Path | None = None) -> dict[str, str]:
    """Where an item's follow-up goes: {target, destination}. The pulse's
    stored target (decided when it was written, or the owner's later choice)
    while it still exists; otherwise the item's own conversation live in hop,
    the session the actions agent picked, the conversation reopened, or a
    new agent — in that order."""
    target = str(action.get("target") or "")
    kind, _, rest = target.partition(":")
    live = {t["internal_name"]: t for t in sessions.values()}
    resumed = None
    if kind == "live" and rest in live:
        pass
    elif kind == "resume" and rest:
        resumed = source if source and rest.endswith(source["session_id"]) else (
            source_session(db_path, rest) if db_path else None)
        if resumed is None:
            target = ""
    elif kind != "new":
        target = ""
    if not target:
        ref = str(action.get("source_ref") or "")
        found = hop_target_for(ref, sessions) or hop_target_named(str(action.get("hop_session") or ""), sessions)
        if found:
            target = f"live:{found['internal_name']}"
        elif source:
            target, resumed = f"resume:{source['agent']}:{source['session_id']}", source
        else:
            target = "new"
    kind, _, rest = target.partition(":")
    agent = engine_agent(engine)
    if kind == "live":
        destination = f"hop session “{live[rest]['name']}” (open now)"
    elif kind == "resume" and resumed:
        where = _short_path(resumed["cwd"])
        destination = f"{resumed['agent']} conversation {resumed['session_id'][:8]}, reopened in hop" + (
            f" ({where})" if where else "")
    else:
        destination = f"a new {agent} session in hop ({_short_path(str(action.get('cwd') or '~/Code'))})"
    return {"target": target, "destination": destination}


def follow_ups_text(actions: list[dict[str, Any]]) -> str:
    """The follow-ups as text for surfaces that can't launch them (Discord,
    email, the chat thread): where each goes and exactly what it says."""
    if not actions:
        return ""
    blocks = []
    waiting = False
    for action in actions:
        text = str(action.get("prompt_edited") or action.get("prompt") or "").strip()
        quoted = "\n".join(f"> {line}" if line.strip() else ">" for line in text.splitlines())
        spawned = action.get("spawned") or {}
        where = (f"sent to hop session “{spawned.get('terminal')}”" if spawned.get("auto")
                 else action.get("destination") or "hop")
        waiting = waiting or not spawned
        blocks.append(f"**{action.get('label') or 'Follow up'}** ({action.get('id')}) → {where}\n{quoted}")
    note = (" — the rest send from the Pulse tab in the Mac app or in hop on the phone" if waiting
            and any((a.get("spawned") or {}).get("auto") for a in actions)
            else " — send from the Pulse tab in the Mac app or in hop on the phone" if waiting else "")
    return f"\n\n**Follow-ups**{note}\n\n" + "\n\n".join(blocks)


def hop_target_for(source_ref: str, sessions: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    """The live hop session for a pulse item's source session. Refs from the
    actions agent are sometimes abbreviated ("claude:2099f0a8…"), so match on
    the conversation id's prefix."""
    ident = (source_ref.split(":", 1)[1] if ":" in source_ref else source_ref).rstrip("…. ").lower()
    if len(ident) < 8:
        return None
    for conversation, target in sessions.items():
        if conversation.lower().startswith(ident):
            return target
    return None


def pulse_message(date: str, label: str, task_path: Path) -> str:
    # One line: input is submitted with Enter, so a newline would split it.
    return (
        f"From mybot's morning pulse ({date}): {label}. The details and the ask are in "
        f"{task_path} - please read it and pick this up here; check with me before anything "
        "irreversible or outward-facing."
    )


def pulse_batch_message(date: str, items: list[tuple[str, Path]]) -> str:
    """Several items for one session, still one line."""
    listing = "; ".join(f"{i}) {label} - {path}" for i, (label, path) in enumerate(items, 1))
    return (
        f"From mybot's morning pulse ({date}), {len(items)} items for this session: {listing}. "
        "Please read each file and pick them up here; check with me before anything "
        "irreversible or outward-facing."
    )


def hop_target_named(name: str, sessions: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    name = name.strip()
    if not name:
        return None
    for target in sessions.values():
        if target["name"] == name or target["internal_name"] == name:
            return target
    return None
