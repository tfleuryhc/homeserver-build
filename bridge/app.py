"""Bridge: ntfy topics -> Markdown notes in each member's vault, plus two commands.

Tenant-aware: members come from users.yml (see tenancy.py). Without that file it runs
exactly as before, for one vault mounted at /vault."""
import collections
import datetime as dt
import json
import os
import re
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

import tenancy
import vaultcmd

NTFY = os.environ.get("NTFY_URL", "http://ntfy:80").rstrip("/")
TOKEN = os.environ["NTFY_TOKEN"]
TZ = ZoneInfo(os.environ.get("TZ", "America/Toronto"))
INBOX_DIR = os.environ.get("INBOX_DIR", "00-Input/Inbox")
STATE = Path(os.environ.get("DATA_PATH", "/data")) / "state.json"
OTHER = {w for w in os.environ.get("OTHER_COMMANDS", "").lower().split(",") if w}
AUTH = {"Authorization": f"Bearer {TOKEN}"}
MAX_BODY = 32000

REG = tenancy.Registry()
HITS = collections.defaultdict(collections.deque)

# Names that mailin.py and review.py import from this module. Keep them working.
_DEFAULT = REG.default()
VAULT = _DEFAULT.vault
INBOX = _DEFAULT.path(INBOX_DIR)
T_IN, T_CMD, T_REPLY = _DEFAULT.topic("inbox"), _DEFAULT.topic("cmd"), _DEFAULT.topic("reply")


class RateLimited(Exception):
    pass


def log(*args):
    print(time.strftime("%H:%M:%S"), *args, flush=True)


def reply(text, title="Bridge", member=None):
    member = member or REG.default()
    requests.post(f"{NTFY}/{member.topic('reply')}", data=text.encode(), headers={**AUTH, "Title": title}, timeout=15)


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "note"


def allowed(member):
    limit = int(member.quotas.get("msgs_per_hour", 600))
    now = time.time()
    q = HITS[member.name]
    while q and now - q[0] > 3600:
        q.popleft()
    if len(q) >= limit:
        return False
    q.append(now)
    return True


def save_note(title, body, member=None):
    member = member or REG.default()
    if not allowed(member):
        raise RateLimited(member.name)
    now = dt.datetime.now(TZ)
    body = (body or "")[:MAX_BODY]
    title = " ".join((title or "").split()) or " ".join(body.split())[:60] or "Note"
    inbox = member.path(INBOX_DIR)
    inbox.mkdir(parents=True, exist_ok=True)
    base = f"{now:%Y-%m-%d-%H%M}-{slug(title)}"
    n = 1
    while True:
        path = inbox / (base + ("" if n == 1 else f"-{n}") + ".md")
        try:
            with open(path, "x", encoding="utf-8") as f:
                f.write(
                    "---\ntype: note\nstatus: inbox\n"
                    f"created: {now:%Y-%m-%dT%H:%M}\nsource: ntfy\ntags: [type/note]\n---\n\n"
                    f"# {title}\n\n{body}\n"
                )
            return path
        except FileExistsError:
            n += 1


def command(text, member=None):
    member = member or REG.default()
    text = text.strip()
    words = text.split()
    word = words[0].lower() if words else ""
    rest = text[len(words[0]):].strip() if words else ""
    if word == "ping":
        return "pong " + dt.datetime.now(member.tz).strftime("%H:%M:%S")
    if word == "help":
        return vaultcmd.help_text() if member.has("tasks") else "Commands: help, ping"
    if word in vaultcmd.WORDS and member.has("tasks"):
        if word == "task" and not allowed(member):
            return "Too many tasks this hour; this one was not saved."
        try:
            return vaultcmd.run(member, word, rest, dt.datetime.now(member.tz))
        except PermissionError:
            log("blocked path for", member.name, word)
            return "That could not be done."
        except OSError as e:
            log("command failed for", member.name, word, repr(e))
            return "That could not be saved. Try again later."
    return f"Unknown command: {word or '(empty)'}. Send help."


def build_routes():
    routes = {}
    for m in REG.members():
        if m.has("notes"):
            routes[m.topic("inbox")] = (m, "inbox")
            routes[m.topic("cmd")] = (m, "cmd")
    return routes


def handle(m, routes):
    route = routes.get(m.get("topic"))
    if not route:
        return
    member, kind = route
    body = m.get("message", "")
    if kind == "inbox":
        try:
            path = save_note(m.get("title", ""), body, member)
        except RateLimited:
            reply("Too many notes this hour; this one was not saved.", "Slow down", member)
            return
        reply(f"Saved to Inbox: {path.name}", "Saved", member)
    elif kind == "cmd":
        words = body.strip().split()
        if member.has("drop") and words and words[0].lower() in OTHER:
            return  # review.py answers these
        reply(command(body, member), "Reply", member)


def load_since():
    try:
        return json.loads(STATE.read_text())["since"]
    except Exception:
        return str(int(time.time()))


def save_since(value):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps({"since": value}))


def run():
    since = load_since()
    log("bridge started; members =", [m.name for m in REG.members()])
    while True:
        try:
            version = REG.refresh()
            routes = build_routes()
            if not routes:
                log("no members with the notes feature")
                time.sleep(30)
                continue
            url = f"{NTFY}/{','.join(routes)}/json"
            with requests.get(url, headers=AUTH, params={"since": since}, stream=True, timeout=(10, 90)) as r:
                r.raise_for_status()
                for line in r.iter_lines():
                    if REG.refresh() != version:
                        log("users.yml changed; reconnecting")
                        break
                    if not line:
                        continue
                    m = json.loads(line)
                    if m.get("event") != "message":
                        continue
                    try:
                        handle(m, routes)
                    except Exception as e:
                        log("handle error:", repr(e))
                    since = m["id"]
                    save_since(since)
            time.sleep(1)
        except Exception as e:
            log("stream error:", repr(e))
            time.sleep(10)


if __name__ == "__main__":
    run()
