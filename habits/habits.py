"""Habit reminders, one set per member.

For every member with the tasks feature it reads their HabitDB and LogDB and sends a reminder to
that member's own topic (u-NAME-habits; vault-habits for the owner) when a habit is due and not yet
logged today. Without users.yml it behaves as before, for one owner."""
import json
import os
import re
import time
from datetime import datetime, timedelta
from pathlib import Path

import requests

import tenancy

NTFY = os.environ.get("NTFY_URL", "http://ntfy:80").rstrip("/")
TOKEN = os.environ["NTFY_TOKEN"]
DATA = Path(os.environ.get("DATA_PATH", "/data"))
DEFAULT_TIME = os.environ.get("HABIT_DEFAULT_TIME", "08:00")
QUIET_START, QUIET_END = 1, 6      # reminders from 01:00 to 05:59 wait until 06:00
GRACE = timedelta(minutes=120)     # a reminder more than 2 hours late is skipped
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
REG = tenancy.Registry()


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


def logged_today(member, today):
    out = set()
    for p in member.md_files("01-Databases/LogDB/Habits", f"{today}*.md"):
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


def send(member, name):
    owner = member.prefix == "vault"
    headers = {"Authorization": "Bearer " + TOKEN, "Title": name.encode("utf-8"), "Tags": "white_check_mark"}
    click = os.environ.get("HABIT_CLICK", "") if owner else ""
    if click:
        headers["Click"] = click
    if owner and member.has("google"):
        body = "Tick it in Google Tasks."
    else:
        body = f"Reply 'done {name}' on {member.topic('cmd')} to log it."
    r = requests.post(f"{NTFY}/{member.topic('habits')}", data=body.encode("utf-8"), headers=headers, timeout=15)
    r.raise_for_status()


def tick(member, state, now):
    changed = False
    today = now.strftime("%Y-%m-%d")
    done = state.setdefault(today, [])
    logged = logged_today(member, today)
    for path in member.md_files("01-Databases/HabitDB"):
        props = read_props(path)
        if props.get("db", "").lower() != "habit":
            continue
        name = path.stem
        if name in done or name in logged or not runs_today(props.get("days"), now.weekday()):
            continue
        due = due_time(props, now)
        if due <= now < due + GRACE:
            try:
                send(member, name)
                done.append(name)
                changed = True
                print(f"{now:%H:%M:%S} {member.name} sent: {name}", flush=True)
            except Exception as e:
                print(f"{now:%H:%M:%S} {member.name} send failed for {name}: {e}", flush=True)
    cutoff = (now - timedelta(days=2)).strftime("%Y-%m-%d")
    for d in [d for d in state if d < cutoff]:
        del state[d]
        changed = True
    return changed


def state_file(member):
    d = DATA / member.name
    d.mkdir(parents=True, exist_ok=True)
    return d / "state.json"


def load_state(member):
    try:
        return json.loads(state_file(member).read_text())
    except Exception:
        old = DATA / "state.json"  # the single-owner file from before users.yml
        if member.prefix == "vault" and old.exists():
            try:
                return json.loads(old.read_text())
            except Exception:
                pass
        return {}


def run_once(states):
    REG.refresh()
    for member in REG.members():
        if not member.has("tasks"):
            continue
        try:
            state = states.setdefault(member.name, load_state(member))
            if tick(member, state, datetime.now(member.tz)):
                state_file(member).write_text(json.dumps(state))
        except Exception as e:
            print(f"{member.name}: tick failed:", repr(e), flush=True)


def main():
    print(f"{time.strftime('%H:%M:%S')} habits started for: "
          f"{', '.join(m.name for m in REG.members() if m.has('tasks')) or '(nobody)'}", flush=True)
    states = {}
    while True:
        run_once(states)
        time.sleep(30)


if __name__ == "__main__":
    main()
