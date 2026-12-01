import os, json, time, threading
from urllib.parse import quote as _q
from datetime import datetime as _dt
from zoneinfo import ZoneInfo as _Z
import json
import os
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

HABITS = Path("/habits")
LOGS = Path("/logs")
STATE = Path("/data/state.json")
NTFY = os.environ.get("NTFY_URL", "http://ntfy:80").rstrip("/")
TOKEN = os.environ["NTFY_TOKEN"]
TOPIC = os.environ.get("HABIT_TOPIC", "vault-habits")
TZ = ZoneInfo(os.environ.get("TZ", "America/Toronto"))
DEFAULT_TIME = os.environ.get("HABIT_DEFAULT_TIME", "08:00")
QUIET_START, QUIET_END = 1, 6      # reminders from 01:00 to 05:59 wait until 06:00
GRACE = timedelta(minutes=120)     # a reminder more than 2 hours late is skipped
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def read_props(path):
    text = path.read_text(encoding="utf-8", errors="replace")
    m = re.match(r"^---\s*\n(.*?)\n---\s*(\n|$)", text, re.S)
    props = {}
    if m:
        for line in m.group(1).splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                props[k.strip().lower()] = v.strip().strip("\"'")
    return props


def runs_today(days, weekday):
    d = (days or "daily").lower().replace(" ", "").strip("[]")
    if d == "daily":
        return True
    if d == "weekdays":
        return weekday < 5
    if d == "weekends":
        return weekday >= 5
    return DAYS[weekday] in d.split(",")


def due_time(props, now):
    raw = props.get("time") or DEFAULT_TIME
    try:
        hh, mm = [int(x) for x in raw.split(":")[:2]]
        if not (0 <= hh < 24 and 0 <= mm < 60):
            raise ValueError
    except ValueError:
        hh, mm = [int(x) for x in DEFAULT_TIME.split(":")]
    if QUIET_START <= hh < QUIET_END:
        hh, mm = QUIET_END, 0
    return now.replace(hour=hh, minute=mm, second=0, microsecond=0)


def logged_today(today):
    out = set()
    for p in LOGS.glob(f"{today}*.md"):
        try:
            props = read_props(p)
        except OSError:
            continue
        if props.get("date") != today:
            continue
        m = re.search(r"\[\[(.+?)\]\]", props.get("habit", ""))
        if m:
            out.add(m.group(1).split("|")[0])
    return out


def send(name):
    base = os.environ["NTFY_URL"].rstrip("/")
    headers = {
        "Authorization": "Bearer " + os.environ["NTFY_TOKEN"],
        "Title": name.encode("utf-8"),
        "Tags": "white_check_mark",
    }
    click = os.environ.get("HABIT_CLICK", "")
    if click:
        headers["Click"] = click
    body = "Tick it in Google Tasks."
    requests.post(base + "/vault-habits", data=body.encode("utf-8"), headers=headers, timeout=15)


def tick(state):
    changed = False
    now = datetime.now(TZ)
    today = now.strftime("%Y-%m-%d")
    done = state.setdefault(today, [])
    logged = logged_today(today)
    for path in sorted(HABITS.glob("*.md")):
        props = read_props(path)
        if props.get("db", "").lower() != "habit":
            continue
        name = path.stem
        if name in done or name in logged or not runs_today(props.get("days"), now.weekday()):
            continue
        due = due_time(props, now)
        if due <= now < due + GRACE:
            try:
                send(name)
                done.append(name)
                changed = True
                print(f"{now:%H:%M:%S} sent: {name}", flush=True)
            except Exception as e:
                print(f"{now:%H:%M:%S} send failed for {name}: {e}", flush=True)
    cutoff = (now - timedelta(days=2)).strftime("%Y-%m-%d")
    for d in [d for d in state if d < cutoff]:
        del state[d]
        changed = True
    return changed


def main():
    print(f"{datetime.now(TZ):%H:%M:%S} habits started; watching {HABITS}", flush=True)
    try:
        state = json.loads(STATE.read_text())
    except Exception:
        state = {}
    while True:
        try:
            if tick(state):
                STATE.write_text(json.dumps(state))
        except Exception as e:
            print("tick failed:", e, flush=True)
        time.sleep(30)


main()
