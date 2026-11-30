"""Minimal bridge: ntfy topics -> Markdown notes in the vault, plus two commands."""
import datetime as dt
import json
import os
import re
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

NTFY = os.environ.get("NTFY_URL", "http://ntfy:80").rstrip("/")
TOKEN = os.environ["NTFY_TOKEN"]
TZ = ZoneInfo(os.environ.get("TZ", "America/Toronto"))
VAULT = Path(os.environ.get("VAULT_PATH", "/vault"))
INBOX = VAULT / os.environ.get("INBOX_DIR", "00-Input/Inbox")
STATE = Path(os.environ.get("DATA_PATH", "/data")) / "state.json"
T_IN = os.environ.get("TOPIC_INBOX", "vault-inbox")
T_CMD = os.environ.get("TOPIC_CMD", "vault-cmd")
T_REPLY = os.environ.get("TOPIC_REPLY", "vault-reply")
OTHER = {w for w in os.environ.get("OTHER_COMMANDS", "").lower().split(",") if w}
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def log(*args):
    print(time.strftime("%H:%M:%S"), *args, flush=True)


def reply(text, title="Bridge"):
    requests.post(f"{NTFY}/{T_REPLY}", data=text.encode(), headers={**AUTH, "Title": title}, timeout=15)


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "note"


def save_note(title, body):
    now = dt.datetime.now(TZ)
    title = " ".join((title or "").split()) or " ".join(body.split())[:60] or "Note"
    INBOX.mkdir(parents=True, exist_ok=True)
    base = f"{now:%Y-%m-%d-%H%M}-{slug(title)}"
    n = 1
    while True:
        path = INBOX / (base + ("" if n == 1 else f"-{n}") + ".md")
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


def command(text):
    words = text.strip().split()
    word = words[0].lower() if words else ""
    if word == "ping":
        return "pong " + dt.datetime.now(TZ).strftime("%H:%M:%S")
    if word == "help":
        return "Commands: help, ping"
    return f"Unknown command: {word or '(empty)'}. Send help."


def handle(m):
    topic, body = m.get("topic"), m.get("message", "")
    if topic == T_IN:
        path = save_note(m.get("title", ""), body)
        reply(f"Saved to Inbox: {path.name}", "Saved")
    elif topic == T_CMD:
        words = body.strip().split()
        if not words or words[0].lower() not in OTHER:
            reply(command(body), "Reply")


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
    log("bridge started; vault =", VAULT)
    while True:
        try:
            url = f"{NTFY}/{T_IN},{T_CMD}/json"
            with requests.get(url, headers=AUTH, params={"since": since}, stream=True, timeout=(10, 90)) as r:
                r.raise_for_status()
                for line in r.iter_lines():
                    if not line:
                        continue
                    m = json.loads(line)
                    if m.get("event") != "message":
                        continue
                    try:
                        handle(m)
                    except Exception as e:
                        log("handle error:", repr(e))
                    since = m["id"]
                    save_since(since)
        except Exception as e:
            log("stream error:", repr(e))
            time.sleep(10)


if __name__ == "__main__":
    run()
