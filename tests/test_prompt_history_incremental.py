"""A prompt log that grew is read from where the last read ended, and stored
prompts are re-checked against the policy only when the policy changed."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import app.prompt_history as prompt_history
from app.prompt_history import PromptHistoryStore


def entry(text: str, ts: int, session: str = "s1", project: str = "/Users/x/proj") -> str:
    return json.dumps({"display": text, "timestamp": ts, "sessionId": session, "project": project})


class IncrementalImportTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.log = self.dir / "history.jsonl"
        self.store = PromptHistoryStore(str(self.dir / "ph.sqlite3"))

    def texts(self) -> list[str]:
        with sqlite3.connect(self.store.db_path) as conn:
            return [r[0] for r in conn.execute("SELECT text FROM prompt_history ORDER BY ts")]

    def refresh(self, policy_key: str = "p1", is_allowed=None) -> dict:
        return self.store.refresh(history_paths={"claude": [str(self.log)]}, is_allowed=is_allowed,
                                  policy_key=policy_key)

    def test_a_grown_log_is_read_from_where_the_last_read_ended(self) -> None:
        first = entry("where is the dnase model", 1_765_000_000_000)
        self.log.write_text(first + "\n")
        self.refresh()
        torn = entry("and the checkpoint path", 1_765_000_060_000)
        with open(self.log, "a") as handle:
            handle.write(entry("which run is best", 1_765_000_030_000) + "\n" + torn[:15])
        starts = []
        real = prompt_history.iter_complete_jsonl_lines

        def spy(path, offset=0):
            starts.append(offset)
            return real(path, offset)

        with mock.patch.object(prompt_history, "iter_complete_jsonl_lines", spy):
            self.assertEqual(self.refresh()["inserted"], 1)
            with open(self.log, "a") as handle:
                handle.write(torn[15:] + "\n")  # the line being written completes
            self.assertEqual(self.refresh()["inserted"], 1)
        self.assertEqual(starts[0], len(first) + 1)
        self.assertEqual(self.texts(), ["where is the dnase model", "which run is best", "and the checkpoint path"])

    def test_stored_prompts_are_rechecked_only_when_the_policy_changes(self) -> None:
        self.log.write_text(entry("keep this one", 1_765_000_000_000) + "\n"
                            + entry("from a private folder", 1_765_000_001_000, session="s2",
                                    project="/Users/x/private") + "\n")
        self.refresh(is_allowed=lambda *a: True)
        with open(self.log, "a") as handle:
            handle.write(entry("a new prompt", 1_765_000_002_000) + "\n")
        checked = []

        def allowed(source, session, cwd):
            checked.append(session)
            return cwd != "/Users/x/private"

        self.refresh(is_allowed=allowed)  # same policy: only the new line is checked
        self.assertEqual(checked, ["s1"])
        result = self.refresh(policy_key="p2", is_allowed=allowed)  # the private folder was excluded
        self.assertEqual(result["purged"], 1)
        self.assertEqual(self.texts(), ["keep this one", "a new prompt"])

    def test_a_replaced_log_is_read_from_the_start(self) -> None:
        self.log.write_text(entry("old prompt", 1_765_000_000_000) + "\n")
        self.refresh()
        replacement = self.dir / "history.new"
        replacement.write_text(entry("old prompt", 1_765_000_000_000) + "\n"
                               + entry("written after a rotation", 1_765_000_100_000) + "\n")
        replacement.replace(self.log)  # new inode
        self.assertEqual(self.refresh()["inserted"], 1)
        self.assertEqual(self.texts(), ["old prompt", "written after a rotation"])

    def test_an_older_database_gains_the_new_columns(self) -> None:
        path = self.dir / "old.sqlite3"
        with sqlite3.connect(path) as conn:
            conn.execute("CREATE TABLE prompt_history_files (path TEXT PRIMARY KEY, size INTEGER NOT NULL, "
                         "mtime REAL NOT NULL, policy_key TEXT NOT NULL DEFAULT '')")
            conn.execute("INSERT INTO prompt_history_files VALUES ('/x', 1, 1.0, 'p1')")
        PromptHistoryStore(str(path))
        with sqlite3.connect(path) as conn:
            self.assertEqual(conn.execute("SELECT read_offset, inode FROM prompt_history_files").fetchone(), (0, 0))


if __name__ == "__main__":
    unittest.main()
