import json
import os
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

EVENTS = Path("/events")
NTFY = os.environ.get("NTFY_URL", "http://ntfy:80").rstrip("/")
TOKEN = os.environ["NTFY_TOKEN"]
TOPIC = os.environ.get("CAL_TOPIC", "vault-calendar")
TZ = ZoneInfo(os.environ.get("TZ", "America/Toronto"))
LEAD = timedelta(minutes=int(os.environ.get("CAL_LEAD_MIN", "15")))
DIGEST_HOUR = int(os.environ.get("CAL_DIGEST_HOUR", "20"))
QUIET_START, QUIET_END = 1, 6      # nothing is sent from 01:00 to 05:59
STATE = Path("/data/state.json")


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


def load_events():
    out = []
    for p in EVENTS.glob("*.md"):
        try:
            props, title = read_note(p)
        except OSError:
            continue
        if props.get("db") != "event":
            continue
        s = props.get("start", "")
        e = props.get("end", "") or s
        key = props.get("key", p.name)
        try:
            if props.get("allday", "false").lower() == "true":
                first = datetime.strptime(s[:10], "%Y-%m-%d").date()
                last = datetime.strptime(e[:10], "%Y-%m-%d").date()
                out.append({"key": key, "title": title, "allday": True, "first": first, "last": last, "start": None})
            else:
                start = datetime.strptime(s[:16], "%Y-%m-%dT%H:%M").replace(tzinfo=TZ)
                out.append({"key": key, "title": title, "allday": False, "first": start.date(), "last": start.date(), "start": start})
        except ValueError:
            continue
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
    events = load_events()

    for e in events:
        if e["allday"]:
            continue
        key = f'rem|{e["key"]}'
        if key in sent or not (e["start"] - LEAD <= now < e["start"]):
            continue
        mins = max(1, round((e["start"] - now).total_seconds() / 60))
        try:
            send("Calendar", f'{e["title"]} at {e["start"]:%H:%M} (in {mins} min)')
            sent.append(key)
            changed = True
            print(f"{now:%H:%M:%S} reminder: {e['title']}", flush=True)
        except Exception as ex:
            print(f"{now:%H:%M:%S} send failed: {ex}", flush=True)

    tomorrow = (now + timedelta(days=1)).date()
    dkey = f"dig|{now.date().isoformat()}"
    if DIGEST_HOUR <= now.hour < 23 and dkey not in sent:
        todays = sorted(
            (e for e in events if e["first"] <= tomorrow <= e["last"]),
            key=lambda e: (not e["allday"], e["start"] or now),
        )
        lines = [
            f'- {"all day" if e["allday"] else e["start"].strftime("%H:%M")}  {e["title"]}'
            for e in todays
        ] or ["Nothing scheduled."]
        try:
            send("Tomorrow", "\n".join(lines))
            sent.append(dkey)
            changed = True
            print(f"{now:%H:%M:%S} digest sent ({len(todays)} events)", flush=True)
        except Exception as ex:
            print(f"{now:%H:%M:%S} digest failed: {ex}", flush=True)

    del sent[:-500]
    return changed


def main():
    print(f"{datetime.now(TZ):%H:%M:%S} calendar reminders started; watching {EVENTS}", flush=True)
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
        time.sleep(60)


main()
