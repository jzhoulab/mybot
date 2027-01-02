"""Follow-up queries (a hit's title, the planner's guesses) only find
candidates: what was asked ranks them. And a hyphenated query word matches
the other ways a text writes it."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import app.trajectory_index as trajectory_index
from app.trajectory_index import TrajectoryChunkIndex
from sources.trajectory_lookup import matched_query_tokens, text_tokens
from tests.test_word_pieces import add_chunk


def chunk(ref: str, title: str, body: str) -> str:
    """Chunk text as the index stores it: a header, then the turns."""
    return (f"Title: {title} Source: {ref.split(':')[0]} Source ref: {ref} CWD: /w "
            f"Updated: 2026-11-26T21:40:50+00:00 {body}")


class FollowupRankingTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.index = TrajectoryChunkIndex(db_path=str(Path(tmp.name) / "i.sqlite3"), model_name="unused",
                                          source_names=["claude"], max_files_per_tool=5)
        # No embedding model in tests: keyword scores only.
        patcher = patch.object(TrajectoryChunkIndex, "_vector_scores", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)

    def state(self):
        from app.server import AppState

        index = self.index

        class State(AppState):
            def __init__(self) -> None:
                self.config = SimpleNamespace(
                    trajectory_agentic_search=True, trajectory_search_limit=5, trajectory_agentic_max_steps=6,
                    trajectory_query_planner=False, trajectory_query_planner_max_rounds=0,
                    trajectory_search_time_budget_seconds=60,
                )
                self.trajectory_chunk_index = index
                self.memory_store = SimpleNamespace(search=lambda **kw: [], lexical_trajectory_search=lambda **kw: [],
                                                    session_refs=set)

            def ensure_trajectory_chunk_index_current(self):
                return {}

            def source_allowed_by_visibility(self, source):
                return True

            def strip_private_trajectory_payloads(self, payloads, actor_id):
                return payloads

        return State()

    def test_a_follow_up_made_from_a_title_does_not_lift_that_session(self) -> None:
        add_chunk(self.index, "claude:work", 2, "Directory notes",
                  chunk("claude:work", "Directory notes",
                        "USER: where are the Harish protein model directories? ASSISTANT: under Protenix."))
        wiki = "can you use the nebula notebook to read the lab wiki"
        for n in range(6):
            body = f"USER: update wiki page {n} with the lab meeting notes and the notebook links."
            if n == 3:
                body += " Harish joined; we talked about many things, budgets, a protein assay, travel."
            add_chunk(self.index, "claude:wiki", n, wiki, chunk("claude:wiki", wiki, body))
        trace: list = []
        # Follow-ups run whenever the first results look weak; here they
        # always run, since what is tested is how their hits rank.
        from app.server import AppState

        with patch.object(AppState, "trajectory_search_needs_iteration", return_value=True):
            hits = self.state().trajectory_agentic_search(
                query="Harish protein", actor_id="owner", memory_scope="private", target_user_id=None,
                limit=5, trace=trace,
            )
        # The wiki title was searched as a follow-up (it matches every chunk
        # of that session), yet the session asked about stays first.
        self.assertIn(wiki, [step.get("query") for step in trace])
        refs = [hit["source_ref"] for hit in hits]
        self.assertEqual(refs[0], "claude:work")
        scores = {hit["source_ref"]: float(hit.get("match_score") or hit.get("score") or 0) for hit in hits}
        self.assertLess(scores.get("claude:wiki", 0.0), scores["claude:work"])

    def test_slow_lookups_run_only_when_the_index_finds_too_little(self) -> None:
        for name in ("a", "b"):
            add_chunk(self.index, f"claude:{name}", 0, "Notes",
                      chunk(f"claude:{name}", "Notes", "USER: the prior prectx motif list"))
        old = {"source_type": "trajectory", "source_ref": "claude:old", "title": "Old", "match_score": 9.0}
        for limit, slow in ((2, False), (5, True)):
            calls: list[str] = []

            def lookup(name, hits):
                return lambda **kw: calls.append(name) or [dict(hit) for hit in hits]

            def lexical(**kw):
                # "claude:a" is in the index, which has already matched its words.
                self.assertEqual(kw["only_refs"], {"claude:old"})
                return lookup("lexical", [old])()

            state = self.state()
            state.memory_store = SimpleNamespace(search=lookup("semantic", []),
                                                 lexical_trajectory_search=lexical,
                                                 session_refs=lambda: {"claude:a", "claude:old"})
            state.trajectory_lookup = SimpleNamespace(search=lookup("files", []))
            with patch.object(type(state), "trajectory_search_needs_iteration", return_value=True):
                hits = state.trajectory_agentic_search(
                    query="prior prectx motif", actor_id="owner", memory_scope="private", target_user_id=None,
                    limit=limit, depth="fast",
                )
            refs = {hit["source_ref"] for hit in hits}
            self.assertEqual(calls, ["semantic", "lexical", "files"] if slow else [])
            self.assertEqual(refs, {"claude:a", "claude:b"} | ({"claude:old"} if slow else set()))

    def test_only_the_given_chunks_are_scored(self) -> None:
        add_chunk(self.index, "claude:a", 0, "Notes", "USER: prectx motif bank, prectx motif bank, prectx motif")
        add_chunk(self.index, "claude:b", 0, "Notes", "USER: the prectx motif list")
        with self.index._connect() as conn:
            b_id = conn.execute("SELECT id FROM trajectory_chunks WHERE source_ref = 'claude:b'").fetchone()[0]
        refs = [hit["source_ref"] for hit in self.index.search(query="prectx motif", limit=5, chunk_ids={b_id})]
        self.assertEqual(refs, ["claude:b"])

    def test_a_chunk_matching_by_meaning_alone_counts_only_when_none_holds_the_words(self) -> None:
        add_chunk(self.index, "claude:words", 0, "Notes", "USER: the prectx motif list")
        add_chunk(self.index, "claude:meaning", 0, "Notes", "USER: deduplicate the sequence logos")
        with self.index._connect() as conn:
            ids = dict(conn.execute("SELECT source_ref, id FROM trajectory_chunks").fetchall())

        def every_candidate_is_close(index, query, *, limit, candidate_rowids=None):
            return [(rowid, 50.0) for rowid in sorted(candidate_rowids or [])]

        with patch.object(TrajectoryChunkIndex, "_vector_scores", every_candidate_is_close):
            both = self.index.search(query="prectx motif", limit=5, chunk_ids=set(ids.values()))
            alone = self.index.search(query="prectx motif", limit=5, chunk_ids={ids["claude:meaning"]})
        # A planner's guess finds chunks near the topic that hold none of the
        # asked words; next to chunks that do, they would crowd the list.
        self.assertEqual([hit["source_ref"] for hit in both], ["claude:words"])
        self.assertEqual([hit["source_ref"] for hit in alone], ["claude:meaning"])


class HyphenatedWordTest(unittest.TestCase):
    def test_a_hyphenated_word_matches_joined_or_by_its_parts(self) -> None:
        tokens = ["prectx", "motif", "clean-up", "300-motif"]
        self.assertEqual(matched_query_tokens(tokens, text_tokens("the motif cleanup")), {"motif", "clean-up"})
        self.assertEqual(matched_query_tokens(tokens, text_tokens("clean the prectx bank")), {"prectx", "clean-up"})
        self.assertEqual(matched_query_tokens(tokens, text_tokens("300 motifs")), set())
        self.assertEqual(matched_query_tokens(tokens, text_tokens("the 300 motif set")), {"motif", "300-motif"})

    def test_a_chunk_spelling_the_word_another_way_is_found(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            index = TrajectoryChunkIndex(db_path=str(Path(tmp) / "i.sqlite3"), model_name="unused",
                                         source_names=["claude"], max_files_per_tool=5)
            add_chunk(index, "claude:joined", 0, "Bank", "USER: prectx motif cleanup is done")
            add_chunk(index, "claude:spaced", 0, "Bank", "USER: we will clean the prectx motif bank")
            add_chunk(index, "claude:other", 0, "Bank", "USER: a prectx training run")
            # In the real index "prectx" and "motif" are in thousands of
            # chunks, so no rare word rescues a chunk missing the anchor.
            with patch.object(trajectory_index, "RARE_TOKEN_MAX_CHUNKS", 0):
                refs = {hit["source_ref"] for hit in index.search(query="prectx motif clean-up", mode="exact", limit=5)}
        # "clean-up" is a long word, so it anchors: before, only a chunk with
        # the hyphenated spelling could match at all.
        self.assertEqual(refs, {"claude:joined", "claude:spaced"})


if __name__ == "__main__":
    unittest.main()
