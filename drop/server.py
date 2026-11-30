"""Drop box: a tiny public intake. It accepts text and a few files and stores them as inert
items on disk for the review service. It never touches the vault and never opens a file."""
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import threading
import time
import zipfile
from collections import defaultdict, deque
from pathlib import Path

import requests
from flask import Flask, render_template_string, request

INTAKE = Path(os.environ.get("INTAKE_DIR", "/intake"))
PENDING = INTAKE / "pending"
LINKS = Path(os.environ.get("LINKS_FILE", "/drop/links.json"))
CATEGORIES = [c.strip() for c in os.environ.get("CATEGORIES", "Genealogy,Idea,Question,Other").split(",") if c.strip()]
SITE_KEY = os.environ.get("TURNSTILE_SITE_KEY", "")
TURNSTILE_SECRET = os.environ.get("TURNSTILE_SECRET", "")
MAX_FILES = int(os.environ.get("MAX_FILES", "4"))
MAX_FILE_MB = int(os.environ.get("MAX_FILE_MB", "20"))
HOURLY_ALL = int(os.environ.get("HOURLY_ALL", "40"))
HOURLY_PUBLIC_IP = int(os.environ.get("HOURLY_PUBLIC_IP", "5"))
HOURLY_PRIVATE_IP = int(os.environ.get("HOURLY_PRIVATE_IP", "20"))
QUOTA_MB = int(os.environ.get("QUOTA_MB", "2048"))
SALT = secrets.token_bytes(16)

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = (MAX_FILES * MAX_FILE_MB + 2) * 1024 * 1024

HITS = defaultdict(deque)
LOCK = threading.Lock()

PAGE = """<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Send a note</title>
<style>
body{font:16px/1.5 system-ui,sans-serif;max-width:34rem;margin:2rem auto;padding:0 1rem;color:#1c1c1e;background:#fbfbfb}
label{display:block;margin:.9rem 0 .2rem;font-weight:600}input,select,textarea{width:100%;box-sizing:border-box;padding:.5rem;font:inherit;border:1px solid #bbb;border-radius:6px}
button{margin-top:1rem;padding:.6rem 1.4rem;font:inherit;border:0;border-radius:6px;background:#0b5bd3;color:#fff}
.err{color:#a40000;font-weight:600}.hint{color:#555;font-size:.9rem}.hp{position:absolute;left:-9999px}
@media(prefers-color-scheme:dark){body{background:#161618;color:#eee}input,select,textarea{background:#222;color:#eee;border-color:#555}}
</style>
<h1>{{ heading }}</h1>
{% if error %}<p class="err">{{ error }}</p>{% endif %}
{% if receipt %}<p>Received. Your reference is <strong>{{ receipt }}</strong>. Keep it if you want to ask about this later.</p>
{% else %}
<form method="post" action="{{ action }}" enctype="multipart/form-data">
<label for="category">Category</label>
<select id="category" name="category">{% for c in cats %}<option{{ ' selected' if c == vals.get('category') }}>{{ c }}</option>{% endfor %}</select>
<label for="title">Title</label><input id="title" name="title" maxlength="120" required value="{{ vals.get('title','') }}">
<label for="body">Note</label><textarea id="body" name="body" rows="8" maxlength="8000">{{ vals.get('body','') }}</textarea>
<label for="source">Link or source (optional)</label><input id="source" name="source" maxlength="300" value="{{ vals.get('source','') }}">
<label for="person">Person this is about (optional)</label><input id="person" name="person" maxlength="120" value="{{ vals.get('person','') }}">
<label for="contact">Your name or contact (optional)</label><input id="contact" name="contact" maxlength="120" value="{{ vals.get('contact','') }}">
<label for="files">Files (optional)</label><input id="files" name="files" type="file" multiple>
<p class="hint">Up to {{ max_files }} files, {{ max_mb }} MB each. {{ types }}</p>
<input class="hp" name="website" tabindex="-1" autocomplete="off" aria-hidden="true">
{% if site_key %}<div class="cf-turnstile" data-sitekey="{{ site_key }}"></div>
<script src="https://challenges.cloudflare.com/turnstile/v0/api.js" async defer></script>{% endif %}
<button type="submit">Send</button>
</form>{% endif %}
</html>"""


@app.after_request
def headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Content-Security-Policy"] = (
        "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; form-action 'self'; "
        "script-src https://challenges.cloudflare.com; frame-src https://challenges.cloudflare.com; "
        "connect-src https://challenges.cloudflare.com; frame-ancestors 'none'; base-uri 'none'")
    return resp


def allow(key, limit, window=3600):
    now = time.time()
    with LOCK:
        q = HITS[key]
        while q and q[0] < now - window:
            q.popleft()
        if len(q) >= limit:
            return False
        q.append(now)
        return True


def client_ip():
    return request.headers.get("CF-Connecting-IP") or request.remote_addr or "?"


def label_for(token):
    try:
        links = json.loads(LINKS.read_text())
    except Exception:
        return None
    for t, info in links.items():
        if hmac.compare_digest(t.encode(), token.encode()):
            return (info.get("label") if isinstance(info, dict) else str(info)) or "private"
    return None


def clean(text, limit):
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text or "").strip()
    return text[:limit]


def sniff(f, private):
    """Return the file type from its CONTENT (never its name), or None if not allowed."""
    f.seek(0)
    head = f.read(16)
    f.seek(0)
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if head[:3] == b"\xff\xd8\xff":
        return "jpg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[4:8] == b"ftyp" and head[8:12] in (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1", b"heim", b"heis"):
        return "heic"
    if head[:5] == b"%PDF-":
        return "pdf"
    if private and head[:4] == b"PK\x03\x04":
        try:
            names = zipfile.ZipFile(f).namelist()
        except Exception:
            return None
        finally:
            f.seek(0)
        if "word/document.xml" in names and not any(n.lower().endswith("vbaproject.bin") for n in names):
            return "docx"
    return None


def pending_bytes():
    total = 0
    for p in INTAKE.rglob("*"):
        try:
            if p.is_file():
                total += p.stat().st_size
        except OSError:
            pass
    return total


def verify_turnstile(token):
    if not (SITE_KEY and TURNSTILE_SECRET and token):
        return False
    try:
        r = requests.post("https://challenges.cloudflare.com/turnstile/v0/siteverify", timeout=10,
                          data={"secret": TURNSTILE_SECRET, "response": token, "remoteip": client_ip()})
        return bool(r.json().get("success"))
    except Exception:
        return False


def page(heading, action, tier, vals=None, error=None, receipt=None, status=200):
    types = "Photos (PNG, JPEG, GIF, WebP, HEIC) and PDF" + (" and Word (.docx)." if tier == "private" else ".")
    html = render_template_string(PAGE, heading=heading, action=action, cats=CATEGORIES, vals=vals or {},
                                  error=error, receipt=receipt, max_files=MAX_FILES, max_mb=MAX_FILE_MB,
                                  types=types, site_key=SITE_KEY if tier == "public" else "")
    return html, status


def handle(tier, label, action):
    heading = "Send something to the vault"
    vals = {k: request.form.get(k, "") for k in ("category", "title", "body", "source", "person", "contact")}
    ip_key = hmac.new(SALT, client_ip().encode(), hashlib.sha256).hexdigest()[:12]
    if not allow(f"{tier}:{ip_key}", HOURLY_PUBLIC_IP if tier == "public" else HOURLY_PRIVATE_IP):
        return page(heading, action, tier, vals, "Too many submissions from you just now. Try again later.", status=429)
    if not allow("all", HOURLY_ALL):
        return page(heading, action, tier, vals, "The box is busy right now. Try again later.", status=429)
    if request.form.get("website"):  # honeypot: pretend success, store nothing
        return page(heading, action, tier, receipt="OK-" + secrets.token_hex(3))
    if tier == "public" and not verify_turnstile(request.form.get("cf-turnstile-response", "")):
        return page(heading, action, tier, vals, "Please complete the check and try again.", status=400)
    category = request.form.get("category", "")
    title = clean(request.form.get("title"), 120)
    body = clean(request.form.get("body"), 8000)
    files = [f for f in request.files.getlist("files") if f and f.filename]
    if category not in CATEGORIES or not title or not (body or files):
        return page(heading, action, tier, vals, "Please choose a category, add a title, and write a note or attach a file.", status=400)
    if len(files) > MAX_FILES:
        return page(heading, action, tier, vals, f"At most {MAX_FILES} files.", status=400)
    if pending_bytes() > QUOTA_MB * 1024 * 1024:
        return page(heading, action, tier, vals, "The box is full. Try again later.", status=503)

    stamp = time.strftime("%Y%m%d-%H%M")
    item_id = f"{stamp}-{secrets.token_hex(3)}"
    tmp = PENDING / f".{item_id}.tmp"
    (tmp / "files").mkdir(parents=True)
    stored = []
    try:
        for f in files:
            kind = sniff(f.stream, tier == "private")
            if not kind:
                raise ValueError("Unsupported file type: " + clean(f.filename, 60))
            name = f"{secrets.token_hex(4)}.{kind}"
            f.save(tmp / "files" / name)
            size = (tmp / "files" / name).stat().st_size
            if size > MAX_FILE_MB * 1024 * 1024:
                raise ValueError(f"A file is larger than {MAX_FILE_MB} MB.")
            digest = hashlib.sha256((tmp / "files" / name).read_bytes()).hexdigest()
            shown = re.sub(r"[^\w.\- ]", "_", Path(f.filename).name)[:80]
            stored.append({"name": shown, "stored": name, "type": kind, "size": size, "sha256": digest})
        item = {"id": item_id, "created": time.strftime("%Y-%m-%dT%H:%M"), "tier": tier, "label": label,
                "category": category, "title": title, "body": body, "source": clean(request.form.get("source"), 300),
                "person": clean(request.form.get("person"), 120), "contact": clean(request.form.get("contact"), 120),
                "files": stored, "ip": ip_key}
        (tmp / "item.json").write_text(json.dumps(item, ensure_ascii=False))
        tmp.rename(PENDING / item_id)
    except ValueError as e:
        shutil.rmtree(tmp, ignore_errors=True)
        return page(heading, action, tier, vals, str(e), status=400)
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        return page(heading, action, tier, vals, "Something went wrong. Nothing was saved.", status=500)
    return page(heading, action, tier, receipt=item_id)


@app.get("/")
def public_form():
    if not (SITE_KEY and TURNSTILE_SECRET):
        return page("Send something to the vault", "/submit", "public", error="The public form is not open.", receipt=None, status=503)
    return page("Send something to the vault", "/submit", "public")


@app.post("/submit")
def public_submit():
    if not (SITE_KEY and TURNSTILE_SECRET):
        return page("Send something to the vault", "/submit", "public", error="The public form is not open.", status=503)
    return handle("public", "public", "/submit")


@app.get("/s/<token>")
def private_form(token):
    if label_for(token) is None:
        return "Not found", 404
    return page("Send something to the vault", f"/s/{token}", "private")


@app.post("/s/<token>")
def private_submit(token):
    label = label_for(token)
    if label is None:
        return "Not found", 404
    return handle("private", label, f"/s/{token}")


@app.get("/healthz")
def healthz():
    return "ok"
