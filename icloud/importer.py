import hashlib
import os
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import caldav
import icalendar
import recurring_ical_events

EVENTS = Path("/events")
TZ = ZoneInfo(os.environ.get("TZ", "America/Toronto"))
WANT = [n.strip().lower() for n in os.environ.get("ICLOUD_CALENDARS", "").split(",") if n.strip()]
DRYRUN = os.environ.get("ICLOUD_DRYRUN", "1") != "0"
EVERY = int(os.environ.get("ICLOUD_INTERVAL_MIN", "10")) * 60
DAYS_AHEAD = int(os.environ.get("ICLOUD_DAYS_AHEAD", "60"))
MAX_DELETES = 25


def log(msg):
    print(f"{datetime.now(TZ):%H:%M:%S} {msg}", flush=True)


def clean(text, limit=60):
    text = re.sub(r'[\\/:*?"<>|#^\[\]]', " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit].strip() or "event"


def q(text):
    return '"' + str(text).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ") + '"'


def read_props(path):
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    m = re.match(r"^---\s*\n(.*?)\n---\s*(\n|$)", text, re.S)
    props = {}
    if m:
        for line in m.group(1).splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                props[k.strip().lower()] = v.strip().strip('"')
    return props


def norm(value):
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=TZ)
        return value.astimezone(TZ), False
    return value, True          # a plain date means an all-day event


def build(ev, cal_name):
    title = str(ev.get("SUMMARY", "(no title)"))
    uid = str(ev.get("UID", title))
    start, allday = norm(ev["DTSTART"].dt)
    end = norm(ev["DTEND"].dt)[0] if "DTEND" in ev else start
    if allday:
        end = end - timedelta(days=1) if end > start else start
        s, e = start.isoformat(), end.isoformat()
        stamp = f"{s} allday"
    else:
        s, e = start.strftime("%Y-%m-%dT%H:%M"), end.strftime("%Y-%m-%dT%H:%M")
        stamp = start.strftime("%Y-%m-%d %H%M")
    key = hashlib.sha1(f"{uid}|{s}".encode()).hexdigest()[:16]
    location = str(ev.get("LOCATION", "")).strip()
    notes = str(ev.get("DESCRIPTION", "")).strip()
    lines = [
        "---", "db: event", "source: icloud", f"calendar: {q(cal_name)}", f"key: {key}",
        f"start: {s}", f"end: {e}", f"allday: {str(allday).lower()}",
    ]
    if location:
        lines.append(f"location: {q(location)}")
    lines += ["---", "", f"# {title}"]
    if notes:
        lines += ["", notes]
    return key, f"{stamp} {clean(title)}.md", "\n".join(lines) + "\n"


def fetch():
    client = caldav.DAVClient(
        url="https://caldav.icloud.com/",
        username=os.environ["ICLOUD_USER"],
        password=os.environ["ICLOUD_APP_PASSWORD"],
    )
    start = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=DAYS_AHEAD)
    desired = {}
    for c in client.principal().calendars():
        name = getattr(c, "name", None) or ""
        if name.strip().lower() not in WANT:
            continue
        count = 0
        for obj in c.search(start=start, end=end, event=True):
            cal = icalendar.Calendar.from_ical(obj.data)
            for ev in recurring_ical_events.of(cal).between(start, end):
                if str(ev.get("STATUS", "")).upper() == "CANCELLED":
                    continue
                key, fname, content = build(ev, name)
                desired[key] = (fname, content)
                count += 1
        log(f"calendar '{name}': {count} events in the next {DAYS_AHEAD} days")
    return desired, start.strftime("%Y-%m-%d")


def free_name(fname, key, used):
    n, name = 2, fname
    while name in used or ((EVENTS / name).exists() and read_props(EVENTS / name).get("key") != key):
        name = f"{fname[:-3]} {n}.md"
        n += 1
    return name


def reconcile(desired, today):
    existing = {}
    for p in EVENTS.glob("*.md"):
        props = read_props(p)
        if props.get("source") == "icloud" and props.get("key"):
            existing[props["key"]] = (p, props.get("start", "")[:10])
    used, writes, deletes = set(), [], []
    for key, (fname, content) in sorted(desired.items()):
        name = free_name(fname, key, used)
        used.add(name)
        target = EVENTS / name
        old = existing.get(key)
        if old and old[0] != target:
            deletes.append(old[0])
        if not target.exists() or target.read_text(encoding="utf-8", errors="replace") != content:
            writes.append((target, content))
    for key, (p, day) in existing.items():
        if key not in desired and day >= today:
            deletes.append(p)
    return writes, deletes


def write_atomic(path, content):
    tmp = path.with_name(".~" + path.name)
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def run_once():
    desired, today = fetch()
    writes, deletes = reconcile(desired, today)
    if deletes and (not desired or len(deletes) > MAX_DELETES):
        log(f"safety check: skipping {len(deletes)} deletions")
        deletes = []
    log(f"{'DRY RUN: would write' if DRYRUN else 'writing'} {len(writes)} notes, "
        f"{'would delete' if DRYRUN else 'deleting'} {len(deletes)}")
    for path, content in writes:
        log(f"  write: {path.name}")
        if not DRYRUN:
            write_atomic(path, content)
    for path in deletes:
        log(f"  delete: {path.name}")
        if not DRYRUN:
            path.unlink()


def main():
    log(f"importer started; calendars={WANT}; dry-run={DRYRUN}")
    while True:
        try:
            run_once()
        except Exception as e:
            log(f"run failed: {type(e).__name__}: {str(e)[:200]}")
        time.sleep(EVERY)


main()
