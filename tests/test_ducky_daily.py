"""Date-bounded news and active résumé through Telegram's entry points."""
import datetime as dt
import unittest
from unittest.mock import MagicMock, Mock, patch

import requests
from reportlab.pdfgen import canvas

from _home import make_home, use
from jobhunter import bot, news
from _home import test_db as DB
from jobhunter.db import Job
from jobhunter.util import IST

HOME = make_home()


def setUpModule():
    use(HOME)


class DuckyDaily(unittest.TestCase):
    def test_dated_news_filters_ist_boundaries_and_reports_failures(self):
        db = DB(HOME / "data" / "dated.db")
        start = dt.datetime(2026, 12, 15, tzinfo=IST)
        end = start + dt.timedelta(days=1)

        def story(title, at):
            return news.Story(title, "https://example.org/article", at.astimezone(dt.timezone.utc), "Hacker News")

        with patch.object(news, "_hn", return_value=[
            story("Yesterday leak", start - dt.timedelta(seconds=1)),
            story("Midnight <article>", start),
            story("Duplicated link", start + dt.timedelta(hours=3)),
            story("Tomorrow leak", end),
        ]) as hn, patch.object(news, "_get", side_effect=requests.Timeout), patch.object(
                news, "now", return_value=end + dt.timedelta(hours=12)):
            response = bot.handle("Ducky, news 15 December 2026", db=db, chat="news")
            self.assertFalse(response.complete)
            reply = "\n".join(response)
            self.assertIn('href="https://example.org/article">Midnight &lt;article&gt;</a>', reply)
            for title in ("Yesterday leak", "Tomorrow leak", "Duplicated link"):
                self.assertNotIn(title, reply)
            self.assertIn("Unavailable sources", reply)
            hn.assert_called_once_with(start, end)
        with patch.object(news, "digest") as digest:
            self.assertIn("future", news.command("2027-01-01", at=end))
            self.assertIn("YYYY-MM-DD", news.command("2026-02-30", at=end))
            digest.assert_not_called()

    def test_hi_catches_up_to_last_delivered_brief(self):
        db = DB(HOME / "data" / "catch-up.db")
        at = dt.datetime(2026, 12, 16, 12, tzinfo=IST)
        checkpoint = at - dt.timedelta(days=3)
        db.c.execute("INSERT INTO events VALUES ('', ?, 'brief_sent', 'telegram-hi')", (checkpoint.isoformat(),))
        db.c.execute("INSERT INTO events VALUES ('sample', ?, 'interview', '')",
                     ((checkpoint + dt.timedelta(hours=1)).isoformat(),))
        db.c.commit()
        with patch("jobhunter.morning.now", return_value=at), patch.object(news, "now", return_value=at), \
                patch.object(news, "digest", return_value=["Headlines"]) as digest:
            reply = "\n".join(bot.handle("hi", db=db, chat="catch-up"))
        self.assertIn("Tracker activity", reply)
        self.assertIn("Headlines", reply)
        digest.assert_called_once_with(checkpoint, at, compact=True)

    def test_pdf_upload_replaces_matching_evidence_and_reads_third_page(self):
        db = DB(HOME / "data" / "resume-chat.db")
        for term in ("Terraform", "OpenTelemetry"):
            db.upsert(Job(f"{term} engineer", f"{term} Labs", "Bengaluru", url=f"https://example.org/{term}",
                          description=f"Experience with {term} is required."))
        self.assertIn("Ducky", bot.handle("Ducky", db=db, chat="resume"))

        def upload(skill):
            path = HOME / "data" / f"{skill}.pdf"
            pdf = canvas.Canvas(str(path))
            for _ in range(2):
                pdf.drawString(20, 800, "Work experience and project notes with a detailed record of engineering outcomes.")
                pdf.drawString(20, 760, "Independent project work with details on testing and release.")
                pdf.showPage()
            pdf.drawString(20, 800, "Technical Skills")
            pdf.drawString(20, 760, skill)
            pdf.save()
            meta = Mock()
            meta.json.return_value = {"result": {"file_path": "resume.pdf"}}
            download = MagicMock()
            download.__enter__.return_value.iter_content.return_value = [path.read_bytes()]
            update = {"message": {"chat": {"id": "resume"}, "caption": "hi",
                                  "document": {"file_name": "resume.pdf", "file_id": "upload"}}}
            with patch.object(bot.requests, "get", side_effect=[meta, download]), \
                    patch.object(bot, "DB", side_effect=lambda: DB(db.path)), patch.object(bot, "send", return_value=True) as send:
                bot._handle_update("api", "token", "resume", "bot", update)
            return "\n".join(call.args[2] for call in send.call_args_list)

        first = upload("Terraform")
        self.assertIn("3 pages read", first)
        self.assertIn("Terraform engineer", first)
        self.assertNotIn("OpenTelemetry engineer", first)
        second = upload("OpenTelemetry")
        self.assertIn('href="https://example.org/OpenTelemetry"', second)
        self.assertNotIn("Terraform engineer", second)
        self.assertIn("OpenTelemetry engineer", "\n".join(bot.handle("Tell me about the first role", db=db, chat="resume")))
        self.assertIn("OpenTelemetry", "\n".join(bot.handle("resume details", db=db, chat="resume")))
        self.assertIn("OpenTelemetry engineer",
                      "\n".join(bot.handle("jobs for my updated resume", db=db, chat="resume")))
        with patch("jobhunter.assistant._ask", return_value='{"answer":"Your résumé lists OpenTelemetry."}') as ask:
            reply = "\n".join(bot.handle("Ducky, what is listed in my updated resume?", db=db, chat="resume"))
        self.assertIn("Résumé source · current PDF", reply)
        prompt = ask.call_args.args[0].split("Current résumé PDF")[-1]
        self.assertIn("OpenTelemetry", prompt)
        self.assertNotIn("Terraform", prompt)

    def test_brief_excludes_expired_jobs_before_counting_and_limiting(self):
        from jobhunter import morning
        db = DB(HOME / 'data' / 'expired-brief.db')
        today = dt.date(2026, 12, 16)
        for index in range(12):
            job = Job(f'Python engineer {index}', 'Example', 'Bengaluru',
                      deadline='2026-12-15' if index < 10 else '2026-12-16')
            db.upsert(job)
            db.set_score(job.id, 90, [], [], False)
        with patch.object(morning, 'last_sent', return_value='2020-01-01'):
            brief = morning.build(db=db, today=today, heartbeat=False)
        self.assertEqual(brief['open'], 2)
        self.assertEqual(brief['new_count'], 2)
        self.assertEqual(len(brief['new']), 2)
        self.assertTrue(all(job['deadline'] == today.isoformat() for job in brief['new']))
        db.c.close()

    def test_cached_skill_patterns_follow_changed_vocabulary(self):
        from jobhunter.tailor import keywords
        text = 'OpenTelemetry and C++ with JavaScript'
        self.assertIn('OpenTelemetry', keywords(text, extra=['OpenTelemetry']))
        self.assertNotIn('OpenTelemetry', keywords(text))
        self.assertIn('C++', keywords(text))
        self.assertNotIn('Java', keywords(text))

    def test_long_catch_up_requests_today_separately(self):
        start = dt.datetime(2026, 12, 1, tzinfo=IST)
        end = dt.datetime(2026, 12, 16, 12, tzinfo=IST)
        midnight = end.replace(hour=0)
        def fetch(begin, finish):
            return [news.Story(str(begin.date()), 'https://example.org', begin, 'Hacker News')]
        with patch.object(news, '_hn', side_effect=fetch) as fetcher:
            stories = news._hn_catch_up(start, end)
        self.assertEqual(stories[0].published, midnight)
        self.assertEqual(stories[1].published, start)
        self.assertEqual({call.args for call in fetcher.call_args_list}, {(start, midnight), (midnight, end)})
        with patch.object(news, '_get') as request:
            self.assertIn('just begun', news.command('today', at=midnight)[0])
            request.assert_not_called()

    def test_telegram_rate_limit_retries_same_message(self):
        limited = Mock(ok=False, status_code=429)
        limited.json.return_value = {'parameters': {'retry_after': 2}}
        with patch.object(bot.requests, 'post', side_effect=[limited, Mock(ok=True)]) as post, \
                patch.object(bot.time, 'sleep') as sleep:
            self.assertTrue(bot.send('api', 'chat', '<b>Daily news</b>'))
        sleep.assert_any_call(2)
        self.assertEqual(post.call_args_list[0], post.call_args_list[1])

    def test_source_failure_preserves_catch_up_checkpoint_until_recovery(self):
        from jobhunter import morning
        db = DB(HOME / 'data' / 'news-recovery.db')
        partial = news.NewsPages(['A news source is unavailable'], complete=False)
        recovered = news.NewsPages(['News recovered'])
        with patch.object(bot, 'DB', side_effect=lambda: DB(db.path)), patch.object(bot.requests, 'post'), \
                patch.object(bot, 'send', return_value=True), \
                patch.object(news, 'catch_up', side_effect=[partial, recovered]):
            bot._reply('api', 'catch-up-recovery', 'hi')
            self.assertIsNone(morning.last_sent(db))
            bot._reply('api', 'catch-up-recovery', 'hi')
            self.assertIsNotNone(morning.last_sent(db))
        db.c.close()

    def test_resume_matching_considers_older_open_listings(self):
        from jobhunter import resumes
        db = DB(HOME / 'data' / 'all-resume-matches.db')
        with db.c:
            db.c.executemany('INSERT INTO jobs (id,title,company,found_at,url,description,kind) VALUES (?,?,?,?,?,?,?)',
                            [(f'{i:012x}', 'Unrelated role', 'Example', '2026-12-16',
                              'https://example.org/job', 'No recognized requirements', 'private') for i in range(1001)])
            db.c.execute('INSERT INTO jobs (id,title,company,found_at,url,description,kind) VALUES (?,?,?,?,?,?,?)',
                         ('abcdefabcdef', 'Python engineer', 'Older match', '2026-12-01',
                          'https://example.org/python', 'Python required', 'private'))
        with patch.object(resumes, 'active_text', return_value='Skills: Python'):
            result = '\n'.join(resumes.matches(db))
        self.assertIn('Older match', result)
        db.c.close()
