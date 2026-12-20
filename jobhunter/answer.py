"""Grounded answers about named jobs (used by assistant.reply).

mentioned(): the jobs a question is about ("the Artha Labs ML job", "2a56ee6e", "Uniphore vs CommerceIQ"), found in code
before the model runs, so a fast model can't answer "not in the posting" without having seen the posting.
passages(): the parts of a long posting that answer the question (the stack is often in the last paragraph).
page(): the job's own page re-read for deadline / pay / eligibility questions, short cache, a browser only when the page
needs JavaScript. cite(): the job ids an answer names must be ones the tools returned; the cards are exactly those.
scam_note(): any answer about applying to a job flagged scam? starts with the warning, whatever the model said.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import textwrap
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qsl, urlsplit

from .companies import _main_name, cname
from .db import DB
from .notify import pages as _pages

_LIMIT = 3500                    # Telegram's cap is 4096: room for the HTML tags

ANALYSIS = re.compile(r"\b(?:fit|fits|compare|comparison|vs\.?|versus|better|should i apply|worth|missing|miss|meet|"
                      r"eligible|qualify|chances?|tailor|gaps?|strengths?|weakness)\b", re.I)
APPLYING = re.compile(r"\b(?:should i apply|apply (?:to|for)|worth applying|go for (?:it|this)|recommend)\b", re.I)
TOPICS = {   # what the question asks → words a posting uses for it
    "deadline": (r"deadline|last date|closes?|closing|due|apply by|till", "deadline last date apply by closing closes date till"),
    "pay": (r"salary|stipend|pays?|ctc|lpa|package|compensation|earn", "stipend salary ctc ₹ lpa pay compensation per month inr lakh"),
    "eligibility": (r"eligib\w*|qualif\w*|degree|cgpa|gpa|age|batch|graduat\w*|experience|years|meet|require\w*",
                    "eligib qualif degree cgpa gpa graduat batch exp experience years yrs age b.tech b.e master bachelor require"),
    "stack": (r"stack|tech|tools?|technolog\w*|frameworks?|librar\w*|languages?|skills?",
              "stack python tools technolog framework librar language skills pytorch tensorflow sql react java"),
    "duration": (r"how long|duration|months?|weeks?|tenure", "duration months weeks month"),
    "place": (r"remote|hybrid|onsite|on-site|office|location|wfh|relocat\w*|work mode", "remote hybrid onsite office location work from home relocat"),
    "process": (r"interview|process|rounds?|selection|assessment", "interview process round selection assessment test"),
}
VERIFY = ("deadline", "pay", "eligibility")             # questions whose answer is re-checked on the job's own page
LIVE = re.compile(r"\b(?:currently|still open|still hiring|still available|live page|live posting|latest|refresh|recheck|"
                  r"check (?:the )?(?:link|posting|listing|page)|current (?:browser|page|posting|listing)|"
                  r"(?:job|posting|listing) (?:open|active|closed|expired)|browser tab)\b", re.I)
BROWSER_TAB = re.compile(r"\b(?:current (?:browser|tab)|(?:my|this|open) browser tab|in my browser)\b", re.I)
GENERIC = {"ai", "data", "digital", "smart", "global", "new", "next", "first", "open", "applied", "in", "of", "for",
           "and", "my", "one", "job", "jobs", "role", "the", "big", "cloud", "tech", "info", "best", "top", "hr"}
JOBISH = re.compile(r"\b(?:job|role|intern|internship|posting|position|opening|post|recruitment|vacanc\w*|company)\b", re.I)
STOP = {"the", "a", "an", "and", "or", "of", "for", "to", "in", "at", "on", "is", "are", "does", "do", "what", "which",
        "how", "job", "role", "me", "my", "i", "it", "its", "this", "that", "with", "about", "tell", "posting", "page"}
HEXID = re.compile(r"(?<![0-9a-z])[0-9a-f]{8,12}(?![0-9a-z])")


def topics(t: str) -> list[str]:
    return [k for k, (rx, _) in TOPICS.items() if re.search(rf"\b(?:{rx})\b", t, re.I)]


def _url_key(url: str) -> tuple:
    from .linkinfo import _linkedin_job_id

    try:
        u = urlsplit(url)
    except ValueError:
        return ()
    host = (u.hostname or "").removeprefix("www.")
    if host == "linkedin.com" or host.endswith(".linkedin.com"):
        if jid := _linkedin_job_id(u):
            return "linkedin.com", jid
    query = tuple(sorted((k, v) for k, v in parse_qsl(u.query)
                         if not (k.lower().startswith("utm_") or k.lower() in {"gclid", "fbclid", "gh_src"})))
    return host, u.path.rstrip("/"), query


def linked_job(db: DB, url: str) -> dict | None:
    """Match the posting URL or a saved alternate URL without dropping job-id query parameters."""
    if not (key := _url_key(url)):
        return None
    matches = []
    for jid, primary, alts in db.c.execute("SELECT id, url, urls FROM jobs WHERE url<>'' OR urls<>'[]'"):
        for candidate in [primary, *((json.loads(alts) or []) if alts else [])]:
            if candidate and _url_key(candidate) == key:
                matches.append(jid)
                break
    return db.get(matches[0]) if len(matches) == 1 else None


def posting_url(job: dict) -> str | None:
    for url in [job.get("url"), *(job.get("urls") or [])]:
        if isinstance(url, str) and url.startswith(("https://", "http://")):
            return url
    return None


def posting_request(db: DB, message: str) -> tuple[str, str, dict | None] | None:
    """A shared posting link, optionally with a question. Leave company homepages to company research."""
    from .linkinfo import is_url, _norm

    href = re.search(r"https?://[^\s<>]+", message, re.I)
    if not href and not is_url(message):
        return None
    url = _norm(href[0] if href else message)
    question = (message[:href.start()] + " " + message[href.end():]).strip(" \t\n:–—-") if href else ""
    try:
        u = urlsplit(url)
    except ValueError:
        return None
    if not u.hostname or u.username or u.password:
        return None
    job = linked_job(db, url)
    if job or LIVE.search(question) or re.search(r"\b(?:job|role|posting|stipend|salary)\b", question, re.I) or re.search(
            r"/(?:jobs/(?:view/|[^/?#]+)|job/[^/?#]+|jobposting/|careers/[^/?#]+|positions/[^/?#]+|"
            r"opportunities/[^/?#]+|internships/[^/?#]+)|[?&](?:currentJobId|jobId|gh_jid)=", url, re.I) or (
            (u.hostname or "").endswith(("lever.co", "ashbyhq.com", "myworkdayjobs.com")) and u.path.count("/") >= 2):
        return url, question or "Summarize this job posting", job
    return None


def _words(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9+#]+", (s or "").lower()) if w not in STOP and len(w) > 1}


def _names(company: str) -> set[str]:
    full = cname(_main_name(company))
    full = re.sub(r"(?:\s+(?:in|of|and|part|yc|w\d\d))+$", "", full).strip()
    out = {full} if len(full) >= 3 else set()
    first = full.split()[0] if full else ""
    if len(first) >= 3 and first not in GENERIC:
        out.add(first)
    return out


def mentioned(db: DB, t: str, most: int = 3) -> list[dict]:
    """The jobs this question names: by id, else by company (+ title words to pick the right posting), in the order named."""
    low = (t or "").lower()
    by_id = [j for i in HEXID.findall(low) if (j := db.get(i))]
    if HEXID.search(low):
        return list({j["id"]: j for j in by_id}.values())[:most]
    jobish = bool(JOBISH.search(low))
    q = _words(low)
    rank = {"interview": 0, "offer": 0, "applied": 1, "needs_you": 2, "queued": 2, "alerted": 3, "new": 3}
    best: dict[str, tuple] = {}
    for jid, title, company, status, score in db.c.execute(
            "SELECT id, title, company, status, score FROM jobs WHERE status NOT IN ('filtered','expired')"):
        names = _names(company)
        full = max(names, key=len, default="")
        for n in names:
            at = re.search(rf"(?<![a-z0-9]){re.escape(n)}(?![a-z0-9])", low)
            if not at:
                continue
            overlap = len(q & _words(title))
            if not overlap and not jobish:
                continue
            cand = (n != full, -overlap, rank.get(status, 4), -(score or 0), at.start(), jid)
            if n not in best or cand < best[n]:          # one pick per name the question used ("IQVIA" = IQVIA, Iqvia Biotech)
                best[n] = cand
    picks = list(best.values())
    if any(not c[0] for c in picks):                     # "Inspot IT" named in full: drop first-word guesses ("Agentic …")
        picks = [c for c in picks if not c[0]]
    elif picks:                                          # only first words ("KEA …", "Women …"): the best title match
        top = min(c[1] for c in picks)
        picks = [c for c in picks if c[1] == top]
    picks.sort(key=lambda c: c[4])                       # in the order the question names them
    return [db.get(c[5]) for c in picks[:most]]


def stated_duration(job: dict, question: str) -> str | None:
    """Answer simple duration questions from explicit internship or contract labels."""
    if ANALYSIS.search(question):
        return None
    if not re.fullmatch(r"(?:how long is |what(?:'s| is) the duration of ).+", question, re.I):
        return None
    if re.search(r"\b(?:and|or|notice|probation|interview|application|training|trial|process|commute|break|shift|leave|onboarding|deadline|wait|benefits?)\b|[?].+|[,;]", question, re.I):
        return None
    period = r"(\d+(?:\s*[-–]\s*\d+)?[ -]+(?:days?|weeks?|months?|years?))"
    text = (job["title"] + "\n" + (job.get("description") or "")).replace("*", "")
    matches = re.findall(r"\b" + period + r"[ -]+(?:internship|contract)\b", text, re.I)
    matches += re.findall(r"\b(?:internship|contract) duration[ \t]*[:–-][ \t]*" + period + r"\b", text, re.I)
    values = {v.lower().strip() for v in matches}
    if len(values) == 1:
        return f"The posting lists a duration of {values.pop()} [{job['id'][:8]}]."
    return None


def stated_experience(text: str, question: str) -> str | None:
    """Use an explicit experience label when the question asks for a number or range."""
    if not re.search(r"\b(?:experience range|how many years.{0,40}(?:experience|required|needed)|years of experience)\b",
                     question, re.I):
        return None
    if re.search(r"\b(?:and|or|compare|interview|internship count)\b", question, re.I):
        return None
    years = {re.sub(r"\s*[-–—]\s*", "–", m) for m in re.findall(
        r"\bexp(?:erience)?(?: range| required)?\s*[:–-]\s*"
        r"(\d+(?:\s*[-–—]\s*\d+|\+)?)\s*(?:yrs?\.?|years?)\b", text, re.I)}
    return years.pop() if len(years) == 1 else None


def stated_work_mode(text: str, question: str) -> str | None:
    mode = r"remote|hybrid|on[- ]?site|in[- ]office"
    if not re.search(rf"\b(?:{mode}|work (?:mode|arrangement)|wfh)\b", question, re.I):
        return None
    if re.search(r"\b(?:and|or|compare|why)\b", question, re.I):
        return None
    candidates = []
    for line in text.splitlines():
        line = line.strip(" \t-*#")
        if label := re.match(r"(?:work (?:mode|arrangement)|(?:work )?location)\s*:\s*(.+)", line, re.I):
            candidates.append(label[1])
        elif re.fullmatch(rf"(?:{mode})(?: mode| in [\w ,.-]+)?[.!]?", line, re.I):
            candidates.append(line)
    if any(re.search(r"\b(?:no|not|only if|subject to)\b", line, re.I) for line in candidates):
        return None
    modes = {m.lower().replace("-", "").replace(" ", "") for line in candidates
             for m in re.findall(rf"\b({mode})\b", line, re.I)}
    if len(modes) == 1:
        value = modes.pop()
        return "in-office" if value == "inoffice" else value
    return None


def passages(text: str, question: str, budget: int = 2500) -> str:
    """The posting whole when it fits; else its opening plus the sentences that answer the question, in order."""
    text = (text or "").strip()
    if len(text) <= budget:
        return text
    if budget < 8:
        return text[:max(0, budget)]
    topic_names = topics(question)
    if ANALYSIS.search(question):
        topic_names.append("eligibility")
    anchors = {w for k in topic_names for w in TOPICS[k][1].split()}
    query = _words(question)
    parts = []
    width = min(400, max(1, budget // 2 - 3))
    for paragraph in re.split(r"\n+|(?<=[.!?•])\s+", text):
        parts.extend(textwrap.wrap(paragraph, width=width, break_on_hyphens=False))
    if not parts:
        return ""
    def score(part):
        words = _words(part)
        # Topic matches outweigh the company and title repeated in boilerplate.
        return (sum(any(word.startswith(a) for word in words) for a in anchors), len(query & words))
    selected = {0}
    used = len(parts[0])
    ranked = sorted(enumerate(map(score, parts)), key=lambda item: item[1], reverse=True)
    for i, weight in ranked:
        if i and weight != (0, 0) and used + 3 + len(parts[i]) <= budget:
            selected.add(i)
            used += 3 + len(parts[i])
    return " … ".join(parts[i] for i in sorted(selected))


# ── the job's own page ─────────────────────────────────────────────────────
NEEDS_JS = re.compile(r"enable javascript|requires javascript|you need to enable|please turn on javascript", re.I)
UNREADABLE = re.compile(r"\b(?:just a moment|access denied|verify (?:you are|that you.re) human|"
                        r"sign in to (?:continue|view)|page not found|job not found)\b", re.I)
CLOSED = re.compile(r"\b(?:no longer accepting applications|(?:this|the) (?:job|posting) "
                    r"(?:is no longer available|has been (?:closed|removed|filled)))\b", re.I)


def _markdown(html: str, url: str = "") -> str:
    """Main text as Markdown, headings and lists kept; menus, scripts and footers dropped."""
    from bs4 import BeautifulSoup
    from markdownify import markdownify
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript", "nav", "header", "footer", "aside", "form", "svg", "iframe"]):
        tag.decompose()
    main = soup.find("main") or soup.find("article") or soup.find(attrs={"role": "main"}) or soup.body or soup
    md = markdownify(str(main), heading_style="ATX", bullets="-", strip=["a", "img"])
    text = re.sub(r"\n{3,}", "\n\n", md).strip()
    if url:
        from .notify import pay_text
        from .sources.ats_more import parse_jsonld

        try:
            postings = parse_jsonld(html, url)
        except (AttributeError, TypeError, ValueError):
            postings = []
        matches = [j for j in postings if j.get("title") and _url_key(j["url"]) == _url_key(url)]
        if len(matches) == 1:
            job = matches[0]
            label = " · ".join(v for k in ("title", "company", "location") if (v := job.get(k)))
            data = [label, pay_text(job), job.get("description")]
            text = "\n\n".join(v for v in [*(x for x in data if x), text] if v)
    return text


def _ensure(db: DB) -> None:
    db.c.execute("CREATE TABLE IF NOT EXISTS page_cache (url TEXT PRIMARY KEY, at REAL, text TEXT, how TEXT)")


def page(db: DB, url: str, timeout: float = 10, ttl: float = 600) -> dict:
    """Read public posting text. A cached result reports when it was fetched."""
    _ensure(db)
    if ttl and (row := db.c.execute("SELECT at, text, how FROM page_cache WHERE url=? AND at > ?",
                                   (url, time.time() - ttl)).fetchone()):
        return {"url": url, "text": row[1], "how": row[2], "at": row[0], "cached": True}
    import requests
    from .companies import _render
    key = _url_key(url)
    public = f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{key[1]}" if key[:1] == ("linkedin.com",) and len(key) == 2 else url
    html, how = "", "page"
    try:
        r = requests.get(public, timeout=timeout, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Chrome/130 Safari/537.36"})
        if r.status_code >= 400:
            return {"url": url, "error": f"the page answered {r.status_code}"}
        target = r.url if isinstance(r.url, str) and r.url else public
        path = urlsplit(target).path.rstrip("/")
        if _url_key(url) != _url_key(target) and (
                path.lower() in ("", "/jobs", "/careers", "/search") or
                re.search(r"/(?:login|signin|sign-in|authwall)(?:/|$)", path, re.I)):
            return {"url": url, "error": "the link redirected away from the posting"}
        html = r.text
    except requests.RequestException as exc:
        return {"url": url, "error": f"couldn't open it ({type(exc).__name__})"}
    text = _markdown(html, target)
    if UNREADABLE.search(text[:450]):
        return {"url": url, "error": "the page shows a login, access check or unavailable posting"}
    if len(text) < 35 or NEEDS_JS.search(html[:20000]) and len(text) < 150:   # an app shell: render it
        html, how = _render(public), "browser"
        text = _markdown(html, target) if html else ""
    if CLOSED.search(text[:600]):
        return {"url": url, "error": "the page says the posting or applications are closed"}
    if UNREADABLE.search(text[:450]):
        return {"url": url, "error": "the browser shows a login, access check or unavailable posting"}
    if len(text) < 35:
        return {"url": url, "error": "the page had no readable text"}
    db.c.execute("INSERT OR REPLACE INTO page_cache VALUES (?,?,?,?)", (url, time.time(), text[:60000], how))
    db.c.commit()
    return {"url": url, "text": text, "how": how, "at": time.time()}


def pages(db: DB, urls: list[str], *, refresh: bool = False) -> list[dict]:
    """Up to 3 pages at once, 10 s each (the browser fallback has its own 30 s)."""
    def read(url):
        worker_db = DB(db.path)
        try:
            return page(worker_db, url, ttl=0) if refresh else page(worker_db, url)
        finally:
            worker_db.c.close()

    with ThreadPoolExecutor(max_workers=3) as ex:
        return list(ex.map(read, urls[:3]))


# ── steps the model sees before it answers ─────────────────────────────────
def prefetch(db: DB, ctx: dict, t: str, details, link, *, posting=None) -> tuple[list[dict], list[dict]]:
    """(jobs named, tool steps): each named job's details (the parts that answer t) and, for deadline / pay /
    eligibility questions, what its own page says now."""
    fresh = bool(posting or LIVE.search(t))
    jobs = ([posting[1]] if posting[1] else []) if posting else mentioned(db, t)
    steps = []
    urls = [(posting[1], posting[0])] if posting else [
        (j, u) for j in jobs if (fresh or any(k in VERIFY for k in topics(t))) and (u := link(j))]
    verified = set()
    if urls:
        ctx["progress"]("🔎 checking the job's own page…")
        for (j, u), p in zip(urls, pages(db, [u for _, u in urls], refresh=fresh)):
            res = {"url": u}
            if j:
                res.update(id=j["id"][:8], title=j["title"], company=j["company"])
            if j and "text" in p and (title := _words(j["title"]) - GENERIC):
                common = title & _words(p["text"])
                if len(common) * 2 < len(title):
                    p = {"error": "the page didn't match the saved job title"}
            if "text" in p:
                res.update(says=passages(p["text"], t, 2500).replace(" … ", "\n…\n"), cached=p.get("cached", False))
                if j:
                    verified.add(j["id"])
            else:
                res["error"] = p["error"]
            steps.append({"tool": "job_page", "args": {"url": u}, "result": res})
    for j in jobs:
        if j["id"] not in verified:
            steps.append({"tool": "job_details", "args": {"id": j["id"][:8]}, "result": details(db, ctx, j["id"])["data"]})
    return jobs, steps


def cite(ans: str, steps: list[dict], jobs: list[dict]) -> str:
    """Only ids the tools returned survive; an answer about exactly one job that names none gets that job's id."""
    ok = set()
    for step in steps:
        data = step.get("result")
        for row in data if isinstance(data, list) else [data]:
            if isinstance(row, dict) and HEXID.fullmatch(str(row.get("id", ""))):
                ok.add(row["id"][:8].lower())

    def keep(m):
        return m.group(0) if m.group(0)[:8] in ok else ""
    ans = re.sub(r"\[([0-9a-f]{6,16})\]", lambda m: m[0] if m[1].lower()[:8] in ok else "", ans, flags=re.I)
    ans = re.sub(r"\s*\[\s*\]", "", HEXID.sub(keep, ans)).strip()
    named = {i[:8] for i in HEXID.findall(ans.lower())}
    if not named and len(jobs) == 1 and not re.fullmatch(r"\W*not (?:found|in the posting)\W*", ans, re.I):
        ans = f"{ans.rstrip()} [{jobs[0]['id'][:8]}]"
    return ans


def scam_note(db: DB, t: str, ans: str, jobs: list[dict]) -> str:
    """'⚠ X looks like a scam …' for any job the answer is about that is flagged, when applying is in question."""
    if not (APPLYING.search(t) or re.search(r"\bapply\b", ans, re.I)):
        return ""
    ids = {i[:8] for i in HEXID.findall(ans.lower())} | {j["id"][:8] for j in jobs}
    out = []
    for i in ids:
        j = db.get(i)
        if j and "scam?" in (j.get("flags") or []):
            why = next((r for r in j.get("reasons") or [] if "scam" in r), "looks like a scam")
            out.append(f"⚠️ {j['title']} · {j['company']} [{i}]: {why.lstrip('⚠ ')}. Don't pay anything; check the "
                       f"company's own careers page before applying.")
    return "\n".join(out)


def sources(steps: list[dict]) -> str:
    lines = []
    for step in steps:
        if step["tool"] != "job_page":
            continue
        result = step["result"]
        if "error" in result:
            lines.append(f"Live check unavailable ({result['error']}): {result['url']}")
        else:
            label = "Recent copy of the job page" if result.get("cached") else "Checked on the job's page today"
            lines.append(f"{label}: {result['url']}")
    if any(s["tool"] == "job_details" for s in steps):
        lines.append("Saved posting details are from the tracker.")
    return "\n".join(lines)


# ── tools the model can call ───────────────────────────────────────────────
def closing_soon(db: DB, days: int = 7) -> list[dict]:
    """Open jobs (any kind) whose last date is between today and `days` from now, soonest first."""
    today = dt.date.today()
    return [db.get(r[0]) for r in db.c.execute(
        "SELECT id FROM jobs WHERE status IN ('new','alerted','queued','needs_you','filled') AND deadline BETWEEN ? AND ? "
        "ORDER BY deadline, score DESC", (str(today), str(today + dt.timedelta(days=int(days)))))]


def best_paid(jobs: list[dict]) -> list[dict]:
    """Postings that list pay, highest first (per year: a monthly stipend ×12); the rest after, by score."""
    per_year = lambda j: (j.get("pay_max") or j.get("pay_min") or 0) * (12 if (j.get("pay_period") or "") == "month" else 1)  # noqa: E731
    return sorted(jobs, key=lambda j: (-per_year(j), -(j.get("score") or 0)))


def closing_days(t: str) -> dict | None:
    """"which jobs close tomorrow / this week / in 3 days" → closing_soon's args."""
    m = re.search(r"\b(?:clos\w*|deadlines?|last dates?|due)\b.*?\b(today|tomorrow|this week|next week|in (\d+) days?)\b|"
                  r"\b(today|tomorrow|this week)\b.*?\b(?:clos\w*|deadlines?|last dates?)\b", t or "", re.I)
    if not m:
        return None
    w = (m[1] or m[3]).lower()
    return {"today": {"days": 0}, "tomorrow": {"start": 1, "days": 1}, "this week": {"days": 7},
            "next week": {"start": 7, "days": 14}}.get(w) or {"days": int(m[2])}


def t_closing_soon(db: DB, ctx: dict, days: int = 7, start: int = 0):
    from .assistant import _cards
    days, start = int(days), int(start)
    jobs = [j for j in closing_soon(db, days) if j["deadline"][:10] >= str(dt.date.today() + dt.timedelta(days=start))]
    when = {(1, 1): "tomorrow", (0, 0): "today"}.get((start, days), f"in the next {days} days")
    if not jobs:
        return {"data": [], "show": [f"No open job closes {when}."]}
    return _cards(db, ctx, jobs, f"⏰ <b>{len(jobs)} open job{'s' * (len(jobs) > 1)} close {when}</b>", 5)


# ── Telegram's size limit ──────────────────────────────────────────────────
def _fit(msgs: list[str]) -> list[str]:
    """Every message ≤ 3500 chars, split between blocks (a card is never cut)."""
    out: list[str] = []
    for m in msgs:
        if len(m) <= _LIMIT:
            out.append(m)
            continue
        blocks = []
        for b in m.split("\n\n"):
            while len(b) > _LIMIT:
                cut = b.rfind("\n", 0, _LIMIT)
                cut = cut if cut > 0 else _LIMIT
                blocks.append(b[:cut])
                b = b[cut:].lstrip("\n")
            blocks.append(b)
        out += [p.strip() for p in _pages("", blocks, limit=_LIMIT)]
    return [m for m in out if m.strip()]


def _join(show: list[str]) -> list[str]:
    """Cards → whole messages: as many blocks as fit per message."""
    return _fit([p.strip() for p in _pages("", [s for s in show if s], limit=_LIMIT)])


