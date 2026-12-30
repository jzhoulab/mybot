---
name: mybot-memory
description: Search the user's own past Claude Code, Codex and Antigravity coding sessions (their "mybot" trajectory memory). Use when the user asks about their own prior work — "have I done X before", "what was the config/command for Y", "did I already try Z", "what did I decide about W", "where's that error I hit", or wants grounded evidence from earlier sessions rather than a guess. Provides hybrid semantic + exact search, read-only SQL with regex over the cleaned index, and windowed transcript reads.
---

# mybot memory: search your own coding history

You have a searchable index of the user's past **Claude Code, Codex and Antigravity sessions**
on this machine — every prior conversation, command, and tool output, cleaned and
deduplicated. Use it to answer "have I done this before / what was that config /
did that job finish / what did I decide" with **real evidence from their history**,
not a guess. **You drive the search yourself** — plan queries, read the exact
window you need, compose SQL, and iterate until the answer is grounded.

**Prerequisite:** the local mybot server must be running (default
`http://127.0.0.1:8788`). If commands report "chat server is not running", tell
the user to start it (`./run_chatbot.sh` in their mybot install, or open the
mybot menu app) and stop.

All commands go through the `mybot` CLI (owner identity + server URL are preset):

## Search

```
mybot trajectory-search -q "<query>" [--limit N] [--after YYYY-MM-DD] [--before YYYY-MM-DD] [--source codex|claude|antigravity] [--depth fast|refine|deep]
```
Hybrid lexical + semantic search over sessions. Each hit reports `source_ref`,
`title`, `cwd`, `updated_at`, a `snippet`, and in `metadata`: `event_start`,
`event_end`, and `chunk_id` — the coordinates for a follow-up windowed read.
`--after/--before` filter by date; `--source` restricts to one tool. The same
filters also work inside the query (`source:claude after:2026-11-25`).
Your own conversation is left out (it holds your query word for word);
`excluded_own_session` says when it matched, and `--include-self` keeps it.
The default is one fast lookup. If it misses, reword the query or add
`--depth deep`, which follows up on the hits and has a model plan more queries
(several times slower).
Name the distinctive things you are after (model, file, sample, gene names): a
word few sessions use counts for more than the common words around it.

```
mybot memory-search -q "<query>" [--limit N]
```
Search promoted long-term notes (semantic memory), separate from raw sessions.

## Read the exact spot

```
mybot trajectory-read --source-ref "<codex|claude|antigravity:id>" [--around-event N --events-before 3 --events-after 6] [--chunk-id C] [-q "<query>"]
```
Zoom into a session. `--around-event N` (from a hit's `event_start`) reads a
window; `--chunk-id C` (from a hit's `metadata.chunk_id`) reads that exact chunk
with related context. Reads report `total_events`, so you can page — **the tail
is the freshest** (continued sessions carry live state at the end).

## Exact / enumeration SQL (with grep/sed/awk/jq built in)

```
mybot sql -q "<SELECT …>" [--limit N]
```
Read-only SQL over the cleaned, included-only index. Tables:
- `trajectory_chunks(id, source_ref, source_name, cwd, title, updated_at, event_start, event_end, text, metadata_json)`
- FTS5 `trajectory_chunks_fts(title, cwd, text)`
- `prompt_history(id, source_name, session_id, ts, cwd, text)` — every prompt the user
  typed (Claude Code, Codex, Antigravity) with ISO `ts` and project dir; FTS5
  `prompt_history_fts(text, cwd)`. Durable: it survives transcript deletion, so it
  places work in time and names the session (`source_name:session_id`) even when
  `trajectory_chunks` has nothing. `trajectory-search` also returns `prompt_history` hits;
  one with `"transcript": false` has no readable transcript, so a read of it returns
  only the prompts typed in that session.
  Messages other agents sent through hop sit there too, starting `[hop message`
  (search hits mark them `from_agent`). For only what the user typed, add
  `text NOT LIKE '[hop message%'`. Their prompts are short and often misspelled
  ("roght now only randi option is open"), so search them with a few plain key
  terms, not a paraphrase of the decision.

**Column types:** `updated_at` is the ISO timestamp and the ONLY date column —
filter/sort time with it (`WHERE updated_at >= '2026-07-06'`, `ORDER BY
updated_at DESC`). `event_start`/`event_end` are **integer event indices** within
a session (0..total_events), **not** dates — never compare them to a date; feed
them to `trajectory-read --around-event`. For a recent-window search use
`--after/--before`.

Your text-tool equivalents run **inside** the query:
- `text REGEXP '...'` — case-insensitive grep
- `regexp_extract(text, pattern[, group])` — grep -o / sed capture
- `regexp_count(text, pattern)` — count matches
- `json_extract(metadata_json, '$.key')` — jq over metadata
- `GROUP BY` / `COUNT` — aggregation

**Narrow with FTS first.** There are ~400k chunks: a `REGEXP` or `LIKE '%…%'`
over all of `trajectory_chunks` runs into the 10 s limit ("SQL error:
interrupted"). Pick the rows with the FTS index, then refine them:
`WHERE id IN (SELECT rowid FROM trajectory_chunks_fts WHERE trajectory_chunks_fts MATCH '"p95 latency"') AND text REGEXP '…'`.
FTS matches whole words, including the parts of paths and joined names
(`"1d2d"` finds `orca-superres-1d2d/experiments`), not arbitrary substrings. A
date window (`updated_at >= '2026-11-20'`) also narrows enough for a week or two.

A row's `id` is the `--chunk-id` for `trajectory-read`, so SQL-find → read-context
is one flow. Only `SELECT` runs (writes, `ATTACH`, multi-statement are refused;
results are capped).

## How to work

- **Be relentless and grounded.** Dig with these until the answer rests on real
  evidence, then say what's certain vs. not — with **dates** for time-sensitive
  values.
- **Live numbers hide in command output.** Versions, quotas, job states,
  benchmark results were usually printed by a past command — hunt for the literal
  line (`mybot sql -q "SELECT text FROM trajectory_chunks WHERE id IN (SELECT rowid FROM trajectory_chunks_fts WHERE trajectory_chunks_fts MATCH '\"p95 latency\"') ORDER BY updated_at DESC LIMIT 3"`)
  before concluding there's no record.
- **Find, then zoom.** Search or SQL to locate the session/chunk, then
  `trajectory-read` the exact window for full context rather than trusting a
  snippet.
- **Prefer SQL for enumeration** ("every project that mentions X", "count by
  source/month") and search for fuzzy/semantic recall.
- Compose freely with `grep`, `sort`, `uniq`, `jq` on the CLI output when that's
  sharper than another query.

## When search lets you down, report it

Search only gets better when its misses are reported. Run one `mybot report`, then
carry on with your task, whenever:
- what you wanted was in the history but search didn't surface it (you got there
  through SQL, a different wording, a read, or somewhere else entirely);
- it took three or more rewordings to get there;
- the top hits were stale, off-topic, or from the wrong tool or time even though
  the question made those clear;
- a command errored, timed out, or returned something malformed.

```
mybot report -q "<query you ran>" [-q "<another you tried>"] --wanted "<what you were looking for>" --got "<what came back, or why it fell short>" [--found "<source_ref / chunk id where it really was, or 'not found'>"]
```
The report goes to the session that maintains mybot, which reproduces the
queries and fixes search itself. Keep it to the search: the queries, what you
wanted, what came back. Don't wait for a reply.

## Example flows

Recall a past decision:
```
mybot trajectory-search -q "why we chose the streaming parser over the batch one" --limit 5
mybot trajectory-read --source-ref "codex:019e…" --chunk-id 637926 -q "streaming parser tradeoff"
```

Enumerate + aggregate:
```
mybot sql -q "SELECT source_name, substr(updated_at,1,7) AS month, COUNT(DISTINCT source_ref) AS sessions FROM trajectory_chunks WHERE id IN (SELECT rowid FROM trajectory_chunks_fts WHERE trajectory_chunks_fts MATCH 'deploy') GROUP BY 1,2 ORDER BY 2 DESC"
```

Find a literal value with its date:
```
mybot sql -q "SELECT substr(updated_at,1,10) AS day, regexp_extract(text,'p95 latency:? [0-9.]+ ?ms') AS p95 FROM trajectory_chunks WHERE id IN (SELECT rowid FROM trajectory_chunks_fts WHERE trajectory_chunks_fts MATCH '\"p95 latency\"') ORDER BY updated_at DESC LIMIT 8"
```
