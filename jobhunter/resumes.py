"""Your own resume PDF: the file every application uploads (config/resume.pdf).

Set it with `hunt resume --use FILE` or by sending the PDF to your Telegram bot.
The previous file is kept in data/resume-history/ (newest 10).
"""
from __future__ import annotations

import datetime as dt
import html
import io
import re
import shutil
import tempfile
import textwrap
from functools import lru_cache
from pathlib import Path

from . import config

MAX_BYTES = 5 * 1024 * 1024
MATCH_REQUEST = re.compile(
    r"(?:(?:resume|résumé|cv) (?:matches|jobs)|(?:(?:find|show|list) (?:me )?)?"
    r"(?:jobs|roles|openings) (?:for|from|based on|matching) my (?:latest |updated |new )?(?:resume|résumé|cv))[.!? ]*", re.I)
DETAIL_REQUEST = re.compile(r"(?:read my |show my )?(?:resume|résumé|cv) (?:details|text|skills)[.!? ]*", re.I)


def send_current(api, chat, send):
    import requests
    from .apply.runner import my_resume
    resume = my_resume()
    if not resume:
        send(api, chat, "No résumé yet. Send your PDF to upload one.")
        return
    try:
        with resume.open("rb") as fh:
            response = requests.post(f"{api}/sendDocument", timeout=60, data={"chat_id": chat,
                "caption": f"Current résumé ({resume.name}). Send a new PDF to replace it."},
                files={"document": (resume.name, fh, "application/pdf")})
            response.raise_for_status()
    except (OSError, requests.RequestException) as exc:
        send(api, chat, f"Couldn't send the résumé ({type(exc).__name__}). Try /resume again.")


def check(data: bytes) -> tuple[bool, str, int]:
    """(ok, message, pages): a real PDF, under 5 MB, 1-3 pages, with readable text."""
    ok, message, pages, _ = _read(data)
    return ok, message, pages


def _read(data: bytes) -> tuple[bool, str, int, str]:
    if not data.startswith(b"%PDF"):
        return False, "Send a PDF.", 0, ""
    if len(data) > MAX_BYTES:
        return False, f"too big ({len(data) // 1024} KB). The limit is 5 MB.", 0, ""
    try:
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(data))
        pages = len(reader.pages)
        if not 1 <= pages <= 3:
            return False, f"{pages} pages. Send a résumé with 1–3 pages.", pages, ""
        extracted = [(page.extract_text() or "").strip() for page in reader.pages]
    except Exception as exc:
        return False, f"the PDF can't be read ({type(exc).__name__})", 0, ""
    text = "\n\n".join(extracted)
    if not all(extracted) or len(text) < 200:
        return False, "Every page needs selectable text. Export a text-based PDF and send it again.", pages, ""
    return True, "ok", pages, text


@lru_cache(maxsize=1)
def _active(path: Path, signature: tuple[int, int, int]) -> str:
    return _read(path.read_bytes())[3]


def active_text() -> str:
    path = config.path("config", "resume.pdf")
    try:
        stat = path.stat()
        return _active(path, (stat.st_ino, stat.st_mtime_ns, stat.st_size))
    except OSError:
        return ""


def document_skills(text: str) -> list[str]:
    from .tailor import keywords
    section = re.search(r"(?im)^\s*(?:(?:technical|core) )?skills\b[ \t]*:?[ \t]*([\s\S]*)", text)
    listed = []
    if section:
        body = re.split(r"(?im)^\s*(?:experience|work experience|education|projects|certifications|"
                        r"achievements|publications|interests|languages|summary|leadership)\s*:?\s*$", section[1])[0]
        for line in body.splitlines():
            for term in re.split(r"[,;|•]", line.partition(":")[2] if ":" in line else line):
                term = term.strip(" \t-–")
                if 2 <= len(term) <= 32 and len(term.split()) <= 4:
                    listed.append(term)
    return list({skill.casefold(): skill for skill in [*listed, *keywords(text)]}.values())


def details(skills_only: bool = False) -> list[str]:
    from .notify import pages
    text = active_text()
    if not text:
        return ["Send a text-based résumé PDF to read it here."]
    if skills_only:
        text = ", ".join(document_skills(text)) or "I found no skills I could identify in this PDF."
    chunks = [html.escape(chunk, quote=False) for line in text.splitlines()
              for chunk in textwrap.wrap(line, width=600, replace_whitespace=False)]
    return pages("<b>Skills in the current PDF</b>" if skills_only else "<b>Text from the current résumé PDF</b>", chunks)


def matches(db) -> list[str]:
    from .notify import apply_link, pages
    from .tailor import keywords
    from .util import clip, now

    text = active_text()
    if not text:
        return ["Send a text-based résumé PDF to get job matches."]
    skills = document_skills(text)
    today = now().date().isoformat()
    rows = db.query(status=["new", "alerted", "queued", "needs_you"], kind="private", limit=-1,
                    order="found_at DESC, score DESC")
    ranked = []
    skill_keys = {skill.casefold() for skill in skills}
    for job in rows:
        link = apply_link(job)
        if not link or "scam?" in (job.get("flags") or []) or (job.get("deadline") and job["deadline"] < today):
            continue
        asked = list({term.casefold(): term for term in
                      keywords(f"{job['title']}\n{job.get('description') or ''}", extra=skills)}.values())
        overlap = [term for term in asked if term.casefold() in skill_keys]
        if overlap:
            ranked.append((job, overlap, [term for term in asked if term not in overlap], link))
    ranked.sort(key=lambda row: (len(row[1]), -len(row[2]), row[0]["score"]), reverse=True)
    head = "<b>Saved jobs matching your current résumé PDF</b>"
    if not ranked:
        return [head + "\nNo explicit skill overlap in the open saved listings checked. Use /scan to refresh the tracker."]
    blocks = []
    for job, overlap, other, link in ranked[:5]:
        e = html.escape
        block = (f"<b>{e(clip(job['title'], 120))}</b> · {e(clip(job['company'], 80))} /show_{job['id'][:8]}\n"
                 f"{e(job.get('location') or 'Location unavailable')} · {link}\n"
                 f"In both PDF and listing · {e(', '.join(overlap[:10]))}")
        if other:
            block += "\nOther skills mentioned · " + e(", ".join(other[:6]))
        blocks.append(block)
    return pages(head, [*blocks, "Ranked by shared skills. Opening status is from the tracker. Tap the posting to verify."])


def deliver_matches(db, chat: str, send) -> None:
    from .chat_info import card_ids
    from .chat_memory import ensure

    ensure(db)
    with db.c:
        db.c.execute("DELETE FROM chat_pending WHERE chat=?", (chat,))
    db.set_state("chat_more:" + chat, [])
    shown = []
    for page in matches(db):
        if not send(page):
            break
        shown.extend(card_ids(page))
    db.set_state("telegram_context:" + chat, {"kind": "jobs", "jobs": shown} if shown else {})


def upload_reply(db, api, chat, ok, message, send):
    from . import delivery, resume_profile
    parts = [("✓ Résumé " if ok else "✗ Résumé upload failed · ") + html.escape(message)]
    if ok:
        deliver_matches(db, chat, lambda page: parts.append(page) or True)
    delivery.enqueue(db, chat, parts)
    delivery.drain(db, chat, lambda page, markup: send(api, chat, page, markup))
    if ok:
        try:
            review = resume_profile.command("review")
            parts = review if isinstance(review, list) else [review]
        except Exception:
            parts = ["Your PDF was saved. Profile extraction is unavailable; retry /profile review."]
        delivery.enqueue(db, chat, parts)
        delivery.drain(db, chat, lambda page, markup: send(api, chat, page, markup))


def use(src: Path | None = None, data: bytes | None = None) -> tuple[bool, str]:
    if data is None:
        if not src or not src.is_file():
            return False, f"no such file: {src}"
        data = src.read_bytes()
    ok, why, pages = check(data)
    if not ok:
        return False, why
    dst = config.path("config", "resume.pdf")
    hist = config.data_dir() / "resume-history"
    if dst.is_file():
        if dst.read_bytes() == data:
            from .resume_profile import uploaded
            uploaded()
            return True, f"that's already your resume ({pages} pages)"
        hist.mkdir(exist_ok=True)
        shutil.copyfile(dst, hist / dt.datetime.now().strftime("resume-%Y%m%d-%H%M%S-%f.pdf"))
        for old in sorted(hist.glob("resume-*.pdf"))[:-10]:
            old.unlink()
    from .selection import register, versions
    versions()                                  # the resume you had until now becomes v1 before it's replaced
    with tempfile.NamedTemporaryFile(dir=dst.parent, prefix=".resume-", delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(data)
            out.close()
            tmp.replace(dst)
        finally:
            tmp.unlink(missing_ok=True)
    ver = register(data)
    from .resume_profile import uploaded
    uploaded()
    s = config.cfg("search").get("apply", {}).get("resume", "own")
    from .apply.runner import my_resume
    up = my_resume()
    upload = f"Own-résumé applications use {up.name}." if s == "own" and up else "Applications are set to use a tailored résumé."
    return True, f"saved as {ver} ({pages} pages read). {upload} Review extracted profile changes with /profile review."


def receive(api: str, token: str, doc: dict) -> tuple[bool, str]:
    """Download one Telegram PDF with both declared and actual size limits."""
    import requests

    name = doc.get("file_name") or ""
    if doc.get("mime_type") != "application/pdf" and not name.lower().endswith(".pdf"):
        return False, "Send your résumé as a PDF."
    if (doc.get("file_size") or 0) > MAX_BYTES:
        return False, "That PDF exceeds 5 MB. Export a smaller PDF."
    try:
        response = requests.get(f"{api}/getFile", params={"file_id": doc["file_id"]}, timeout=20)
        response.raise_for_status()
        path = response.json()["result"]["file_path"]
        with requests.get(f"https://api.telegram.org/file/bot{token}/{path}", timeout=20, stream=True) as download:
            download.raise_for_status()
            data = bytearray()
            for chunk in download.iter_content(65536):
                data.extend(chunk)
                if len(data) > MAX_BYTES:
                    return False, "That PDF exceeds 5 MB. Export a smaller PDF."
    except (requests.RequestException, KeyError, ValueError) as exc:
        return False, f"Download failed ({type(exc).__name__}). Send it again."
    return use(data=bytes(data))
