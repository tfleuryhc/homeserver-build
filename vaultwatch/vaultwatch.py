import hashlib
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

ROOT = Path("/vault")
OUT = Path("/out/audit")
TZ = ZoneInfo(os.environ.get("TZ", "America/Toronto"))
QUIET = int(os.environ.get("WATCH_QUIET_SEC", "30"))
PAIR_WINDOW = 15
SKIP_PREFIX = "01-Databases/LogDB"
TEMP_ENDINGS = ("~", ".tmp", ".part", ".crdownload")

lock = threading.Lock()
pending = {}
INDEX = {}


def rel(p):
    try:
        return str(Path(p).relative_to(ROOT))
    except ValueError:
        return None


def skip(r):
    if not r:
        return True
    if any(part.startswith(".") for part in Path(r).parts):
        return True
    return r == SKIP_PREFIX or r.startswith(SKIP_PREFIX + "/")


def is_temp(r):
    return bool(r) and Path(r).name.endswith(TEMP_ENDINGS)


def file_hash(r):
    try:
        p = ROOT / r
        size = p.stat().st_size
        if size == 0:
            return None
        with p.open("rb") as fh:
            return f"{size}:{hashlib.sha1(fh.read(1048576)).hexdigest()}"
    except OSError:
        return None


def build_index():
    for dirpath, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for f in files:
            r = rel(os.path.join(dirpath, f))
            if skip(r) or is_temp(r):
                continue
            h = file_hash(r)
            if h:
                INDEX[r] = h


def write_line(folder, ts, kind, text):
    dt = datetime.fromtimestamp(ts, TZ)
    day = dt.date().isoformat()
    p = folder / f"{day}.md"
    try:
        if not p.exists():
            p.write_text(f"---\ndb: log\ntype: {kind}\ndate: {day}\n---\n# {kind.title()} {day}\n\n",
                         encoding="utf-8")
        with p.open("a", encoding="utf-8") as fh:
            fh.write(f"- {dt:%H:%M:%S} {text}\n")
    except OSError as e:
        print("write failed:", e, flush=True)


def mark(r, kind):
    with lock:
        p = pending.get(r)
        if p and kind == "edited":
            p["ts"] = time.time()
        else:
            pending[r] = {"kind": kind, "ts": time.time()}


def mark_deleted(r):
    with lock:
        p = pending.get(r)
        if p and p["kind"] == "created":
            del pending[r]
            return
        pending[r] = {"kind": "deleted", "ts": time.time(), "hash": INDEX.get(r)}


class Handler(FileSystemEventHandler):
    def on_created(self, e):
        r = rel(e.src_path)
        if skip(r) or is_temp(r):
            return
        if e.is_directory:
            write_line(OUT, time.time(), "audit", f"folder created `{r}`")
        else:
            mark(r, "created")

    def on_modified(self, e):
        r = rel(e.src_path)
        if e.is_directory or skip(r) or is_temp(r):
            return
        mark(r, "edited")

    def on_deleted(self, e):
        r = rel(e.src_path)
        if skip(r) or is_temp(r):
            return
        if e.is_directory:
            write_line(OUT, time.time(), "audit", f"folder deleted `{r}`")
            return
        mark_deleted(r)

    def on_moved(self, e):
        s, d = rel(e.src_path), rel(e.dest_path)
        if is_temp(s) and d and not skip(d) and not e.is_directory:
            mark(d, "edited")
            return
        if skip(s) and skip(d):
            return
        if skip(d):
            mark_deleted(s)
            return
        if skip(s):
            mark(d, "created")
            return
        with lock:
            p = pending.pop(s, None)
            if p and p["kind"] == "created":
                pending[d] = {"kind": "created", "ts": time.time()}
        if not e.is_directory and s in INDEX:
            INDEX[d] = INDEX.pop(s)
        what = "folder " if e.is_directory else ""
        verb = "renamed" if Path(s).parent == Path(d).parent else "moved"
        write_line(OUT, time.time(), "audit", f"{what}{verb} `{s}` \u2192 `{d}`")


def pair_up(now):
    moves = []
    with lock:
        dels = [(r, p) for r, p in pending.items() if p["kind"] == "deleted"]
        news = [(r, p) for r, p in pending.items() if p["kind"] == "created"]
        for dr, dp in dels:
            if now - dp["ts"] < 3:
                continue
            for cr, cp in news:
                if cr not in pending or dr not in pending:
                    continue
                if abs(cp["ts"] - dp["ts"]) > PAIR_WINDOW:
                    continue
                h_new = file_hash(cr)
                same_hash = bool(dp.get("hash")) and h_new == dp["hash"]
                same_name = Path(cr).name == Path(dr).name
                if same_hash or same_name:
                    moves.append((max(cp["ts"], dp["ts"]), dr, cr))
                    del pending[dr]
                    del pending[cr]
                    INDEX.pop(dr, None)
                    if h_new:
                        INDEX[cr] = h_new
                    break
    return moves


def flusher():
    while True:
        time.sleep(5)
        now = time.time()
        for ts, dr, cr in sorted(pair_up(now)):
            verb = "renamed" if Path(dr).parent == Path(cr).parent else "moved"
            write_line(OUT, ts, "audit", f"{verb} `{dr}` \u2192 `{cr}`")
        ready = []
        with lock:
            for r, p in list(pending.items()):
                if now - p["ts"] >= QUIET:
                    ready.append((p["ts"], r, p["kind"]))
                    del pending[r]
        for ts, r, kind in sorted(ready):
            write_line(OUT, ts, "audit", f"{kind} `{r}`")
            if kind == "deleted":
                INDEX.pop(r, None)
            else:
                h = file_hash(r)
                if h:
                    INDEX[r] = h


def main():
    build_index()
    obs = Observer()
    obs.schedule(Handler(), str(ROOT), recursive=True)
    obs.start()
    threading.Thread(target=flusher, daemon=True).start()
    print(f"vaultwatch started, {len(INDEX)} files indexed", flush=True)
    try:
        while True:
            time.sleep(60)
    finally:
        obs.stop()


main()
