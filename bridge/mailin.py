"""Email in: read a dedicated mailbox over IMAP and turn allowed messages into Inbox notes.

A message becomes a note only if the sender is on MAIL_ALLOWED_SENDERS AND the subject
contains MAIL_SECRET. Everything else is skipped and summarised in one alert per check.
Attachments are never saved; HTML is reduced to text."""
import email
import email.policy
import imaplib
import os
import re
import ssl
import time
from email.utils import parseaddr
from html.parser import HTMLParser

import requests

import app  # reuses save_note(), reply(), log(), NTFY and AUTH

HOST = os.environ.get("MAIL_IMAP_HOST", "imap.gmail.com")
PORT = int(os.environ.get("MAIL_IMAP_PORT", "993"))
USER = os.environ["MAIL_USER"]
PASSWORD = os.environ["MAIL_PASSWORD"].replace(" ", "")
ALLOWED = [s.strip().lower() for s in os.environ.get("MAIL_ALLOWED_SENDERS", "").split(",") if s.strip()]
SECRET = os.environ.get("MAIL_SECRET", "")
POLL = int(os.environ.get("MAIL_POLL_SEC", "120"))
FOLDER = os.environ.get("MAIL_FOLDER", "INBOX")
T_ALERTS = os.environ.get("TOPIC_ALERTS", "vault-alerts")


class Strip(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        elif tag in ("br", "p", "div", "li", "tr"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.skip:
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def html_to_text(html):
    p = Strip()
    p.feed(html)
    return re.sub(r"\n{3,}", "\n\n", "".join(p.parts)).strip()


def evaluate(raw):
    """Returns (ok, reason, sender, title, body)."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    sender = parseaddr(str(msg.get("From", "")))[1].lower()
    subject = str(msg.get("Subject", "")).strip()
    if sender not in ALLOWED:
        return False, "sender not allowed", sender, subject, ""
    if SECRET not in subject:
        return False, "secret word missing", sender, subject, ""
    title = subject.replace(SECRET, "").strip(" []:-") or "Email note"
    part = msg.get_body(preferencelist=("plain", "html"))
    body = ""
    if part is not None:
        body = part.get_content()
        if part.get_content_type() == "text/html":
            body = html_to_text(body)
    return True, "ok", sender, title, body.strip()


def alert(text):
    requests.post(f"{app.NTFY}/{T_ALERTS}", data=text.encode(), headers={**app.AUTH, "Title": "Email"}, timeout=15)


def poll():
    saved, rejected = 0, []
    conn = imaplib.IMAP4_SSL(HOST, PORT, ssl_context=ssl.create_default_context())
    try:
        conn.login(USER, PASSWORD)
        conn.select(FOLDER)
        typ, data = conn.search(None, "UNSEEN")
        for num in (data[0].split() if typ == "OK" and data and data[0] else []):
            typ, parts = conn.fetch(num, "(BODY.PEEK[])")
            if typ != "OK" or not parts or not isinstance(parts[0], tuple):
                continue
            try:
                ok, why, sender, title, body = evaluate(parts[0][1])
                if ok:
                    app.save_note(title, body)
                    saved += 1
                else:
                    rejected.append(f"{sender or 'unknown'} ({why})")
                conn.store(num, "+FLAGS", "\\Seen")
            except Exception as e:
                app.log("email error:", repr(e))
    finally:
        try:
            conn.logout()
        except Exception:
            pass
    if saved:
        app.reply(f"{saved} email note(s) saved", "Email")
    if rejected:
        alert(f"{len(rejected)} email(s) skipped: " + "; ".join(rejected[:5]))


def run():
    if not SECRET or not ALLOWED:
        raise SystemExit("Set MAIL_SECRET and MAIL_ALLOWED_SENDERS first")
    app.log("mailin started; polling", HOST, "every", POLL, "s")
    while True:
        try:
            poll()
        except Exception as e:
            app.log("mail error:", repr(e))
        time.sleep(POLL)


if __name__ == "__main__":
    run()
