"""Live Antigravity transcripts reach 100 MB and dozens grow at once: a pass
reads only what was appended, and lists the conversation folders once."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import sources.antigravity as antigravity
from sources.antigravity import AntigravitySourceAdapter, conversation_index, transcript_workdir

IDENT = "9b2c4c1e-1111-4a2b-9c3d-aaaaaaaaaaaa"


def step(i, kind, content="", cwd="", source="MODEL"):
    calls = [{"name": "run_command", "args": {"CommandLine": "ls", "Cwd": cwd}}] if cwd else []
    return json.dumps({"step_index": i, "source": source, "type": kind, "content": content,
                       "created_at": f"2026-12-29T10:{i:02d}:00Z", "tool_calls": calls}) + "\n"


class ResumeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.path = self.home / "antigravity-cli" / "brain" / IDENT / ".system_generated" / "logs" / "transcript_full.jsonl"
        self.path.parent.mkdir(parents=True)
        self.path.write_text(step(1, "USER_INPUT", "<USER_REQUEST>find the motif bank</USER_REQUEST>", source="USER_EXPLICIT")
                             + step(2, "PLANNER_RESPONSE", "Looking.", cwd="/w/a"))

    def turns(self):
        session, = AntigravitySourceAdapter(base_dir=str(self.home)).discover_sessions()
        return [t.text for t in session.turns], session

    def append(self, text):
        with self.path.open("a") as handle:
            handle.write(text)

    def test_growth_reads_only_what_was_appended(self):
        first, held = self.turns()
        self.append(step(3, "PLANNER_RESPONSE", "Found it."))
        with mock.patch.object(antigravity, "_fold_step", wraps=antigravity._fold_step) as fold:
            texts, _ = self.turns()
            self.assertEqual(transcript_workdir(str(self.path), str(self.home)), "/w/a")
        self.assertEqual(fold.call_count, 1)
        self.assertEqual(texts, ["find the motif bank", "Looking.", "Found it."])
        self.assertEqual([t.text for t in held.turns], first)  # a session handed out doesn't change

    def test_a_line_still_being_written_is_read_once_whole(self):
        self.turns()
        line = step(3, "PLANNER_RESPONSE", "Found it.")
        self.append(line[:30])
        self.assertEqual(len(self.turns()[0]), 2)
        self.append(line[30:])
        self.assertEqual(self.turns()[0][-1], "Found it.")

    def test_a_rewritten_transcript_is_read_from_the_start(self):
        self.turns()
        self.path.write_text(step(1, "USER_INPUT", "<USER_REQUEST>start over</USER_REQUEST>", source="USER_EXPLICIT"))
        self.assertEqual(self.turns()[0], ["start over"])

    def test_a_pass_over_many_old_conversations_reads_none_of_them_again(self):
        brain = self.home / "antigravity-cli" / "brain"
        for i in range(60):
            path = brain / f"9b2c4c1e-2222-4a2b-9c3d-{i:012d}" / ".system_generated" / "logs" / "transcript_full.jsonl"
            path.parent.mkdir(parents=True)
            path.write_text(step(1, "USER_INPUT", f"<USER_REQUEST>task {i}</USER_REQUEST>", source="USER_EXPLICIT"))
            os.utime(path, (1_700_000_000, 1_700_000_000))
        adapter = AntigravitySourceAdapter(base_dir=str(self.home))
        first = adapter.discover_sessions()
        self.assertFalse([p for p in antigravity._SCANS if "2222" in p])  # finished: not held twice
        with mock.patch.object(antigravity, "_fold_step", wraps=antigravity._fold_step) as fold:
            self.assertEqual(len(adapter.discover_sessions()), len(first))
        self.assertEqual(fold.call_count, 0)

    def test_the_caches_hold_more_than_a_pass_walks(self):
        # 7,800 conversations on one Mac in December 2026, growing daily; a
        # cache smaller than the pass hits nothing at all.
        from sources import common
        self.assertGreaterEqual(min(antigravity._SCANS_MAX, common._DISCOVERY_CACHE_MAX), 50_000)

    def test_folders_are_listed_once_a_minute_unless_something_moves(self):
        base = str(self.home)
        conversation_index(base)
        with mock.patch.object(antigravity.glob, "glob", wraps=antigravity.glob.glob) as listing:
            conversation_index(base)
            self.assertFalse([c for c in listing.call_args_list if "transcript_full" in c.args[0]])
            os.mkdir(self.home / "antigravity-cli" / "brain" / "new")
            os.utime(self.home / "antigravity-cli" / "brain", (1, 1))
            conversation_index(base)
            self.assertTrue([c for c in listing.call_args_list if "transcript_full" in c.args[0]])


if __name__ == "__main__":
    unittest.main()
