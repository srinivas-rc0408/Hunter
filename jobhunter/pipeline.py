"""One scan: every source → dedupe → score → store → alert."""
from __future__ import annotations
from contextlib import ExitStack

import datetime as dt
import os
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path

from . import config, notify, outcomes
from .db import DB, Job
from .score import is_dream, score
from .sources import ats, boards, govt, intern, pages
from .util import Http, console, iso


def watch_careers(db: DB, errors: list[str]) -> list[Job]:
    """New links on watched career pages (dream companies without an API)."""
    out = []
    http = Http(pause=1.5)
    from .companies import watchlist
    pages_ = list(config.cfg("companies").get("watch", []) or [])
    pages_ += [{"company": w["company"], "url": w["url"], "include": [], "exclude": []}
               for w in watchlist() if w.get("type") == "page" and w.get("url")]
    for w in pages_:
        for link in pages.watch(db, http, w["url"], w.get("include", []), w.get("exclude", []), errors):
            j = Job(title=link.text[:160], company=w["company"], location="Karnataka (check)", url=link.href,
                    source="careers-page", description=link.context)
            j.dream = bool(w.get("dream")) or bool(is_dream(w["company"]))
            j.score = 55 + (15 if j.dream else 0)
            j.reasons = [f"★ new on {w['company']} careers page" if j.dream else f"new on {w['company']} careers page",
                         "location/eligibility not parsed: open the link"]
            j.flags = ["careers-page"] + (["dream"] if j.dream else [])
            out.append(j)
    return out


def save(db: DB, jobs: list[Job]) -> list[str]:
    """Score and store board/ATS jobs exactly as a scan does. Returns the ids new to us."""
    new_ids: list[str] = []
    old_cut = dt.date.today() - dt.timedelta(days=14)
    learned = outcomes.model(db)                  # None until 20 decided outcomes: then jobs like your interviews rank up
    for j in jobs:
        score(j)
        outcomes.apply(learned, j)
        if j.status != "filtered" and not db.c.execute("SELECT 1 FROM jobs WHERE id=?", (j.id,)).fetchone():
            why = None
            if j.posted_at and str(j.posted_at)[:10] < str(old_cut) and not (j.deadline and j.deadline >= str(dt.date.today())):
                why = f"old posting (posted {str(j.posted_at)[:10]})"   # an internship still taking applications stays
            elif old := db.find_repost(j.company, j.title, j.location):
                db.add_url(old, j.url)
                j.flags.append("repost")
                why = f"repost of {old}"
            if why:
                j.status, j.score, j.reasons = "filtered", 0, [f"filtered: {why}"]
        if db.upsert(j):
            db.set_score(j.id, j.score, j.reasons, j.flags, j.dream, j.status)
            new_ids.append(j.id)
        else:
            cur = db.get(j.id)
            if cur and cur["status"] in ("new", "filtered") and j.score > cur["score"]:
                db.set_score(j.id, j.score, j.reasons, j.flags, j.dream, j.status)
    return new_ids


LIMIT = 90     # seconds one source gets
BUDGET = 570   # seconds the whole scan gets (under 10 min): a late source gets what's left


def _source(name: str, errors: list[str], fn, limit: float = LIMIT, covs: dict | None = None) -> list:
    """fn(out, cov) fills out with one source's jobs. A source that crashes or runs past `limit` is an error line,
    never the end of the scan; the jobs it found before the limit are kept. cov is the source's own count
    ({"done", "total"}, company boards' "marks"); cov["stop"] is set at the limit so the source stops too.
    covs[name] gets cov as it stood when the scan moved on."""
    out: list = []
    cov: dict = {"stop": threading.Event()}

    def go():
        try:
            fn(out, cov)
        except Exception as exc:
            errors.append(f"{name} crashed: {type(exc).__name__}: {str(exc)[:160]}")
            console.print(f"[red]{name} crashed ({type(exc).__name__}); the other sources carry on[/]")
    # ponytail: a Python thread can't be killed; past its limit a source is asked to stop (cov["stop"]) and its
    # late jobs are dropped. Sources that don't check it run on until the process exits.
    t = threading.Thread(target=go, name=name, daemon=True)
    t.start()
    t.join(limit)
    cut = t.is_alive()
    if cut:
        cov["stop"].set()
    # counts first, then jobs: a board's marks are appended after its jobs, so every mark kept has its jobs
    snap = {k: (list(v) if isinstance(v, list) else v) for k, v in cov.items() if k != "stop"}
    snap["cut"] = cut
    jobs = list(out)
    if cut:
        errors.append(f"{name}: stopped at the {limit:g} s limit (kept {len(jobs)} jobs)")
        console.print(f"[yellow]{name}: {limit:g} s limit, moving on with {len(jobs)} jobs[/]")
    snap["found"] = len(jobs)
    if covs is not None:
        covs[name] = snap
    return jobs


def silent(db: DB, source: str) -> tuple[bool, list[int]]:
    """(0 jobs 2 runs in a row though it usually finds some, the counts before). Runs that didn't get through
    (rate-limited, cut before a search finished) don't count either way: those aren't a layout change."""
    rows = [r[0] for r in db.c.execute("SELECT found FROM coverage WHERE source=? AND done>0 AND found IS NOT NULL"
                                       " ORDER BY rowid DESC LIMIT 7", (source,))]
    before = rows[2:]
    return len(rows) >= 2 and rows[0] == rows[1] == 0 and sum(n > 0 for n in before) >= 3, before


def _silence_alerts(db: DB, sources: list[str], send=None) -> list[str]:
    """Telegram once when a source goes quiet (its site likely changed layout or is blocking us), once when it's back."""
    send = send or notify.telegram
    quiet = db.state("silent", {})
    msgs = []
    for src_ in sources:
        now, before = silent(db, src_)
        if now and src_ not in quiet:
            where = " (cloud radar)" if os.environ.get("GITHUB_ACTIONS") else ""      # its IP is blocked apart from yours
            msgs.append(f"⚠️ <b>{src_} returned 0 jobs 2 scans in a row{where}</b>\nIt usually finds some "
                        f"({', '.join(map(str, before[:5]))} in the scans before). Its page layout may have changed, or "
                        f"it's blocking us: <code>hunt scan --dry-run</code> shows what it returns.")
            quiet[src_] = iso()
        elif src_ in quiet and (r := db.c.execute("SELECT found FROM coverage WHERE source=? AND done>0 AND found IS NOT NULL"
                                                   " ORDER BY rowid DESC LIMIT 1", (src_,)).fetchone()) and r[0]:
            msgs.append(f"✅ {src_} is returning jobs again ({r[0]} this scan).")
            quiet.pop(src_)
    db.set_state("silent", quiet)
    for m in msgs:
        send(m)
    return msgs


ROTATE = {"company boards", "indeed", "linkedin", "naukri", "glassdoor", "google"}   # resume where the last scan stopped
UNIT = {"company boards": "boards"}


def _remember(db: DB, covs: dict, light: bool) -> dict[str, str]:
    """After the jobs are saved: boards' posting memory, rotation positions, coverage. → source: "40/95 queries"."""
    shown = {}
    for name, c in covs.items():
        for key, sids, day in c.get("marks", []):
            db.set_board_seen(key, sids)
            db.set_state(f"since:{key}", day)
            db.log_coverage(f"board {key}", 1, 1, len(sids))   # postings it lists: 0 after 40 = its feed broke
        tag = name + (" (light)" if light else "")
        done, total = (c.get("done", 0), c["total"]) if c.get("total") else (int(not c["cut"]), 1)
        if name in ROTATE and total:
            db.set_state(f"rot:{tag}", (db.state(f"rot:{tag}", 0) + done) % total)
        db.log_coverage(tag, done, total, None if name == "company boards" else c.get("found"))
        shown[tag] = f"{done}/{total} {UNIT.get(name, 'queries')}" if c.get("total") else ("cut" if c["cut"] else "done")
    return shown


def alert(db: DB, new_ids: list[str]) -> int:
    """Telegram for the new jobs worth it (scan and Naukri alert emails alike). Returns how many were sent."""
    sc = config.cfg("search").get("scoring", {})
    thr, dthr = sc.get("alert_threshold", 60), sc.get("dream_alert_threshold", 35)
    to_alert = []
    for jid in new_ids:
        j = db.get(jid)
        if not j or j["status"] != "new":
            continue
        if j["kind"] == "govt":
            if "eligibility:ineligible" not in j["flags"] and "tech" in j["flags"]:
                to_alert.append(j)
        elif j["score"] >= thr or (j["dream"] and j["score"] >= dthr):
            to_alert.append(j)
    to_alert.sort(key=lambda j: (not j["dream"], j["kind"] != "govt", -j["score"]))
    sent = 0
    if to_alert:
        from . import urgent
        hot, to_alert = urgent.split(db, to_alert)        # score ≥ 95: 🚨 APPLY NOW, pinned, max 3 a day
        for j in hot:
            urgent.send(db, j)
            sent += 1
        sent += notify.alert_jobs(to_alert[:25])
        for j in to_alert[:25]:
            db.set_status(j["id"], "alerted", "telegram")
    return sent


def run(light: bool = False, notify_on: bool = True, only: set[str] | None = None,
        offline_ats: str | None = None, baseline_new: bool = False, dry: bool = False) -> dict:
    with ExitStack() as stack:
        db = stack.enter_context(DB())
        if dry:                                   # a throwaway copy: real dedupe and govt baselines, nothing saved or sent
            tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="jh-dry-")))
            copy = stack.enter_context(DB(tmp / "jobs.db"))
            db.c.backup(copy.c)
            db, notify_on = copy, False
        s = config.cfg("search")
        errors: list[str] = []
        want = only or {"boards", "ats", "intern", "pages", "govt"}
        private: list[Job] = []
        t0 = dt.datetime.now()
        end = time.monotonic() + BUDGET

        covs: dict[str, dict] = {}

        def src(name, fn):
            return _source(name, errors, fn, limit=max(1.0, min(LIMIT, end - time.monotonic())), covs=covs)

        def stored(jid):                           # a job we already have keeps its description: no page read
            row = db.c.execute("SELECT description FROM jobs WHERE id=?", (jid,)).fetchone()
            return row[0] if row else None

        def at(name):                              # where this source's rotation starts this run
            return db.state(f"rot:{name}" + (" (light)" if light else ""), 0)
        extra: list[Job] = []
        # govt and company boards first, LinkedIn last: a rate-limited board can't eat the others' time
        if "govt" in want and s.get("govt", {}).get("enabled", True):
            console.print("[bold]Government radar[/]")
            extra += src("govt radar", lambda out, cov: out.extend(govt.scan(db, errors, baseline_new=baseline_new)))
        if "ats" in want and s.get("company_boards", {}).get("enabled", True):
            console.print("[bold]Company boards[/] (Greenhouse/Lever/Ashby/Workday)")
            private += src("company boards", lambda out, cov: ats.scan(errors, offline=offline_ats, out=out, db=db,
                                                                         start=at("company boards"), cov=cov))
        if "pages" in want:
            console.print("[bold]Watched career pages[/] (Birla …)")
            extra += src("career pages", lambda out, cov: out.extend(watch_careers(db, errors)))
        if "intern" in want and not light:
            console.print("[bold]Internships + fresher sites[/] (Internshala/Unstop/Wellfound)")
            for site in intern.enabled():
                private += src(site, lambda out, cov, site=site: intern.scan(errors, sites=[site], out=out))
        if "boards" in want:
            console.print("[bold]Job boards[/] (Indeed, then LinkedIn)")
            boards.say_skipped()
            for site in boards.enabled(light):
                private += src(site, lambda out, cov, site=site: boards.scan(errors, light=light, sites=[site], out=out,
                                                                      start=at(site), cov=cov, stored=stored))
        found = len(private)
        new_ids = save(db, private)
        for j in extra:
            found += 1
            if db.upsert(j):
                db.set_score(j.id, j.score, j.reasons, j.flags, j.dream)
                new_ids.append(j.id)
        coverage = _remember(db, covs, light)
        if notify_on:
            tags = [n + (" (light)" if light else "") for n in covs if n != "company boards"]
            _silence_alerts(db, tags + [f"board {k}" for c in covs.values() for k, _, _ in c.get("marks", [])])
        console.print("[bold]Coverage[/] " + " · ".join(f"{k} {v}" for k, v in coverage.items()))
        src = {j.id: j.source or "?" for j in private + extra}
        news = Counter(src.get(i, "?") for i in new_ids)
        by_source = {s: {"found": n, "new": news.get(s, 0)} for s, n in Counter(src[j.id] for j in private + extra).most_common()}

        sent = alert(db, new_ids) if notify_on else 0
        db.log_run("light" if light else "full", found, len(new_ids), sent, errors)
        secs = (dt.datetime.now() - t0).seconds
        console.print(f"\n[bold green]Done[/] in {secs}s · found {found} · new {len(new_ids)} · alerted {sent}"
                      f" · errors {len(errors)}")
        for e in errors[:12]:
            console.print(f"  [yellow]·[/] {e}")
        return {"found": found, "new": len(new_ids), "alerted": sent, "errors": errors, "at": iso(), "dry": dry,
                "by_source": by_source, "coverage": coverage}


def digest(send: bool = True) -> str:
    with DB() as db:
        since = (dt.datetime.now() - dt.timedelta(days=1)).isoformat(timespec="seconds")
        jobs = db.query(status=["new", "alerted", "queued"], kind="private", min_score=40, since=since, limit=25)
        gov = db.query(kind="govt", since=since, limit=20)
        stats = {"new today": len(jobs) + len(gov), "applied total": db.count("status='applied'"),
                 "waiting for you": db.count("status='needs_you'"), "interviews": db.count("status='interview'")}
        body = notify.digest_html(jobs, gov, stats)
        if send and not notify.email(f"JobHunter: {stats['new today']} new · {stats['waiting for you']} waiting", body):
            raise SystemExit("Digest email was not sent. Check SMTP settings or use --print.")
        return body
