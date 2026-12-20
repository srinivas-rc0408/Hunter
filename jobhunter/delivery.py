"""Durable FIFO for Telegram replies. Delivery is at least once after a crash."""
import time
import uuid
import html
import json
import re


def ensure(db):
    db.c.executescript("""
    CREATE TABLE IF NOT EXISTS telegram_outbox (
        id INTEGER PRIMARY KEY AUTOINCREMENT, chat TEXT NOT NULL,
        body TEXT NOT NULL, checkpoint TEXT, markup TEXT NOT NULL DEFAULT '{}', attempts INTEGER NOT NULL DEFAULT 0,
        retry_at REAL NOT NULL DEFAULT 0, lease TEXT, leased_until REAL NOT NULL DEFAULT 0
    );
    CREATE INDEX IF NOT EXISTS telegram_outbox_chat ON telegram_outbox(chat, id);
    """)
    if "markup" not in {row[1] for row in db.c.execute("PRAGMA table_info(telegram_outbox)")}:
        db.c.execute("ALTER TABLE telegram_outbox ADD COLUMN markup TEXT NOT NULL DEFAULT '{}'")


def enqueue(db, chat, parts, checkpoint=None):
    ensure(db)
    safe = []
    for part in parts:
        if len(part) <= 3800:
            safe.append(part)
        else:
            plain = html.unescape(re.sub(r"<[^>]+>", "", part))
            safe.extend(html.escape(plain[i:i + 600], quote=False) for i in range(0, len(plain), 600))
    parts = safe
    from .outcomes import buttons_for
    with db.c:
        db.c.executemany("INSERT INTO telegram_outbox(chat,body,checkpoint,markup) VALUES (?,?,?,?)",
                         [(chat, text, checkpoint if i == len(parts) - 1 else None,
                           json.dumps(buttons_for(text, db, chat=chat) or {}))
                          for i, text in enumerate(parts)])


def drain(db, chat, send, *, limit=30):
    """Lease the oldest reply; failures retain it and all following pages."""
    ensure(db)
    for _ in range(limit):
        token, at = uuid.uuid4().hex, time.time()
        with db.c:
            row = db.c.execute("""UPDATE telegram_outbox SET lease=?, leased_until=?
                WHERE id=(SELECT id FROM telegram_outbox WHERE chat=? ORDER BY id LIMIT 1)
                AND retry_at<=? AND leased_until<=? RETURNING *""",
                               (token, at + 600, chat, at, at)).fetchone()
        if row is None:
            break
        try:
            ok = send(row["body"], json.loads(row["markup"]))
        except Exception:
            ok = False
        with db.c:
            if ok:
                removed = db.c.execute("DELETE FROM telegram_outbox WHERE id=? AND lease=?",
                                       (row["id"], token)).rowcount
                if removed and row["checkpoint"]:
                    db.c.execute("INSERT INTO events VALUES ('', ?, 'brief_sent', 'telegram-hi')",
                                 (row["checkpoint"],))
            else:
                db.c.execute("""UPDATE telegram_outbox SET attempts=attempts+1, retry_at=?,
                    lease=NULL, leased_until=0 WHERE id=? AND lease=?""",
                             (time.time() + min(3600, 15 * 2 ** min(row["attempts"], 8)), row["id"], token))
                break
    return not db.c.execute("SELECT 1 FROM telegram_outbox WHERE chat=? LIMIT 1", (chat,)).fetchone()
