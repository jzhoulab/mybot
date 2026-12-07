"""A thread whose last reply from mybot was an error gets a follow-up: the
question is asked again on a backoff and the answer posted in that thread."""
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.followups import FollowUps  # noqa: E402


class Clock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self):
        return self.t


class FollowUpsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.clock = Clock()
        self.q = FollowUps(Path(tmp.name) / "followups.json", clock=self.clock)

    def test_retried_on_a_backoff(self):
        self.q.add("C1:100", {"ask": {"message": "where is the code?"}})
        self.assertEqual(self.q.due(), [])
        self.clock.t += 301
        [(key, item)] = self.q.due()
        self.assertEqual((key, item["ask"]["message"]), ("C1:100", "where is the code?"))
        self.q.failed_again("C1:100")
        self.clock.t += 301
        self.assertEqual(self.q.due(), [])          # second wait is 10 min
        self.clock.t += 300
        self.assertEqual(len(self.q.due()), 1)

    def test_an_answer_in_the_thread_cancels_it(self):
        self.q.add("C1:100", {"ask": {}})
        self.q.drop("C1:100")
        self.clock.t += 4000
        self.assertEqual(self.q.due(), [])

    def test_the_latest_question_in_a_thread_wins(self):
        self.q.add("C1:100", {"ask": {"message": "first"}})
        self.q.add("C1:100", {"ask": {"message": "second"}})
        self.clock.t += 301
        self.assertEqual([i["ask"]["message"] for _, i in self.q.due()], ["second"])

    def test_given_up_after_a_day(self):
        self.q.add("C1:100", {"ask": {}})
        self.clock.t += 25 * 3600
        [(key, item)] = self.q.due()
        self.assertTrue(item["expired"])
        self.assertEqual(self.q.pending(), {})

    def test_the_file_is_private(self):
        self.q.add("C1:100", {"ask": {"message": "x"}})
        self.assertEqual(stat.S_IMODE(os.stat(self.q.path).st_mode), 0o600)


class SlackLoopTest(unittest.TestCase):
    def test_answer_lands_in_the_thread_mentioning_the_asker(self):
        try:
            from app import slack_bridge
        except ImportError as exc:  # slack_bolt missing
            self.skipTest(str(exc))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        clock = Clock()
        queue = FollowUps(Path(tmp.name) / "f.json", clock=clock)
        queue.add("C1:100.1", {"ask": {"message": "where is the alphagenome code?"}, "channel_id": "C1",
                                "is_dm": False, "thread_ts": "100.1", "user_id": "U9"})
        clock.t += 301
        posted = []
        api = SimpleNamespace(chat=lambda **kw: {"text": "It's in ~/Code/alphagenome."})
        bridge = SimpleNamespace(follow_ups=queue, api=api, channel_available=lambda *a: True)
        app = SimpleNamespace(client=SimpleNamespace(chat_postMessage=lambda **kw: posted.append(kw)))

        class Stop(Exception):
            pass

        with mock.patch.object(slack_bridge.time, "sleep", side_effect=[None, Stop()]), \
                mock.patch.object(slack_bridge.log, "info"):  # keep it out of logs/slack.log
            with self.assertRaises(Stop):
                slack_bridge.follow_up_loop(app, bridge)
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0]["thread_ts"], "100.1")
        self.assertTrue(posted[0]["text"].startswith("<@U9> Following up"))
        self.assertIn("~/Code/alphagenome", posted[0]["text"])
        self.assertEqual(queue.pending(), {})

    def test_still_failing_waits_longer(self):
        try:
            from app import slack_bridge
        except ImportError as exc:
            self.skipTest(str(exc))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        clock = Clock()
        queue = FollowUps(Path(tmp.name) / "f.json", clock=clock)
        queue.add("D1:dm", {"ask": {}, "channel_id": "D1", "is_dm": True, "thread_ts": None, "user_id": "U9"})
        clock.t += 301

        def fail(**kw):
            raise RuntimeError("mybot's answer engine is signed out")

        bridge = SimpleNamespace(follow_ups=queue, api=SimpleNamespace(chat=fail), channel_available=lambda *a: True)
        app = SimpleNamespace(client=SimpleNamespace(chat_postMessage=lambda **kw: self.fail("posted")))

        class Stop(Exception):
            pass

        with mock.patch.object(slack_bridge.time, "sleep", side_effect=[None, Stop()]), \
                mock.patch.object(slack_bridge.log, "info"):
            with self.assertRaises(Stop):
                slack_bridge.follow_up_loop(app, bridge)
        self.assertEqual(queue.pending()["D1:dm"]["attempts"], 1)


if __name__ == "__main__":
    unittest.main()
