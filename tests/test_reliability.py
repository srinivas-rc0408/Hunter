"""Recovery and review regressions through the real SQLite and command paths."""
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

from _home import make_home, use
from jobhunter import bot, chat_memory, config, delivery, news, resume_profile
from _home import test_db as DB
from jobhunter.util import IST

HOME = make_home()


def setUpModule():
    use(HOME)


class Recovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "jobs.db"
        self.db = DB(self.path)
        self.addCleanup(self.db.c.close)

    def test_bot_closes_owned_connections_even_after_handler_failures(self):
        import sqlite3
        for failure in (False, True):
            connection = DB(self.path)
            with patch.object(bot, "DB", return_value=connection), patch("threading.Thread"), \
                    patch.object(bot, "handle", side_effect=ValueError("broken") if failure else None,
                                 return_value="reply"), patch.object(bot, "send", return_value=True):
                bot._reply("api", "one", "/ping")
            with self.assertRaises(sqlite3.ProgrammingError):
                connection.c.execute("SELECT 1")
        connection = DB(self.path)
        with patch.object(bot, "DB", return_value=connection), \
                patch("jobhunter.urgent.tick", side_effect=ValueError("broken")):
            bot._tick()
        with self.assertRaises(sqlite3.ProgrammingError):
            connection.c.execute("SELECT 1")

    def test_failed_page_survives_restart_and_only_then_checkpoints(self):
        delivery.enqueue(self.db, "one", ["first", "second", "third"], "2026-12-16T12:00:00+05:30")
        sent = []
        def send(text, markup):
            sent.append(text)
            return text == "first"
        self.assertFalse(delivery.drain(self.db, "one", send))
        self.assertEqual(sent, ["first", "second"])
        self.assertFalse(self.db.c.execute("SELECT 1 FROM events WHERE kind='brief_sent'").fetchone())
        other = DB(self.path)
        self.addCleanup(other.c.close)
        self.assertFalse(delivery.drain(other, "one", lambda text, markup: self.fail("backoff ignored")))
        with other.c:
            other.c.execute("UPDATE telegram_outbox SET retry_at=0")
        self.assertTrue(delivery.drain(other, "one", lambda text, markup: sent.append(text) or True))
        self.assertEqual(sent, ["first", "second", "second", "third"])
        delivery.drain(other, "one", lambda text, markup: self.fail("duplicate"))
        self.assertEqual(other.c.execute("SELECT count(*) FROM events WHERE kind='brief_sent'").fetchone()[0], 1)

    def test_concurrent_drain_respects_lease_and_crash_lease_expires(self):
        delivery.enqueue(self.db, "one", ["reply"])
        other = DB(self.path)
        self.addCleanup(other.c.close)
        def send(text, markup):
            self.assertFalse(delivery.drain(other, "one", lambda _, markup: self.fail("duplicate delivery")))
            return True
        self.assertTrue(delivery.drain(self.db, "one", send))
        delivery.enqueue(self.db, "one", ["after crash"])
        with self.db.c:
            self.db.c.execute("UPDATE telegram_outbox SET lease='dead', leased_until=1")
        self.assertTrue(delivery.drain(other, "one", lambda _, markup: True))

    def test_queued_confirmation_keeps_original_action_and_long_text(self):
        chat_memory.ensure(self.db)
        with self.db.c:
            self.db.c.execute("INSERT INTO chat_pending VALUES ('one',1,'skip','{}','old action')")
        delivery.enqueue(self.db, "one", ["I'll skip the old job. Tap ✅ Confirm"])
        with self.db.c:
            self.db.c.execute("UPDATE chat_pending SET at=2")
        captured = []
        delivery.drain(self.db, "one", lambda body, markup: captured.append(markup) or True)
        self.assertEqual(captured[0]["inline_keyboard"][0][0]["callback_data"], "c:yes:1.0")
        text = "<&> " * 3000
        import html
        delivery.enqueue(self.db, "one", [html.escape(text)])
        parts = [row[0] for row in self.db.c.execute("SELECT body FROM telegram_outbox ORDER BY id")]
        self.assertEqual("".join(html.unescape(part) for part in parts), text)
        self.assertTrue(all(len(part) <= 3800 for part in parts))

    def test_memory_controls_are_scoped_and_not_remembered(self):
        bot.handle("remember that my skill is Rust", self.db, "one")
        bot.handle("remember that my skill is Go", self.db, "two")
        ident = self.db.c.execute("SELECT rowid FROM chat_turns WHERE chat='one' AND role='user'").fetchone()[0]
        delivery.enqueue(self.db, "one", ["Old Rust reply"])
        bot.handle(f"/memory correct {ident} remember that my skill is Python", self.db, "one")
        export = "\n".join(bot.handle("/memory export", self.db, "one"))
        self.assertIn("Python", export)
        self.assertNotIn("Rust", export)
        self.assertNotIn("/memory", export)
        self.assertIn("No remembered", bot.handle(f"/memory forget {ident}", self.db, "two"))
        bot.handle("/memory forget all", self.db, "one")
        self.assertEqual(chat_memory.history(self.db, "one"), [])
        self.assertTrue(chat_memory.history(self.db, "two"))
        self.assertFalse(self.db.c.execute("SELECT 1 FROM telegram_outbox WHERE chat='one'").fetchone())

    def test_archive_survives_feed_failure_and_keeps_fetch_time(self):
        start = dt.datetime(2026, 12, 14, tzinfo=IST)
        end = start + dt.timedelta(days=1)
        story = news.Story("Archived headline", "https://example.org/archive", start, "Publisher")
        with patch("jobhunter.db.DB", side_effect=lambda: DB(self.path)):
            news.archive("Hacker News", [story], start, end)
            before = self.db.c.execute("SELECT fetched_at FROM news_archive").fetchone()[0]
            news.archive("Hacker News", [story], start, end)
            self.assertEqual(self.db.c.execute("SELECT fetched_at FROM news_archive").fetchone()[0], before)
            with patch.object(news, "_hn", side_effect=requests.Timeout), patch.object(news, "_get", side_effect=requests.Timeout):
                result = news.digest(start, end)
            self.assertIn("Archived headline", "\n".join(result))
            self.assertFalse(result.complete)
            self.assertEqual(news.archive("Hacker News", [], end, end + dt.timedelta(days=1)), [])


class ProfileReview(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        (self.home / "config").mkdir()
        (self.home / "config" / "resume.pdf").write_bytes(b"first PDF")
        patcher = patch.object(config, "home", return_value=self.home)
        patcher.start()
        self.addCleanup(patcher.stop)
        config.reload()
        self.addCleanup(config.reload)
        self.source = "Jane\nSkills: Python\nNew project\nBuilt a Python tool."
        self.proposal = {"resume": {"projects": [{"name": "New project", "bullets": ["Built a Python tool."],
                                                "stack": ["Python"]}]},
                         "profile": {"name": "Jane", "skills": {"technical": ["Python"]}}}

    def test_legacy_pdf_requires_review_before_using_yaml_facts(self):
        self.assertEqual(resume_profile.read(), {})
        self.assertTrue(resume_profile.pending())
        self.assertEqual(resume_profile.overlay("resume", {"summary": "Old facts"}), {})
        profile = resume_profile.overlay("profile", {"skills": {"technical": ["Old skill"]}})
        self.assertEqual(profile["skills"], {})
        (self.home / "config" / "resume.pdf").unlink()
        self.assertFalse(resume_profile.pending())
        self.assertEqual(resume_profile.overlay("resume", {"summary": "Original"}), {"summary": "Original"})

    def test_review_approval_publishes_once_and_rejects_stale_pdf(self):
        resume_profile.uploaded()
        self.assertTrue(resume_profile.pending())
        with patch("jobhunter.resumes.active_text", return_value=self.source), \
                patch("jobhunter.llm.chat", return_value=json.dumps(self.proposal)):
            review = "\n".join(resume_profile.command("review"))
        self.assertIn("New project", review)
        self.assertEqual(config.cfg("resume"), {})
        state = resume_profile.read()
        self.assertIn("No matching", resume_profile.command("approve wrong"))
        self.assertIn("Approved", resume_profile.command("approve " + state["code"]))
        self.assertFalse(resume_profile.pending())
        self.assertEqual(config.cfg("resume")["projects"][0]["name"], "New project")
        from jobhunter.resume_pdf import master
        self.assertEqual(master(), config.cfg("resume"))
        self.assertEqual(config.cfg("profile")["skills"], {"technical": ["Python"]})
        (self.home / "config" / "resume.pdf").write_bytes(b"second PDF")
        self.assertTrue(resume_profile.pending())
        self.assertEqual(config.cfg("resume"), {})
        with self.assertRaisesRegex(ValueError, "/profile review"):
            master()
        self.assertIn("No matching", resume_profile.command("approve " + state["code"]))

    def test_extraction_rejects_invention_types_and_unavailable_model(self):
        for raw in ("[]", '{"resume":{},"profile":{}}', json.dumps({**self.proposal, "unexpected": "x"}),
                    json.dumps(self.proposal).replace("Python", "Kubernetes")):
            with self.assertRaises((ValueError, TypeError)):
                resume_profile.validate(raw, self.source)
        with patch("jobhunter.resumes.active_text", return_value=self.source), patch("jobhunter.llm.chat", return_value=None):
            self.assertIn("not replaced", resume_profile.command("review"))
        self.assertTrue(resume_profile.pending())
        self.assertNotIn("approved", resume_profile.read())

    def test_backup_restores_profile_queue_memory_and_archive(self):
        from jobhunter import ops
        resume_profile.uploaded()
        approved = resume_profile.validate(json.dumps(self.proposal), self.source)
        resume_profile.write({"approved": approved, "approved_sha": resume_profile.fingerprint()})
        db = DB()
        self.addCleanup(db.c.close)
        chat_memory.ensure(db)
        chat_memory.remember(db, "one", "user", "remember Python")
        delivery.enqueue(db, "one", ["pending"])
        start = dt.datetime(2026, 12, 14, tzinfo=IST)
        news.archive("Hacker News", [news.Story("Saved news", "https://example.org/saved", start, "Publisher")],
                     start, start + dt.timedelta(days=1))
        (self.home / "data" / "resume-versions.json").write_text('[{"v":1}]')
        (self.home / "config" / "resume.yaml").write_text("summary: Original source facts\n")
        backup_path = self.home / "backups"
        backup_path.mkdir()
        with patch.object(ops, "env", return_value="test-only-key"), patch.object(ops, "backup_dir", return_value=backup_path):
            backup = ops.backup()
            restored = self.home / "restored"
            with patch.object(config, "home", return_value=restored):
                ops.restore(str(backup))
                restored_db = DB()
                self.addCleanup(restored_db.c.close)
                self.assertEqual(restored_db.c.execute("SELECT body FROM telegram_outbox").fetchone()[0], "pending")
                self.assertEqual(chat_memory.history(restored_db, "one"), [("user", "remember Python")])
                self.assertTrue((restored / "data" / "resume-profile.json").exists())
                self.assertTrue((restored / "data" / "resume-versions.json").exists())
                self.assertEqual(resume_profile.read()["approved"], approved)
                self.assertFalse(resume_profile.pending())
                self.assertEqual(restored_db.c.execute("SELECT title FROM news_archive").fetchone()[0], "Saved news")
                self.assertEqual((restored / "config" / "resume.yaml").read_text(),
                                 "summary: Original source facts\n")
                self.assertEqual(restored_db.c.execute("PRAGMA integrity_check").fetchone()[0], "ok")
