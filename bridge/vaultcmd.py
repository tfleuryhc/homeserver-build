"""Native task and habit commands for members.

They write the same kind of notes the Google importer does (db: task, status, list, due, key),
so masterlists, the scheduler and the habit reminders treat them the same way.
Every path goes through Member.path / Member.md_files, so nothing can leave the member's vault."""
import datetime as dt
import json
import os
import re
import uuid

TASKS_DIR = "01-Databases/TaskDB"
HABITS_DIR = "01-Databases/HabitDB"
LOGS_DIR = "01-Databases/LogDB/Habits"
WORDS = {"task", "tasks", "done"}
WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
LIST_ALIASES = {
    "today": "Today", "inbox": "Inbox", "thisweek": "This Week", "week": "This Week",
    "future": "In The Future", "inthefuture": "In The Future", "later": "In The Future",
}
USAGE = "Usage: task TITLE [@tomorrow | @2026-12-05 | @fri] [#today | #week | #future]"


def help_text():
    return ("Commands: help, ping, task, tasks, done\n"
            "task TITLE [@date] [#list]  add a task\n"
            "tasks  what is due or on Today\n"
            "done NAME  log a habit or finish a task")


def read_note(path):
    text = path.read_text(encoding="utf-8", errors="replace")
    props, body = {}, text
    m = re.match(r"^---\s*\n(.*?)\n---\s*(\n|$)", text, re.S)
    if m:
        body = text[m.end():]
        for line in m.group(1).splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                props[k.strip().lower()] = v.strip().strip("\"'")
    title = path.stem
    for line in body.splitlines():
        if line.startswith("# "):
            title = line[2:].strip()
            break
    return props, title


def clean(title):
    name = re.sub(r'[\\/:*?"<>|#^\[\]]', "", title).strip()[:80].strip()
    return name or "Untitled"


def parse_due(word, today):
    w = word.lower()
    if w == "today":
        return today
    if w == "tomorrow":
        return today + dt.timedelta(days=1)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", w):
        try:
            return dt.datetime.strptime(w, "%Y-%m-%d").date()
        except ValueError:
            return None
    names = {d: i for i, d in enumerate(WEEKDAYS)}
    full = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
    idx = names.get(w) if w in names else (full.index(w) if w in full else None)
    if idx is None:
        return None
    return today + dt.timedelta(days=(idx - today.weekday()) % 7 or 7)


def write_new(member, rel_dir, base, text):
    """Create a new file without overwriting. Returns the file name used."""
    n = 1
    while True:
        fn = base + ("" if n == 1 else f" {n}") + ".md"
        try:
            with open(member.path(f"{rel_dir}/{fn}"), "x", encoding="utf-8") as f:
                f.write(text)
            return fn
        except FileExistsError:
            n += 1


def add_task(member, text, today):
    words, due, lst = [], None, "Inbox"
    for w in text.split():
        if w.startswith("@") and len(w) > 1:
            d = parse_due(w[1:], today)
            if d:
                due = d
                continue
        if w.startswith("#") and len(w) > 1:
            name = LIST_ALIASES.get(w[1:].lower().replace("-", ""))
            if name:
                lst = name
                continue
        words.append(w)
    title = " ".join(words)[:200]
    if not title:
        return USAGE
    member.path(TASKS_DIR).mkdir(parents=True, exist_ok=True)
    lines = ["---", "db: task", "source: native", f"key: n-{uuid.uuid4().hex[:10]}", "status: open",
             f"list: {json.dumps(lst)}"]
    if due:
        lines.append(f"due: {due.isoformat()}")
    lines += ["---", f"# {title}", ""]
    write_new(member, TASKS_DIR, clean(title), "\n".join(lines))
    return f"Task added: {title}" + (f" (due {due})" if due else "") + f" [{lst}]"


def open_tasks(member):
    out = []
    for p in member.md_files(TASKS_DIR):
        try:
            props, title = read_note(p)
        except OSError:
            continue
        if props.get("db") == "task" and props.get("status", "open") in ("open", ""):
            out.append((p, props, title))
    return out


def list_tasks(member, today):
    rows = []
    for p, props, title in open_tasks(member):
        try:
            due = dt.datetime.strptime(props.get("due", "")[:10], "%Y-%m-%d").date()
        except ValueError:
            due = None
        if (due and due <= today) or props.get("list") == "Today":
            rows.append((due or today, title, due is not None and due < today))
    if not rows:
        return "Nothing due and nothing on Today."
    rows.sort()
    out = [f"- {t}" + (" (overdue)" if late else "") for _, t, late in rows[:10]]
    if len(rows) > 10:
        out.append(f"...and {len(rows) - 10} more")
    return "\n".join(out)


def match(candidates, text):
    """candidates: list of (key, [names]). Exact name wins, then a unique partial match.
    Returns ('one', key), ('many', [keys]) or ('none', None)."""
    t = text.casefold().strip()
    exact = [k for k, names in candidates if any(n.casefold() == t for n in names)]
    if len(exact) == 1:
        return "one", exact[0]
    part = [k for k, names in candidates if any(t in n.casefold() for n in names)]
    if len(exact) > 1:
        part = exact
    if len(part) == 1:
        return "one", part[0]
    if part:
        return "many", part
    return "none", None


def set_status(path, status):
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---\n"):
        return False
    end = text.find("\n---\n", 4)
    if end == -1:
        return False
    fm, done = text[4:end].split("\n"), False
    for i, line in enumerate(fm):
        if line.split(":", 1)[0] == "status":
            fm[i], done = f"status: {status}", True
    if not done:
        fm.append(f"status: {status}")
    tmp = path.with_name(path.name + ".~")
    tmp.write_text("---\n" + "\n".join(fm) + text[end:], encoding="utf-8")
    os.replace(tmp, path)
    return True


def log_habit(member, stem, now):
    today = now.strftime("%Y-%m-%d")
    for p in member.md_files(LOGS_DIR, f"{today}*.md"):
        try:
            props, _ = read_note(p)
        except OSError:
            continue
        m = re.search(r"\[\[(.+?)\]\]", props.get("habit", ""))
        if props.get("date") == today and m and m.group(1).split("|")[0] == stem:
            return f"{stem} is already logged today."
    member.path(LOGS_DIR).mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-")[:40] or "habit"
    text = ("---\ndb: log\ntype: habit\n" f"habit: \"[[{stem}]]\"\n" f"date: {today}\n"
            f"time: {now:%H:%M}\n" "source: ntfy\n---\n")
    write_new(member, LOGS_DIR, f"{today}-{now:%H%M}-{slug}", text)
    return f"Logged: {stem}"


def finish(member, text, now):
    text = text.strip()
    if not text:
        return "Usage: done HABIT or done TASK"
    habits = []
    for p in member.md_files(HABITS_DIR):
        try:
            props, title = read_note(p)
        except OSError:
            continue
        if props.get("db", "").lower() == "habit":
            habits.append((p.stem, [p.stem, title]))
    kind, found = match(habits, text)
    if kind == "one":
        return log_habit(member, found, now)
    if kind == "many":
        return "Which habit? " + ", ".join(found[:5])
    tasks = [(p, [p.stem, title]) for p, _, title in open_tasks(member)]
    kind, found = match(tasks, text)
    if kind == "one":
        set_status(found, "done")
        return f"Done: {found.stem}"
    if kind == "many":
        return "Which task? " + ", ".join(p.stem for p in found[:5])
    return f"No habit or open task matches {text!r}."


def run(member, word, rest, now):
    today = now.date()
    if word == "task":
        return add_task(member, rest, today)
    if word == "tasks":
        return list_tasks(member, today)
    if word == "done":
        return finish(member, rest, now)
    return None


INBOX_DIR = "00-Input/Inbox"


def write_inbox_note(member, title, body, now, source="portal", inbox=INBOX_DIR):
    """A note in the member's Inbox, in the same shape the bridge writes. Returns the file name."""
    title = " ".join((title or "").split()) or " ".join((body or "").split())[:60] or "Note"
    body = (body or "")[:32000]
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40] or "note"
    member.path(inbox).mkdir(parents=True, exist_ok=True)
    base = f"{now:%Y-%m-%d-%H%M}-{slug}"
    text = ("---\ntype: note\nstatus: inbox\n" f"created: {now:%Y-%m-%dT%H:%M}\nsource: {source}\n"
            "tags: [type/note]\n---\n\n" f"# {title}\n\n{body}\n")
    n = 1
    while True:
        fn = base + ("" if n == 1 else f"-{n}") + ".md"
        try:
            with open(member.path(f"{inbox}/{fn}"), "x", encoding="utf-8") as f:
                f.write(text)
            return fn
        except FileExistsError:
            n += 1


def recent_inbox(member, limit=10, inbox=INBOX_DIR):
    files = []
    for p in member.md_files(inbox):
        try:
            files.append((p.stat().st_mtime, p))
        except OSError:
            continue
    out = []
    for _, p in sorted(files, key=lambda x: x[0], reverse=True)[:limit]:
        try:
            out.append(read_note(p)[1])
        except OSError:
            continue
    return out


def complete_task(member, stem):
    """Mark the open task whose file name (without .md) is exactly this one as done."""
    for p, _, _ in open_tasks(member):
        if p.stem == stem:
            return set_status(p, "done")
    return False


def dispatch(member, text, now):
    """One line of text in, one reply out: the same words the phone commands use."""
    text = text.strip()
    words = text.split()
    word = words[0].lower() if words else ""
    rest = text[len(words[0]):].strip() if words else ""
    if word == "ping":
        return "pong " + now.strftime("%H:%M:%S")
    if word == "help":
        return help_text()
    if word in WORDS:
        return run(member, word, rest, now)
    return f"Unknown command: {word or '(empty)'}. Type help."
