"""Scheduler: turns each member's events, habits and tasks into a plan for the day.

For every member in users.yml who has the calendar or tasks feature, it reads their EvDB,
HabitDB and TaskDB and places time blocks. The blocks go to a sink:
  - the owner's own Google calendar, when the Google token is mounted, or
  - a note, 06-Dashboards/Today plan.md, in the member's own vault (everyone else).
Without users.yml it behaves as before, for one owner."""
import json
import os
import re
import time
from datetime import datetime, timedelta
from datetime import time as dtime
from pathlib import Path

import requests

try:
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
except ImportError:  # the notes-only sink does not need Google
    Request = Credentials = None

import tenancy

CAL_NAME = os.environ.get("SCHED_CALENDAR", "Server time blocks")
DAY_START = int(os.environ.get("SCHED_START_HOUR", "8"))
DAY_END = int(os.environ.get("SCHED_END_HOUR", "22"))
PLAN_FROM = 7
DEFAULT_MIN = int(os.environ.get("SCHED_DEFAULT_MIN", "15"))
BUFFER = timedelta(minutes=int(os.environ.get("SCHED_BUFFER_MIN", "10")))
DRY = os.environ.get("SCHED_DRYRUN", "1") == "1"
INTERVAL = int(os.environ.get("SCHED_INTERVAL_MIN", "10")) * 60
NTFY = os.environ.get("NTFY_URL", "http://ntfy:80").rstrip("/")
TOKEN = os.environ.get("NTFY_TOKEN", "")
DATA = Path(os.environ.get("DATA_PATH", "/data"))
TOKEN_FILE = Path(os.environ.get("GOOGLE_TOKEN", "/g/token.json"))
PLAN_NOTE = "06-Dashboards/Today plan.md"
G = "https://www.googleapis.com/calendar/v3"
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
REG = tenancy.Registry()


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


def load_events(member, day):
    out = []
    for p in member.md_files("01-Databases/EvDB"):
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


def load_habits(member, day):
    out = []
    for p in member.md_files("01-Databases/HabitDB"):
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


def load_tasks(member, day):
    items = []
    for p in member.md_files("01-Databases/TaskDB"):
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


# ---------- sink 1: Google calendar (the owner only) ----------

def call(creds, method, path, **kw):
    if not creds.valid:
        creds.refresh(Request())
    r = requests.request(method, G + path, headers={"Authorization": "Bearer " + creds.token},
                         timeout=30, **kw)
    r.raise_for_status()
    return r.json() if r.content else {}


class GoogleSink:
    def __init__(self, creds, member):
        self.creds, self.member = creds, member
        self.cal_id = None

    def existing(self, day):
        items = call(self.creds, "GET", "/users/me/calendarList", params={"maxResults": 250}).get("items", [])
        self.cal_id = next((c["id"] for c in items if c.get("summary") == CAL_NAME), None)
        if not self.cal_id and not DRY:
            self.cal_id = call(self.creds, "POST", "/calendars",
                               json={"summary": CAL_NAME, "timeZone": self.member.tzname})["id"]
        if not self.cal_id:
            return []
        tz = self.member.tz
        t0 = datetime.combine(day, dtime(0)).replace(tzinfo=tz)
        params = {"timeMin": t0.isoformat(), "timeMax": (t0 + timedelta(days=1)).isoformat(),
                  "singleEvents": "true", "maxResults": 250, "privateExtendedProperty": "src=server"}
        out = []
        for e in call(self.creds, "GET", f"/calendars/{self.cal_id}/events", params=params).get("items", []):
            if "dateTime" not in e.get("start", {}):
                continue
            priv = e.get("extendedProperties", {}).get("private", {})
            s = datetime.fromisoformat(e["start"]["dateTime"]).astimezone(tz).replace(tzinfo=None)
            en = datetime.fromisoformat(e["end"]["dateTime"]).astimezone(tz).replace(tzinfo=None)
            out.append({"id": e["id"], "key": priv.get("key", ""), "kind": priv.get("kind", ""),
                        "start": s, "end": en})
        return out

    def apply(self, day, existing, deletes, inserts, events, unplaced, now):
        if len(deletes) > 40:
            print(f"{self.member.name}: too many deletions, skipping this cycle", flush=True)
            return False
        for b in deletes:
            call(self.creds, "DELETE", f"/calendars/{self.cal_id}/events/{b['id']}")
        for i in inserts:
            body = {
                "summary": i["title"],
                "start": {"dateTime": i["start"].isoformat(), "timeZone": self.member.tzname},
                "end": {"dateTime": i["end"].isoformat(), "timeZone": self.member.tzname},
                "colorId": "10" if i["kind"] == "habit" else "9",
                "reminders": {"useDefault": False},
                "extendedProperties": {"private": {"src": "server", "key": i["key"], "kind": i["kind"]}},
            }
            call(self.creds, "POST", f"/calendars/{self.cal_id}/events", json=body)
        return True


# ---------- sink 2: a note in the member's own vault ----------

def render_plan(day, blocks, events, unplaced):
    lines = ["---", "db: plan", f"date: {day.isoformat()}", "---", "# Today plan", "",
             "> Generated by the server. Changes made here are overwritten.", ""]
    rows = [(s, f"- {s:%H:%M}\u2013{e:%H:%M} event: {t}") for s, e, t in events]
    rows += [(b["start"], f"- {b['start']:%H:%M}\u2013{b['end']:%H:%M} {b['kind']}: {b['title']}")
             for b in blocks]
    lines += [text for _, text in sorted(rows)] or ["Nothing planned."]
    if unplaced:
        lines += ["", "## No room today", ""] + [f"- {t['title']}" for t in unplaced]
    return "\n".join(lines) + "\n"


class NoteSink:
    def __init__(self, member, state):
        self.member, self.state = member, state

    def existing(self, day):
        saved = self.state.get("plan") or {}
        if saved.get("day") != day.isoformat():
            return []
        out = []
        for b in saved.get("blocks", []):
            s, e = datetime.fromisoformat(b["start"]), datetime.fromisoformat(b["end"])
            out.append({"id": f"{b['key']}|{b['start']}", "key": b["key"], "kind": b["kind"],
                        "title": b["title"], "start": s, "end": e})
        return out

    def apply(self, day, existing, deletes, inserts, events, unplaced, now):
        dead = {b["id"] for b in deletes}
        blocks = [b for b in existing if b["id"] not in dead]
        blocks += [{**i, "id": f"{i['key']}|{i['start'].isoformat()}"} for i in inserts]
        blocks.sort(key=lambda b: b["start"])
        self.state["plan"] = {"day": day.isoformat(), "blocks": [
            {"key": b["key"], "kind": b["kind"], "title": b["title"],
             "start": b["start"].isoformat(), "end": b["end"].isoformat()} for b in blocks]}
        text = render_plan(day, blocks, events, unplaced)
        path = self.member.path(PLAN_NOTE)
        try:
            if path.read_text(encoding="utf-8") == text:
                return True
        except OSError:
            pass
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".~")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
        return True


def notify(member, title, body):
    r = requests.post(f"{NTFY}/{member.topic('tasks')}", data=body.encode("utf-8"),
                      headers={"Authorization": f"Bearer {TOKEN}", "Title": title}, timeout=10)
    r.raise_for_status()


def cycle(member, sink, state, now):
    day = now.date()
    we = datetime.combine(day, dtime(DAY_END))
    if now.hour < PLAN_FROM or now >= we:
        return False
    events = load_events(member, day) if member.has("calendar") else []
    habits = load_habits(member, day) if member.has("tasks") else []
    tasks = load_tasks(member, day) if member.has("tasks") else []
    existing = sink.existing(day)
    deletes, inserts, unplaced = plan(now, day, events, habits, tasks, existing)
    deletes = list({b["id"]: b for b in deletes}.values())
    tag = " (dry run)" if DRY else ""
    print(f"{now:%H:%M} {member.name}: {len(events)} events, {len(habits)} habits, {len(tasks)} tasks | "
          f"add {len(inserts)}, delete {len(deletes)}, unplaced {len(unplaced)}{tag}", flush=True)
    for i in sorted(inserts, key=lambda x: x["start"]):
        print(f"   + {i['start']:%H:%M}-{i['end']:%H:%M} {i['kind']}: {i['title']}", flush=True)
    for t in unplaced:
        print(f"   ! no room: {t['title']}", flush=True)
    if DRY:
        return False
    if sink.apply(day, existing, deletes, inserts, [(s, e, t) for s, e, t in events], unplaced, now) is False:
        return False
    changed = isinstance(sink, NoteSink)
    sent = state.setdefault("sent", [])
    fresh = [t for t in unplaced if f"over|{day}|{t['key']}" not in sent]
    if fresh and TOKEN:
        notify(member, "Schedule", "No room today for:\n" + "\n".join(f"- {t['title']}" for t in fresh))
        sent += [f"over|{day}|{t['key']}" for t in fresh]
        del sent[:-500]
        changed = True
    return changed


def state_file(member):
    d = DATA / member.name
    d.mkdir(parents=True, exist_ok=True)
    return d / "state.json"


def load_state(member):
    f = state_file(member)
    try:
        return json.loads(f.read_text())
    except Exception:
        old = DATA / "state.json"  # the single-owner file from before users.yml
        if member.prefix == "vault" and old.exists():
            try:
                return json.loads(old.read_text())
            except Exception:
                pass
        return {}


def google_creds():
    if Credentials is None or not TOKEN_FILE.exists():
        return None
    return Credentials.from_authorized_user_file(str(TOKEN_FILE))


def sink_for(member, creds, state):
    # One Google token exists: it belongs to the owner's own account. Nobody else gets Google.
    if creds is not None and member.prefix == "vault" and member.has("google"):
        return GoogleSink(creds, member)
    return NoteSink(member, state)


def run_once(creds, fake=None):
    REG.refresh()
    for member in REG.members():
        if not (member.has("calendar") or member.has("tasks")):
            continue
        now = datetime.now(member.tz).replace(tzinfo=None)
        if fake:
            hh, mm = fake.split(":")
            now = datetime.combine(now.date(), dtime(int(hh), int(mm)))
        try:
            state = load_state(member)
            if cycle(member, sink_for(member, creds, state), state, now):
                state_file(member).write_text(json.dumps(state))
        except Exception as e:
            print(f"{member.name}: cycle failed:", repr(e), flush=True)


def main():
    creds = google_creds()
    print(f"scheduler started, window {DAY_START}:00-{DAY_END}:00, dryrun={DRY}, "
          f"google={'yes' if creds else 'no'}", flush=True)
    fake = os.environ.get("SCHED_FAKE_NOW")
    while True:
        run_once(creds, fake)
        if os.environ.get("SCHED_ONCE") == "1":
            return
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
