"""Searches agents run all day: which conversation is asking, how much text
comes back, and what a request does before it searches."""

import json
import os
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

from app.server import AppState, compact_trajectory_match
from scripts import mybot_tool
from sources.trajectory_lookup import snippets_for_query


class WhoIsAskingTest(unittest.TestCase):
    def identity(self, parents, **env):
        me = os.getppid()
        table = {me: (101, "zsh"), **{101 + i: (102 + i, name) for i, name in enumerate(parents)}}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(mybot_tool, "parent_and_name", lambda pid: table.get(pid, (0, ""))):
            return mybot_tool.reporter_identity()["conversation"]

    def test_antigravity_with_an_inherited_codex_id(self):
        with tempfile.TemporaryDirectory() as home:
            rooms = Path(home) / "claude-sessions"
            rooms.mkdir()
            (rooms / "s_1.agy").write_text(json.dumps({"sessionId": "125bfbb0"}))
            env = {"HOP_HOME": home, "HOP_SESSION": "s_1", "CODEX_THREAD_ID": "stale"}
            self.assertEqual(self.identity(["agy", "codex"], **env), "antigravity:125bfbb0")
            self.assertEqual(self.identity(["codex", "agy"], **env), "codex:stale")

    def test_a_process_is_read_from_the_system(self):
        self.assertEqual(mybot_tool.parent_and_name(os.getpid())[0], os.getppid())
        self.assertEqual(mybot_tool.parent_and_name(2 ** 22 + 1), (0, ""))

    def test_claude(self):
        self.assertEqual(self.identity(["claude"], CLAUDE_CODE_SESSION_ID="c1"), "claude:c1")


class ReplySizeTest(unittest.TestCase):
    def test_snippets_do_not_repeat_each_other(self):
        text = "x " * 400 + "the prectx motif bank was deduplicated here " + "y " * 900 + "prectx again, elsewhere " + "z " * 400
        found = snippets_for_query(text, "prectx motif bank", limit=2, width=500)
        self.assertEqual(len(found), 2)
        self.assertIn("deduplicated", found[0])
        self.assertNotIn("deduplicated", found[1])
        self.assertEqual(len(snippets_for_query(text[:1200], "prectx motif bank", limit=2, width=500)), 1)

    def test_the_preview_goes_when_a_snippet_shows_the_match(self):
        match = {"source_ref": "claude:1", "text_preview": "Title: t Source: claude", "snippets": ["the match"]}
        self.assertNotIn("text_preview", compact_trajectory_match(match))
        self.assertIn("text_preview", compact_trajectory_match({**match, "snippets": []}))


class DefaultDepthTest(unittest.TestCase):
    def depth(self, *flags, **env):
        argv = ["mybot", "--actor-id", "owner", "trajectory-search", "-q", "x", *flags]
        with mock.patch.dict(os.environ, env, clear=True), mock.patch("sys.argv", argv), \
                mock.patch.object(mybot_tool, "call_and_print") as call:
            mybot_tool.main()
        return call.call_args.args[2]["depth"]

    def test_agents_get_the_fast_lookup_and_mybots_answers_the_deep_one(self):
        self.assertEqual(self.depth(), "fast")
        self.assertEqual(self.depth("--depth", "deep"), "deep")
        self.assertEqual(self.depth(MYBOT_TOOL_TOKEN="grant"), "deep")


class RequestRefreshTest(unittest.TestCase):
    def test_a_burst_of_searches_starts_one_background_check(self):
        state = types.SimpleNamespace(config=types.SimpleNamespace(trajectory_index_autobuild=True),
                                      trajectory_index_maintenance_lock=threading.Lock(),
                                      _refresh_index_quietly=mock.Mock())
        with mock.patch("app.server.REQUEST_REFRESH_DELAY_SECONDS", 0.05):
            for _ in range(3):
                self.assertFalse(AppState.ensure_trajectory_chunk_index_current(state)["rebuilt"])
            state._refresh_index_quietly.assert_not_called()  # the search goes first
        for thread in threading.enumerate():
            if thread.name == "index-refresh":
                thread.join(5)
        state._refresh_index_quietly.assert_called_once()

    def test_a_model_that_cannot_load_does_not_stop_startup(self):
        embedder = mock.Mock()
        embedder.encode.side_effect = RuntimeError("no model")
        AppState.warm_embedding_model(types.SimpleNamespace(
            trajectory_chunk_index=types.SimpleNamespace(embedder=embedder)))
        embedder.encode.assert_called_once()


if __name__ == "__main__":
    unittest.main()
