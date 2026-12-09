"""Conversation tests through Telegram's message handler, with isolated saved jobs."""
import unittest
from unittest.mock import patch

from _home import make_home, use
from jobhunter import bot
from jobhunter.db import DB, Job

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
