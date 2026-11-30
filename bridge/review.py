"""Review: turns drop-box items into quarantined notes, alerts you, and runs the review commands."""
import datetime as dt
import json
import os
import re
import secrets
import shutil
import time
from pathlib import Path

import requests

import app  # reuses reply(), slug(), log(), NTFY, AUTH, VAULT, INBOX, TZ

INTAKE = Path(os.environ.get("INTAKE_DIR", "/intake"))
PENDING, HELD = INTAKE / "pending", INTAKE / "held"
STATE = INTAKE / "review_state.json"
LINKS = Path(os.environ.get("LINKS_FILE", "/drop/links.json"))
QUEUE = app.VAULT / os.environ.get("QUEUE_DIR", "00-Input/Public")
FILES_DIR = app.VAULT / os.environ.get("FILES_DIR", "00-Input/Files")
DROP_URL = os.environ.get("DROP_URL", "").rstrip("/")
PUBLIC_NTFY = os.environ.get("PUBLIC_NTFY_URL", "").rstrip("/")
ACTION_TOKEN = os.environ.get("NTFY_ACTION_TOKEN", "")
T_ALERTS = os.environ.get("TOPIC_ALERTS", "vault-alerts")
POLL = int(os.environ.get("REVIEW_POLL_SEC", "10"))
ID_RE = re.compile(r"^\d{8}-\d{4}-[0-9a-f]{6}$")


def one_line(s):
    return " ".join(str(s or "").split())


def fence(text):
    """Wrap untrusted text in a ~~~text fence longer than any run of ~ inside it."""
    longest = max([len(m) for m in re.findall(r"~+", text)] + [2])
    bar = "~" * (longest + 1)
    return f"{bar}text\n{text}\n{bar}"


def build_note(item, status):
    now = dt.datetime.now(app.TZ)
    who = one_line(item.get("contact")) or "anonymous"
    head = (f"---\ntype: submission\nstatus: {status}\nid: {item['id']}\ntier: {item['tier']}\n"
            f"category: {item['category']}\ncreated: {item['created']}\n"
            f"tags: [type/submission]\n---\n\n")
    parts = [f"# {one_line(item['title'])}\n"]
    parts.append(f"From: {fence(who)}\n" if item["tier"] == "public" else f"From: {one_line(item['label'])}\n")
    if item.get("person"):
        parts.append("About: " + one_line(item["person"]) + "\n")
    if item.get("source"):
        parts.append("Source:\n" + fence(item["source"]) + "\n")
    if item.get("body"):
        parts.append(fence(item["body"]) + "\n")
    if item.get("files"):
        parts.append("Files held for review:\n" + "\n".join(
            f"- {one_line(f['name'])} ({f['type']}, {f['size']//1024} KB, sha256 {f['sha256'][:12]})" for f in item["files"]) + "\n")
    return head + "\n".join(parts)


def write_unique(folder, base, text):
    folder.mkdir(parents=True, exist_ok=True)
    n = 1
    while True:
        p = folder / (base + ("" if n == 1 else f"-{n}") + ".md")
        try:
            with open(p, "x", encoding="utf-8") as f:
                f.write(text)
            return p
        except FileExistsError:
            n += 1


def notify(item, path):
    who = one_line(item.get("contact")) or ("anonymous" if item["tier"] == "public" else item["label"])
    text = f"{item['category']}: {one_line(item['title'])[:80]} (from {who}; {len(item['files'])} file(s))\nid {item['id']}"
    headers = {**app.AUTH, "Title": "Drop box: new item", "Tags": "inbox_tray"}
    if PUBLIC_NTFY and ACTION_TOKEN and (item["tier"] == "public" or item["files"]):
        url = f"{PUBLIC_NTFY}/{app.T_CMD}"
        auth = f"Authorization=Bearer {ACTION_TOKEN}"
        headers["Actions"] = (f"http, Accept, {url}, method=POST, body=accept {item['id']}, headers.{auth}, clear=true; "
                              f"http, Reject, {url}, method=POST, body=reject {item['id']}, headers.{auth}, clear=true")
    requests.post(f"{app.NTFY}/{T_ALERTS}", data=text.encode(), headers=headers, timeout=15)


def process(d):
    item = json.loads((d / "item.json").read_text())
    if not ID_RE.match(item["id"]) or item["id"] != d.name:
        raise ValueError("bad item id")
    quarantined = item["tier"] == "public" or bool(item["files"])
    if quarantined:
        folder = QUEUE / re.sub(r"[^A-Za-z0-9 _-]", "", item["category"]) 
        path = write_unique(folder, f"{item['id']}-{app.slug(item['title'])}", build_note(item, "review"))
    else:
        path = write_unique(app.INBOX, f"{item['created'][:10]}-{item['created'][11:13]}{item['created'][14:16]}-{app.slug(item['title'])}",
                            build_note(item, "inbox"))
    meta = {"note": str(path.relative_to(app.VAULT)), "quarantined": quarantined}
    HELD.mkdir(parents=True, exist_ok=True)
    (d / "meta.json").write_text(json.dumps(meta))
    if quarantined:
        shutil.move(str(d), str(HELD / d.name))
    else:
        shutil.rmtree(d)
    notify(item, path)


def sweep():
    if not PENDING.exists():
        return
    for d in sorted(PENDING.iterdir()):
        if d.name.startswith(".") or not (d / "item.json").exists():
            continue
        try:
            process(d)
        except Exception as e:
            app.log("review error:", d.name, repr(e))
            bad = INTAKE / "bad"
            bad.mkdir(exist_ok=True)
            shutil.move(str(d), str(bad / d.name))


def held(item_id):
    if not ID_RE.match(item_id or ""):
        return None
    d = HELD / item_id
    return d if (d / "item.json").exists() else None


def set_status(note, status):
    if note.exists():
        t = note.read_text(encoding="utf-8")
        note.write_text(re.sub(r"^status: .*$", f"status: {status}", t, count=1, flags=re.M), encoding="utf-8")


def accept(item_id):
    d = held(item_id)
    if not d:
        return "No such item: " + item_id
    item, meta = json.loads((d / "item.json").read_text()), json.loads((d / "meta.json").read_text())
    note = app.VAULT / meta["note"]
    set_status(note, "accepted")
    moved = 0
    if item["files"]:
        dest = FILES_DIR / item_id
        dest.mkdir(parents=True, exist_ok=True)
        for f in item["files"]:
            src = d / "files" / f["stored"]
            if src.exists():
                shutil.copy2(src, dest / f["stored"])
                moved += 1
        with open(note, "a", encoding="utf-8") as fh:
            fh.write("\nAccepted files:\n" + "\n".join(
                f"- [[{FILES_DIR.relative_to(app.VAULT)}/{item_id}/{f['stored']}]] ({one_line(f['name'])})" for f in item["files"]) + "\n")
    shutil.rmtree(d)
    return f"Accepted {item_id}" + (f" ({moved} file(s) copied to {FILES_DIR.name}/{item_id})" if moved else "")


def reject(item_id):
    d = held(item_id)
    if not d:
        return "No such item: " + item_id
    meta = json.loads((d / "meta.json").read_text())
    (app.VAULT / meta["note"]).unlink(missing_ok=True)
    shutil.rmtree(d)
    return f"Rejected {item_id}; note and files deleted"


def queue():
    ids = sorted(p.name for p in HELD.iterdir()) if HELD.exists() else []
    if not ids:
        return "Queue is empty"
    lines = []
    for i in ids[:15]:
        it = json.loads((HELD / i / "item.json").read_text())
        lines.append(f"{i} {it['category']}: {one_line(it['title'])[:50]} ({len(it['files'])} file(s))")
    return f"{len(ids)} waiting:\n" + "\n".join(lines)


def load_links():
    try:
        return json.loads(LINKS.read_text())
    except Exception:
        return {}


def save_links(links):
    LINKS.parent.mkdir(parents=True, exist_ok=True)
    tmp = LINKS.with_suffix(".tmp")
    tmp.write_text(json.dumps(links))
    os.replace(tmp, LINKS)


def newlink(label):
    label = re.sub(r"[^a-z0-9_-]", "", label.lower())[:30]
    if not label:
        return "Usage: newlink <label>"
    links = load_links()
    token = secrets.token_urlsafe(24)
    links[token] = {"label": label, "created": dt.date.today().isoformat()}
    save_links(links)
    return f"Link for {label}:\n{DROP_URL}/s/{token}"


def revoke(label):
    links = load_links()
    gone = [t for t, i in links.items() if i.get("label") == label.lower()]
    for t in gone:
        del links[t]
    save_links(links)
    return f"Revoked {len(gone)} link(s) for {label}"


def list_links():
    links = load_links()
    if not links:
        return "No private links"
    return "\n".join(f"{i['label']} (made {i.get('created','?')})" for i in links.values())


def run_command(text):
    w = text.strip().split()
    if not w:
        return None
    c, arg = w[0].lower(), " ".join(w[1:])
    if c == "queue":
        return queue()
    if c == "accept":
        return accept(arg)
    if c == "reject":
        return reject(arg)
    if c == "links":
        return list_links()
    if c == "newlink":
        return newlink(arg)
    if c == "revoke":
        return revoke(arg)
    return None


def poll_commands(since):
    r = requests.get(f"{app.NTFY}/{app.T_CMD}/json", headers=app.AUTH, params={"poll": "1", "since": since}, timeout=20)
    r.raise_for_status()
    for line in r.text.splitlines():
        if not line.strip():
            continue
        m = json.loads(line)
        if m.get("event") != "message":
            continue
        since = m["id"]
        try:
            out = run_command(m.get("message", ""))
            if out:
                app.reply(out, "Drop box")
        except Exception as e:
            app.log("command error:", repr(e))
    return since


def load_since():
    try:
        return json.loads(STATE.read_text())["since"]
    except Exception:
        return str(int(time.time()))


def run():
    since = load_since()
    app.log("review started")
    while True:
        try:
            sweep()
            since = poll_commands(since)
            STATE.write_text(json.dumps({"since": since}))
        except Exception as e:
            app.log("review loop error:", repr(e))
        time.sleep(POLL)


if __name__ == "__main__":
    run()
