"""Local conversation history and bounded recall for Telegram."""
from __future__ import annotations

import heapq
import html
import json
import re
import time

from .answer import STOP, _join
from .db import DB

NAME = "Ducky"
ADDRESS = re.compile(r"^(?:hey\s+)?ducky(?:\s+|\s*[,!:]\s*)", re.I)
IDENTITY = re.compile(r"^(?:(?:hey\s+)?ducky(?:[, ]+hi)?|who are you|what is your name|what's your name|are you ducky)[?! .]*$", re.I)
NOTE = re.compile(r"^(?:please )?remember (?:that )?(.+)$", re.I | re.S)
RECALL = re.compile(r"^(?:(?:what did i (?:say|tell you)(?: about (.+?))?)|"
                    r"(?:what do you remember about (.+?))|what did i ask you to remember)[?! .]*$", re.I)
REPLY_RECALL = re.compile(r"^(?:what did you (?:say|tell me|reply|answer)|remind me what you (?:said|told me))"
                          r"(?: (?:about|on) (.+?))?[?! .]*$", re.I)
COMMON = STOP | {"you", "did", "said", "say", "told", "remember"}


def control(db: DB, chat: str, text: str):
    """Explicit controls are never themselves remembered or sent to a model."""
    match = re.fullmatch(r"/?memory(?:@\w+)?(?:\s+(.*))?", text, re.I | re.S)
    if not match:
        return None
    ensure(db)
    arg = (match[1] or "list").strip()
    action, _, rest = arg.partition(" ")
    action = action.lower()
    help_text = ("Use /memory list, /memory export, /memory forget ID, /memory forget all, "
                 "or /memory correct ID replacement text. IDs come from /memory list. "
                 "This controls this chat's local history; Telegram messages and existing backups are separate.")
    if action in ("list", "export"):
        rows = db.c.execute("SELECT rowid AS id, at, role, text FROM chat_turns WHERE chat=? ORDER BY at, rowid",
                            (chat,)).fetchall()
        if action == "export":
            payload = json.dumps([dict(row) for row in rows], ensure_ascii=False, indent=2)
            chunks = [payload[i:i + 600] for i in range(0, len(payload), 600)]
            return [f"<b>Chat memory export · JSON · {i}/{len(chunks)}</b>\n<pre>{html.escape(chunk)}</pre>"
                    for i, chunk in enumerate(chunks, 1)]
        users = [row for row in rows if row["role"] == "user"][-30:]
        return _join(["<b>Remembered messages · most recent 30</b>",
                      *(f"{row['id']}: {html.escape(row['text'][:500])}" for row in users), help_text])
    if action not in ("forget", "correct") or not rest:
        return help_text
    ident, _, replacement = rest.strip().partition(" ")
    all_rows = action == "forget" and ident.lower() == "all" and not replacement
    if not all_rows and (not ident.isdigit() or (action == "correct" and not replacement.strip())):
        return help_text
    with db.c:
        if all_rows:
            db.c.execute("DELETE FROM chat_turns WHERE chat=?", (chat,))
        else:
            row = db.c.execute("SELECT rowid FROM chat_turns WHERE chat=? AND rowid=? AND role='user'",
                               (chat, ident)).fetchone()
            if not row:
                return "No remembered user message with that ID in this chat."
            if action == "correct":
                db.c.execute("UPDATE chat_turns SET text=? WHERE chat=? AND rowid=?", (replacement, chat, ident))
            else:
                db.c.execute("DELETE FROM chat_turns WHERE chat=? AND rowid=?", (chat, ident))
            # Old answers may repeat the deleted or corrected fact.
            db.c.execute("DELETE FROM chat_turns WHERE chat=? AND role!='user'", (chat,))
        db.c.execute("DELETE FROM chat_pending WHERE chat=?", (chat,))
        db.c.execute("DELETE FROM state WHERE k IN (?,?)", ("telegram_context:" + chat, "chat_more:" + chat))
        if db.c.execute("SELECT 1 FROM sqlite_master WHERE name='telegram_outbox'").fetchone():
            db.c.execute("DELETE FROM telegram_outbox WHERE chat=?", (chat,))
    return "Chat memory updated. Old assistant replies, pending replies and conversation context were cleared."


def ensure(db: DB) -> None:
    db.c.executescript("""
    CREATE TABLE IF NOT EXISTS chat_turns (chat TEXT, at REAL, role TEXT, text TEXT);
    CREATE INDEX IF NOT EXISTS chat_turns_chat ON chat_turns(chat, at);
    CREATE TABLE IF NOT EXISTS chat_pending (chat TEXT PRIMARY KEY, at REAL, tool TEXT, args TEXT, what TEXT);
    """)


def history(db: DB, chat: str, n: int = 10) -> list[tuple[str, str]]:
    rows = db.c.execute("SELECT role, text FROM chat_turns WHERE chat=? ORDER BY at DESC, rowid DESC LIMIT ?", (chat, n)).fetchall()
    return [(r[0], r[1]) for r in reversed(rows)]


def remember(db: DB, chat: str, role: str, text: str) -> None:
    plain = text if role == "user" else html.unescape(re.sub(r"<[^>]+>", "", text))
    db.c.execute("INSERT INTO chat_turns VALUES (?,?,?,?)", (chat, time.time(), role, plain))
    db.c.commit()


def record(db: DB, chat: str, text: str, reply: str | list[str] | None) -> None:
    at = time.time()
    turns = [(chat, at, "user", text)]
    if reply is not None:
        role = "assistant (recall)" if RECALL.fullmatch(text) or REPLY_RECALL.fullmatch(text) else "assistant"
        body = reply if isinstance(reply, str) else "\n".join(reply)
        turns.append((chat, at, role, html.unescape(re.sub(r"<[^>]+>", "", body))))
    with db.c:
        db.c.executemany("INSERT INTO chat_turns VALUES (?,?,?,?)", turns)


def _terms(text: str) -> set[str]:
    return {w for w in re.findall(r"[\w+#]+", text.casefold()) if len(w) >= 3 and w not in COMMON}


def _relevant(db: DB, chat: str, query: str, *, skip: int, limit: int, notes: bool = False,
              role: str = "user") -> list[str]:
    terms = _terms(query)
    rows = db.c.execute("""SELECT text FROM chat_turns WHERE chat=? AND role=?
                           ORDER BY at DESC, rowid DESC LIMIT -1 OFFSET ?""", (chat, role, skip))

    def matches():
        for index, (text,) in enumerate(rows):
            if role == "user" and (RECALL.fullmatch(text) or REPLY_RECALL.fullmatch(text)):
                continue
            note = NOTE.fullmatch(text)
            if notes and not note:
                continue
            score = len(terms & _terms(text)) if terms else 0
            if score or notes or (not terms and not query):
                yield score, -index, note[1] if notes else text

    # ponytail: scan one chat's user messages. Use an indexed search if chat history grows large.
    best = heapq.nlargest(limit, matches())
    return [item[2] for item in sorted(best, key=lambda item: item[1])]


def context(db: DB, chat: str, query: str) -> list[tuple[str, str]]:
    recent = history(db, chat)
    older = _relevant(db, chat, query, skip=sum(role == "user" for role, _ in recent), limit=4)
    return [("user (earlier)", text[:900]) for text in older] + [(role, text[:800]) for role, text in recent]


def requested_reply(db: DB, chat: str, text: str) -> str | list[str] | None:
    if IDENTITY.fullmatch(text):
        return f"I'm {NAME}, your JobHunter AI assistant. Ask me a question or send /help."
    if recall := REPLY_RECALL.fullmatch(text):
        topic = recall[1] or ""
        found = _relevant(db, chat, topic, skip=0, limit=3 if topic else 1, role="assistant")
        if not found:
            return "I couldn't find an earlier reply about that in this chat."
        return _join([f"<b>Earlier replies from {NAME}</b> · saved conversation", *
                      (html.escape(row[:1800], quote=False) + ("…" if len(row) > 1800 else "") for row in found)])
    if NOTE.fullmatch(text):
        return "Saved in this chat. Ask what you told me about a topic to recall it."
    if recall := RECALL.fullmatch(text):
        topic = next((group for group in recall.groups() if group and group.casefold() != "me"), "")
        notes = not topic and "remember" in text.casefold()
        found = _relevant(db, chat, topic, skip=0, limit=8, notes=notes)
        if not found:
            return "I couldn't find a matching message in this chat."
        return _join(["<b>From your earlier messages</b>", *(html.escape(row, quote=False) for row in found)])
    return None
