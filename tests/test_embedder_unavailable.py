"""When the embedding model can't load (expired Hugging Face sign-in, offline,
cache cleared), indexing keeps the text and search answers from keyword
matches instead of failing; the embedder backs off rather than retrying the
Hub for every batch."""

from __future__ import annotations

import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from app.semantic_memory import LocalEmbedder
from app.trajectory_index import ChunkDraft, TrajectoryChunkIndex


def draft(n: int, text: str) -> ChunkDraft:
    return ChunkDraft(
        source_ref="claude:s1", source_name="claude", session_id="s1", chunk_index=n,
        title="t", cwd="/w", updated_at=f"2026-12-14T00:00:{n:02d}Z", file_path="/nonexistent",
        event_start=0, event_end=1, char_start=0, char_end=1, text=text, metadata={},
    )


def broken_encode(texts, *, prefix):
    raise OSError("401 Client Error ... OAuth token has expired")


class IndexWithoutModelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.index = TrajectoryChunkIndex(
            db_path=str(Path(self.tmp.name) / "index.sqlite3"),
            model_name="unused",
            source_names=["claude"],
            max_files_per_tool=5,
        )
        self.index.embedder.encode = broken_encode

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_drafts_keep_their_text_without_vectors(self):
        drafts = [draft(0, "nucleosome helical periodicity"), draft(1, "linker spacing")]
        self.assertEqual(self.index._embeddings_for_drafts(drafts, include_vectors=True), [[], []])

    def test_search_answers_from_keywords(self):
        drafts = [draft(0, "nucleosome helical periodicity"), draft(1, "linker spacing")]
        with self.index._connect() as conn:
            self.index._insert_drafts(conn, drafts, [[], []], indexed_at="2026-12-14T00:01:00Z")
        hits = self.index.search(query="helical periodicity", limit=5)
        self.assertTrue(hits)
        self.assertEqual(hits[0]["source_ref"], "claude:s1")


class EmbedderBackoffTests(unittest.TestCase):
    def setUp(self) -> None:
        fake = types.ModuleType("sentence_transformers")
        fake.SentenceTransformer = object
        patcher = mock.patch.dict(sys.modules, {"sentence_transformers": fake})
        patcher.start()
        self.addCleanup(patcher.stop)
        env = mock.patch.dict("os.environ", {"EMBEDDING_THREADS": "0"})
        env.start()
        self.addCleanup(env.stop)

    def test_failed_load_is_remembered_then_retried(self):
        embedder = LocalEmbedder("org/model")
        calls = []

        def failing_open(factory, device):
            calls.append(device)
            raise OSError("401 Client Error\nOAuth token has expired")

        embedder._open_model = failing_open
        clock = [1000.0]
        with mock.patch("app.semantic_memory.time.monotonic", lambda: clock[0]), \
                mock.patch("builtins.print"):
            with self.assertRaises(OSError):
                embedder.encode(["x"], prefix="query")
            self.assertIn("OAuth token has expired", embedder.load_error)
            with self.assertRaisesRegex(RuntimeError, "unavailable"):
                embedder.encode(["x"], prefix="query")
            self.assertEqual(len(calls), 1)  # no second trip to the Hub
            clock[0] += LocalEmbedder.LOAD_RETRY_SECONDS + 1
            with self.assertRaises(OSError):
                embedder.encode(["x"], prefix="query")
            self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
