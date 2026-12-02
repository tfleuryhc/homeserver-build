"""Verify the signed login token that Cloudflare Access adds to every request it lets through.

Cloudflare sends it in the Cf-Access-Jwt-Assertion header. We accept it only if the signature
matches one of Cloudflare's published keys for our team, the audience is our one Access app, the
issuer is our team, and it has not expired. Anything else yields "" (no identity)."""
import json
import threading
import time
import urllib.request

import jwt


def _fetch(team):
    url = f"https://{team}.cloudflareaccess.com/cdn-cgi/access/certs"
    with urllib.request.urlopen(url, timeout=5) as r:
        return json.loads(r.read(200_000))


class Verifier:
    def __init__(self, team, aud, fetch=None, ttl=3600, cooldown=60):
        if not team or not aud:
            raise ValueError("CF_TEAM and CF_AUD are required")
        self.team, self.aud = team, aud
        self.issuer = f"https://{team}.cloudflareaccess.com"
        self._fetch = fetch or (lambda: _fetch(team))
        self.ttl, self.cooldown = ttl, cooldown
        self._keys, self._at, self._tried = {}, 0.0, 0.0
        self._lock = threading.Lock()

    def _key(self, kid):
        with self._lock:
            now = time.time()
            stale = now - self._at > self.ttl
            if (kid not in self._keys or stale) and now - self._tried > self.cooldown:
                self._tried = now
                try:
                    doc = self._fetch()
                    self._keys = {k["kid"]: k for k in doc.get("keys", []) if k.get("kid")}
                    self._at = now
                except Exception as e:  # network trouble: keep what we have
                    print("cloudflare key fetch failed:", repr(e), flush=True)
            return self._keys.get(kid)

    def verify(self, token):
        if not token or len(token) > 8192:
            return ""
        try:
            head = jwt.get_unverified_header(token)
            if head.get("alg") != "RS256" or not head.get("kid"):
                return ""
            jwk = self._key(head["kid"])
            if jwk is None:
                return ""
            claims = jwt.decode(token, jwt.PyJWK(jwk).key, algorithms=["RS256"], audience=self.aud,
                                issuer=self.issuer, leeway=30,
                                options={"require": ["exp", "iat", "aud", "iss"]})
        except Exception:
            return ""
        email = claims.get("email")
        return email.strip().lower() if isinstance(email, str) else ""
