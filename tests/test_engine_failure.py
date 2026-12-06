"""When the answer engine fails, the asker gets one plain sentence — never the
CLI's JSON dump — and the owner is told how to fix it."""
import io
import json
import os
import sys
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.server import engine_failure_kind, engine_failure_message  # noqa: E402

# What the Claude CLI printed on Dec 6 2026 when its login had expired.
EXPIRED = (
    'Claude CLI failed (exit 1). Failed to authenticate: OAuth session expired and could not be refreshed '
    'stderr= stdout={"duration_api_ms":0,"session_id":"6d799270-e3fd-4aa4-aac8-abd99ba61e19",'
    '"terminal_reason":"api_error","is_error":true,"num_turns":1,'
    '"result":"Failed to authenticate: OAuth session expired and could not be refreshed","type":"result"}'
)


class EngineFailureTest(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual(engine_failure_kind(EXPIRED), "auth")
        self.assertEqual(engine_failure_kind("Antigravity CLI failed (exit 1). Individual quota reached"), "usage")
        self.assertEqual(engine_failure_kind("Claude CLI failed (exit 1). You've hit your usage limit"), "usage")
        self.assertEqual(engine_failure_kind("Claude CLI failed (exit 2). segfault"), "other")

    def test_teammate_reads_one_sentence(self):
        text = engine_failure_message(EXPIRED, for_owner=False, owner="Jian")
        self.assertEqual(text, "mybot's answer engine is signed out, so it can't answer until Jian signs it back in.")
        for leak in ("{", "session_id", "stdout", "OAuth"):
            self.assertNotIn(leak, text)
        other = engine_failure_message('Claude CLI failed (exit 2). stdout={"session_id":"x"}', for_owner=False)
        self.assertNotIn("session_id", other)

    def test_owner_is_told_which_login_to_renew(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(Path.home() / ".claude2")}):
            text = engine_failure_message(EXPIRED, for_owner=True)
        self.assertIn("~/.claude2", text)
        self.assertIn("/login", text)
        self.assertNotIn("{", text)


class BridgeErrorTest(unittest.TestCase):
    def test_discord_bridge_passes_the_servers_sentence_not_the_body(self):
        try:
            from app import discord_bridge
        except ImportError as exc:  # discord.py missing
            self.skipTest(str(exc))
        body = json.dumps({"ok": False, "error": "mybot's answer engine is signed out, so it can't answer until Jian signs it back in.",
                           "error_kind": "auth"}).encode()
        api = discord_bridge.ChatbotApi.__new__(discord_bridge.ChatbotApi)
        api.config = SimpleNamespace(chatbot_base_url="http://127.0.0.1:1", request_timeout_seconds=5)
        err = urllib.error.HTTPError("http://x/chat", 502, "Bad Gateway", {}, io.BytesIO(body))
        with mock.patch.object(discord_bridge.urllib.request, "urlopen", side_effect=err), \
                mock.patch.object(discord_bridge, "authorize", lambda request: None):
            with self.assertRaises(RuntimeError) as ctx:
                api._post_json("/chat", {})
        self.assertEqual(str(ctx.exception),
                         "mybot's answer engine is signed out, so it can't answer until Jian signs it back in.")


if __name__ == "__main__":
    unittest.main()
