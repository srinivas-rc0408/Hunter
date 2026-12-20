"""Conversation tests through Telegram's message handler, with isolated saved jobs."""
import time
import unittest
from unittest.mock import patch

from _home import make_home, use
from jobhunter import bot
from _home import test_db as DB
from jobhunter.db import Job

HOME = make_home()


def setUpModule():
    use(HOME)


class Conversations(unittest.TestCase):
    def setUp(self):
        self.db = DB(HOME / "data" / (self._testMethodName + ".db"))
        self.addCleanup(self.db.c.close)
        self.job = Job("Backend Engineer", "Example Lab", "Bengaluru", description="Build FastAPI services using Docker.")
        self.db.upsert(self.job)
        self.db.set_score(self.job.id, 80, [], [], False)

    def say(self, q, chat="1", **kwargs):
        out = bot.handle(q, self.db, chat, **kwargs)
        return out if isinstance(out, str) else "\n".join(out)

    @patch("jobhunter.news.catch_up", return_value=["News"])
    def test_hi_shows_the_brief_and_followups_use_its_cards(self, _):
        self.say(f"mark {self.job.id[:8]} as rejected")
        self.assertIn("Morning brief", self.say(" HI "))
        self.assertIn("Nothing is waiting", self.say("yes"))
        self.assertEqual(self.db.get(self.job.id)["status"], "new")
        self.say("hi")
        self.assertIn("Example Lab", self.say("Tell me about the first role"))
        with patch("jobhunter.morning.build", side_effect=AssertionError("unexpected daily brief")), \
                patch("jobhunter.llm.chat", return_value='{"answer":"Hello!"}'):
            for message in ("hello", "hi there", "history", "/start", "/brief", "brief", "/today"):
                self.assertNotIn("Morning brief", self.say(message))

    def test_command_cancels_the_previous_change(self):
        self.say(f"mark {self.job.id[:8]} as rejected")
        self.say("/stats")
        self.assertIn("Nothing is waiting", self.say("yes"))
        self.assertEqual(self.db.get(self.job.id)["status"], "new")

    def test_company_question_uses_directory_alias_and_cites_source(self):
        info = {"description": "Business software", "source": "https://example.org/company"}
        with patch("jobhunter.companies.about", return_value=info):
            reply = self.say("What does Zoho Corporation do?")
        self.assertIn("Business software", reply)
        self.assertIn(info["source"], reply)
        with patch("jobhunter.companies.about", return_value={}):
            self.assertIn("https://zoho.com", self.say("What does Zoho do?"))

    def test_project_conversation(self):
        self.assertIn("AEGIS", self.say("Tell me about my projects"))
        self.assertIn("LangGraph", self.say("Explain the first project"))
        self.assertIn("Stack: Python", self.say("What stack did it use?"))
        with patch("jobhunter.llm.chat", return_value='{"lines":[]}'):
            self.assertIn("does not specify", self.say("How many customers does it have?"))

    def test_posting_and_matching_project(self):
        self.say("/top")
        self.assertIn("Build FastAPI services", self.say("Tell me about the first role"))
        out = self.say("Which of my projects fits this role?")
        self.assertIn("Geo Measure", out)
        self.assertIn("FastAPI", out)
        self.assertIn("Which posting", self.say("Which project fits this role?", chat="2"))

    def test_quoted_card_and_project_docs(self):
        self.assertIn("Example Lab", self.say("Give me all details", quoted=[self.job.id]))
        self.assertIn("JobHunter README", self.say("Explain the JobHunter project"))
        self.assertIn("AI/ML Engineer", self.say("Which roles am I targeting?"))

    def test_multiple_questions_are_answered_in_order(self):
        out = self.say("Which roles am I targeting?\nWhat projects are on my résumé?")
        self.assertLess(out.index("AI/ML Engineer"), out.index("AEGIS"))

    def test_command_menu_and_handlers_agree(self):
        from jobhunter.bot_views import COMMAND_MENU
        self.assertEqual(set(COMMAND_MENU), bot.KNOWN)
        with patch("jobhunter.bot.subprocess.Popen") as launch, patch("jobhunter.health.checks", return_value=[]):
            for command in COMMAND_MENU:
                with self.subTest(command=command):
                    reply = self.say("/" + command + "@TestBot")
                    self.assertTrue(reply.strip())
                    self.assertNotIn("Unknown command", reply)
        self.assertTrue(launch.called)

    def test_full_user_text_persists(self):
        from jobhunter import assistant
        assistant.ensure(self.db)
        msg = "Posting: <junior>\n" + "detail " * 250 + "remote only"
        assistant.remember(self.db, "1", "user", msg)
        self.assertEqual(assistant.history(self.db, "1")[-1], ("user", msg))

    def test_chat_retrieves_older_user_facts_after_reopening_database(self):
        import json

        from jobhunter import assistant

        with patch("jobhunter.llm.chat", return_value=None):
            self.assertIn("AI is busy", self.say("My Nimbus stipend target is ₹18500."))
        for _ in range(24):
            self.say("/ping")
        old = self.db
        self.db = DB(HOME / "data" / (self._testMethodName + ".db"))
        self.addCleanup(self.db.c.close)
        self.assertEqual(assistant.history(self.db, "1", 100)[0][1], "My Nimbus stipend target is ₹18500.")
        self.assertNotIn("Nimbus", " ".join(text for _, text in assistant.history(self.db, "1")))
        with patch("jobhunter.llm.chat", return_value=json.dumps({"answer": "Your target is ₹18500."})) as model:
            self.assertIn("₹18500", self.say("Can you remind me of my Nimbus stipend target?"))
            self.assertIn("My Nimbus stipend target is ₹18500.", model.call_args.args[1])
            self.assertEqual(self.say("Can you remind me of my Nimbus stipend target?", chat="2"), "not found")
            self.assertNotIn("My Nimbus stipend target is ₹18500.", model.call_args.args[1])
        self.assertIsNot(self.db.c, old.c)

    def test_memory_commands_quote_original_user_messages_without_calling_model(self):
        with patch("jobhunter.llm.chat", side_effect=AssertionError("unexpected model call")):
            self.assertIn("Saved", self.say("Remember that my interview project is <Atlas>."))
            self.assertIn("Saved", self.say("Remember that my interview project is now Borealis."))
            for query in ("What did I ask you to remember?", "What did I tell you about my interview project?"):
                reply = self.say(query)
                self.assertIn("&lt;Atlas&gt;", reply)
                self.assertLess(reply.index("&lt;Atlas&gt;"), reply.index("Borealis"))
                self.assertNotIn(query, self.say(query))
                self.assertIn("couldn't find", self.say(query, chat="2"))

    def test_ducky_recalls_its_own_reply_after_eight_days(self):
        with patch("jobhunter.llm.chat", side_effect=AssertionError("unexpected model call")):
            self.assertIn("Ducky", self.say("What is your name?"))
        with patch("jobhunter.llm.chat", return_value='{"answer":"Practice FastAPI routing."}'):
            self.assertIn("Practice FastAPI routing", self.say("What should I practice?"))
        self.db.c.execute("UPDATE chat_turns SET at=?", (time.time() - 8 * 86400,))
        self.db.c.commit()
        with patch("jobhunter.llm.chat", side_effect=AssertionError("unexpected model call")):
            self.assertIn("Practice FastAPI routing", self.say("What did you tell me about FastAPI?"))
            self.assertIn("couldn't find", self.say("What did you tell me about FastAPI?", chat="2"))

    def test_tell_me_about_a_general_topic_goes_to_ducky(self):
        with patch("jobhunter.bot._link_report", side_effect=AssertionError("unexpected company lookup")), \
                patch("jobhunter.llm.chat", return_value='{"answer":"Dark matter is inferred from gravity."}'):
            self.assertIn("inferred from gravity", self.say("Tell me about dark matter"))

    def test_more_survives_reopening_and_skips_closed_jobs(self):
        from jobhunter import assistant

        for title in ("Closing Engineer", "Remaining Engineer"):
            self.db.upsert(Job(title, "Page Labs", "Bengaluru"))
        jobs = self.db.query(limit=10)
        shown, closed, remaining = jobs
        assistant._cards(self.db, {"chat": "1"}, [shown, closed, remaining], "Test page", 1)
        self.db.set_status(closed["id"], "expired")
        self.db = DB(self.db.path)
        self.addCleanup(self.db.c.close)
        reply = self.say("more")
        self.assertIn(remaining["title"], reply)
        self.assertNotIn(closed["title"], reply)
