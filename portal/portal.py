"""Member portal: one small page per member, reached over Tailscale only.

Who is asking comes from the Tailscale-User-Login header that the Tailscale sidecar sets on every
request it forwards (and strips if a client sends its own). That login must belong to exactly one
member in users.yml. Anything else gets a 403, never a default member.

The portal has no ntfy token, no Docker access and no network except the one it shares with the
sidecar. It reads and writes only inside the asking member's own vault, through Member.path."""
import collections
import datetime as dt
import html
import os
import re
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import tenancy
import vaultcmd

AUTH = os.environ.get("PORTAL_AUTH", "tailscale")
VERIFIER = None
if AUTH == "cloudflare":
    import cfaccess
    VERIFIER = cfaccess.Verifier(os.environ.get("CF_TEAM", ""), os.environ.get("CF_AUD", ""))
elif AUTH != "tailscale":
    raise SystemExit("PORTAL_AUTH must be tailscale or cloudflare")

PORT = int(os.environ.get("PORTAL_PORT", "8080"))
MAX_BODY = 64 * 1024
PLAN_NOTE = "06-Dashboards/Today plan.md"
REG = tenancy.Registry()
HITS = collections.defaultdict(collections.deque)
FLASH = {}
LISTS = ["Inbox", "Today", "This Week", "In The Future"]

CSS = """
:root{color-scheme:light dark;--bg:#f3f5f7;--fg:#16191d;--mut:#555d68;--card:#fff;--line:#dfe3e8;--acc:#0b6b5d;--acc2:#0f8a77;--onacc:#fff;--soft:#e6f4f1;--warn:#a4390f;--warnbg:#fdeee6;--r:16px}
@media(prefers-color-scheme:dark){:root{--bg:#0e1113;--fg:#eceff2;--mut:#a3abb5;--card:#171b1f;--line:#2a3036;--acc:#4fd1b8;--acc2:#2fb59c;--onacc:#06201b;--soft:#16302b;--warn:#ffb08a;--warnbg:#38211a}}
*{box-sizing:border-box}html{scroll-behavior:smooth;scroll-padding-bottom:5rem}
body{margin:0;background:var(--bg);color:var(--fg);font:1.0625rem/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:44rem;margin:0 auto;padding:1rem 1rem 6rem}
.skip{position:absolute;left:-999px;top:.5rem;background:var(--acc);color:var(--onacc);padding:.6rem 1rem;border-radius:10px;z-index:9}.skip:focus{left:.5rem}
.hero{background:linear-gradient(135deg,var(--acc),var(--acc2));color:var(--onacc);border-radius:var(--r);padding:1.4rem 1.25rem;margin:.25rem 0 1rem}
.hero h1{font-size:1.6rem;line-height:1.2;margin:0 0 .25rem}.hero p{margin:.15rem 0;opacity:.95}
.chips{display:flex;gap:.5rem;flex-wrap:wrap;margin-top:.9rem}
.chip{background:rgba(255,255,255,.2);border-radius:999px;padding:.25rem .8rem;font-size:.95rem;font-weight:600}
@media(prefers-color-scheme:dark){.chip{background:rgba(0,0,0,.22)}}
section{background:var(--card);border:1px solid var(--line);border-radius:var(--r);padding:1rem 1.1rem;margin:0 0 1rem;box-shadow:0 1px 2px rgba(0,0,0,.04)}
h2{font-size:1.1rem;margin:0 0 .6rem;display:flex;align-items:center;gap:.5rem}
h2 .ico{display:inline-grid;place-items:center;width:1.9rem;height:1.9rem;border-radius:9px;background:var(--soft);font-size:1rem}
ul{list-style:none;margin:0;padding:0}
li{display:flex;justify-content:space-between;gap:.75rem;align-items:center;padding:.65rem 0;border-top:1px solid var(--line)}li:first-child{border-top:0}
.t{min-width:0;overflow-wrap:anywhere}.mut{color:var(--mut);font-size:.92rem}p.mut{margin:.25rem 0}
.badge{display:inline-block;border-radius:999px;padding:.05rem .6rem;font-size:.82rem;font-weight:600;background:var(--soft);color:var(--acc);margin-left:.3rem}
.badge.late{background:var(--warnbg);color:var(--warn)}
form{margin:0}
label{display:block;font-size:.92rem;font-weight:600;margin:.6rem 0 .25rem}
input,select,textarea,button{font:inherit;color:inherit;background:var(--bg);border:1px solid var(--line);border-radius:12px;padding:.65rem .8rem;min-height:2.75rem}
input[type=text],input[type=date],textarea,select{width:100%}
button{background:var(--acc);color:var(--onacc);border-color:var(--acc);font-weight:600;cursor:pointer;padding:.65rem 1.1rem}
button.ghost{background:transparent;color:var(--acc);border-color:var(--acc);padding:.5rem .9rem}
button:hover{filter:brightness(1.08)}
:focus-visible{outline:3px solid var(--acc);outline-offset:2px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:.6rem}@media(max-width:30rem){.grid{grid-template-columns:1fr}}
.row{display:flex;gap:.5rem;flex-wrap:wrap;margin-top:.75rem;align-items:end}.row .grow{flex:1 1 12rem}
pre{white-space:pre-wrap;margin:.5rem 0 0;background:var(--bg);border:1px solid var(--line);border-radius:12px;padding:.7rem;font:.95rem/1.4 ui-monospace,Menlo,Consolas,monospace}
.flash{border-left:6px solid var(--acc)}
details summary{cursor:pointer;font-weight:600;min-height:2.75rem;display:flex;align-items:center}
nav.bar{position:fixed;left:0;right:0;bottom:0;background:var(--card);border-top:1px solid var(--line);display:flex;justify-content:center;gap:.25rem;padding:.4rem .5rem calc(.4rem + env(safe-area-inset-bottom))}
nav.bar a{flex:1 1 0;max-width:9rem;text-align:center;text-decoration:none;color:var(--fg);padding:.5rem .25rem;border-radius:12px;font-size:.85rem;font-weight:600;min-height:2.75rem}
nav.bar a span{display:block;font-size:1.15rem}nav.bar a:hover{background:var(--soft)}
@media(prefers-reduced-motion:reduce){html{scroll-behavior:auto}}
"""


def esc(x):
    return html.escape(str(x), quote=True)


def allowed(member):
    limit = int(member.quotas.get("msgs_per_hour", 600))
    now = time.time()
    q = HITS[member.name]
    while q and now - q[0] > 3600:
        q.popleft()
    if len(q) >= limit:
        return False
    q.append(now)
    return True


def plan_lines(member):
    try:
        text = member.path(PLAN_NOTE).read_text(encoding="utf-8")
    except OSError:
        return None
    return [l[2:] for l in text.splitlines() if l.startswith("- ")]


def greeting(now):
    h = now.hour
    return "Good morning" if h < 12 else "Good afternoon" if h < 18 else "Good evening"


def task_rows(member, today):
    rows = []
    for p, props, title in vaultcmd.open_tasks(member):
        due = (props.get("due") or "")[:10]
        rows.append((due or "9999-99-99", p, props, title, due))
    rows.sort(key=lambda r: (r[0], r[3].lower()))
    return rows


def render(member, flash=None):
    now = dt.datetime.now(member.tz)
    today = now.date().isoformat()
    trows = task_rows(member, today) if member.has("tasks") else []
    notes = vaultcmd.recent_inbox(member) if member.has("notes") else []
    late = sum(1 for r in trows if r[4] and r[4] < today)
    chips = []
    if member.has("tasks"):
        chips.append(f"{len(trows)} open task{'s' if len(trows) != 1 else ''}")
        if late:
            chips.append(f"{late} overdue")
    if member.has("notes"):
        chips.append(f"{len(notes)} in inbox")
    nav = []
    if member.has("tasks"):
        nav += ["<a href=#today><span aria-hidden=true>&#9728;</span>Today</a>",
                "<a href=#tasks><span aria-hidden=true>&#10003;</span>Tasks</a>"]
    if member.has("notes"):
        nav.append("<a href=#inbox><span aria-hidden=true>&#9993;</span>Inbox</a>")
    if member.has("tasks"):
        nav.append("<a href=#shell><span aria-hidden=true>&#62;_</span>Shell</a>")
    out = [f"<!doctype html><html lang=en><meta charset=utf-8>"
           f"<meta name=viewport content='width=device-width,initial-scale=1'>"
           f"<meta name=theme-color content='#0b6b5d'><link rel=manifest href=/manifest.webmanifest crossorigin=use-credentials>"
           f"<link rel=icon href=/icon.svg type=image/svg+xml><link rel=apple-touch-icon href=/icon.svg>"
           f"<title>Fleury Lab</title><style>{CSS}</style>"
           f"<a class=skip href=#content>Skip to content</a><main id=content>"
           f"<header class=hero><h1>{greeting(now)}, {esc(member.display)}</h1>"
           f"<p>{now:%A, %B %-d}</p><div class=chips>"
           + "".join(f"<span class=chip>{esc(c)}</span>" for c in chips) + "</div></header>"]
    if flash:
        text, output = flash
        out.append(f"<section class=flash role=status aria-live=polite><div>{esc(text)}</div>"
                   + (f"<pre>{esc(output)}</pre>" if output else "") + "</section>")
    if member.has("tasks"):
        plan = plan_lines(member)
        out.append("<section id=today aria-labelledby=h-today><h2 id=h-today><span class=ico aria-hidden=true>&#9728;</span>Today</h2>")
        if plan is None:
            out.append("<p class=mut>No plan for today yet. It appears here once your daily plan is written.</p>")
        elif not plan:
            out.append("<p class=mut>Nothing planned. Enjoy the open day.</p>")
        else:
            out.append("<ul>" + "".join(f"<li><span class=t>{esc(l)}</span></li>" for l in plan) + "</ul>")
        out.append("</section>")
        out.append("<section id=tasks aria-labelledby=h-tasks><h2 id=h-tasks><span class=ico aria-hidden=true>&#10003;</span>Tasks</h2>")
        rows = []
        for _, p, props, title, due in trows:
            lst = props.get("list", "").strip('"')
            badge = ""
            if due:
                cls = "badge late" if due < today else "badge"
                label = "Overdue " if due < today else "Due "
                badge = f"<span class='{cls}'>{label}{esc(due)}</span>"
            rows.append(
                f"<li><span class=t>{esc(title)}<br><span class=mut>{esc(lst)}</span>{badge}</span>"
                f"<form method=post action=/done><input type=hidden name=stem value='{esc(p.stem)}'>"
                f"<button class=ghost aria-label='Mark done: {esc(title)}'>&#10003; Done</button></form></li>")
        out.append(("<ul>" + "".join(rows) + "</ul>") if rows else "<p class=mut>All clear. No open tasks.</p>")
        opts = "".join(f"<option>{esc(n)}</option>" for n in LISTS)
        out.append("<form method=post action=/task><label for=nt>Add a task</label>"
                   "<input id=nt type=text name=title placeholder='What needs doing?' maxlength=200 required>"
                   "<div class=grid><div><label for=nd>Due date (optional)</label><input id=nd type=date name=due></div>"
                   f"<div><label for=nl>List</label><select id=nl name=list>{opts}</select></div></div>"
                   "<div class=row><button>Add task</button></div></form></section>")
    if member.has("notes"):
        out.append("<section id=inbox aria-labelledby=h-inbox><h2 id=h-inbox><span class=ico aria-hidden=true>&#9993;</span>Inbox</h2>")
        out.append(("<ul>" + "".join(f"<li><span class=t>{esc(t)}</span></li>" for t in notes) + "</ul>")
                   if notes else "<p class=mut>Your inbox is empty.</p>")
        out.append("<form method=post action=/note><label for=ntl>Title (optional)</label>"
                   "<input id=ntl type=text name=title maxlength=200>"
                   "<label for=nb>Note</label><textarea id=nb name=body rows=3 maxlength=32000></textarea>"
                   "<div class=row><button>Save note</button></div></form></section>")
    if member.has("tasks"):
        out.append("<section id=shell aria-labelledby=h-shell><h2 id=h-shell><span class=ico aria-hidden=true>&#62;_</span>Shell</h2>"
                   "<p class=mut>Quick commands, like <code>task buy milk</code> or <code>tasks</code>. Type <code>help</code> to see them all.</p>"
                   "<form method=post action=/cmd class=row><div class=grow><label for=ln>Command</label>"
                   "<input id=ln type=text name=line placeholder='help' maxlength=300 autocomplete=off autocapitalize=none required></div>"
                   "<button>Run</button></form></section>")
    out.append("<p class=mut>Sync settings are managed by the owner for now.</p></main>")
    if nav:
        out.append("<nav class=bar aria-label='Sections'>" + "".join(nav) + "</nav>")
    return "".join(out)


ICON = ("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 192 192'><rect width='192' height='192' rx='40' fill='#0b6b5d'/>"
        "<path d='M60 52h72v20H84v22h40v20H84v26H60z' fill='#fff'/></svg>")
MANIFEST = ('{"name":"Fleury Lab","short_name":"Fleury Lab","start_url":"/","display":"standalone",'
            '"background_color":"#0b6b5d","theme_color":"#0b6b5d",'
            '"icons":[{"src":"/icon.svg","sizes":"any","type":"image/svg+xml","purpose":"any"}]}')


class Handler(BaseHTTPRequestHandler):
    server_version = "portal"
    sys_version = ""

    def log_message(self, fmt, *args):
        print(time.strftime("%H:%M:%S"), self.client_address[0], fmt % args, flush=True)

    # ---- helpers ----
    def send(self, code, body, ctype="text/html; charset=utf-8", extra=()):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; manifest-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def deny(self, code, text):
        self.send(code, f"<!doctype html><meta charset=utf-8><title>{esc(text)}</title><p>{esc(text)}</p>")

    def member(self):
        REG.refresh()
        if VERIFIER is not None:  # Cloudflare mode: only the signed token counts, never the Tailscale header
            login = VERIFIER.verify(self.headers.get("Cf-Access-Jwt-Assertion", ""))
        else:
            login = self.headers.get("Tailscale-User-Login", "")
        m = REG.by_login(login)
        if m is None:
            self.deny(403, "This device or account is not set up for the portal.")
        return m

    def same_origin(self):
        site = self.headers.get("Sec-Fetch-Site")
        if site is not None:
            return site in ("same-origin", "none")
        origin, host = self.headers.get("Origin"), self.headers.get("Host", "")
        if origin:
            return urllib.parse.urlparse(origin).netloc == host
        return False  # no way to tell: refuse

    def redirect(self):
        self.send_response(303)
        self.send_header("Location", "/")
        self.send_header("Content-Length", "0")
        self.end_headers()

    # ---- routes ----
    def do_GET(self):
        if self.path == "/healthz":
            return self.send(200, "ok", "text/plain")
        if self.path == "/icon.svg":
            return self.send(200, ICON, "image/svg+xml")
        if self.path == "/manifest.webmanifest":
            return self.send(200, MANIFEST, "application/manifest+json")
        if self.path.split("?")[0] != "/":
            return self.deny(404, "Not found.")
        m = self.member()
        if m is None:
            return
        self.send(200, render(m, FLASH.pop(m.name, None)))

    def do_POST(self):
        m = self.member()
        if m is None:
            return
        if not self.same_origin():
            return self.deny(403, "Cross-site request refused.")
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self.deny(400, "Bad request.")
        if n < 0 or n > MAX_BODY:
            return self.deny(413, "Too large.")
        form = {k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(n).decode("utf-8", "replace")).items()}
        if not allowed(m):
            FLASH[m.name] = ("Too many actions this hour. Try again later.", None)
            return self.redirect()
        now = dt.datetime.now(m.tz)
        try:
            FLASH[m.name] = self.act(m, self.path, form, now)
        except PermissionError:
            print("blocked path for", m.name, flush=True)
            FLASH[m.name] = ("That could not be done.", None)
        except OSError as e:
            print("action failed for", m.name, repr(e), flush=True)
            FLASH[m.name] = ("That could not be saved. Try again later.", None)
        self.redirect()

    def act(self, m, path, form, now):
        if path == "/task" and m.has("tasks"):
            title = " ".join(form.get("title", "").split())
            if not title:
                return ("A task needs a title.", None)
            text = title
            due = form.get("due", "")
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", due):
                text += f" @{due}"
            lst = form.get("list", "Inbox")
            alias = {"Today": "#today", "This Week": "#week", "In The Future": "#future"}.get(lst)
            if alias:
                text += f" {alias}"
            return (vaultcmd.add_task(m, text, now.date()), None)
        if path == "/done" and m.has("tasks"):
            stem = form.get("stem", "")
            if not stem or "/" in stem or "\\" in stem or stem.startswith("."):
                return ("That task could not be found.", None)
            return ("Task done." if vaultcmd.complete_task(m, stem) else "That task could not be found.", None)
        if path == "/note" and m.has("notes"):
            title, body = form.get("title", ""), form.get("body", "")
            if not (title.strip() or body.strip()):
                return ("A note needs a title or some text.", None)
            return (f"Saved to Inbox: {vaultcmd.write_inbox_note(m, title, body, now)}", None)
        if path == "/cmd" and m.has("tasks"):
            line = form.get("line", "")[:300]
            return (f"> {line}", vaultcmd.dispatch(m, line, now))
        return ("That is not available for your account.", None)


def main():
    print(f"portal listening on :{PORT}; members = {[m.name for m in REG.members()]}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
