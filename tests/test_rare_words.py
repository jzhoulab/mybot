"""A word few sessions use (a model or sample name) anchors a search the way a
long word does, and an agent's own conversation stays out of its results."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import app.trajectory_index as trajectory_index
from app.trajectory_index import TrajectoryChunkIndex
from tests.test_word_pieces import add_chunk


class RareWordTest(unittest.TestCase):
    def test_a_rare_form_of_a_common_word_is_not_rare(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.object(trajectory_index, "RARE_TOKEN_MAX_CHUNKS", 2):
            index = TrajectoryChunkIndex(db_path=str(Path(tmp) / "i.sqlite3"), model_name="unused",
                                         source_names=["claude"], max_files_per_tool=5)
            for n in range(4):
                add_chunk(index, f"claude:one{n}", 0, "Notes", "USER: a dimer scan with one gap")
            add_chunk(index, "claude:many", 0, "Notes", "USER: the dimers and the zebras")
            self.assertEqual(index.rare_word_sessions("dimers"), set())
            self.assertEqual(index.rare_word_sessions("zebras"), {"claude:many"})

    def test_a_rare_name_finds_its_chunk_among_common_words(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            index = TrajectoryChunkIndex(db_path=str(Path(tmp) / "i.sqlite3"), model_name="unused",
                                         source_names=["codex"], max_files_per_tool=5)
            for n in range(4):
                add_chunk(index, f"codex:generic-{n}", 0, "Benchmarks",
                          "USER: compact models match larger predictors on every benchmark figure")
            add_chunk(index, "claude:figure", 0, "Overview figure",
                      "USER: redraw the overview figure with the Tailfin and Epifin panels")
            query = "Compact models match or exceed much larger predictors Tailfin Epifin Figure 2"
            with patch.object(trajectory_index, "RARE_TOKEN_MAX_CHUNKS", 2):
                refs = [hit["source_ref"] for hit in index.search(query=query, mode="exact", limit=10)]
            self.assertIn("claude:figure", refs)
            # Without rarity only the long word "predictors" anchors, so the
            # figure chunk (no "predictors") was dropped.
            with patch.object(trajectory_index, "RARE_TOKEN_MAX_CHUNKS", 0):
                refs = [hit["source_ref"] for hit in index.search(query=query, mode="exact", limit=10)]
            self.assertNotIn("claude:figure", refs)

            with patch.object(trajectory_index, "RARE_TOKEN_MAX_CHUNKS", 2):
                self.assertEqual(index.rare_word_sessions(query), {"claude:figure"})
                self.assertEqual(index.rare_word_sessions("compact models figure"), set())


class MaintainerEchoTest(unittest.TestCase):
    def test_a_session_testing_mybot_does_not_outrank_the_work_it_quotes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            index = TrajectoryChunkIndex(db_path=str(Path(tmp) / "i.sqlite3"), model_name="unused",
                                         source_names=["codex"], max_files_per_tool=5)
            add_chunk(index, "claude:work", 0, "Figure", "USER: Tailfin Epifin overview figure script")
            add_chunk(index, "claude:maint", 0, "Search", "USER: Tailfin Epifin overview figure script")
            with index._connect() as conn:
                conn.execute("UPDATE trajectory_chunks SET cwd = ?, text = text || ' run mybot trajectory-search' "
                             "WHERE source_ref = 'claude:maint'", (trajectory_index.MYBOT_REPO_DIR,))
            hits = index.search(query="Tailfin Epifin overview figure", mode="exact", limit=5)
            scores = {hit["source_ref"]: hit["score"] for hit in hits}
            self.assertLess(scores["claude:maint"], scores["claude:work"] * 0.5)


class OwnConversationTest(unittest.TestCase):
    def test_the_askers_own_conversation_is_left_out(self) -> None:
        from app.server import ChatHandler

        sent: list[dict] = []
        hits = [{"source_ref": "codex:me", "title": "mine"}, {"source_ref": "claude:other", "title": "x"}]
        state = SimpleNamespace(
            config=SimpleNamespace(imported_owner_actor_id="owner", trajectory_search_limit=5),
            can_use_local_trajectory_lookup=lambda **kw: True,
            trajectory_agentic_search=lambda **kw: list(hits),
            prompt_history_hits=lambda *a, **kw: [{"source_ref": "codex:me"}, {"source_ref": "claude:other"}],
        )
        fake = SimpleNamespace(server=SimpleNamespace(state=state),
                               respond_json=lambda code, body: sent.append(body))
        ChatHandler.handle_trajectory_search(fake, {"query": "tailfin", "limit": 5, "exclude_refs": ["codex:me"]})
        body = sent[0]
        self.assertEqual([m["source_ref"] for m in body["matches"]], ["claude:other"])
        self.assertEqual([h["source_ref"] for h in body["prompt_history"]], ["claude:other"])
        self.assertEqual(body["excluded_own_session"]["source_ref"], "codex:me")


if __name__ == "__main__":
    unittest.main()
