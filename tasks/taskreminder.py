import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

TASKS = Path("/tasks")
NTFY = os.environ.get("NTFY_URL", "http://ntfy:80").rstrip("/")
TOKEN = os.environ["NTFY_TOKEN"]
TOPIC = os.environ.get("TASK_TOPIC", "vault-tasks")
TZ = ZoneInfo(os.environ.get("TZ", "America/Toronto"))
SUMMARY_HOUR = int(os.environ.get("TASK_SUMMARY_HOUR", "7"))
DUE_HOUR = int(os.environ.get("TASK_DUE_HOUR", "9"))
WINDOW = 3                         # hours after the start hour that a reminder may still go out
QUIET_START, QUIET_END = 1, 6      # nothing is sent from 01:00 to 05:59
STATE = Path(os.environ.get("TASK_STATE", "/data/state.json"))


def read_note(path):
    text = path.read_text(encoding="utf-8", errors="replace")
    props, body = {}, text
    m = re.match(r"^---\s*\n(.*?)\n---\s*(\n|$)", text, re.S)
    if m:
        body = text[m.end():]
        for line in m.group(1).splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                props[k.strip().lower()] = v.strip().strip('"')
    title = path.stem
    for line in body.splitlines():
        if line.startswith("# "):
            title = line[2:].strip()
            break
    return props, title


def load_tasks():
    out = []
    for p in TASKS.glob("*.md"):
        try:
            props, title = read_note(p)
        except OSError:
            continue
        if props.get("db") != "task" or props.get("status", "open") not in ("open", ""):
            continue
        try:
            due = datetime.strptime(props.get("due", "")[:10], "%Y-%m-%d").date()
        except ValueError:
            due = None
        out.append({"key": props.get("key", p.name), "title": title,
                    "list": props.get("list", ""), "due": due})
    return out


def send(title, body):
    r = requests.post(
        f"{NTFY}/{TOPIC}",
        data=body.encode("utf-8"),
        headers={"Authorization": f"Bearer {TOKEN}", "Title": title},
        timeout=10,
    )
    r.raise_for_status()


def tick(state):
    changed = False
    now = datetime.now(TZ)
    if QUIET_START <= now.hour < QUIET_END:
        return False
    sent = state.setdefault("sent", [])
    today = now.date()
    tasks = load_tasks()

    overdue = sorted((t for t in tasks if t["due"] and t["due"] < today), key=lambda t: t["due"])
    due_today = [t for t in tasks if t["due"] == today]
    today_list = [t for t in tasks if t["list"] == "Today" and not (t["due"] and t["due"] <= today)]

    skey = f"sum|{today.isoformat()}"
    if SUMMARY_HOUR <= now.hour < SUMMARY_HOUR + WINDOW and skey not in sent:
        sections = []
        if overdue:
            sections.append("Overdue\n" + "\n".join(f'- {t["title"]} ({t["due"]:%b %d})' for t in overdue))
        if due_today:
            sections.append("Due today\n" + "\n".join(f'- {t["title"]}' for t in due_today))
        if today_list:
            sections.append("Today\n" + "\n".join(f'- {t["title"]}' for t in today_list))
        try:
            if sections:
                send("Tasks", "\n\n".join(sections))
            sent.append(skey)
            changed = True
            print(f"{now:%H:%M:%S} summary: {len(overdue)} overdue, {len(due_today)} due, "
                  f"{len(today_list)} today", flush=True)
        except Exception as ex:
            print(f"{now:%H:%M:%S} summary failed: {ex}", flush=True)

    if DUE_HOUR <= now.hour < DUE_HOUR + WINDOW:
        for t in due_today:
            key = f'due|{t["key"]}|{today.isoformat()}'
            if key in sent:
                continue
            try:
                send("Due today", t["title"])
                sent.append(key)
                changed = True
                print(f"{now:%H:%M:%S} due reminder: {t['title']}", flush=True)
            except Exception as ex:
                print(f"{now:%H:%M:%S} send failed: {ex}", flush=True)

    del sent[:-500]
    return changed


def main():
    print(f"{datetime.now(TZ):%H:%M:%S} task reminders started; watching {TASKS}", flush=True)
    try:
        state = json.loads(STATE.read_text())
    except Exception:
        state = {}
    once = os.environ.get("TASK_ONCE") == "1"
    while True:
        try:
            if tick(state):
                STATE.write_text(json.dumps(state))
        except Exception as e:
            print("tick failed:", e, flush=True)
        if once:
            return
        time.sleep(60)


main()
