#!/usr/bin/env python3
"""Local mybot tool for agentic memory and trajectory lookup."""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import struct
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any


def post_via_proxy(proxy_url: str, request: urllib.request.Request) -> str:
    """POST through an HTTP proxy unconditionally (absolute-URI request line +
    Proxy-Authorization), sidestepping urllib's NO_PROXY bypass logic."""
    import base64
    import http.client
    import urllib.parse

    parsed = urllib.parse.urlparse(proxy_url)
    if not parsed.hostname or not parsed.port:
        raise SystemExit(f"Unusable proxy URL in HTTP_PROXY: {proxy_url!r}")
    headers = {"Content-Type": "application/json"}
    if request.get_header("Authorization"):
        headers["Authorization"] = request.get_header("Authorization")
    if parsed.username:
        credentials = f"{parsed.username}:{parsed.password or ''}"
        headers["Proxy-Authorization"] = "Basic " + base64.b64encode(credentials.encode()).decode()
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=180)
    try:
        conn.request("POST", request.full_url, body=request.data, headers=headers)
        response = conn.getresponse()
        raw = response.read().decode("utf-8")
        if response.status >= 400:
            raise SystemExit(f"HTTP {response.status}: {raw}")
        return raw
    except OSError as exc:
        raise SystemExit(f"Connection failed (direct and via sandbox proxy): {exc}") from exc
    finally:
        conn.close()


def api_credential() -> str:
    """The answer agent's per-request grant (scoped to its asker), else the
    owner's local API key — readable by the owner's own tools, never from
    inside the answer agent's sandbox."""
    token = os.environ.get("MYBOT_TOOL_TOKEN", "").strip()
    if token:
        return token
    path = os.path.expanduser(os.environ.get("MYBOT_API_KEY_PATH", "~/.mybot/api-key"))
    try:
        with open(path) as handle:
            return handle.read().strip()
    except OSError:
        return ""


def post_json(base_url: str, path: str, payload: dict[str, Any]) -> dict[str, Any]:
    request = urllib.request.Request(
        url=f"{base_url.rstrip('/')}{path}",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
    )
    request.add_header("Content-Type", "application/json")
    credential = api_credential()
    if credential:
        request.add_header("Authorization", f"Bearer {credential}")
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            raw = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise SystemExit(f"HTTP {exc.code}: {body}") from exc
    except urllib.error.URLError as exc:
        # Sandboxed shells (Claude Code's seatbelt) block direct sockets —
        # even loopback — and set NO_PROXY for localhost, so every stdlib
        # opener (ProxyHandler included: it honors proxy_bypass) skips the one
        # route that works: the sandbox proxy. On a permission-denied connect,
        # retry by speaking to the proxy directly via http.client.
        proxy = os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy") or ""
        reason = getattr(exc, "reason", None)
        denied = (isinstance(reason, OSError) and reason.errno == 1) or "not permitted" in str(exc).lower()
        if not (proxy and denied):
            refused = isinstance(reason, ConnectionRefusedError) or "refused" in str(exc).lower()
            if refused:
                raise SystemExit(
                    f"chat server is not running at {base_url} — start it with ./run_chatbot.sh "
                    "in your mybot checkout (or open the mybot menu app)"
                ) from exc
            raise SystemExit(f"Connection failed: {exc}") from exc
        raw = post_via_proxy(proxy, request)
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"Invalid JSON response: {raw[:500]}") from exc
    if not isinstance(parsed, dict):
        raise SystemExit("Expected a JSON object response")
    return parsed


def hop_antigravity_conversation() -> str:
    """Antigravity names no conversation in its environment, but hop records
    the one each of its rooms is running."""
    room = os.environ.get("HOP_SESSION", "")
    if not room or "/" in room:
        return ""
    home = os.environ.get("HOP_HOME") or os.path.expanduser("~/.hop2")
    try:
        with open(os.path.join(home, "claude-sessions", f"{room}.agy"), encoding="utf-8") as handle:
            return str(json.load(handle).get("sessionId") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def calling_agent() -> str:
    """The agent whose process this runs under: claude, codex, antigravity,
    or "". Its environment can't tell: a room started from another agent's
    shell inherits that agent's variables, stale conversation id included."""
    names = {"claude": "claude", "codex": "codex", "agy": "antigravity"}
    pid = os.getppid()
    for _ in range(40):
        if pid <= 1:
            break
        pid, name = parent_and_name(pid)
        if name in names:
            return names[name]
    return ""


def parent_and_name(pid: int) -> tuple[int, str]:
    """(parent pid, program name), asked of the system directly: `ps` takes
    many seconds on an overloaded machine. (0, "") when it can't be read."""
    try:
        if sys.platform == "darwin":
            info = ctypes.create_string_buffer(136)  # struct proc_bsdinfo
            libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
            if libproc.proc_pidinfo(pid, 3, ctypes.c_uint64(0), info, 136) != 136:
                return 0, ""
            name = info.raw[48:64].split(b"\0")[0].decode("utf-8", "replace")
            return struct.unpack_from("I", info.raw, 16)[0], name
        with open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
            head, _, tail = handle.read().rpartition(")")
        return int(tail.split()[1]), head.partition("(")[2]
    except (OSError, ValueError, AttributeError, IndexError):
        return 0, ""


def reporter_identity() -> dict[str, str]:
    """Who is reporting, so the maintainer can read the conversation."""
    room_conversation = hop_antigravity_conversation()
    if room_conversation and calling_agent() == "antigravity":
        agent, conversation = "antigravity", f"antigravity:{room_conversation}"
    elif os.environ.get("CLAUDE_CODE_SESSION_ID"):
        agent, conversation = "claude", f"claude:{os.environ['CLAUDE_CODE_SESSION_ID']}"
    elif os.environ.get("CODEX_THREAD_ID"):
        agent, conversation = "codex", f"codex:{os.environ['CODEX_THREAD_ID']}"
    elif os.environ.get("CLAUDECODE"):
        agent, conversation = "claude", ""
    elif any(name.startswith("CODEX_") for name in os.environ):
        agent, conversation = "codex", ""
    else:
        agent, conversation = "", ""
    return {"agent": agent, "conversation": conversation,
            "hop_session": os.environ.get("HOP_SESSION", ""), "cwd": os.getcwd()}


def actor_payload(args: argparse.Namespace) -> dict[str, Any]:
    actor_id = (
        args.actor_id
        or os.environ.get("MYBOT_TOOL_ACTOR_ID")
        or os.environ.get("MEMORY_IMPORTED_OWNER_ID")
        or ""
    ).strip()
    if not actor_id:
        raise SystemExit("actor_id is required; pass --actor-id or set MYBOT_TOOL_ACTOR_ID")
    memory_scope = (args.memory_scope or os.environ.get("MYBOT_TOOL_MEMORY_SCOPE") or "private").strip()
    target_user_id = (args.target_user_id or os.environ.get("MYBOT_TOOL_TARGET_USER_ID") or "").strip()
    payload: dict[str, Any] = {
        "actor_id": actor_id,
        "memory_scope": memory_scope,
    }
    if target_user_id:
        payload["target_user_id"] = target_user_id
    return payload


def print_json(value: Any) -> None:
    print(json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False))


def estimate_tokens(value: Any) -> int:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True) if not isinstance(value, str) else value
    return max(1, round(len(text) / 4))


def result_count(result: dict[str, Any]) -> int:
    matches = result.get("matches")
    if isinstance(matches, list):
        return len(matches)
    if isinstance(result.get("rows"), list):
        return len(result["rows"])
    if isinstance(result.get("trajectory"), dict):
        return 1
    return 0


def attach_budget(
    result: dict[str, Any],
    *,
    command: str,
    path: str,
    payload: dict[str, Any],
    started_at: float,
) -> dict[str, Any]:
    elapsed = time.monotonic() - started_at
    output_tokens = estimate_tokens(result)
    input_tokens = estimate_tokens(payload)
    budget = {
        "tool": command,
        "endpoint": path,
        "seconds": round(elapsed, 3),
        "tool_calls": 1,
        "tokens_estimate": input_tokens + output_tokens,
        "input_tokens_estimate": input_tokens,
        "output_tokens_estimate": output_tokens,
        "result_count": result_count(result),
    }
    trace = result.get("trace")
    if isinstance(trace, list):
        budget["retrieval_steps"] = len(trace)
    result["_budget"] = budget
    return result


def source_summaries(result: dict[str, Any]) -> list[dict[str, Any]]:
    """Compact (ref, title) summaries of what a search returned or a read
    opened — logged per request so the chat server can show the user which
    trajectories grounded the reply (and make them clickable)."""
    out: list[dict[str, Any]] = []
    matches = result.get("matches")
    if isinstance(matches, list):
        for match in matches[:8]:
            if not isinstance(match, dict) or not match.get("source_ref"):
                continue
            out.append(
                {
                    "source_ref": str(match.get("source_ref")),
                    "source_name": str(match.get("source_name") or ""),
                    "record_kind": "match",
                    "title": str(match.get("title") or match.get("summary_short") or ""),
                    "match_score": match.get("match_score") or match.get("score"),
                }
            )
    trajectory = result.get("trajectory")
    if isinstance(trajectory, dict):
        ref = str(trajectory.get("source_ref") or "")
        if ref:
            metadata = trajectory.get("metadata") if isinstance(trajectory.get("metadata"), dict) else {}
            out.append(
                {
                    "source_ref": ref,
                    "source_name": str(metadata.get("tool") or ref.split(":", 1)[0]),
                    "record_kind": "read",
                    "title": str(trajectory.get("title") or ""),
                    "match_score": None,
                }
            )
    return out


def write_budget_log(budget: dict[str, Any], payload: dict[str, Any], result: dict[str, Any] | None = None) -> None:
    log_path = os.environ.get("MYBOT_TOOL_BUDGET_LOG", "").strip()
    if not log_path:
        return

    record = {
        **budget,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if result is not None:
        summaries = source_summaries(result)
        if summaries:
            record["sources"] = summaries
    query = payload.get("query")
    if isinstance(query, str) and query.strip():
        # Generous cap: the UI shows the full call on demand, and a long SQL
        # SELECT is exactly what the owner wants to inspect.
        record["query"] = query[:4000]
    source_ref = payload.get("source_ref")
    if isinstance(source_ref, str) and source_ref.strip():
        record["source_ref"] = source_ref[:300]

    try:
        directory = os.path.dirname(log_path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n")
    except OSError:
        return


def spent_seconds() -> float:
    """Total retrieval seconds already spent in THIS chat request (from the
    per-request budget log the server points us at)."""
    log_path = os.environ.get("MYBOT_TOOL_BUDGET_LOG", "").strip()
    if not log_path or not os.path.exists(log_path):
        return 0.0
    total = 0.0
    try:
        with open(log_path, encoding="utf-8") as handle:
            for line in handle:
                try:
                    total += float(json.loads(line).get("seconds") or 0)
                except (json.JSONDecodeError, TypeError, ValueError):
                    continue
    except OSError:
        return 0.0
    return total


def base_budget_seconds() -> float:
    try:
        return float(os.environ.get("MYBOT_TOOL_TOTAL_BUDGET_SECONDS", "90"))
    except ValueError:
        return 90.0


def max_budget_seconds() -> float:
    """Ceiling the budget can be extended to (owner-configurable). The default
    leaves room for genuinely hard questions without allowing runaway loops."""
    try:
        return float(os.environ.get("MYBOT_TOOL_MAX_BUDGET_SECONDS", "600"))
    except ValueError:
        return 600.0


def granted_extension_seconds() -> float:
    """Extra seconds granted for THIS request via `budget --extend` (recorded
    in the budget log so extensions are visible in the reply's summary)."""
    log_path = os.environ.get("MYBOT_TOOL_BUDGET_LOG", "").strip()
    if not log_path or not os.path.exists(log_path):
        return 0.0
    total = 0.0
    try:
        with open(log_path, encoding="utf-8") as handle:
            for line in handle:
                try:
                    total += float(json.loads(line).get("extension_seconds") or 0)
                except (json.JSONDecodeError, TypeError, ValueError):
                    continue
    except OSError:
        return 0.0
    return total


def total_budget_seconds() -> float:
    return min(max_budget_seconds(), base_budget_seconds() + granted_extension_seconds())


def budget_status() -> dict[str, Any]:
    budget = total_budget_seconds()
    spent = spent_seconds()
    return {
        "budget_seconds": round(budget, 1),
        "base_budget_seconds": round(base_budget_seconds(), 1),
        "extension_seconds_granted": round(granted_extension_seconds(), 1),
        "max_budget_seconds": round(max_budget_seconds(), 1),
        "spent_seconds": round(spent, 1),
        "remaining_seconds": round(max(0.0, budget - spent), 1),
    }


def extend_budget(seconds: float, reason: str) -> dict[str, Any]:
    """Grant extra retrieval seconds for this request. The 90s default is a
    soft pacing limit, not a wall: the agent may deliberately extend when the
    question warrants deeper digging, and the owner sees every extension (with
    its reason) in the reply's budget summary. MYBOT_TOOL_MAX_BUDGET_SECONDS
    is the hard ceiling the owner controls."""
    log_path = os.environ.get("MYBOT_TOOL_BUDGET_LOG", "").strip()
    if not log_path:
        return {
            "ok": True,
            "note": "No budget tracking for this invocation (no budget log); searches are not time-limited here.",
            **budget_status(),
        }
    reason = " ".join((reason or "").split())[:300]
    if not reason:
        return {"ok": False, "error": "A --reason is required: say what still needs digging and why it is worth more time."}
    seconds = max(0.0, float(seconds))
    headroom = max(0.0, max_budget_seconds() - total_budget_seconds())
    granted = min(seconds, headroom)
    if granted <= 0:
        return {
            "ok": False,
            "error": (
                "Budget ceiling reached — no further extensions. Answer with the evidence "
                "already retrieved; note what remained unverified."
            ),
            **budget_status(),
        }
    record = {
        "tool": "budget-extend",
        "seconds": 0.0,
        "extension_seconds": round(granted, 1),
        "reason": reason,
        "requested_seconds": round(seconds, 1),
    }
    try:
        directory = os.path.dirname(log_path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n")
    except OSError as exc:
        return {"ok": False, "error": f"could not record extension: {exc}"}
    status = budget_status()
    status.update({"ok": True, "granted_seconds": round(granted, 1), "reason": reason})
    if granted < seconds:
        status["note"] = "Granted less than requested: the owner-set ceiling caps the total."
    return status


def enforce_total_budget(command: str) -> None:
    """Pace search loops: after the per-request budget is spent, searches stop
    until the agent either answers with the evidence it has or deliberately
    extends the budget (visible to the owner). Reads stay allowed — using
    found evidence is the goal."""
    if command not in ("memory-search", "trajectory-search", "sql"):
        return
    budget = total_budget_seconds()
    spent = spent_seconds()
    if spent <= budget:
        return
    if budget >= max_budget_seconds():
        hint = (
            "The budget ceiling is reached — no further extensions. Answer the user now "
            "using the evidence already retrieved; say what remained unverified."
        )
    else:
        hint = (
            "Default action: answer the user now using the evidence already retrieved "
            "(if nothing relevant was found, say the memory has no grounded record). "
            "ONLY IF the question clearly warrants deeper digging and you have a "
            "specific next lead, you may extend once: "
            "`budget --extend <seconds> --reason \"<the specific lead>\"` — the owner "
            "sees every extension and its reason in the reply."
        )
    print_json({
        "ok": False,
        "budget_exhausted": True,
        "error": f"Retrieval budget exhausted ({spent:.0f}s spent of {budget:.0f}s). {hint}",
        **budget_status(),
    })
    raise SystemExit(0)


def call_and_print(args: argparse.Namespace, path: str, payload: dict[str, Any]) -> None:
    enforce_total_budget(args.command)
    started_at = time.monotonic()
    result = post_json(args.base_url, path, payload)
    result = attach_budget(
        result,
        command=args.command,
        path=path,
        payload=payload,
        started_at=started_at,
    )
    write_budget_log(result["_budget"], payload, result)
    # The log now includes this call, so spent_seconds() is the true running
    # total — surface what's left so the model can pace its remaining searches.
    if os.environ.get("MYBOT_TOOL_BUDGET_LOG", "").strip():
        result["_budget"]["budget_seconds_remaining"] = round(
            max(0.0, total_budget_seconds() - spent_seconds()), 1
        )
    print_json(result)


def add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--base-url", default=os.environ.get("MYBOT_TOOL_BASE_URL", "http://127.0.0.1:8788"))
    parser.add_argument("--actor-id", default="")
    parser.add_argument("--memory-scope", default="")
    parser.add_argument("--target-user-id", default="")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    add_common_args(parser)
    subparsers = parser.add_subparsers(dest="command", required=True)

    memory_search = subparsers.add_parser("memory-search", help="Search semantic memory")
    memory_search.add_argument("-q", "--query", required=True)
    memory_search.add_argument("--limit", type=int, default=5)

    trajectory_search = subparsers.add_parser("trajectory-search", help="Search Codex and Claude trajectories")
    trajectory_search.add_argument("-q", "--query", required=True)
    trajectory_search.add_argument("--limit", type=int, default=5)
    trajectory_search.add_argument("--trace", action="store_true")
    trajectory_search.add_argument("--depth", choices=("fast", "refine", "deep"),
                                   # mybot's own answers (which carry a grant) start from vaguer questions.
                                   default="deep" if os.environ.get("MYBOT_TOOL_TOKEN") else "fast",
                                   help="fast: one lookup; refine: also follow up on its hits; "
                                        "deep: also have a model plan more queries when results are weak")
    trajectory_search.add_argument("--after", default="", help="Only sessions updated on/after this ISO date (YYYY-MM-DD)")
    trajectory_search.add_argument("--before", default="", help="Only sessions updated on/before this ISO date (YYYY-MM-DD)")
    trajectory_search.add_argument("--source", default="", help="Restrict to one source: codex, claude or antigravity")
    trajectory_search.add_argument("--include-self", action="store_true",
                                   help="Keep hits from your own conversation (left out by default: it holds your query)")

    trajectory_read = subparsers.add_parser("trajectory-read", help="Read focused evidence from a trajectory")
    trajectory_read.add_argument("--source-ref", required=True)
    trajectory_read.add_argument("-q", "--query", default="")
    trajectory_read.add_argument("--max-chars", type=int, default=12000)
    trajectory_read.add_argument(
        "--around-event", type=int, default=None,
        help="Zoom to this exact event index (search hits report event_start/event_end; reads report total_events)",
    )
    trajectory_read.add_argument("--events-before", type=int, default=3, help="Events of context before --around-event")
    trajectory_read.add_argument("--events-after", type=int, default=6, help="Events of context after --around-event")
    trajectory_read.add_argument(
        "--chunk-id", type=int, default=None,
        help="Read one indexed chunk by id (metadata.chunk_id in search hits), with related-chunk context",
    )

    sql_parser = subparsers.add_parser("sql", help="Read-only SQL over the trajectory index (SELECT only)")
    sql_parser.add_argument("-q", "--query", required=True)
    sql_parser.add_argument("--limit", type=int, default=50, help="Max rows returned (cap 200)")

    subparsers.add_parser("trajectory-stats", help="Inspect trajectory index stats")

    report_parser = subparsers.add_parser(
        "report",
        help="Tell mybot's maintainer that search came up short, so search itself gets fixed",
    )
    report_parser.add_argument("-q", "--query", action="append", required=True,
                               help="A query you ran (repeat for each one you tried)")
    report_parser.add_argument("--wanted", required=True, help="What you were looking for")
    report_parser.add_argument("--got", default="", help="What came back instead, or why it fell short")
    report_parser.add_argument("--found", default="",
                               help="Where it really was, if you found it (source_ref, chunk id, file), or 'not found'")

    budget_parser = subparsers.add_parser(
        "budget", help="Show the retrieval budget for this request, or extend it (--extend N --reason ...)"
    )
    budget_parser.add_argument("--extend", type=float, default=0.0, help="Extra seconds to grant this request")
    budget_parser.add_argument("--reason", default="", help="Why more retrieval time is warranted (shown to the owner)")

    args = parser.parse_args()

    # Local-only command: no server call, no actor needed.
    if args.command == "budget":
        if args.extend > 0:
            print_json(extend_budget(args.extend, args.reason))
        else:
            print_json({"ok": True, **budget_status()})
        return 0

    payload = actor_payload(args)

    if args.command == "memory-search":
        payload.update({"query": args.query, "limit": args.limit})
        call_and_print(args, "/memory/search", payload)
        return 0

    if args.command == "trajectory-search":
        payload.update({"query": args.query, "limit": args.limit, "return_trace": bool(args.trace), "compact": True,
                        "depth": args.depth})
        if args.after:
            payload["after"] = args.after
        if args.before:
            payload["before"] = args.before
        if args.source:
            payload["source"] = args.source
        own = reporter_identity()["conversation"]
        if own and not args.include_self:
            payload["exclude_refs"] = [own]
        call_and_print(args, "/trajectory/search", payload)
        return 0

    if args.command == "trajectory-read":
        payload.update({"source_ref": args.source_ref, "query": args.query, "max_chars": args.max_chars})
        if args.around_event is not None:
            payload["event_index"] = args.around_event
            payload["events_before"] = args.events_before
            payload["events_after"] = args.events_after
        if args.chunk_id is not None:
            payload["chunk_id"] = args.chunk_id
        call_and_print(args, "/trajectory/read", payload)
        return 0

    if args.command == "sql":
        payload.update({"query": args.query, "limit": args.limit})
        call_and_print(args, "/trajectory/sql", payload)
        return 0

    if args.command == "trajectory-stats":
        call_and_print(args, "/trajectory/index/stats", payload)
        return 0

    if args.command == "report":
        payload.update({"action": "search", "queries": args.query, "wanted": args.wanted,
                        "got": args.got, "found": args.found, **reporter_identity()})
        print_json(post_json(args.base_url, "/feedback", payload))  # not a search: no budget
        return 0

    raise SystemExit(f"Unknown command: {args.command}")


if __name__ == "__main__":
    raise SystemExit(main())
