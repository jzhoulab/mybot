"""A live Claude transcript is read once: as it grows, discovery folds in
only the appended lines, and the result is exactly what a cold read of the
whole file gives."""

from __future__ import annotations

import dataclasses
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import sources.access as access
import sources.claude as claude
import sources.common as common
from sources.claude import ClaudeSourceAdapter


def line(kind: str, text: str, ts: str, **extra) -> str:
    message = {"role": kind, "content": text if kind == "user" else [{"type": "text", "text": text}]}
    return json.dumps({"type": kind, "message": message, "timestamp": ts, "cwd": "/Users/x/proj", **extra})


def forget_everything() -> None:
    common._DISCOVERY_CACHE.clear()
    claude._TRANSCRIPT_SCANS.clear()
    access._CLAUDE_HEAD_MEMO.clear()


class IncrementalDiscoveryTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.path = Path(tmp.name) / "-Users-x-proj" / "s1.jsonl"
        self.path.parent.mkdir()
        forget_everything()
        self.addCleanup(forget_everything)

    def discover(self) -> list[dict]:
        return [dataclasses.asdict(s) for s in ClaudeSourceAdapter(base_dir=self.root).discover_sessions(max_files=0)]

    def cold(self) -> list[dict]:
        forget_everything()
        return self.discover()

    def append(self, text: str) -> None:
        with open(self.path, "a") as handle:
            handle.write(text)

    def test_growth_reads_only_the_appended_lines_and_matches_a_cold_read(self) -> None:
        first = line("user", "where is the dnase model?", "2026-12-12T10:00:00Z", entrypoint="cli", slug="s")
        second = line("assistant", "Looking.", "2026-12-12T10:00:05Z")
        torn = line("user", "and its checkpoint?", "2026-12-12T10:01:00Z")
        self.path.write_text(first + "\n" + second + "\n" + torn[:20])  # a line still being written
        before = self.discover()
        self.assertEqual([t["text"] for t in before[0]["turns"]], ["where is the dnase model?", "Looking."])

        self.append(torn[20:] + "\n" + line("assistant", "On randi.", "2026-12-12T10:01:09Z") + "\n")
        offsets = []
        real = common.iter_complete_jsonl_lines

        def spy(path, offset=0):
            offsets.append(offset)
            return real(path, offset)

        with mock.patch.object(claude, "iter_complete_jsonl_lines", spy):
            grown = self.discover()
        self.assertEqual(offsets, [len(first) + len(second) + 2])  # resumed before the torn line
        self.assertEqual([t["text"] for t in grown[0]["turns"]],
                         ["where is the dnase model?", "Looking.", "and its checkpoint?", "On randi."])
        self.assertEqual(grown, self.cold())

    def test_a_replaced_file_is_read_from_the_start(self) -> None:
        self.path.write_text(line("user", "first version of the question", "2026-12-12T10:00:00Z",
                                  entrypoint="cli") + "\n")
        self.discover()
        replacement = self.path.with_suffix(".tmp")
        replacement.write_text(line("user", "rewritten question here", "2026-12-12T11:00:00Z",
                                    entrypoint="cli") + "\n"
                               + line("assistant", "rewritten answer", "2026-12-12T11:00:04Z") + "\n")
        os.replace(replacement, self.path)  # new inode
        after = self.discover()
        self.assertEqual([t["text"] for t in after[0]["turns"]], ["rewritten question here", "rewritten answer"])
        self.assertEqual(after, self.cold())

    def test_a_session_handed_out_does_not_change_as_the_file_grows(self) -> None:
        self.path.write_text(line("user", "the question asked first", "2026-12-12T10:00:00Z",
                                  entrypoint="cli") + "\n")
        [session] = ClaudeSourceAdapter(base_dir=self.root).discover_sessions(max_files=0)
        self.append(line("user", "a later question", "2026-12-12T10:05:00Z") + "\n")
        self.discover()
        self.assertEqual([t.text for t in session.turns], ["the question asked first"])


class HeadMetadataTest(unittest.TestCase):
    def test_a_head_without_an_entrypoint_resumes_where_it_stopped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "-Users-x-proj" / "s2.jsonl"
            path.parent.mkdir()
            path.write_text(line("user", "no entrypoint yet", "2026-12-12T10:00:00Z", sessionId="abc") + "\n")
            access._CLAUDE_HEAD_MEMO.clear()
            self.addCleanup(access._CLAUDE_HEAD_MEMO.clear)
            self.assertEqual(access.discover_claude_metadata(str(path)), ("abc", "/Users/x/proj", []))
            with open(path, "a") as handle:
                handle.write(line("user", "now one", "2026-12-12T10:02:00Z", cwd="/Users/x/other",
                                  entrypoint="sdk-cli") + "\n")
            resumed = access.discover_claude_metadata(str(path))
            access._CLAUDE_HEAD_MEMO.clear()
            self.assertEqual(resumed, access.discover_claude_metadata(str(path)))
            self.assertEqual(resumed, ("abc", "/Users/x/other", ["sdk-cli"]))


if __name__ == "__main__":
    unittest.main()
