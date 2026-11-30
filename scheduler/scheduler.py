import json
import os
import re
import time
from datetime import date, datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

EVENTS, HABITS, TASKS = Path("/events"), Path("/habits"), Path("/tasks")
CAL_NAME = os.environ.get("SCHED_CALENDAR", "Server time blocks")
TZNAME = os.environ.get("TZ", "America/Toronto")
TZ = ZoneInfo(TZNAME)
DAY_START = int(os.environ.get("SCHED_START_HOUR", "8"))
DAY_END = int(os.environ.get("SCHED_END_HOUR", "22"))
PLAN_FROM = 7
DEFAULT_MIN = int(os.environ.get("SCHED_DEFAULT_MIN", "15"))
BUFFER = timedelta(minutes=int(os.environ.get("SCHED_BUFFER_MIN", "10")))
DRY = os.environ.get("SCHED_DRYRUN", "1") == "1"
INTERVAL = int(os.environ.get("SCHED_INTERVAL_MIN", "10")) * 60
NTFY = os.environ.get("NTFY_URL", "http://ntfy:80").rstrip("/")
TOKEN = os.environ.get("NTFY_TOKEN", "")
TOPIC = os.environ.get("TASK_TOPIC", "vault-tasks")
STATE = Path("/data/state.json")
G = "https://www.googleapis.com/calendar/v3"
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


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


def duration(props):
    try:
        return max(5, min(480, int(props.get("duration", ""))))
    except ValueError:
        return DEFAULT_MIN


def habit_on(days, day):
    s = days.lower().replace("[", "").replace("]", "").strip()
    wd = day.weekday()
    if s in ("", "daily", "everyday", "every day"):
        return True
    if s == "weekdays":
        return wd < 5
    if s == "weekends":
        return wd >= 5
    return DAYS[wd] in {t[:3] for t in re.split(r"[,\s]+", s) if t}


def load_events(day):
    out = []
    for p in EVENTS.glob("*.md"):
        try:
            props, title = read_note(p)
        except OSError:
            continue
        if props.get("db") != "event" or props.get("allday", "false").lower() == "true":
            continue
        try:
            s = datetime.strptime(props.get("start", "")[:16], "%Y-%m-%dT%H:%M")
            e = datetime.strptime((props.get("end") or props.get("start", ""))[:16], "%Y-%m-%dT%H:%M")
        except ValueError:
            continue
        if s.date() == day:
            out.append((s, max(e, s + timedelta(minutes=15)), title))
    return out


def load_habits(day):
    out = []
    for p in sorted(HABITS.glob("*.md")):
        try:
            props, title = read_note(p)
        except OSError:
            continue
        if props.get("db") != "habit" or not habit_on(props.get("days", ""), day):
            continue
        try:
            hh, mm = props.get("time", "08:00").split(":")[:2]
            start = datetime.combine(day, dtime(int(hh), int(mm)))
        except ValueError:
            continue
        out.append({"key": f"h|{p.stem}|{day.isoformat()}", "title": title,
                    "start": start, "dur": duration(props)})
    return out


def load_tasks(day):
    items = []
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
        if due and due <= day:
            rank = 0 if due < day else 1
        elif props.get("list") == "Today":
            rank = 2
        else:
            continue
        items.append({"key": "t|" + props.get("key", p.name), "title": title,
                      "rank": rank, "due": due or day, "dur": duration(props)})
    items.sort(key=lambda t: (t["rank"], t["due"], t["title"].lower()))
    return items


def overlaps(a0, a1, b0, b1):
    return a0 < b1 and b0 < a1


def round_up(dt, m=5):
    dt = dt.replace(second=0, microsecond=0)
    return dt + timedelta(minutes=(-dt.minute) % m)


def place(busy, start, minutes, end_limit):
    d = timedelta(minutes=minutes)
    t = start
    for _ in range(300):
        if t + d > end_limit:
            return None
        hit = next(((s, e) for s, e in sorted(busy) if overlaps(t, t + d, s, e)), None)
        if not hit:
            return t
        t = round_up(hit[1])
    return None


def plan(now, day, events, habits, tasks, existing):
    ws = datetime.combine(day, dtime(DAY_START))
    we = datetime.combine(day, dtime(DAY_END))
    busy = [(s - BUFFER, e + BUFFER) for s, e, _ in events]
    deletes, inserts, unplaced = [], [], []
    by_key = {}
    for b in existing:
        by_key.setdefault(b["key"], []).append(b)

    habit_keys = {h["key"] for h in habits}
    for h in habits:
        end = h["start"] + timedelta(minutes=h["dur"])
        blocks = by_key.get(h["key"], [])
        if end <= now:
            deletes += [b for b in blocks if b["end"] > now]
            continue
        busy.append((h["start"], end))
        if any(b["start"] == h["start"] and b["end"] == end for b in blocks):
            continue
        deletes += blocks
        inserts.append({"key": h["key"], "kind": "habit", "title": h["title"],
                        "start": h["start"], "end": end})
    for b in existing:
        if b["kind"] == "habit" and b["key"] not in habit_keys and b["end"] > now:
            deletes.append(b)

    wanted = {t["key"] for t in tasks}
    for b in existing:
        if b["kind"] == "task" and b["key"] not in wanted and b["end"] > now:
            deletes.append(b)

    kept = set()
    for t in tasks:
        blocks = by_key.get(t["key"], [])
        good = next((b for b in blocks if b["end"] > now and not any(
            overlaps(b["start"], b["end"], s, e) for s, e in busy)), None)
        if good:
            busy.append((good["start"], good["end"]))
            kept.add(t["key"])
            deletes += [b for b in blocks if b is not good]
        else:
            deletes += blocks

    t0 = max(ws, round_up(now))
    for t in tasks:
        if t["key"] in kept:
            continue
        s = place(busy, t0, t["dur"], we)
        if s is None:
            unplaced.append(t)
            continue
        e = s + timedelta(minutes=t["dur"])
        busy.append((s, e))
        inserts.append({"key": t["key"], "kind": "task", "title": t["title"], "start": s, "end": e})
    return deletes, inserts, unplaced


def call(creds, method, path, **kw):
    if not creds.valid:
        creds.refresh(Request())
    r = requests.request(method, G + path, headers={"Authorization": "Bearer " + creds.token},
                         timeout=30, **kw)
    r.raise_for_status()
    return r.json() if r.content else {}


def find_calendar(creds):
    items = call(creds, "GET", "/users/me/calendarList", params={"maxResults": 250}).get("items", [])
    for c in items:
        if c.get("summary") == CAL_NAME:
            return c["id"]
    if DRY:
        return None
    return call(creds, "POST", "/calendars", json={"summary": CAL_NAME, "timeZone": TZNAME})["id"]


def existing_blocks(creds, cal_id, day):
    if not cal_id:
        return []
    t0 = datetime.combine(day, dtime(0)).replace(tzinfo=TZ)
    params = {"timeMin": t0.isoformat(), "timeMax": (t0 + timedelta(days=1)).isoformat(),
              "singleEvents": "true", "maxResults": 250, "privateExtendedProperty": "src=server"}
    out = []
    for e in call(creds, "GET", f"/calendars/{cal_id}/events", params=params).get("items", []):
        if "dateTime" not in e.get("start", {}):
            continue
        priv = e.get("extendedProperties", {}).get("private", {})
        s = datetime.fromisoformat(e["start"]["dateTime"]).astimezone(TZ).replace(tzinfo=None)
        en = datetime.fromisoformat(e["end"]["dateTime"]).astimezone(TZ).replace(tzinfo=None)
        out.append({"id": e["id"], "key": priv.get("key", ""), "kind": priv.get("kind", ""),
                    "start": s, "end": en})
    return out


def apply(creds, cal_id, deletes, inserts):
    for b in deletes:
        call(creds, "DELETE", f"/calendars/{cal_id}/events/{b['id']}")
    for i in inserts:
        body = {
            "summary": i["title"],
            "start": {"dateTime": i["start"].isoformat(), "timeZone": TZNAME},
            "end": {"dateTime": i["end"].isoformat(), "timeZone": TZNAME},
            "colorId": "10" if i["kind"] == "habit" else "9",
            "reminders": {"useDefault": False},
            "extendedProperties": {"private": {"src": "server", "key": i["key"], "kind": i["kind"]}},
        }
        call(creds, "POST", f"/calendars/{cal_id}/events", json=body)


def notify(title, body):
    r = requests.post(f"{NTFY}/{TOPIC}", data=body.encode("utf-8"),
                      headers={"Authorization": f"Bearer {TOKEN}", "Title": title}, timeout=10)
    r.raise_for_status()


def cycle(creds, state, now):
    day = now.date()
    we = datetime.combine(day, dtime(DAY_END))
    if now.hour < PLAN_FROM or now >= we:
        return False
    events, habits, tasks = load_events(day), load_habits(day), load_tasks(day)
    cal_id = find_calendar(creds)
    existing = existing_blocks(creds, cal_id, day)
    deletes, inserts, unplaced = plan(now, day, events, habits, tasks, existing)
    deletes = list({b["id"]: b for b in deletes}.values())
    tag = " (dry run)" if DRY else ""
    print(f"{now:%H:%M} plan: {len(events)} events, {len(habits)} habits, {len(tasks)} tasks | "
          f"add {len(inserts)}, delete {len(deletes)}, unplaced {len(unplaced)}{tag}", flush=True)
    for i in sorted(inserts, key=lambda x: x["start"]):
        print(f"   + {i['start']:%H:%M}-{i['end']:%H:%M} {i['kind']}: {i['title']}", flush=True)
    for t in unplaced:
        print(f"   ! no room: {t['title']}", flush=True)
    changed = False
    if not DRY:
        if len(deletes) > 40:
            print("too many deletions, skipping this cycle", flush=True)
            return False
        apply(creds, cal_id, deletes, inserts)
        sent = state.setdefault("sent", [])
        fresh = [t for t in unplaced if f"over|{day}|{t['key']}" not in sent]
        if fresh and TOKEN:
            notify("Schedule", "No room today for:\n" + "\n".join(f"- {t['title']}" for t in fresh))
            sent += [f"over|{day}|{t['key']}" for t in fresh]
            del sent[:-500]
            changed = True
    return changed


def main():
    creds = Credentials.from_authorized_user_file("/g/token.json")
    print(f"scheduler started, window {DAY_START}:00-{DAY_END}:00, dryrun={DRY}", flush=True)
    try:
        state = json.loads(STATE.read_text())
    except Exception:
        state = {}
    fake = os.environ.get("SCHED_FAKE_NOW")
    while True:
        now = datetime.now(TZ).replace(tzinfo=None)
        if fake:
            hh, mm = fake.split(":")
            now = datetime.combine(now.date(), dtime(int(hh), int(mm)))
        try:
            if cycle(creds, state, now):
                STATE.write_text(json.dumps(state))
        except Exception as e:
            print("cycle failed:", repr(e), flush=True)
        if os.environ.get("SCHED_ONCE") == "1":
            return
        time.sleep(INTERVAL)


main()
