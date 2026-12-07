"""Which Claude login mybot's agents run as — and moving to another one, as
hop does, when that login expires or runs out of usage.

Claude Code keeps one login per config root (CLAUDE_CONFIG_DIR): ~/.claude,
~/.claude_fable, ~/.claude2 … each its own account and quota. The server used
to run on whatever root the terminal that started it had — and when that
login expired (Dec 6 2026), every teammate's answer failed while other logins
on the same Mac had room to spare.

Now a Claude run that fails because its login expired or hit a usage limit
sets that account aside and runs again on another: signed in, not left out
of hop's own rotation (~/.hop2/accounts.json `excluded`), not the same login
in another folder, with the most room left for the model. Room is read the
way hop reads it — a `get_usage` request on the CLI's control channel, which
sends no prompt and spends nothing. The account that worked stays in use.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator

log = logging.getLogger("mybot.server")

ACCOUNT_DIR_RE = re.compile(r"^\.claude[_-]?[A-Za-z0-9][A-Za-z0-9_-]*$")
ACCOUNT_MARKERS = (".claude.json", "projects")
READING_MAX_AGE = 5 * 60          # re-read an account's login and usage after this
AUTH_BENCH_SECONDS = 30 * 60      # a login that failed is tried again after this
USAGE_BENCH_SECONDS = 60 * 60     # …a usage limit with no known reset, after this
MIN_HEADROOM = 10                 # an account this close to its limit is no target (hop's rule)


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(text or "").lower())


def _epoch(value: Any) -> float | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return float(value) / (1000 if value > 1e11 else 1)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


@dataclass
class Reading:
    """One look at an account: who it is signed in as and how much is left."""
    at: float
    logged_in: bool = False
    email: str = ""
    expires_at: float | None = None
    meters: list[dict[str, Any]] = field(default_factory=list)  # {percent, resets_at, model}
    usage_known: bool = False

    def signed_in(self, now: float) -> bool:
        return self.logged_in and not (self.expires_at and self.expires_at <= now)

    def room(self, model: str, now: float) -> tuple[float | None, float | None]:
        """(headroom in points, when the blocking window resets) for `model`:
        account-wide meters, and scoped ones that name the model ("Fable
        week"). None headroom when usage is unknown."""
        if not self.usage_known:
            return None, None
        m = _norm(model)
        worst, until = 0.0, None
        for meter in self.meters:
            scope = _norm(meter.get("model") or "")
            if scope and m and scope not in m and m not in scope:
                continue
            resets = meter.get("resets_at")
            used = float(meter.get("percent") or 0) if (resets is None or resets > now) else 0.0
            if used >= worst:
                worst, until = used, resets
        return max(0.0, 100.0 - worst), (until if worst >= 100 else None)


class ClaudeAccounts:
    def __init__(
        self,
        command: str,
        *,
        home: Path | None = None,
        preferred: str | None = None,
        hop_accounts_file: Path | None = None,
        enabled: bool = True,
        clock: Callable[[], float] = time.time,
        reader: Callable[[Path], Reading] | None = None,
    ) -> None:
        self.command = command
        self.home = home or Path.home()
        self.default_dir = self.home / ".claude"
        self.hop_accounts_file = hop_accounts_file or (self.home / ".hop2" / "accounts.json")
        self.enabled = enabled
        self.clock = clock
        self._reader = reader or self._read
        start = Path(preferred).expanduser() if preferred else self.default_dir
        self.current: Path = start
        self._bench: dict[tuple[str, str], tuple[float, str]] = {}  # (dir, model|"*") -> (until, why)
        self._readings: dict[str, Reading] = {}
        self._lock = threading.Lock()

    # -- which accounts exist -------------------------------------------------
    def label(self, account: Path) -> str:
        return str(account).replace(str(self.home), "~", 1)

    def excluded(self) -> set[str]:
        """Accounts the owner left out of hop's rotation stay out of mybot's."""
        try:
            data = json.loads(self.hop_accounts_file.read_text())
        except (OSError, ValueError):
            return set()
        return {str(Path(d).expanduser()) for d in (data.get("excluded") or []) if isinstance(d, str)}

    def discover(self) -> list[Path]:
        out: list[Path] = []
        if self.default_dir.is_dir():
            out.append(self.default_dir)
        try:
            entries = sorted(os.listdir(self.home))
        except OSError:
            entries = []
        for name in entries:
            path = self.home / name
            if path == self.default_dir or not ACCOUNT_DIR_RE.match(name) or not path.is_dir():
                continue
            if any((path / marker).exists() for marker in ACCOUNT_MARKERS):
                out.append(path)
        if self.current not in out and self.current.is_dir():
            out.append(self.current)
        skip = self.excluded()
        return [p for p in out if str(p) not in skip or p == self.current]

    def env_for(self, account: Path) -> dict[str, str | None]:
        """The environment change that runs the CLI as `account` (None = unset)."""
        return {"CLAUDE_CONFIG_DIR": None if account == self.default_dir else str(account)}

    # -- reading an account -----------------------------------------------------
    def _cli_env(self, account: Path) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items()
               if not (k.startswith("CLAUDE_CODE_OAUTH_TOKEN") or k in {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"})}
        env.pop("CLAUDE_CONFIG_DIR", None)
        if account != self.default_dir:
            env["CLAUDE_CONFIG_DIR"] = str(account)
        return env

    def _read(self, account: Path) -> Reading:
        now = self.clock()
        reading = Reading(at=now)
        env = self._cli_env(account)
        try:
            proc = subprocess.run([self.command, "auth", "status"], capture_output=True, text=True,
                                  env=env, timeout=15)
            out = proc.stdout
            status = json.loads(out[out.index("{"): out.rindex("}") + 1])
            reading.logged_in = status.get("loggedIn") is True
            reading.email = str(status.get("email") or "")
            reading.expires_at = _epoch(status.get("loginExpiresAt"))
        except (OSError, ValueError, subprocess.SubprocessError):
            return reading
        if not reading.signed_in(now):
            return reading
        # Usage, as hop reads it: one control request, no prompt sent.
        args = [self.command, "-p", "--input-format", "stream-json", "--output-format", "stream-json",
                "--verbose", "--no-session-persistence", "--strict-mcp-config",
                "--mcp-config", '{"mcpServers":{}}', "--settings", '{"disableAllHooks":true}']
        proc2 = None
        try:
            proc2 = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, text=True, env=env)
            assert proc2.stdin and proc2.stdout
            proc2.stdin.write(json.dumps({"type": "control_request", "request_id": "mybot-usage",
                                          "request": {"subtype": "get_usage", "skip_behaviors": True}}) + "\n")
            proc2.stdin.flush()
            timer = threading.Timer(20, proc2.kill)
            timer.start()
            try:
                for line in proc2.stdout:
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        continue
                    response = msg.get("response") or {}
                    if msg.get("type") != "control_response" or response.get("request_id") != "mybot-usage":
                        continue
                    if response.get("subtype") == "success":
                        self._parse_usage(reading, response.get("response") or {})
                    break
            finally:
                timer.cancel()
        except (OSError, ValueError, AssertionError):
            pass
        finally:
            if proc2 and proc2.poll() is None:
                proc2.kill()
        return reading

    @staticmethod
    def _parse_usage(reading: Reading, resp: dict[str, Any]) -> None:
        limits = resp.get("rate_limits") if isinstance(resp.get("rate_limits"), dict) else None
        if not (resp.get("rate_limits_available") is True and limits):
            return
        reading.usage_known = True
        for row in limits.get("limits") or []:
            if not isinstance(row, dict):
                continue
            scope = row.get("scope") or {}
            model = ((scope.get("model") or {}).get("display_name") if isinstance(scope, dict) else None) or ""
            reading.meters.append({"percent": row.get("percent") or 0, "resets_at": _epoch(row.get("resets_at")),
                                   "model": model if row.get("kind") != "weekly_all" else ""})
        extra = limits.get("extra_usage") or {}
        if extra.get("spend_limit_reached") is True:
            reading.meters.append({"percent": 100, "resets_at": None, "model": ""})

    def reading(self, account: Path, *, fresh: bool = False) -> Reading:
        key = str(account)
        with self._lock:
            hit = self._readings.get(key)
        if hit and not fresh and self.clock() - hit.at < READING_MAX_AGE:
            return hit
        value = self._reader(account)
        with self._lock:
            self._readings[key] = value
        return value

    # -- choosing ---------------------------------------------------------------
    def _benched(self, account: Path, model: str, now: float) -> bool:
        with self._lock:
            for key in ((str(account), "*"), (str(account), _norm(model))):
                until = self._bench.get(key, (0.0, ""))[0]
                if until > now:
                    return True
        return False

    def candidates(self, model: str) -> Iterator[Path]:
        """Accounts to run `model` on, best first: the one in use (unless it
        just failed), then — read only when needed — the others with room."""
        now = self.clock()
        if not self.enabled:
            yield self.current
            return
        tried: set[str] = set()
        if not self._benched(self.current, model, now):
            tried.add(str(self.current))
            yield self.current
        others = [a for a in self.discover() if str(a) not in tried and not self._benched(a, model, now)]
        if not others:
            return
        with ThreadPoolExecutor(max_workers=min(6, len(others))) as pool:
            readings = dict(zip(others, pool.map(self.reading, others)))
        failed_emails = {self.reading(self.current).email} if self._benched(self.current, model, now) else set()
        ranked: list[tuple[int, float, Path]] = []
        for account, r in readings.items():
            if not r.signed_in(now) or (r.email and r.email in failed_emails):
                continue
            headroom, _ = r.room(model, now)
            if headroom is not None and headroom < MIN_HEADROOM:
                continue
            # Known room first, most room first; unknown after.
            ranked.append((0 if headroom is not None else 1, -(headroom or 0.0), account))
        seen_emails: set[str] = set()
        for _, _, account in sorted(ranked, key=lambda t: (t[0], t[1], str(t[2]))):
            email = readings[account].email
            if email and email in seen_emails:
                continue
            if self._benched(account, model, self.clock()):
                continue
            seen_emails.add(email)
            yield account

    def report_failure(self, account: Path, kind: str, model: str, detail: str = "") -> None:
        now = self.clock()
        if kind == "auth":
            key, until, why = (str(account), "*"), now + AUTH_BENCH_SECONDS, "signed out"
        else:
            reading = self.reading(account, fresh=True)
            _, resets = reading.room(model, now)
            key = (str(account), _norm(model))
            until, why = (resets if resets and resets > now else now + USAGE_BENCH_SECONDS), "usage limit"
        with self._lock:
            self._bench[key] = (until, why)
            self._readings.pop(str(account), None)
        log.warning("claude account %s set aside (%s) until %s", self.label(account), why,
                    time.strftime("%H:%M", time.localtime(until)))

    def report_success(self, account: Path) -> None:
        with self._lock:
            moved = account != self.current
            self.current = account
            for key in [k for k in self._bench if k[0] == str(account)]:
                self._bench.pop(key, None)
        if moved:
            log.warning("claude account: now running on %s", self.label(account))

    def status(self) -> dict[str, Any]:
        now = self.clock()
        with self._lock:
            benched = {f"{self.label(Path(d))}{'' if m == '*' else ' (' + m + ')'}": why
                       for (d, m), (until, why) in self._bench.items() if until > now}
        return {"current": self.label(self.current), "rotation": self.enabled, "set_aside": benched}


class NoClaudeAccount(RuntimeError):
    """Every account was tried; the message names each and why it failed."""
