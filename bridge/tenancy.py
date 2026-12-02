"""Tenant registry. Every per-user path and topic name comes from here.

Reads users.yml (members only; owners are handled by the owner console). Without that
file it falls back to one legacy member, so services keep working exactly as before."""
import os
import re
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

NAME_RE = re.compile(r"^[a-z0-9]{2,16}$")
USERS_FILE = Path(os.environ.get("USERS_FILE", "/config/users.yml"))
VAULTS_ROOT = Path(os.environ.get("VAULTS_ROOT", "/vaults"))
LEGACY_VAULT = Path(os.environ.get("VAULT_PATH", "/vault"))
ALL_FEATURES = ["notes", "tasks", "calendar", "msg", "google", "icloud", "mail", "drop"]


class Member:
    def __init__(self, name, vault, prefix, features, quotas, emails, tz=None, logins=(), display=None):
        self.name = name
        self.display = (display or name).strip()[:24] or name
        self.logins = [str(x).lower() for x in logins]
        self.tzname = tz or os.environ.get("TZ", "America/Toronto")
        self.tz = ZoneInfo(self.tzname)
        self.vault = Path(vault)
        self.prefix = prefix
        self.features = list(features)
        self.quotas = dict(quotas)
        self.emails = list(emails)

    def topic(self, kind):
        return f"{self.prefix}-{kind}"

    def has(self, feature):
        return feature in self.features

    def path(self, rel=""):
        """A path inside this member's vault. Raises PermissionError if it would leave it."""
        root = self.vault.resolve()
        p = (root / rel).resolve()
        if p != root and root not in p.parents:
            raise PermissionError(f"{rel!r} leaves the vault of {self.name}")
        return p

    def md_files(self, rel, pattern="*.md"):
        """Markdown files directly inside a folder of this vault, sorted. A file that is a
        link pointing outside the vault is skipped, never followed."""
        base = self.path(rel)
        if not base.is_dir():
            return []
        root, out = self.vault.resolve(), []
        for p in sorted(base.glob(pattern)):
            try:
                out.append(self.path(p.relative_to(root).as_posix()))
            except (PermissionError, ValueError):
                continue
        return out


def _parse(data):
    root = VAULTS_ROOT.resolve()
    members, prefixes, vaults, emails, logins_seen = {}, set(), set(), set(), set()
    for name, d in (data.get("members") or {}).items():
        name = str(name)
        if not NAME_RE.match(name):
            raise ValueError(f"bad member name {name!r}: use 2-16 lowercase letters or digits")
        d = d or {}
        if "vault" not in d:
            raise ValueError(f"{name}: vault is required")
        vault = Path(d["vault"]).resolve()
        if root not in vault.parents:
            raise ValueError(f"{name}: vault must be inside {root}")
        if vault in vaults:
            raise ValueError(f"{name}: vault is used by another member")
        prefix = d.get("ntfy_prefix", f"u-{name}")
        if prefix not in ("vault", f"u-{name}"):
            raise ValueError(f"{name}: ntfy_prefix must be 'u-{name}' (or 'vault' for the owner's own account)")
        if prefix in prefixes:
            raise ValueError(f"{name}: ntfy_prefix {prefix!r} is already used")
        tz = d.get("tz")
        if tz is not None:
            try:
                ZoneInfo(str(tz))
            except Exception:
                raise ValueError(f"{name}: unknown time zone {tz!r}")
        mails = [str(e).lower() for e in d.get("emails", [])]
        for e in mails:
            if e in emails:
                raise ValueError(f"{name}: email {e!r} belongs to another member")
        logins = [str(x).strip().lower() for x in d.get("logins", []) if str(x).strip()]
        for lg in logins:
            if lg in logins_seen:
                raise ValueError(f"{name}: login {lg!r} belongs to another member")
            logins_seen.add(lg)
        prefixes.add(prefix)
        vaults.add(vault)
        emails.update(mails)
        members[name] = Member(name, vault, prefix, d.get("features", []), d.get("quotas") or {}, mails,
                                tz=str(tz) if tz is not None else None, logins=logins,
                                display=str(d.get("display") or "")[:24] or None)
    if not members:
        raise ValueError("users.yml has no members")
    return members


class Registry:
    def __init__(self, path=None):
        self.path = Path(path) if path else USERS_FILE
        self.version = 0
        self._mtime = None
        self._members = {}
        self.refresh()

    def refresh(self):
        """Reload users.yml if it changed. Returns a number that changes when it does."""
        if not self.path.exists():
            if self.version == 0:
                legacy = Member("default", LEGACY_VAULT, "vault", ALL_FEATURES, {}, [])
                self._members = {"default": legacy}
                self.version = 1
            return self.version
        mtime = self.path.stat().st_mtime_ns
        if mtime == self._mtime:
            return self.version
        self._mtime = mtime
        try:
            self._members = _parse(yaml.safe_load(self.path.read_text()) or {})
            self.version += 1
        except Exception as e:
            print("users.yml rejected, keeping the last good copy:", repr(e), flush=True)
            if self.version == 0:
                raise
        return self.version

    def members(self):
        return list(self._members.values())

    def get(self, name):
        return self._members.get(name)

    def by_login(self, login):
        """The member who owns this Tailscale login, or None. Never guesses."""
        login = (login or "").strip().lower()
        if not login:
            return None
        for m in self._members.values():
            if login in m.logins:
                return m
        return None

    def default(self):
        """The owner's own member (prefix 'vault'), for code that does not know about users yet."""
        for m in self._members.values():
            if m.prefix == "vault":
                return m
        return next(iter(self._members.values()))
