"""Email in: read a dedicated mailbox over IMAP and turn allowed messages into Inbox notes.

Each member with the 'mail' feature has their own secret word and sender list, read from
/mailsecrets/NAME.env (MAIL_SECRET, MAIL_ALLOWED_SENDERS). A message becomes a note in that
member's vault only if the sender is on THEIR list AND the subject contains THEIR secret word.
Everything else is skipped and reported. Attachments are never saved; HTML is reduced to text.

Without users.yml it runs as before for one owner, using MAIL_SECRET and
MAIL_ALLOWED_SENDERS from the environment."""
import collections
import email
import email.policy
import imaplib
import os
import re
import ssl
import time
from email.utils import parseaddr
from html.parser import HTMLParser
from pathlib import Path

import requests

import app  # reuses save_note(), log(), REG, NTFY and AUTH

HOST = os.environ.get("MAIL_IMAP_HOST", "imap.gmail.com")
PORT = int(os.environ.get("MAIL_IMAP_PORT", "993"))
USER = os.environ["MAIL_USER"]
PASSWORD = os.environ["MAIL_PASSWORD"].replace(" ", "")
POLL = int(os.environ.get("MAIL_POLL_SEC", "120"))
FOLDER = os.environ.get("MAIL_FOLDER", "INBOX")
SECRETS = Path(os.environ.get("MAIL_SECRETS_DIR", "/mailsecrets"))
MIN_SECRET = 6
WARNED = set()


def warn_once(key, text):
    if key not in WARNED:
        WARNED.add(key)
        app.log(text)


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


class Rule:
    def __init__(self, member, secret, senders):
        self.member, self.secret, self.senders = member, secret, set(senders)


def read_env(path):
    out = {}
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        out[k.strip()] = v
    return out


def split_senders(text):
    return {s.strip().lower() for s in text.split(",") if s.strip()}


def load_rules():
    app.REG.refresh()
    if not app.REG.path.exists():  # legacy: one owner, settings from the environment
        secret = os.environ.get("MAIL_SECRET", "")
        senders = split_senders(os.environ.get("MAIL_ALLOWED_SENDERS", ""))
        if len(secret) >= MIN_SECRET and senders:
            return [Rule(app.REG.default(), secret, senders)]
        warn_once("legacy", "set MAIL_SECRET and MAIL_ALLOWED_SENDERS first")
        return []
    rules = []
    for m in app.REG.members():
        if not m.has("mail"):
            continue
        try:
            env = read_env(SECRETS / f"{m.name}.env")
        except OSError:
            warn_once(("missing", m.name), f"{m.name}: has the mail feature but no {SECRETS}/{m.name}.env")
            continue
        secret = env.get("MAIL_SECRET", "")
        senders = split_senders(env.get("MAIL_ALLOWED_SENDERS", ""))
        if len(secret) < MIN_SECRET or not senders:
            warn_once(("weak", m.name), f"{m.name}: needs MAIL_SECRET of {MIN_SECRET}+ characters and MAIL_ALLOWED_SENDERS")
            continue
        rules.append(Rule(m, secret, senders))
    owners = collections.defaultdict(list)
    for r in rules:
        for s in r.senders:
            owners[s].append(r.member.name)
    clash = {s for s, who in owners.items() if len(who) > 1}
    if clash:
        warn_once(("clash", tuple(sorted(clash))), "sender address listed for two members; ignored for both: " + ", ".join(sorted(clash)))
        for r in rules:
            r.senders -= clash
    return rules


def evaluate(raw, rules):
    """Returns (rule or None, ok, reason, sender, title, body)."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    sender = parseaddr(str(msg.get("From", "")))[1].lower()
    subject = str(msg.get("Subject", "")).strip()
    rule = next((r for r in rules if sender in r.senders), None)
    if rule is None:
        return None, False, "sender not allowed", sender, subject, ""
    if rule.secret not in subject:
        return rule, False, "secret word missing", sender, subject, ""
    title = subject.replace(rule.secret, "").strip(" []:-") or "Email note"
    part = msg.get_body(preferencelist=("plain", "html"))
    body = ""
    if part is not None:
        body = part.get_content()
        if part.get_content_type() == "text/html":
            body = html_to_text(body)
    return rule, True, "ok", sender, title, body.strip()


def notify(topic, text, title):
    """Post to ntfy and say so in the log if it is refused (the old code ignored a 403)."""
    try:
        r = requests.post(f"{app.NTFY}/{topic}", data=text.encode(), headers={**app.AUTH, "Title": title}, timeout=15)
        if r.status_code >= 400:
            app.log("ntfy refused", topic, r.status_code)
    except Exception as e:
        app.log("ntfy error", topic, repr(e))


def poll():
    rules = load_rules()
    if not rules:
        return
    saved = collections.Counter()
    rejected = []  # (member or None, text)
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
                rule, ok, why, sender, title, body = evaluate(parts[0][1], rules)
                if ok:
                    try:
                        app.save_note(title, body, rule.member)
                        saved[rule.member.name] += 1
                    except app.RateLimited:
                        rejected.append((rule.member, f"{sender} (too many notes this hour)"))
                else:
                    rejected.append((rule.member if rule else None, f"{sender or 'unknown'} ({why})"))
                conn.store(num, "+FLAGS", "\\Seen")
            except Exception as e:
                app.log("email error:", repr(e))
    finally:
        try:
            conn.logout()
        except Exception:
            pass
    owner = app.REG.default()
    for name, n in saved.items():
        notify(app.REG.get(name).topic("reply"), f"{n} email note(s) saved", "Email")
    if rejected:
        notify(owner.topic("alerts"), f"{len(rejected)} email(s) skipped: " + "; ".join(t for _, t in rejected[:5]), "Email")
        by_member = collections.defaultdict(list)
        for m, t in rejected:
            if m is not None and m is not owner:
                by_member[m.name].append(t)
        for name, texts in by_member.items():
            notify(app.REG.get(name).topic("alerts"), f"{len(texts)} email(s) skipped: " + "; ".join(texts[:5]), "Email")


def run():
    app.log("mailin started; polling", HOST, "every", POLL, "s")
    while True:
        try:
            poll()
        except Exception as e:
            app.log("mail error:", repr(e))
        time.sleep(POLL)


if __name__ == "__main__":
    run()
