import unittest

from app.semantic_memory import LocalEmbedder


class FakeFactory:
    """Stands in for SentenceTransformer: records each call's keyword
    arguments and fails the ones listed in ``fail``."""

    def __init__(self, fail):
        self.fail = fail
        self.calls = []

    def __call__(self, name, **kwargs):
        self.calls.append(kwargs)
        mode = (
            "local" if kwargs.get("local_files_only")
            else "anonymous" if kwargs.get("token") is False
            else "token"
        )
        if mode in self.fail:
            raise OSError(f"{mode} failed")
        return mode


class EmbedderLoadingTests(unittest.TestCase):
    def open(self, fail):
        factory = FakeFactory(fail)
        return LocalEmbedder("org/model")._open_model(factory, "cpu"), factory

    def test_cached_model_loads_without_network(self):
        model, factory = self.open(fail=set())
        self.assertEqual(model, "local")
        self.assertEqual(len(factory.calls), 1)

    def test_missing_model_downloads_without_stored_token(self):
        model, factory = self.open(fail={"local"})
        self.assertEqual(model, "anonymous")
        self.assertIs(factory.calls[1]["token"], False)

    def test_private_model_falls_back_to_stored_token(self):
        model, factory = self.open(fail={"local", "anonymous"})
        self.assertEqual(model, "token")
        self.assertNotIn("token", factory.calls[2])

    def test_all_failing_reports_the_anonymous_error(self):
        with self.assertRaisesRegex(OSError, "anonymous failed"):
            self.open(fail={"local", "anonymous", "token"})


if __name__ == "__main__":
    unittest.main()
