"""Control page: one-tap buttons for vault commands. It sends the same commands you would type to
vault-cmd and shows the reply. It has no vault access and no internet; only a connection to ntfy."""
import hashlib
import hmac
import os
import re
import secrets
import time

import requests
from flask import Flask, abort, render_template_string, request

NTFY = os.environ.get("NTFY_URL", "http://ntfy:80").rstrip("/")
AUTH = {"Authorization": "Bearer " + os.environ["NTFY_TOKEN"]}
T_CMD = os.environ.get("TOPIC_CMD", "vault-cmd")
T_REPLY = os.environ.get("TOPIC_REPLY", "vault-reply")
ALLOWED = {e.strip().lower() for e in os.environ.get("CONTROL_EMAILS", "").split(",") if e.strip()}
WAIT = int(os.environ.get("CONTROL_WAIT_SEC", "20"))
KEY = secrets.token_bytes(32)
ID_RE = re.compile(r"^\d{8}-\d{4}-[0-9a-f]{6}$")
LABEL_RE = re.compile(r"^[a-z0-9_-]{1,30}$")

app = Flask(__name__)

PAGE = """<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Vault control</title>
<style>
body{font:16px/1.5 system-ui,sans-serif;max-width:36rem;margin:1.5rem auto;padding:0 1rem;color:#1c1c1e;background:#fbfbfb}
button{padding:.55rem 1rem;margin:.2rem .2rem .2rem 0;font:inherit;border:0;border-radius:6px;background:#0b5bd3;color:#fff}
button.no{background:#a40000}button.ok{background:#1b7a3a}
input{padding:.5rem;font:inherit;border:1px solid #bbb;border-radius:6px;width:10rem}
pre{white-space:pre-wrap;word-break:break-word;background:#eee;padding:.7rem;border-radius:6px}
.row{display:flex;gap:.5rem;align-items:center;flex-wrap:wrap;margin:.4rem 0}.row span{flex:1 1 14rem;word-break:break-word}
@media(prefers-color-scheme:dark){body{background:#161618;color:#eee}pre{background:#262628}input{background:#222;color:#eee;border-color:#555}}
</style>
<h1>Vault control</h1>
<form method="post">
<input type="hidden" name="csrf" value="{{ csrf }}">
<button name="do" value="queue">Review queue</button>
<button name="do" value="links">Private links</button>
<button name="do" value="ping">Ping</button>
</form>
<form method="post" class="row">
<input type="hidden" name="csrf" value="{{ csrf }}">
<input name="label" placeholder="label, e.g. family" maxlength="30" pattern="[A-Za-z0-9_-]+">
<button name="do" value="newlink">New link</button>
</form>
{% if error %}<p style="color:#a40000"><strong>{{ error }}</strong></p>{% endif %}
{% if items %}<h2>Waiting for review</h2>
{% for i in items %}<form method="post" class="row"><input type="hidden" name="csrf" value="{{ csrf }}">
<input type="hidden" name="id" value="{{ i.id }}"><span>{{ i.text }}</span>
<button class="ok" name="do" value="accept">Accept</button><button class="no" name="do" value="reject">Reject</button></form>{% endfor %}{% endif %}
{% if links %}<h2>Private links</h2>
{% for l in links %}<form method="post" class="row"><input type="hidden" name="csrf" value="{{ csrf }}">
<input type="hidden" name="label" value="{{ l.label }}"><span>{{ l.text }}</span>
<button class="no" name="do" value="revoke">Revoke</button></form>{% endfor %}{% endif %}
{% if reply %}<h2>Reply</h2><pre>{{ reply }}</pre>{% endif %}
</html>"""


@app.after_request
def headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Content-Security-Policy"] = ("default-src 'none'; style-src 'unsafe-inline'; "
                                               "form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
    return resp


def who():
    email = request.headers.get("Cf-Access-Authenticated-User-Email", "").strip().lower()
    if not email or (ALLOWED and email not in ALLOWED):
        abort(403)
    return email


def csrf_for(email):
    return hmac.new(KEY, email.encode(), hashlib.sha256).hexdigest()


def send(cmd):
    """Post a command to vault-cmd, then wait for the reply that follows it."""
    sent = int(time.time())
    requests.post(f"{NTFY}/{T_CMD}", data=cmd.encode(), headers=AUTH, timeout=15).raise_for_status()
    deadline = time.time() + WAIT
    while time.time() < deadline:
        time.sleep(1)
        r = requests.get(f"{NTFY}/{T_REPLY}/json", headers=AUTH, params={"poll": "1", "since": str(sent)}, timeout=15)
        r.raise_for_status()
        for line in r.text.splitlines():
            if '"event":"message"' in line.replace(" ", ""):
                import json
                m = json.loads(line)
                if m.get("time", 0) >= sent and m.get("title") in ("Drop box", "Reply"):
                    return m.get("message", "")
    return None


def parse(do, reply):
    items, links = [], []
    for line in (reply or "").splitlines():
        first = line.split(" ", 1)[0]
        if do == "queue" and ID_RE.match(first):
            items.append({"id": first, "text": line})
        if do == "links" and re.match(r"^[a-z0-9_-]+ \(made", line):
            links.append({"label": line.split(" ", 1)[0], "text": line})
    return items, links


def render(email, reply=None, items=None, links=None, error=None, status=200):
    return render_template_string(PAGE, csrf=csrf_for(email), reply=reply, items=items or [], links=links or [],
                                  error=error), status


@app.get("/")
def index():
    return render(who())


@app.post("/")
def act():
    email = who()
    if not hmac.compare_digest(request.form.get("csrf", ""), csrf_for(email)):
        abort(403)
    do = request.form.get("do", "")
    if do in ("queue", "links", "ping"):
        cmd = do
    elif do in ("accept", "reject") and ID_RE.match(request.form.get("id", "")):
        cmd = f"{do} {request.form['id']}"
    elif do in ("newlink", "revoke") and LABEL_RE.match(request.form.get("label", "").strip().lower()):
        cmd = f"{do} {request.form['label'].strip().lower()}"
    else:
        return render(email, error="Not a valid request.", status=400)
    try:
        reply = send(cmd)
    except Exception:
        return render(email, error="Could not reach the server.", status=502)
    if reply is None:
        return render(email, error="No reply yet. Is the review container running?", status=504)
    items, links = parse(do, reply)
    return render(email, reply=None if (items or links) else reply, items=items, links=links)


@app.get("/healthz")
def healthz():
    return "ok"
