import hashlib
import os
import re
import time
from datetime import datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

EVENTS = Path("/events")
CAL_NAME = os.environ.get("EVSYNC_CALENDAR", "iCloud mirror")
TZNAME = os.environ.get("TZ", "America/Toronto")
TZ = ZoneInfo(TZNAME)
DRY = os.environ.get("EVSYNC_DRYRUN", "1") == "1"
INTERVAL = int(os.environ.get("EVSYNC_INTERVAL_MIN", "10")) * 60
DAYS = int(os.environ.get("EVSYNC_DAYS_AHEAD", "70"))
END_INCLUSIVE = os.environ.get("EVSYNC_ALLDAY_END_INCLUSIVE", "1") == "1"
MAX_DELETE = 25
G = "https://www.googleapis.com/calendar/v3"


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


def load_desired(today):
    last = today + timedelta(days=DAYS)
    out = {}
    for p in EVENTS.glob("*.md"):
        try:
            props, title = read_note(p)
        except OSError:
            continue
        if props.get("db") != "event":
            continue
        s = props.get("start", "")
        e = props.get("end", "") or s
        key = props.get("key") or hashlib.sha1(p.name.encode()).hexdigest()[:16]
        loc = props.get("location", "")
        try:
            if props.get("allday", "false").lower() == "true":
                d0 = datetime.strptime(s[:10], "%Y-%m-%d").date()
                d1 = datetime.strptime(e[:10], "%Y-%m-%d").date()
                gend = d1 + timedelta(days=1) if END_INCLUSIVE else d1
                if gend <= d0:
                    gend = d0 + timedelta(days=1)
                if gend <= today or d0 > last:
                    continue
                start, end = {"date": d0.isoformat()}, {"date": gend.isoformat()}
                sig = ("d", d0.isoformat(), gend.isoformat())
                label = f"{d0} allday -> {gend} (google end)"
            else:
                st = datetime.strptime(s[:16], "%Y-%m-%dT%H:%M")
                try:
                    en = datetime.strptime(e[:16], "%Y-%m-%dT%H:%M")
                except ValueError:
                    en = st + timedelta(hours=1)
                if en <= st:
                    en = st + timedelta(hours=1)
                if st.date() < today or st.date() > last:
                    continue
                start = {"dateTime": st.isoformat(), "timeZone": TZNAME}
                end = {"dateTime": en.isoformat(), "timeZone": TZNAME}
                sig = ("t", st.isoformat(timespec="minutes"), en.isoformat(timespec="minutes"))
                label = f"{st:%Y-%m-%d %H:%M}-{en:%H:%M}"
        except ValueError:
            continue
        out[key] = {"key": key, "summary": title, "location": loc, "start": start,
                    "end": end, "sig": (sig, title, loc), "label": label}
    return out


def sig_existing(e):
    s, en = e["start"], e["end"]
    if "date" in s:
        sg = ("d", s["date"], en["date"])
    else:
        a = datetime.fromisoformat(s["dateTime"]).astimezone(TZ).replace(tzinfo=None)
        b = datetime.fromisoformat(en["dateTime"]).astimezone(TZ).replace(tzinfo=None)
        sg = ("t", a.isoformat(timespec="minutes"), b.isoformat(timespec="minutes"))
    return (sg, e.get("summary", ""), e.get("location", ""))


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


def fetch_existing(creds, cal_id, today):
    if not cal_id:
        return {}
    t0 = datetime.combine(today, dtime(0)).replace(tzinfo=TZ)
    params = {"timeMin": t0.isoformat(), "timeMax": (t0 + timedelta(days=DAYS + 2)).isoformat(),
              "singleEvents": "true", "maxResults": 250, "privateExtendedProperty": "src=icloud"}
    out = {}
    while True:
        r = call(creds, "GET", f"/calendars/{cal_id}/events", params=params)
        for e in r.get("items", []):
            key = e.get("extendedProperties", {}).get("private", {}).get("key")
            if key:
                out.setdefault(key, []).append(e)
        tok = r.get("nextPageToken")
        if not tok:
            break
        params["pageToken"] = tok
    return out


def body_for(d):
    return {
        "summary": d["summary"],
        "location": d["location"],
        "start": d["start"],
        "end": d["end"],
        "reminders": {"useDefault": False},
        "extendedProperties": {"private": {"src": "icloud", "key": d["key"]}},
    }


def cycle(creds):
    today = datetime.now(TZ).date()
    desired = load_desired(today)
    cal_id = find_calendar(creds)
    existing = fetch_existing(creds, cal_id, today)
    creates, updates, deletes = [], [], []
    for key, d in desired.items():
        evs = existing.get(key, [])
        if not evs:
            creates.append(d)
            continue
        if sig_existing(evs[0]) != d["sig"]:
            updates.append((evs[0]["id"], d))
        deletes += [e["id"] for e in evs[1:]]
    for key, evs in existing.items():
        if key not in desired:
            deletes += [e["id"] for e in evs]
    tag = " (dry run)" if DRY else ""
    print(f"sync: {len(desired)} desired, {sum(len(v) for v in existing.values())} existing | "
          f"create {len(creates)}, update {len(updates)}, delete {len(deletes)}{tag}", flush=True)
    if DRY:
        for d in creates[:12]:
            print(f"   + {d['label']}  {d['summary']}", flush=True)
        return
    if not desired and existing:
        print("nothing desired but events exist; skipping deletes", flush=True)
        deletes = []
    if len(deletes) > MAX_DELETE:
        print(f"{len(deletes)} deletes exceeds {MAX_DELETE}; skipping deletes", flush=True)
        deletes = []
    for d in creates:
        call(creds, "POST", f"/calendars/{cal_id}/events", json=body_for(d))
        time.sleep(0.15)
    for eid, d in updates:
        call(creds, "PATCH", f"/calendars/{cal_id}/events/{eid}", json=body_for(d))
        time.sleep(0.15)
    for eid in deletes:
        call(creds, "DELETE", f"/calendars/{cal_id}/events/{eid}")
        time.sleep(0.15)


def main():
    creds = Credentials.from_authorized_user_file("/g/token.json")
    print(f"evsync started, calendar={CAL_NAME!r}, dryrun={DRY}", flush=True)
    while True:
        try:
            cycle(creds)
        except Exception as e:
            print("cycle failed:", repr(e), flush=True)
        if os.environ.get("EVSYNC_ONCE") == "1":
            return
        time.sleep(INTERVAL)


main()
