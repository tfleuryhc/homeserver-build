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

PORT = int(os.environ.get("PORTAL_PORT", "8080"))
MAX_BODY = 64 * 1024
PLAN_NOTE = "06-Dashboards/Today plan.md"
REG = tenancy.Registry()
HITS = collections.defaultdict(collections.deque)
FLASH = {}
LISTS = ["Inbox", "Today", "This Week", "In The Future"]

CSS = """
:root{color-scheme:light dark;--bg:#fafafa;--fg:#1c1c1e;--mut:#6b6b70;--card:#fff;--line:#e2e2e6;--acc:#2f6fed}
@media(prefers-color-scheme:dark){:root{--bg:#141416;--fg:#ececf0;--mut:#9a9aa2;--card:#1d1d21;--line:#2c2c32;--acc:#6b9bff}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.45 system-ui,sans-serif}
main{max-width:46rem;margin:0 auto;padding:1rem}header{display:flex;justify-content:space-between;align-items:baseline}
h1{font-size:1.2rem;margin:.6rem 0}h2{font-size:1rem;margin:0 0 .5rem;color:var(--mut);font-weight:600}
section{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:.8rem 1rem;margin:.8rem 0}
ul{list-style:none;margin:0;padding:0}li{display:flex;justify-content:space-between;gap:.6rem;align-items:center;padding:.3rem 0;border-top:1px solid var(--line)}
li:first-child{border-top:0}.mut{color:var(--mut);font-size:.9rem}form{margin:0}
input,select,textarea,button{font:inherit;color:inherit;background:var(--bg);border:1px solid var(--line);border-radius:7px;padding:.4rem .6rem}
input[type=text],textarea{width:100%}button{background:var(--acc);color:#fff;border-color:var(--acc);cursor:pointer}
.row{display:flex;gap:.5rem;flex-wrap:wrap;margin-top:.5rem}.row input[type=text]{flex:1 1 12rem;width:auto}
pre{white-space:pre-wrap;margin:.5rem 0 0;background:var(--bg);border:1px solid var(--line);border-radius:7px;padding:.5rem}
.flash{border-left:4px solid var(--acc)}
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


def render(member, flash=None):
    now = dt.datetime.now(member.tz)
    out = [f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
           f"<title>Fleury Lab</title><style>{CSS}</style><main><header><h1>Fleury Lab \u00b7 {esc(member.name)}</h1>"
           f"<span class=mut>{now:%a %b %-d, %H:%M}</span></header>"]
    if flash:
        text, output = flash
        out.append(f"<section class=flash><div>{esc(text)}</div>" + (f"<pre>{esc(output)}</pre>" if output else "") + "</section>")
    if member.has("tasks"):
        plan = plan_lines(member)
        out.append("<section><h2>Today</h2>")
        if plan is None:
            out.append("<p class=mut>No plan note yet. Your plan may live in your calendar instead.</p>")
        elif not plan:
            out.append("<p class=mut>Nothing planned.</p>")
        else:
            out.append("<ul>" + "".join(f"<li><span>{esc(l)}</span></li>" for l in plan) + "</ul>")
        out.append("</section>")
        out.append("<section><h2>Tasks</h2>")
        rows = []
        for p, props, title in vaultcmd.open_tasks(member):
            meta = props.get("list", "").strip('"')
            if props.get("due"):
                meta += f" \u00b7 due {props['due'][:10]}"
            rows.append(
                f"<li><span>{esc(title)} <span class=mut>{esc(meta)}</span></span>"
                f"<form method=post action=/done><input type=hidden name=stem value='{esc(p.stem)}'>"
                f"<button>Done</button></form></li>")
        out.append(("<ul>" + "".join(rows) + "</ul>") if rows else "<p class=mut>No open tasks.</p>")
        opts = "".join(f"<option>{esc(n)}</option>" for n in LISTS)
        out.append("<form method=post action=/task class=row><input type=text name=title placeholder='New task' "
                   "maxlength=200 required><input type=date name=due><select name=list>" + opts +
                   "</select><button>Add</button></form></section>")
    if member.has("notes"):
        notes = vaultcmd.recent_inbox(member)
        out.append("<section><h2>Inbox</h2>")
        out.append(("<ul>" + "".join(f"<li><span>{esc(t)}</span></li>" for t in notes) + "</ul>")
                   if notes else "<p class=mut>Inbox is empty.</p>")
        out.append("<form method=post action=/note><input type=text name=title placeholder='Title' maxlength=200>"
                   "<textarea name=body rows=3 placeholder='Quick note' maxlength=32000></textarea>"
                   "<div class=row><button>Save note</button></div></form></section>")
    if member.has("tasks"):
        out.append("<section><h2>Shell</h2><form method=post action=/cmd class=row>"
                   "<input type=text name=line placeholder='help' maxlength=300 autocomplete=off required>"
                   "<button>Run</button></form></section>")
    out.append("<p class=mut>Sync settings are managed by the owner for now.</p></main>")
    return "".join(out)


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
                         "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def deny(self, code, text):
        self.send(code, f"<!doctype html><meta charset=utf-8><title>{esc(text)}</title><p>{esc(text)}</p>")

    def member(self):
        REG.refresh()
        m = REG.by_login(self.headers.get("Tailscale-User-Login", ""))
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
