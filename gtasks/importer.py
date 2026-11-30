import json
import os
import re
import time
from pathlib import Path

import requests
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

TASKS = Path("/tasks")
BASE = "https://tasks.googleapis.com/tasks/v1"
INTERVAL = int(os.environ.get("GTASKS_INTERVAL_MIN", "10")) * 60
SKIP = {s.strip() for s in os.environ.get("GTASKS_SKIP_LISTS", "Daily Routine").split(",") if s.strip()}
DRY = os.environ.get("GTASKS_DRYRUN", "1") == "1"


def api_get(creds, url, params=None):
    if not creds.valid:
        creds.refresh(Request())
    r = requests.get(url, headers={"Authorization": "Bearer " + creds.token},
                     params=params, timeout=30)
    r.raise_for_status()
    return r.json()


def fetch(creds):
    out = []
    lists = api_get(creds, BASE + "/users/@me/lists", {"maxResults": 100}).get("items", [])
    for lst in lists:
        if lst["title"] in SKIP:
            continue
        token = None
        while True:
            params = {"showCompleted": "true", "showHidden": "true", "maxResults": 100}
            if token:
                params["pageToken"] = token
            r = api_get(creds, f"{BASE}/lists/{lst['id']}/tasks", params)
            for t in r.get("items", []):
                title = t.get("title", "").strip()
                if not title:
                    continue
                out.append({
                    "id": t["id"],
                    "title": title,
                    "list": lst["title"],
                    "due": t.get("due", "")[:10],
                    "notes": t.get("notes", "").strip(),
                    "parent": t.get("parent"),
                    "done": t.get("status") == "completed",
                })
            token = r.get("nextPageToken")
            if not token:
                break
    return out


def split_fm(text):
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            return text[4:end].split("\n"), text[end + 5:]
    return None, text


def fm_dict(fm):
    return {l.split(":", 1)[0]: l.split(":", 1)[1].strip() for l in fm if ":" in l}


def read_key(p):
    fm, _ = split_fm(p.read_text(encoding="utf-8"))
    if not fm:
        return None
    d = fm_dict(fm)
    return d.get("key") if d.get("source") == "gtasks" else None


def write(p, text):
    if DRY:
        return
    tmp = p.with_name(p.name + ".~")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, p)


def clean(title):
    name = re.sub(r'[\\/:*?"<>|#^\[\]]', "", title).strip()[:80].strip()
    return name or "Untitled"


def update(p, want, remove_if_absent, status):
    text = p.read_text(encoding="utf-8")
    fm, body = split_fm(text)
    if fm is None:
        return False
    idx = {l.split(":", 1)[0]: i for i, l in enumerate(fm) if ":" in l}
    cur = fm_dict(fm).get("status")
    if status == "done" and cur != "done":
        want = {**want, "status": "done"}
    elif status == "removed" and cur not in ("done", "removed"):
        want = {**want, "status": "removed"}
    elif status == "open" and cur in ("done", "removed"):
        want = {**want, "status": "open"}
    changed = False
    for k, v in want.items():
        line = f"{k}: {v}"
        if k in idx:
            if fm[idx[k]] != line:
                fm[idx[k]] = line
                changed = True
        else:
            fm.append(line)
            changed = True
    for k in remove_if_absent:
        if k not in want and k in idx and fm[idx[k]] is not None:
            fm[idx[k]] = None
            changed = True
    if changed:
        fm = [l for l in fm if l is not None]
        write(p, "---\n" + "\n".join(fm) + "\n---\n" + body)
    return changed


def cycle(creds):
    tasks = fetch(creds)
    existing = {}
    for p in TASKS.glob("*.md"):
        k = read_key(p)
        if k:
            existing[k] = p
    stems = {k: p.stem for k, p in existing.items()}
    used = {p.name for p in TASKS.glob("*.md")}
    seen, created, updated, gone = set(), 0, 0, 0

    for t in sorted(tasks, key=lambda x: bool(x["parent"])):
        seen.add(t["id"])
        parent_stem = stems.get(t["parent"]) if t["parent"] else None
        want = {"list": json.dumps(t["list"], ensure_ascii=False)}
        if t["due"]:
            want["due"] = t["due"]
        if parent_stem:
            want["parent"] = json.dumps(f"[[{parent_stem}]]", ensure_ascii=False)
        p = existing.get(t["id"])
        if p is None:
            if t["done"]:
                continue
            name = clean(t["title"])
            fn = name + ".md"
            if fn in used:
                fn = f"{name} {t['id'][:4]}.md"
            used.add(fn)
            stems[t["id"]] = fn[:-3]
            lines = ["---", "db: task", "source: gtasks", f"key: {t['id']}", "status: open"]
            lines += [f"{k}: {v}" for k, v in want.items()]
            lines += ["---", f"# {t['title']}", ""]
            if t["notes"]:
                lines += [t["notes"], ""]
            print(("DRY would create: " if DRY else "create: ") + fn, flush=True)
            write(TASKS / fn, "\n".join(lines))
            created += 1
        else:
            if update(p, want, ("due", "parent"), "done" if t["done"] else "open"):
                updated += 1

    if tasks:
        for k, p in existing.items():
            if k not in seen and update(p, {}, (), "removed"):
                gone += 1
    print(f"cycle: {len(tasks)} tasks, created {created}, updated {updated}, "
          f"removed {gone}{' (dry run)' if DRY else ''}", flush=True)


def main():
    creds = Credentials.from_authorized_user_file("/g/token.json")
    print(f"gtasks importer started, skip={sorted(SKIP)}, dryrun={DRY}", flush=True)
    while True:
        try:
            cycle(creds)
        except Exception as e:
            print("error:", repr(e), flush=True)
        time.sleep(INTERVAL)


main()
