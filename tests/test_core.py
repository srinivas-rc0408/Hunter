import datetime as dt
import json
import unittest
from pathlib import Path

from _home import use, ROOT, make_home

HOME = make_home()


def setUpModule():
    use(HOME)


from jobhunter import config  # noqa: E402
from jobhunter.apply.fields import answer, classify, learn, pick_option  # noqa: E402
from _home import test_db as DB
from jobhunter.db import Job, job_id
from jobhunter.eligibility import check  # noqa: E402
from jobhunter.score import is_dream, score, years_required  # noqa: E402
from jobhunter.sources import pages  # noqa: E402
from jobhunter.sources.boards import row_to_job  # noqa: E402

TODAY = dt.date(2026, 11, 17)


def J(title, company="Acme", loc="Bengaluru, Karnataka, India", **kw):
    return score(Job(title, company, loc, **kw), TODAY)


class Scoring(unittest.TestCase):
    def test_karnataka_only(self):
        self.assertEqual(J("ML Engineer", loc="Pune, Maharashtra").status, "filtered")
        self.assertEqual(J("ML Engineer", loc="Hyderabad").status, "filtered")
        self.assertEqual(J("ML Engineer", loc="Bangalore Urban").status, "new")
        self.assertEqual(J("ML Engineer", loc="Mysuru, KA").status, "new")
        self.assertEqual(J("ML Engineer", loc="Remote, India", is_remote=True).status, "new")
        self.assertEqual(J("ML Engineer", loc="Remote, United States", is_remote=True).status, "filtered")

    def test_seniority_and_experience(self):
        self.assertEqual(J("Senior ML Engineer").status, "filtered")
        self.assertEqual(J("ML Engineer", description="Requires 3+ years of experience").status, "filtered")
        self.assertEqual(J("ML Engineer", description="0-1 years experience, freshers welcome").status, "new")
        self.assertEqual(years_required("Experience: 2-5 Yrs"), 2)

    def test_levels_stale_and_gigs(self):
        import datetime as _dt
        for t in ("Data Scientist III", "(IND) Software Engineer II", "Security Engineer IV", "SDE-2 Backend"):
            self.assertEqual(J(t).status, "filtered", t)
        for t in ("Software Engineer", "Engineer I", "SDE I - Golang", "Forward Deployed Engineer Intern, 2027"):
            self.assertNotEqual(J(t).status, "filtered", t)
        old = str(_dt.date.today() - _dt.timedelta(days=400))
        self.assertEqual(J("ML Engineer", posted_at=old).status, "filtered")
        self.assertNotEqual(J("ML Engineer", posted_at=str(_dt.date.today())).status, "filtered")
        gig, real = J("Data Scientist (Remote | $150–$200/hr)", loc="Bengaluru"), J("Data Scientist", loc="Bengaluru")
        self.assertLess(gig.score, real.score - 15)

    def test_stipend_floor(self):
        self.assertEqual(J("AI Intern", pay_min=8000, pay_period="month", job_type="internship").status, "filtered")
        self.assertEqual(J("AI Intern", pay_min=25000, pay_period="month", job_type="internship").status, "new")
        self.assertEqual(J("AI Intern", job_type="internship").status, "new")   # unlisted stipend kept
        self.assertEqual(J("Software Engineer", pay_min=300000, pay_period="year").status, "filtered")

    def test_non_tech_dropped(self):
        for t in ("Sales Executive", "Telecaller", "Maintenance Supervisor"):
            self.assertEqual(J(t).status, "filtered", t)

    def test_dream_company_bonus(self):
        self.assertEqual(is_dream("Northwind Capital Ltd"), "Northwind Industries")
        self.assertEqual(is_dream("Contoso Software Limited"), "Contoso Software")
        self.assertIsNone(is_dream("Northwood Institute of Technology"))
        d = J("Data Scientist", "Northwind Capital", description="Python SQL")
        n = J("Data Scientist", "Nobody Ltd", description="Python SQL")
        self.assertTrue(d.dream)
        self.assertEqual(d.score - n.score, 15)
        self.assertEqual(J("AI Engineer", "Contoso Software", description="2-4 years").status, "new")  # dream keeps it, penalised

    def test_ranking(self):
        good = J("Machine Learning Engineer Intern", description="Python PyTorch LLMs RAG FastAPI", job_type="internship",
                 posted_at="2026-11-17")
        meh = J("QA Engineer", description="manual testing")
        self.assertGreater(good.score, 75)
        self.assertLess(meh.score, good.score)

    def test_scam(self):
        self.assertLess(J("Python Developer Intern", description="Pay a refundable deposit of 2000").score, 30)


class ScamGuard(unittest.TestCase):
    """Fee, deposit, registration charges, training-then-job, a personal Gmail recruiter: flagged, never auto-applied."""

    def test_flags_and_gate(self):
        from jobhunter.apply import flows
        from jobhunter.apply.browser import FormResult
        from jobhunter.notify import job_card
        d = "Python developer fresher, Bengaluru. "
        for desc, emails in [(d + "Pay a refundable security deposit of Rs 5000.", []),
                             (d + "Registration charges Rs 999 apply.", []),
                             (d + "3 months paid training followed by job in our company.", []),
                             (d + "100% placement assured.", []),
                             (d + "Send your CV.", ["hr.jobs.blr@gmail.com"])]:
            j = J("Python Developer", description=desc, emails=emails)
            self.assertIn("scam?", j.flags, desc)
            self.assertTrue(any("looks like a scam" in r for r in j.reasons), j.reasons)
        for desc in (d + "Apply at careers@acme.com. CTC 6 LPA.",
                     d + "HPE and its agencies will never charge a candidate a registration fee, hiring fee, or any fee.",
                     d + "No fees required - no application fee. - no registration fee."):
            self.assertNotIn("scam?", J("Python Developer", description=desc, emails=["careers@acme.com"]).flags, desc)
        g = score(Job("Assistant Engineer", "KPSC", "Bengaluru", kind="govt", description="Application fee Rs 500"), TODAY)
        self.assertNotIn("scam?", g.flags)                                   # govt notices list a fee legitimately
        bad = {"id": "s1", "title": "Python Developer", "company": "Acme", "score": 99, "dream": True, "flags": ["scam?"],
               "url": "https://x.example/j"}
        flows.APPROVED, was = True, flows.APPROVED
        try:
            ok, why = flows.gate(DB(HOME / "data" / "scam.db"), "greenhouse", bad, FormResult(), [])
        finally:
            flows.APPROVED = was
        self.assertFalse(ok)
        self.assertIn("looks like a scam", why)
        self.assertIn("looks like a scam: check before applying", job_card(bad))


class Dedupe(unittest.TestCase):
    def test_same_job_across_boards(self):
        self.assertEqual(job_id("Sarvam AI", "ML Engineer", "Bengaluru, Karnataka"),
                         job_id("Sarvam AI Pvt Ltd", "ML Engineer (II)", "Bangalore, India"))
        db = DB(HOME / "data" / "dedupe.db")
        a = Job("ML Engineer", "Sarvam AI", "Bengaluru", url="https://www.linkedin.com/jobs/view/1", source="linkedin")
        b = Job("ML Engineer", "Sarvam AI Pvt Ltd", "Bangalore", url="https://jobs.ashbyhq.com/sarvam/1", source="ashby",
                description="longer description " * 10)
        self.assertTrue(db.upsert(a))
        self.assertFalse(db.upsert(b))
        row = db.get(a.id)
        self.assertEqual(set(row["sources"]), {"linkedin", "ashby"})
        self.assertIn("ashbyhq", row["url"])           # company link preferred for applying
        self.assertGreater(len(row["description"]), 50)

    def test_database_initialization_failure_closes_connection(self):
        import sqlite3
        from unittest.mock import Mock, patch
        from jobhunter.db import DB as Store
        connection = Mock()
        connection.executescript.side_effect = sqlite3.OperationalError("invalid schema")
        with patch("jobhunter.db.sqlite3.connect", return_value=connection):
            with self.assertRaises(sqlite3.OperationalError):
                Store(HOME / "data" / "failed-init.db")
        connection.close.assert_called_once()

    def test_failed_merge_rolls_back_and_releases_source(self):
        import sqlite3
        from unittest.mock import patch
        target = DB(HOME / "data" / "merge-target.db")
        source = DB(HOME / "data" / "merge-source.db")
        job = Job("Data Engineer", "Rollback Example", "Bengaluru")
        source.upsert(job)
        source.c.execute("DROP TABLE seen_links")
        source.c.commit()
        connection = sqlite3.connect(source.path)
        with patch("jobhunter.db.sqlite3.connect", return_value=connection):
            with self.assertRaises(sqlite3.OperationalError):
                target.merge_from(source.path)
        self.assertIsNone(target.get(job.id))
        self.assertFalse(target.c.in_transaction)
        with self.assertRaises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")

    def test_merge_keeps_advanced_status(self):
        a, b = DB(HOME / "data" / "a.db"), DB(HOME / "data" / "b.db")
        j = Job("AI Engineer", "Foo", "Bengaluru")
        a.upsert(j)
        b.upsert(j)
        b.upsert(Job("Data Scientist", "Bar", "Bengaluru"))
        a.set_status(j.id, "applied")
        b.set_status(j.id, "alerted")
        added, updated = a.merge_from(b.path)
        self.assertEqual(added, 1)
        self.assertEqual(a.get(j.id)["status"], "applied")


class Eligibility(unittest.TestCase):
    def setUp(self):
        self.p = config.cfg("profile")
        self.rules = {r["name"]: r for r in config.cfg("govt")["rules"]}

    def test_sc_age_relaxation_central(self):
        v = check("Upper age limit 28 years", {}, self.p, "central", on=dt.date(2027, 9, 1))
        self.assertTrue(any("28+5" in r for r in v.reasons), v.lines())
        v = check("Upper age limit 25 years", {}, self.p, "central", on=dt.date(2036, 6, 1))   # 31 > 25+5
        self.assertEqual(v.verdict, "ineligible")

    def test_state_age_with_temporary_relaxation(self):
        r = self.rules["Karnataka state posts"]
        v = check("KPSC recruitment", r, self.p, "state", on=dt.date(2027, 6, 1))
        self.assertTrue(any("40+5" in x for x in v.reasons), v.lines())
        v = check("KPSC recruitment", r, self.p, "state", on=dt.date(2028, 6, 1))
        self.assertTrue(any("limit 40" in x and "+5" not in x for x in v.reasons), v.lines())

    def test_final_year_blocked(self):
        v = check("Final year students are not eligible to apply. Last date 10-12-2026", {}, self.p, "state",
                  on=dt.date(2026, 12, 10))
        self.assertEqual(v.verdict, "ineligible")

    def test_branch_risk_flagged(self):
        v = check("Eligibility: B.E./B.Tech in Computer Science or Information Technology", {}, self.p, "central")
        self.assertEqual(v.verdict, "check")
        self.assertTrue(any("branch" in r for r in v.risks))
        v = check("B.Tech in CSE / Artificial Intelligence and Machine Learning or allied", {}, self.p, "central",
                  on=dt.date(2027, 8, 1))
        self.assertFalse(any("branch" in r for r in v.risks), v.lines())

    def test_gate_paper(self):
        v = check("Selection through GATE score in CS", {"gate_required": True, "gate_papers": ["CS"]}, self.p, "central")
        self.assertEqual(v.verdict, "ineligible")
        v = check("GATE", self.rules["NIC Scientist-B"], self.p, "central", on=dt.date(2028, 4, 1))
        self.assertFalse(v.blockers, v.lines())

    def test_kannada_and_sc_state(self):
        v = check("KEA notification", self.rules["Karnataka state posts"], self.p, "state")
        self.assertTrue(any("Kannada" in r for r in v.reasons))
        self.assertTrue(any("SC reservation" in r for r in v.reasons))


class Fields(unittest.TestCase):
    def test_llm_never_maps_a_label_onto_your_name(self):
        """Live 21 Nov: the LLM called LinkedIn's "Your title" first_name → your name in the job-title box."""
        from unittest import mock
        from jobhunter.apply import fields as F
        F._UNDERSTOOD.clear()
        with mock.patch("jobhunter.llm.chat", return_value="first_name"):
            a = F.answer("Your title")
        self.assertEqual((a.value, a.basis), (None, "none"))
        F._UNDERSTOOD.clear()

    def test_basic_facts(self):
        for label, want in [("First Name", "Asha"), ("Father's Name", "Ramesh K"),
                            ("Mother's Name", "Lakshmi"), ("Date of Birth", "21/07/2004"),
                            ("10th Percentage", 89), ("12th %", 83), ("CGPA", 8.0), ("Year of Graduation", "2027")]:
            a = answer(label)
            self.assertEqual(a.value, want, label)
            self.assertTrue(a.basic, label)
        self.assertEqual(answer("Date of Birth", "date").value, "2004-07-21")
        self.assertEqual(answer("DOB", "text", "MM/DD/YYYY").value, "07/21/2004")

    def test_yes_no_degree_questions_follow_graduation_year(self):
        yn = ["Yes", "No"]                     # test profile: B.Tech 2023-2027, so in progress until 2027
        for label, want in [("Have you completed your Bachelor's degree?", "No"),
                            ("Are you currently pursuing a Bachelor's degree?", "Yes"),
                            ("Will you graduate in 2027?", "Yes"), ("Are you graduating in 2026?", "No"),
                            ("Will you complete your B.Tech degree by 2028?", "Yes"),
                            ("Have you completed a Master's degree?", None)]:      # no masters in profile: ask
            a = answer(label, "radio", "", yn)
            self.assertEqual(a.value, want, label)
            self.assertEqual(a.basis, "profile" if want else "none", label)
        self.assertEqual(answer("Highest degree", "select", "", ["B.Tech", "M.Tech"]).value, "B.Tech")

    def test_llm_only_names_the_question_never_the_answer(self):
        from unittest import mock
        from jobhunter.apply import fields
        label = "Would you be open to moving base for this role?"     # no rule matches it
        self.assertEqual(classify(label, "radio"), "unknown")
        prof = config.cfg("profile")["answers"]["willing_to_relocate"]
        with mock.patch("jobhunter.llm.chat", return_value="relocate") as m:
            a = answer(label, "radio", "", ["Yes", "No"])
        self.assertIn(label, m.call_args.args[1])
        self.assertEqual((a.key, a.value, a.basis), ("relocate", prof, "profile"))
        for reply in ("Yes", "I think yes, relocate", None, "captcha", "consent"):   # an answer, chatter, nothing, unsafe key
            fields._UNDERSTOOD.clear()
            with mock.patch("jobhunter.llm.chat", return_value=reply):
                a = answer(label, "radio", "", ["Yes", "No"])
            self.assertEqual((a.value, a.basis), (None, "none"), reply)

    def test_not_basic(self):
        for label in ("Expected CTC", "Why do you want to join us?", "Gender",
                      "How many years of experience do you have with Kubernetes?", "Caste category"):
            self.assertFalse(answer(label, "textarea" if "Why" in label else "text").basic, label)

    def test_name_is_not_company(self):
        self.assertEqual(classify("Company Name"), "unknown")
        self.assertEqual(classify("College Name"), "college")
        self.assertEqual(classify("Name"), "full_name")

    def test_unconfirmed_year_not_basic(self):
        self.assertFalse(answer("Class 12 passing year").basic)

    def test_learned_answers_become_basic(self):
        q = "How many years of experience do you have with Docker?"
        self.assertFalse(answer(q).basic)
        learn(q, "1", "test")
        self.assertTrue(answer(q).basic)
        self.assertEqual(answer(q).value, "1")

    def test_option_matching(self):
        self.assertEqual(pick_option("B.Tech", ["Select", "B.E./B.Tech", "M.Tech"]), "B.E./B.Tech")
        self.assertEqual(pick_option("Artificial Intelligence and Machine Learning",
                                     ["Computer Science", "Artificial Intelligence and Data Science", "AI & ML"]), "AI & ML")
        self.assertIsNone(pick_option("Artificial Intelligence and Machine Learning",
                                      ["Computer Science", "Artificial Intelligence and Data Science"]))
        self.assertEqual(pick_option("0", ["Yes", "No"]), "No")
        self.assertEqual(pick_option("0", ["0-1 years", "1-3 years"]), "0-1 years")
        self.assertEqual(pick_option("India", ["Afghanistan", "India (+91)"]), "India (+91)")


class Sources(unittest.TestCase):
    def test_jobspy_row(self):
        j = row_to_job({"site": "naukri", "title": "AI Engineer Intern", "company": "Foo", "location": "Bengaluru",
                        "job_url": "https://www.naukri.com/x", "min_amount": 20000.0, "interval": "monthly",
                        "currency": "INR", "date_posted": dt.date(2026, 11, 16), "description": "Python",
                        "emails": "hr@foo.in", "experience_range": "0-1 Yrs", "is_remote": float("nan")})
        self.assertEqual((j.job_type, j.pay_period, j.emails), ("internship", "month", ["hr@foo.in"]))
        self.assertIn("Experience: 0-1 Yrs", j.description)

    def test_ats_offline_with_hunter_fixtures(self):
        from jobhunter.sources import ats
        sc = ats.scout()
        data = json.loads((ROOT / "tests/hunter/fixtures/hunter-scout/lever-palantir.json").read_text())
        jobs = sc.from_lever({"company": "Palantir", "type": "lever"}, data)
        self.assertTrue(jobs and all("title" in j for j in jobs))

    def test_page_watch_and_deadline(self):
        html = """<table><tr><td><a href="/a.pdf">Recruitment of Project Engineer (Computer Science) Advt 5/2026</a>
                  Last date: 12-12-2026</td></tr><tr><td><a href="/r">Result of written test</a></td></tr></table>"""
        links = pages.extract_links(html, "https://x.gov.in/careers")
        inc = config.cfg("govt")["relevance"]["include"]
        exc = config.cfg("govt")["relevance"]["exclude"]
        rel = [l for l in links if pages.relevant(l, inc, exc)]
        self.assertEqual(len(rel), 1)
        self.assertTrue(rel[0].is_pdf)
        self.assertEqual(pages.find_deadline(rel[0].context), "2026-12-12")
        self.assertEqual(pages.find_deadline("apply on or before 5th January 2027"), None)  # ordinal: not parsed
        self.assertEqual(pages.find_deadline("Closing date: 05 Jan 2027"), "2027-01-05")

    def test_govt_scan_baseline_then_new(self):
        from jobhunter.sources import govt
        from jobhunter.util import Http

        pages_html = {"v1": '<a href="/n1.pdf">Recruitment notification Scientist B</a>',
                      "v2": '<a href="/n1.pdf">Recruitment notification Scientist B</a>'
                            '<a href="/n2.pdf">Recruitment of Project Associate - Machine Learning. Last date 30-12-2026</a>'}
        state = {"v": "v1"}

        class R:
            status_code = 200
            content = b""
            @property
            def text(self):
                return pages_html[state["v"]]
        Http.get = lambda self, url, **kw: R()
        Http.allowed = lambda self, url: True
        db = DB(HOME / "data" / "govt.db")
        g = config.cfg("govt")
        g["sources"] = [{"id": "iisc", "name": "IISc", "url": "https://iisc.ac.in/careers/", "kind": "central"}]
        self.assertEqual(govt.scan(db, []), [])            # first visit = baseline
        state["v"] = "v2"
        new = govt.scan(db, [])
        self.assertEqual(len(new), 1)
        self.assertEqual(new[0].deadline, "2026-12-30")
        self.assertIn("tech", new[0].flags)
        config.reload()


class Outputs(unittest.TestCase):
    def test_cover_template_passes_verifier(self):
        from jobhunter import tailor
        r = config.cfg("resume")
        r["projects"][0]["bullets"] = ["Built a FastAPI + MLflow pipeline with 12 automated tests in GitHub Actions"]
        text, rep, how = tailor.cover({"id": "x", "title": "ML Engineer Intern", "company": "Sarvam AI",
                                       "description": "FastAPI MLflow"})
        self.assertEqual(how, "template")
        self.assertIn("Sarvam AI", text)
        fails = [c for c in rep["checks"] if c["status"] == "FAIL" and c["check"] in ("numbers", "placeholders", "company", "other names")]
        self.assertFalse(fails, rep["checks"])
        config.reload()

    def test_resume_pdf_and_dashboard(self):
        from jobhunter import dashboard, resume_pdf
        out = resume_pdf.build(HOME / "data" / "r.pdf", {"id": "x", "description": "Python FastAPI"})
        self.assertTrue(out.read_bytes().startswith(b"%PDF"))
        DB().upsert(Job("AI Engineer", "Foo", "Bengaluru"))
        f = Path(dashboard.build())
        self.assertIn("AI Engineer", f.read_text())


class Screens(unittest.TestCase):
    def test_old_screens_go_but_sent_applications_stay(self):
        import os
        import time
        from jobhunter.apply import runner
        d = config.data_dir() / "screens"
        (d / "dryrun-1").mkdir(parents=True, exist_ok=True)
        old = time.time() - 8 * 86400
        files = {n: d / n for n in ("sent.png", "dry.png", "page.html", "dryrun-1/01.png", "new.png")}
        for f in files.values():
            f.write_text("x")
            if f.name != "new.png":
                os.utime(f, (old, old))
        db = DB()
        db.add_application("j1", "linkedin", "applied", False, False, False, "", [], str(files["sent.png"]), "", None, "", "")
        db.add_application("j2", "linkedin", "applied", False, False, True, "", [], str(files["dry.png"]), "", None, "", "")
        runner.prune_screens(db)
        self.assertEqual(sorted(str(f.relative_to(d)) for f in d.rglob("*")), ["new.png", "sent.png"])


class Retries(unittest.TestCase):
    def setUp(self):
        from jobhunter import notify
        self.sent, self._tg = [], notify.telegram
        notify.telegram = lambda text: self.sent.append(text) or True

    def tearDown(self):
        from jobhunter import notify
        notify.telegram = self._tg

    def _job(self, db, title):
        j = Job(title, "Retry Co", "Bengaluru", url="https://x.example/r")
        db.upsert(j)
        return db.get(j.id)

    def _fail(self, db, job, why):
        from jobhunter.apply import runner
        db.add_application(job["id"], "linkedin", "failed", False, False, False, why, [], "", "", None, "", "")
        return runner.after_failure(db, job, why)

    def test_three_same_errors_then_stop_and_tell_you(self):
        db = DB()
        j = self._job(db, "Retry Engineer A")
        self.assertFalse(self._fail(db, j, "Timeout 30000ms exceeded"))
        self.assertFalse(self._fail(db, j, "Timeout 30001ms exceeded"))       # same cause, other numbers
        self.assertTrue(self._fail(db, j, "Timeout 30002ms exceeded"))
        self.assertEqual(db.get(j["id"])["status"], "needs_you")              # out of the queue, on the dashboard
        self.assertIn("Timeout 30002ms exceeded", self.sent[-1])              # the exact error on Telegram

    def test_five_different_errors_then_stop(self):
        db = DB()
        j = self._job(db, "Retry Engineer B")
        self.assertEqual([self._fail(db, j, f"error {c}") for c in "abcde"], [False] * 4 + [True])

    def test_never_apply_twice(self):
        from jobhunter.apply import runner
        db = DB()
        j = self._job(db, "Retry Engineer C")
        self.assertFalse((runner.applied_before(db, j) is not None))
        db.add_application(j["id"], "linkedin", "applied", False, False, True, "", [], "", "", None, "", "")
        self.assertFalse((runner.applied_before(db, j) is not None))                       # a dry run is not an application
        db.add_application(j["id"], "linkedin", "applied", False, False, False, "", [], "", "", None, "", "")
        self.assertTrue((runner.applied_before(db, j) is not None))

    def test_same_role_same_company_within_30_days(self):
        from jobhunter.apply import runner
        from jobhunter.notify import job_card
        db = DB()
        a = Job("Data Analyst", "Acme Analytics Pvt Ltd", "Bengaluru", url="https://www.linkedin.com/jobs/view/1")
        b = Job("Data Analyst", "Acme Analytics", "Remote", url="https://www.naukri.com/job-listings-2")   # another row
        c = Job("Data Analyst", "Other Co", "Bengaluru", url="https://x.example/3")
        for j in (a, b, c):
            db.upsert(j)
        self.assertIsNone(runner.applied_before(db, db.get(b.id)))
        db.set_status(a.id, "applied", "site=linkedin")
        self.assertTrue(runner.applied_before(db, db.get(b.id)))                 # reposted on another board
        self.assertIsNone(runner.applied_before(db, db.get(c.id)))               # another company
        self.assertIn("already applied on", job_card(db.get(b.id), db))
        self.assertIn("same role, another listing", job_card(db.get(b.id), db))
        db.c.execute("UPDATE events SET at='2020-01-01T00:00:00' WHERE job_id=?", (a.id,))
        db.c.commit()
        self.assertIsNone(runner.applied_before(db, db.get(b.id)))               # more than 30 days ago

    def test_caps_in_plain_words(self):
        from jobhunter.apply import runner
        db = DB()
        self.assertIsNone(runner.cap_reached(db, "linkedin"))
        for i in range(20):
            j = self._job(db, f"Cap Role {i}")
            db.set_status(j["id"], "applied", "site=linkedin auto=True")
        self.assertIn("Linkedin daily cap reached (20", runner.cap_reached(db, "linkedin"))
        self.assertIsNone(runner.cap_reached(db, "naukri"))
        for i in range(5):
            j = self._job(db, f"Cap Naukri {i}")
            db.set_status(j["id"], "applied", "site=naukri auto=True")
        self.assertIn("daily cap reached (25", runner.cap_reached(db, "naukri"))

    def test_agency_flag_on_card(self):
        from jobhunter.notify import job_card
        for co, flagged in (("Sunrise HR Solutions", True), ("Bright Staffing", True), ("Tata Consultancy Services", False),
                            ("Zoho", False)):
            j = Job("Analyst", co, "Bengaluru", url="https://x.example/a")
            card = job_card(vars(j) | {"id": j.id, "score": 50})
            self.assertEqual("⚠ agency: check the real employer" in card, flagged, co)


if __name__ == "__main__":
    unittest.main()
