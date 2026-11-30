import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

TASKS = Path("/tasks")
HABITS = Path("/habits")
LOGS = Path("/logs")
STATE = Path("/data/state.json")
BASE = "https://tasks.googleapis.com/tasks/v1"
LIST_NAME = os.environ.get("GPUSH_LIST", "Server")
TZ = ZoneInfo(os.environ.get("TZ", "America/Toronto"))
DRY = os.environ.get("GPUSH_DRYRUN", "1") == "1"
INTERVAL = int(os.environ.get("GPUSH_INTERVAL_MIN", "5")) * 60
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
ACTIONS = []


def act(msg):
    ACTIONS.append(msg)
    print("   " + msg + (" (dry run)" if DRY else ""), flush=True)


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


def split_fm(text):
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            return text[4:end].split("\n"), text[end + 5:]
    return None, text


def write(p, text):
    if DRY:
        return
    tmp = p.with_name(p.name + ".~")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, p)


def set_prop(p, key, value):
    fm, body = split_fm(p.read_text(encoding="utf-8"))
    if fm is None:
        return
    line = f"{key}: {value}"
    for i, l in enumerate(fm):
        if l.split(":", 1)[0] == key:
            fm[i] = line
            break
    else:
        fm.append(line)
    write(p, "---\n" + "\n".join(fm) + "\n---\n" + body)


def parse_date(s):
    try:
        return datetime.strptime(s[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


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


def api(creds, method, path, **kw):
    if not creds.valid:
        creds.refresh(Request())
    r = requests.request(method, BASE + path, headers={"Authorization": "Bearer " + creds.token},
                         timeout=30, **kw)
    r.raise_for_status()
    return r.json() if r.content else {}


def ensure_list(creds):
    for lst in api(creds, "GET", "/users/@me/lists", params={"maxResults": 100}).get("items", []):
        if lst["title"] == LIST_NAME:
            return lst["id"]
    act(f"create list '{LIST_NAME}'")
    if DRY:
        return None
    return api(creds, "POST", "/users/@me/lists", json={"title": LIST_NAME})["id"]


def fetch(creds, lid):
    if not lid:
        return {}
    out, token = {}, None
    while True:
        params = {"showCompleted": "true", "showHidden": "true", "maxResults": 100}
        if token:
            params["pageToken"] = token
        r = api(creds, "GET", f"/lists/{lid}/tasks", params=params)
        for t in r.get("items", []):
            out[t["id"]] = t
        token = r.get("nextPageToken")
        if not token:
            return out


def due_str(d):
    return f"{d.isoformat()}T00:00:00.000Z"


def sync_tasks(creds, lid, remote, state, today):
    last = state.setdefault("last", {})
    for p in sorted(TASKS.glob("*.md")):
        try:
            props, title = read_note(p)
        except OSError:
            continue
        if props.get("db") != "task" or props.get("source") == "gtasks":
            continue
        if not props.get("list"):
            continue
        status = props.get("status", "open")
        if status == "removed":
            continue
        v = "done" if status == "done" else "open"
        gid = props.get("gtask")
        due = parse_date(props.get("due", ""))
        if due is None and props.get("list") == "Today":
            due = today
        if not gid:
            if v != "open":
                continue
            act(f"create in google: {title}")
            if not DRY:
                body = {"title": title}
                if due:
                    body["due"] = due_str(due)
                t = api(creds, "POST", f"/lists/{lid}/tasks", json=body)
                set_prop(p, "gtask", t["id"])
                last[t["id"]] = "open"
            continue
        g = remote.get(gid)
        if g is None:
            if remote:
                act(f"deleted in google, marking removed: {title}")
                set_prop(p, "status", "removed")
                last.pop(gid, None)
            continue
        gs = "done" if g.get("status") == "completed" else "open"
        prev = last.setdefault(gid, gs)
        if gs != prev:
            if v != gs:
                act(f"google -> vault {gs}: {title}")
                set_prop(p, "status", gs)
            last[gid] = gs
        elif v != prev:
            act(f"vault -> google {v}: {title}")
            body = {"status": "completed"} if v == "done" else {"status": "needsAction", "completed": None}
            if not DRY:
                api(creds, "PATCH", f"/lists/{lid}/tasks/{gid}", json=body)
            last[gid] = v
        if last[gid] == "open" and due and g.get("due", "")[:10] != due.isoformat():
            act(f"set date {due}: {title}")
            if not DRY:
                api(creds, "PATCH", f"/lists/{lid}/tasks/{gid}", json={"due": due_str(due)})


def log_habit(e, g):
    raw = g.get("completed")
    done_at = (datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(TZ)
               if raw else datetime.now(TZ))
    name = re.sub(r'[\\/:*?"<>|#^\[\]]', "", f"{done_at:%Y-%m-%d %H%M} {e['title']}")
    path = LOGS / f"{name}.md"
    if path.exists():
        return
    text = ("---\ndb: log\ntype: habit\nhabit: \"[[" + e["stem"] + "]]\"\n"
            f"date: {done_at:%Y-%m-%d}\ntime: {done_at:%H:%M}\nsource: google-tasks\n---\n"
            f"# {e['title']} done\n")
    act(f"log habit: {e['title']}")
    write(path, text)


def logged_stems(day):
    out = set()
    for p in LOGS.glob(f"{day}*.md"):
        try:
            props, _ = read_note(p)
        except OSError:
            continue
        if props.get("date") != day:
            continue
        m = re.search(r"\[\[(.+?)\]\]", props.get("habit", ""))
        if m:
            out.add(m.group(1).split("|")[0])
    return out


def sync_habits(creds, lid, remote, state, today):
    hs = state.setdefault("habits", {})
    fresh = set()
    for p in sorted(HABITS.glob("*.md")):
        try:
            props, title = read_note(p)
        except OSError:
            continue
        if props.get("db") != "habit" or not habit_on(props.get("days", ""), today):
            continue
        key = f"{today.isoformat()}|{p.stem}"
        if key in hs:
            continue
        act(f"create habit task: {title}")
        if not DRY:
            t = api(creds, "POST", f"/lists/{lid}/tasks", json={"title": title, "due": due_str(today)})
            hs[key] = {"gid": t["id"], "title": title, "stem": p.stem, "logged": False,
                       "rollover": props.get("rollover", "false").lower() == "true"}
            fresh.add(key)
    have_habits = any(HABITS.glob("*.md"))
    for key, e in list(hs.items()):
        day = key.split("|", 1)[0]
        g = remote.get(e["gid"])
        if have_habits and day == today.isoformat() and not (HABITS / (e["stem"] + ".md")).exists():
            act(f"habit note gone, removing task: {e['title']}")
            if g is not None and not DRY:
                api(creds, "DELETE", f"/lists/{lid}/tasks/{e['gid']}")
            if not DRY:
                del hs[key]
            continue
        if g is None:
            if key not in fresh and day < today.isoformat():
                del hs[key]
            continue
        done = g.get("status") == "completed"
        has_log = e["stem"] in logged_stems(day)
        if has_log and not done:
            act(f"complete in google (logged in vault): {e['title']}")
            if not DRY:
                api(creds, "PATCH", f"/lists/{lid}/tasks/{e['gid']}", json={"status": "completed"})
            done = True
        if done and not e["logged"]:
            if not has_log:
                log_habit(e, g)
            e["logged"] = True
        if day < today.isoformat():
            if not done and not e.get("rollover"):
                act(f"delete unfinished habit task from {day}: {e['title']}")
                if not DRY:
                    api(creds, "DELETE", f"/lists/{lid}/tasks/{e['gid']}")
            del hs[key]


def cycle(creds, state):
    today = datetime.now(TZ).date()
    del ACTIONS[:]
    lid = ensure_list(creds)
    remote = fetch(creds, lid)
    sync_tasks(creds, lid, remote, state, today)
    sync_habits(creds, lid, remote, state, today)
    print(f"{datetime.now(TZ):%H:%M} sync: {len(remote)} tasks in '{LIST_NAME}', "
          f"{len(ACTIONS)} changes{' (dry run)' if DRY else ''}", flush=True)
    return not DRY


def main():
    creds = Credentials.from_authorized_user_file("/g/token.json")
    try:
        state = json.loads(STATE.read_text())
    except Exception:
        state = {}
    print(f"gpush started, list={LIST_NAME!r}, dryrun={DRY}", flush=True)
    while True:
        try:
            if cycle(creds, state):
                STATE.write_text(json.dumps(state))
        except Exception as e:
            print("cycle failed:", repr(e), flush=True)
        if os.environ.get("GPUSH_ONCE") == "1":
            return
        time.sleep(INTERVAL)


main()
