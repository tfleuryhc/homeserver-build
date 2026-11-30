import os, json, time, threading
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


DONE_TOPIC = "vault-habit-done"
DONE_URL = os.environ.get("DONE_URL", "").rstrip("/")
DONE_TOKEN = os.environ.get("DONE_TOKEN", "")


def safe(n):
    return n.replace('"', "'").replace("\n", " ")


def send(name):
    base = os.environ["NTFY_URL"].rstrip("/")
    headers = {
        "Authorization": "Bearer " + os.environ["NTFY_TOKEN"],
        "Title": "Habit",
        "Tags": "white_check_mark",
    }
    if DONE_URL and DONE_TOKEN:
        headers["Actions"] = (
            f'http, Done, {DONE_URL}/{DONE_TOPIC}, method=POST, '
            f'headers.Authorization=Bearer {DONE_TOKEN}, body="{safe(name)}", clear=true'
        ).encode("utf-8")
    requests.post(base + "/vault-habits", data=name.encode("utf-8"), headers=headers, timeout=15)


def log_done(name):
    now = _dt.now(_Z(os.environ.get("TZ", "UTC")))
    today = now.strftime("%Y-%m-%d")
    real = None
    for p in HABITS.glob("*.md"):
        if safe(p.stem) == name.strip():
            real = p.stem
            break
    if real is None:
        print("done: unknown habit", repr(name), flush=True)
        return
    if real in logged_today(today):
        print("done: already logged", real, flush=True)
        return
    hhmm = now.strftime("%H%M")
    note = LOGS / f"{today} {hhmm} {real}.md"
    note.write_text(
        "---\n"
        "db: log\ntype: habit\n"
        f'habit: "[[{real}]]"\n'
        f"date: {today}\ntime: {now.strftime('%H:%M')}\nsource: ntfy-done\n"
        "---\n"
    )
    print("done: logged", real, flush=True)


def done_listener():
    url = os.environ["NTFY_URL"].rstrip("/") + "/" + DONE_TOPIC + "/json"
    hdr = {"Authorization": "Bearer " + os.environ["NTFY_TOKEN"]}
    while True:
        try:
            with requests.get(url, headers=hdr, stream=True, timeout=(10, 120)) as r:
                r.raise_for_status()
                print("done listener connected", flush=True)
                for line in r.iter_lines():
                    if not line:
                        continue
                    ev = json.loads(line)
                    if ev.get("event") == "message":
                        log_done(ev.get("message", ""))
        except Exception as e:
            print("done listener:", url, e, flush=True)
        time.sleep(10)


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
    threading.Thread(target=done_listener, daemon=True).start()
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
