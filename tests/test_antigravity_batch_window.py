"""A benchmark harness that runs the CLI once per item must not crowd a
person's conversations out of the recent-conversation window (Dec 15 2026:
3,500 one-shot runs in an evening starved real sessions of re-indexing)."""

import json
import os
import tempfile
import unittest
from pathlib import Path

import sources.antigravity as antigravity
import sources.common as common
from sources.access import TrajectoryAccessAccount
from sources.antigravity import AntigravitySourceAdapter

REAL = [f"aaaaaaaa-0000-0000-0000-{n:012d}" for n in range(3)]
PROMPT = "/plan Answer the multiple-choice question about an isolated piano performance. Q{}"


def step(i, source, kind, content="", calls=None):
    return {"step_index": i, "source": source, "type": kind, "status": "DONE",
            "created_at": f"2026-12-15T10:{i % 60:02d}:00Z", "content": content, "tool_calls": calls or []}


class BatchWindowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.clock = 1_800_000_000
        common._DISCOVERY_CACHE.clear()
        antigravity._index_cache.clear()
        self.addCleanup(common._DISCOVERY_CACHE.clear)
        self.addCleanup(antigravity._index_cache.clear)

    def tearDown(self):
        self.tmp.cleanup()

    def conversation(self, ident, cwd, prompts, replies):
        logs = self.home / "antigravity-cli" / "brain" / ident / ".system_generated" / "logs"
        logs.mkdir(parents=True)
        rows, i = [], 0
        for prompt in prompts:
            i += 1
            rows.append(step(i, "USER_EXPLICIT", "USER_INPUT", f"<USER_REQUEST>{prompt}</USER_REQUEST>"))
            i += 1
            rows.append(step(i, "MODEL", "RUN_COMMAND", "", [{"name": "run_command",
                             "args": {"CommandLine": "ls", "Cwd": cwd}}]))
            for _ in range(replies):
                i += 1
                rows.append(step(i, "MODEL", "PLANNER_RESPONSE", f"reply {i}"))
        path = logs / "transcript_full.jsonl"
        path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        self.clock += 10  # each later conversation is more recent
        os.utime(path, (self.clock, self.clock))

    def discover(self, max_files, **policy):
        account = TrajectoryAccessAccount(source_name="antigravity", name="default",
                                          base_dir=str(self.home), **policy)
        return AntigravitySourceAdapter(account=account).discover_sessions(max_files=max_files)

    def real_sessions(self):
        for n in range(3):
            self.conversation(f"aaaaaaaa-0000-0000-0000-{n:012d}", f"/Users/me/Code/project{n}",
                              [f"look into project {n}", "now plot it"], replies=2)

    def benchmark(self, count, replies=1, prompt=PROMPT):
        for q in range(count):
            self.conversation(f"bbbbbbbb-0000-0000-0000-{q:012d}", f"/Users/me/Code/music/runs/high/q{q}",
                              [prompt.format(q)], replies=replies)

    def test_benchmark_runs_do_not_crowd_out_real_sessions(self):
        self.real_sessions()
        self.benchmark(60)  # newer than every real session
        # A window larger than the batch threshold (production uses 1000):
        # members count as a person's until the run is recognised.
        sessions = self.discover(max_files=25)
        real = [s for s in sessions if s.metadata["origin"] == "interactive"]
        batch = [s for s in sessions if s.metadata.get("origin_detail") == "batch"]
        self.assertEqual(sorted(s.session_id for s in real), REAL)
        self.assertTrue(batch)
        self.assertTrue(all(s.metadata["origin"] == "automated" for s in batch))
        # Their own share of the window, no bigger than a person's.
        self.assertLessEqual(len(batch), 25)

    def test_batch_label_does_not_leak_into_the_discovery_cache(self):
        self.benchmark(25)
        self.discover(max_files=100)
        cached = [v[1] for v in common._DISCOVERY_CACHE.values() if hasattr(v[1], "metadata")]
        self.assertTrue(cached)
        self.assertTrue(all(v.metadata["origin"] == "interactive" for v in cached))

    def test_few_one_shot_runs_are_not_a_batch(self):
        self.benchmark(antigravity.BATCH_MIN_CONVERSATIONS - 1)
        sessions = self.discover(max_files=100)
        self.assertTrue(all(s.metadata["origin"] == "interactive" for s in sessions))

    def test_workers_started_from_one_template_are_not_a_batch(self):
        # Agent-spawned workers share an opening prompt but do real, long work.
        self.benchmark(25, replies=5)
        sessions = self.discover(max_files=100)
        self.assertEqual(len(sessions), 25)
        self.assertTrue(all(s.metadata["origin"] == "interactive" for s in sessions))

    def test_policy_can_leave_batches_out(self):
        self.real_sessions()
        self.benchmark(25)
        sessions = self.discover(max_files=100, excluded_origin_details=["batch"])
        self.assertEqual(sorted(s.session_id for s in sessions), REAL)


if __name__ == "__main__":
    unittest.main()
