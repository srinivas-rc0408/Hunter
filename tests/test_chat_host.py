"""The dedicated host can chat while the desktop has relinquished the same token."""
import os
import unittest
from unittest.mock import patch

from _home import make_home, use
from jobhunter import assistant, bot, config, health
from jobhunter.cli import main
from _home import test_db as DB

HOME = make_home()


def setUpModule():
    use(HOME)


class HostedChat(unittest.TestCase):
    def test_single_receiver_and_host_identity(self):
        role = config.path("data", "service-role")
        self.addCleanup(role.unlink, missing_ok=True)
        role.write_text("desktop-remote\n")
        self.assertNotIn("jobhunter-bot.service", health.active_units())
        with patch.object(bot.requests, "get") as telegram, self.assertRaisesRegex(SystemExit, "chat host"):
            bot.run()
        telegram.assert_not_called()
        role.write_text("chat-host\n")
        self.assertIn("jobhunter-bot.service", health.active_units())
        self.assertNotIn("jobhunter-review.service", health.active_units())
        self.assertIn("chat server", bot.handle("/ping", DB(), chat="42"))

    def test_check_does_not_consume_updates_or_send(self):
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "dummy", "TELEGRAM_CHAT_ID": "42"}), \
                patch.object(bot.requests, "post") as post, patch.object(assistant, "_ask") as ask:
            post.return_value.json.return_value = {"ok": True, "result": {"id": 42}}
            ask.return_value = '{"answer":"Hello"}'
            main(["bot", "--check"])
            self.assertEqual([call.args[0].split("/")[-1] for call in post.call_args_list], ["getChat"])
            ask.return_value = None
            with self.assertRaisesRegex(SystemExit, "NVIDIA"):
                main(["bot", "--check"])
            post.return_value.json.return_value = {"ok": False}
            ask.reset_mock()
            with self.assertRaisesRegex(SystemExit, "Telegram"):
                main(["bot", "--check"])
            ask.assert_not_called()
