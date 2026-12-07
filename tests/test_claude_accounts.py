"""mybot moves its Claude runs to another signed-in account with room when
the one in use has expired or hit its limit — as hop does for sessions."""
import json
import logging
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import claude_accounts  # noqa: E402
from app.claude_accounts import ClaudeAccounts, NoClaudeAccount, Reading  # noqa: E402
from app.server import ProviderClient, engine_failure_kind, engine_failure_message  # noqa: E402

# The module logs to mybot.server, whose handler writes logs/server.log: keep
# these made-up accounts out of the real log.
claude_accounts.log = logging.getLogger("tests.claude_accounts")
claude_accounts.log.addHandler(logging.NullHandler())
claude_accounts.log.propagate = False

EXPIRED = "Claude CLI failed (exit 1). Failed to authenticate: OAuth session expired and could not be refreshed"
LIMIT = "Claude CLI failed (exit 1). You've hit your usage limit · resets 3pm"
NOW = 1_800_000_000.0


class Clock:
    def __init__(self):
        self.t = NOW

    def __call__(self):
        return self.t


def reading(email, used=0.0, *, logged_in=True, expired=False, scoped=None, known=True):
    meters = [{"percent": used, "resets_at": NOW + 86400, "model": ""}]
    if scoped:
        meters.append({"percent": scoped[1], "resets_at": NOW + 86400, "model": scoped[0]})
    return Reading(at=NOW, logged_in=logged_in, email=email, expires_at=(NOW - 1 if expired else NOW + 86400),
                   meters=meters if known else [], usage_known=known)


class Fixture:
    def __init__(self, readings, *, current=".claude_a", excluded=(), test=None):
        self.tmp = tempfile.TemporaryDirectory()
        if test:
            test.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        for name, marker in ((".claude", None), (".claude_a", "projects"), (".claude_b", ".claude.json"),
                             (".claude_c", "projects"), (".claude2", "projects"), (".claude-science", None)):
            (self.home / name).mkdir()
            if marker == "projects":
                (self.home / name / "projects").mkdir()
            elif marker:
                (self.home / name / marker).write_text("{}")
        (self.home / ".hop2").mkdir()
        (self.home / ".hop2" / "accounts.json").write_text(json.dumps(
            {"excluded": [str(self.home / e) for e in excluded]}))
        self.read_count = {}

        def reader(account):
            self.read_count[account.name] = self.read_count.get(account.name, 0) + 1
            return readings.get(account.name, reading("", logged_in=False))

        self.clock = Clock()
        self.pool = ClaudeAccounts("claude", home=self.home, preferred=str(self.home / current),
                                   clock=self.clock, reader=reader)
        self.provider = ProviderClient.__new__(ProviderClient)
        self.provider.claude_accounts = self.pool

    def names(self, model="opus"):
        return [p.name for p in self.pool.candidates(model)]


class DiscoverTest(unittest.TestCase):
    def test_accounts_are_login_roots_not_every_claude_folder(self):
        f = Fixture({}, excluded=(".claude_c",), test=self)
        names = [p.name for p in f.pool.discover()]
        self.assertEqual(names, [".claude", ".claude2", ".claude_a", ".claude_b"])  # no -science, no excluded _c

    def test_default_root_unsets_the_variable(self):
        f = Fixture({}, test=self)
        self.assertEqual(f.pool.env_for(f.home / ".claude"), {"CLAUDE_CONFIG_DIR": None})
        self.assertEqual(f.pool.env_for(f.home / ".claude_b"), {"CLAUDE_CONFIG_DIR": str(f.home / ".claude_b")})


class RotationTest(unittest.TestCase):
    def setUp(self):
        self.f = Fixture({
            ".claude_a": reading("a@x"),
            ".claude_b": reading("b@x", used=40),
            ".claude_c": reading("c@x", used=95),            # too close to its limit
            ".claude2": reading("2@x", expired=True),         # login expired
            ".claude": reading("b@x", used=10),               # same login as _b
        }, test=self)

    def test_the_account_in_use_goes_first_without_reading_anyone(self):
        first = next(self.f.pool.candidates("opus"))
        self.assertEqual(first.name, ".claude_a")
        self.assertEqual(self.f.read_count, {})

    def test_after_a_failure_the_most_room_wins_and_bad_ones_are_skipped(self):
        self.f.pool.report_failure(self.f.home / ".claude_a", "auth", "opus")
        # ~/.claude and _b are one login: listed once (the one with more room)
        self.assertEqual(self.f.names(), [".claude"])

    def test_provider_moves_on_and_stays_where_it_worked(self):
        calls = []

        def run(env):
            calls.append(env["CLAUDE_CONFIG_DIR"])
            if env["CLAUDE_CONFIG_DIR"] == str(self.f.home / ".claude_a"):
                raise RuntimeError(EXPIRED)
            return {"text": "ok"}

        self.assertEqual(self.f.provider.on_claude_account("opus", run), {"text": "ok"})
        self.assertEqual(calls, [str(self.f.home / ".claude_a"), None])  # None: the default root
        self.assertEqual(self.f.pool.current, self.f.home / ".claude")
        self.assertEqual(next(self.f.pool.candidates("opus")), self.f.home / ".claude")

    def test_every_account_failing_names_each(self):
        def run(env):
            raise RuntimeError(EXPIRED if env["CLAUDE_CONFIG_DIR"] else LIMIT)

        with self.assertRaises(NoClaudeAccount) as ctx:
            self.f.provider.on_claude_account("opus", run)
        detail = str(ctx.exception)
        self.assertIn(".claude_a (signed out)", detail)
        self.assertIn(".claude (usage limit)", detail)
        owner = engine_failure_message(detail, for_owner=True)
        self.assertIn(".claude_a (signed out)", owner)
        self.assertNotIn("{", engine_failure_message(detail, for_owner=False, owner="Jian"))

    def test_other_errors_are_not_retried_elsewhere(self):
        calls = []

        def run(env):
            calls.append(env)
            raise RuntimeError("Claude CLI failed (exit 2). segfault")

        with self.assertRaises(RuntimeError):
            self.f.provider.on_claude_account("opus", run)
        self.assertEqual(len(calls), 1)

    def test_an_answer_already_streaming_is_not_repeated(self):
        calls = []

        def run(env):
            calls.append(env)
            raise RuntimeError(LIMIT)

        with self.assertRaises(RuntimeError):
            self.f.provider.on_claude_account("opus", run, streamed=lambda: True)
        self.assertEqual(len(calls), 1)

    def test_a_set_aside_login_is_tried_again_later(self):
        self.f.pool.report_failure(self.f.home / ".claude_a", "auth", "opus")
        self.f.clock.t += 31 * 60
        self.assertEqual(self.f.names()[0], ".claude_a")


class ScopedLimitTest(unittest.TestCase):
    def test_a_model_week_used_up_only_blocks_that_model(self):
        f = Fixture({".claude_a": reading("a@x"), ".claude_b": reading("b@x", used=20, scoped=("Fable", 100))}, test=self)
        f.pool.report_failure(f.home / ".claude_a", "usage", "claude-fable-5-2")
        self.assertEqual(f.names("claude-fable-5-2"), [])
        self.assertEqual(f.names("opus")[0], ".claude_a")  # a's Fable limit doesn't bench its Opus

    def test_usage_failures_classify(self):
        self.assertEqual(engine_failure_kind("Claude CLI failed (exit 1). You're out of usage credits for Fable"), "usage")


if __name__ == "__main__":
    unittest.main()
