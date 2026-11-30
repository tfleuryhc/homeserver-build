import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

LOGS = Path("/dockerlogs")
OUT = Path("/out")
STATE = Path("/data/state.json")
TZ = ZoneInfo(os.environ.get("TZ", "America/Toronto"))
EXCLUDE = {s.strip() for s in os.environ.get(
    "EXEC_EXCLUDE", "execlog,cloudflared,ntfy,silverbullet").split(",") if s.strip()}
IGNORE = re.compile(os.environ.get(
    "EXEC_IGNORE",
    r"add 0, delete 0|created 0, updated 0, removed 0|create 0, update 0, delete 0"))
BACKFILL = os.environ.get("EXEC_BACKFILL") == "1"
INTERVAL = int(os.environ.get("EXEC_INTERVAL_SEC", "15"))
SECRET = re.compile(r"tk_[A-Za-z0-9]{20,}|Bearer\s+\S+|(?i:password|token|secret)=\S+")
PROBLEM = re.compile(r"failed|error|traceback|exception", re.I)


def name_of(d):
    try:
        cfg = json.loads((d / "config.v2.json").read_text())
        return cfg.get("Name", "").lstrip("/") or d.name[:12]
    except Exception:
        return d.name[:12]


def parse_time(s):
    s = re.sub(r"(\.\d{6})\d+", r"\1", s).replace("Z", "+00:00")
    return datetime.fromisoformat(s).astimezone(TZ)


def poll(state):
    offsets = state.setdefault("offsets", {})
    pending, seen = {}, set()
    for d in LOGS.iterdir():
        f = d / f"{d.name}-json.log"
        if not f.is_file():
            continue
        name = name_of(d)
        if name in EXCLUDE:
            continue
        seen.add(d.name)
        size = f.stat().st_size
        off = offsets.get(d.name)
        if off is None:
            if not BACKFILL:
                offsets[d.name] = size
                continue
            off = 0
        if size < off:
            off = 0
        if size == off:
            continue
        with f.open("rb") as fh:
            fh.seek(off)
            data = fh.read(size - off)
        cut = data.rfind(b"\n")
        if cut == -1:
            continue
        chunk = data[:cut + 1]
        offsets[d.name] = off + len(chunk)
        for raw in chunk.splitlines():
            try:
                e = json.loads(raw)
                ts = parse_time(e["time"])
            except (ValueError, KeyError):
                continue
            msg = e.get("log", "").rstrip()
            if not msg or IGNORE.search(msg):
                continue
            msg = SECRET.sub("[hidden]", msg)
            flag = "\u26a0 " if PROBLEM.search(msg) else ""
            line = f"- {ts:%H:%M:%S} **{name}** {flag}{msg}"
            pending.setdefault(ts.date().isoformat(), []).append((ts.isoformat(), line))
    for k in list(offsets):
        if k not in seen:
            del offsets[k]
    return pending


def flush(pending):
    for day, items in pending.items():
        items.sort()
        p = OUT / f"{day}.md"
        if not p.exists():
            p.write_text(f"---\ndb: log\ntype: executions\ndate: {day}\n---\n"
                         f"# Executions {day}\n\n", encoding="utf-8")
        with p.open("a", encoding="utf-8") as fh:
            fh.write("\n".join(line for _, line in items) + "\n")


def main():
    try:
        state = json.loads(STATE.read_text())
    except Exception:
        state = {}
    print(f"execlog started, backfill={BACKFILL}", flush=True)
    while True:
        try:
            pending = poll(state)
            flush(pending)
            STATE.write_text(json.dumps(state))
        except Exception as ex:
            print("poll failed:", repr(ex), flush=True)
        if os.environ.get("EXEC_ONCE") == "1":
            return
        time.sleep(INTERVAL)


main()
