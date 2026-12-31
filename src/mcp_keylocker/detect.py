"""Decide which strings in a server entry are keys.

Two signals: the name next to the value (GITHUB_TOKEN, X-Api-Key, --password)
and the shape of the value (ghp_..., sk-..., a JWT, a URL with a password).
"""

from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass
from typing import List, Optional, Set, Tuple

SHAPES = re.compile(
    r"github_pat_[A-Za-z0-9_]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|glpat-[A-Za-z0-9_-]{16,}"
    r"|sk-[A-Za-z0-9_-]{20,}|[sr]k_(?:live|test)_[A-Za-z0-9]{16,}"
    r"|xox[abeprs]-[A-Za-z0-9-]{10,}|xapp-[A-Za-z0-9-]{10,}"
    r"|(?:AKIA|ASIA)[A-Z0-9]{16}|AIza[A-Za-z0-9_-]{30,}"
    r"|ntn_[A-Za-z0-9]{20,}|secret_[A-Za-z0-9]{30,}|lin_api_[A-Za-z0-9]{20,}"
    r"|hf_[A-Za-z0-9]{20,}|npm_[A-Za-z0-9]{30,}|pypi-[A-Za-z0-9_-]{40,}|tvly-[A-Za-z0-9_-]{16,}"
    r"|figd_[A-Za-z0-9_-]{20,}|sbp_[a-f0-9]{30,}|dop_v1_[a-f0-9]{40,}|ATATT[A-Za-z0-9_=-]{20,}"
    r"|gsk_[A-Za-z0-9]{20,}|xai-[A-Za-z0-9]{20,}|pplx-[A-Za-z0-9]{20,}"
    r"|SG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}|glsa_[A-Za-z0-9_]{20,}"
    r"|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)
URL_PASSWORD = re.compile(r"[a-z][a-z0-9+.-]*://[^/\s:@]*:([^/\s@]+)@", re.I)

_SECRET_WORDS = {
    "key", "apikey", "token", "secret", "password", "passwd", "pwd", "pass", "passphrase", "pat",
    "credential", "credentials", "auth", "authorization", "cookie", "bearer", "jwt", "dsn",
}
# The last word says what the value is: TOKEN_FILE is a path, KEY_ID a public id.
_HARMLESS_LAST = {
    "file", "path", "dir", "url", "uri", "id", "name", "host", "port", "type", "mode", "endpoint", "region",
    "user", "username", "email", "limit", "ttl", "timeout", "enabled", "method", "scheme", "scope", "scopes",
    "provider", "version", "length", "size", "count", "prefix", "header", "issuer", "audience", "algorithm", "env",
}
_WEAK_WORDS = {"auth", "key", "pass", "bearer"}
_PLACEHOLDER = re.compile(
    r"^<.*>$|^\[.*\]$|your[-_ ]|^x{3,}$|^\*+$|^\.{3}$|change[-_ ]?me|replace[-_ ]|placeholder|[-_ ]here$|^(none|null|undefined|todo)$",
    re.I,
)
_REFERENCE = re.compile(r"\$\{[^}]+\}|\$\([^)]+\)|^\$[A-Za-z_]\w*$|^%\w+%$|\{\{[^}]+\}\}|^(op|keychain|keyring|vault|pass|secret|credential)://|^keyring:|^keychain:")


ALSO: Set[str] = set()  # names the user says hold a key, whatever they look like


def _named(name: str, value: str) -> bool:
    return name in ALSO and bool(value.strip()) and not is_reference(value)


def words(name: str) -> List[str]:
    name = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name)
    return [w for w in re.split(r"[^A-Za-z0-9]+", name.lower()) if w]


def is_reference(value: str) -> bool:
    return bool(_REFERENCE.search(value))


def _name_says_secret(name: str) -> Tuple[bool, bool]:
    """(looks like a key by name, only weakly)"""
    ws = words(name)
    hits = [w for w in ws if w in _SECRET_WORDS]
    if not hits or ws[-1] in _HARMLESS_LAST:
        return False, False
    strong = any(w not in _WEAK_WORDS for w in hits) or bool(re.search(r"(api|access|private|secret|auth|signing|encryption|service)_?key", "_".join(ws)))
    return True, not strong


def looks_secret(name: str, value: str) -> bool:
    v = value.strip()
    if not v or is_reference(v) or _PLACEHOLDER.search(v):
        return False
    if SHAPES.search(v) or URL_PASSWORD.search(v):
        return True
    yes, weak = _name_says_secret(name)
    if not yes or len(v) < 6 or v.lower() in ("bearer", "basic", "oauth", "disabled", "enabled", "required", "optional"):
        return False
    if re.match(r"^(~|\.{1,2})?[/\\]|^[A-Za-z]:[\\/]", v) and not re.search(r"[+=]", v):
        return False  # a path to a key file
    if re.match(r"^https?://", v):
        return False  # a plain link; one with a password was caught above
    if weak:
        return len(v) >= 12 and bool(re.search(r"\d", v)) and " " not in v
    return True


@dataclass
class Hit:
    """One key: where it is, the text around it, and the secret itself."""

    label: str  # becomes the last part of its name in the keychain
    before: str
    secret: str
    after: str

    def template(self, reference: str) -> str:
        return self.before + reference + self.after


_SCHEME = re.compile(r"^((?:Bearer|Token|Basic|ApiKey|Api-Key|Key)\s+)(\S.*)$", re.I)


def in_env(name: str, value: str) -> Optional[Hit]:
    if not (_named(name, value) or looks_secret(name, value)):
        return None
    m = _SCHEME.match(value)
    if m and "\n" not in value:
        return Hit(name, m.group(1), m.group(2), "")
    return Hit(name, "", value, "")


def in_header(name: str, value: str) -> Optional[Hit]:
    m = _SCHEME.match(value)
    before, secret = (m.group(1), m.group(2)) if m else ("", value)
    if is_reference(secret) or _PLACEHOLDER.search(secret):
        return None
    if name.lower() in ("authorization", "proxy-authorization", "cookie") and len(secret) >= 6:
        return Hit(name, before, secret, "")
    return Hit(name, before, secret, "") if _named(name, secret) or looks_secret(name, secret) else None


def in_url(url: str) -> Optional[Hit]:
    """The first key in a URL: a password, a query value, or a token in the path."""
    m = URL_PASSWORD.search(url)
    if m and not is_reference(m.group(1)) and not _PLACEHOLDER.search(m.group(1)):
        return Hit("url-password", url[: m.start(1)], m.group(1), url[m.end(1):])
    for m in re.finditer(r"[?&]([^=&#]+)=([^&#]+)", url):
        name, value = urllib.parse.unquote(m.group(1)), m.group(2)
        if looks_secret(name, urllib.parse.unquote(value)):
            return Hit(name, url[: m.start(2)], value, url[m.end(2):])
    parts = re.match(r"^[a-z][a-z0-9+.-]*://[^/?#]+(/[^?#]*)", url, re.I)
    if parts:
        for m in re.finditer(r"[^/]+", parts.group(1)):
            seg = m.group(0)
            random = len(seg) >= 32 and re.search(r"\d", seg) and re.search(r"[A-Za-z]", seg) and re.match(r"^[\w~=.+-]+$", seg)
            if random or SHAPES.fullmatch(seg):
                s, e = parts.start(1) + m.start(), parts.start(1) + m.end()
                return Hit("url-token", url[:s], seg, url[e:])
    return None


_ENV_FLAGS = {"-e", "--env"}
_HEADER_FLAGS = {"--header", "-H", "--headers"}


def in_arg(args: List[str], i: int) -> Optional[Hit]:
    """The key in args[i], if there is one."""
    a, prev = args[i], (args[i - 1] if i else "")
    if prev in _HEADER_FLAGS or (a.startswith(("--header=", "-H="))):
        lead = "" if prev in _HEADER_FLAGS else a[: a.index("=") + 1]
        m = re.match(r"^([\w-]+)(:\s*)(.+)$", a[len(lead):], re.S)
        hit = in_header(m.group(1), m.group(3)) if m else None
        if hit:
            hit.before = lead + m.group(1) + m.group(2) + hit.before
        return hit
    m = re.match(r"^(--?[A-Za-z][\w.-]*=)?([A-Za-z_]\w*)=(.+)$", a, re.S)
    if m and (prev in _ENV_FLAGS or (m.group(1) or "") in ("-e=", "--env=")):
        hit = in_env(m.group(2), m.group(3))
        if hit:
            hit.before = a[: m.start(3)] + hit.before
        return hit
    if re.match(r"^[a-z][a-z0-9+.-]*://", a, re.I):
        return in_url(a)
    m = re.match(r"^(--?([A-Za-z][\w.-]*)=)(.+)$", a, re.S)
    if m:
        value = m.group(3)
        if re.match(r"^[a-z][a-z0-9+.-]*://", value, re.I):
            hit = in_url(value)
        else:
            hit = in_env(m.group(2), value)
        if hit:
            hit.before = m.group(1) + hit.before
        return hit
    if a.startswith("-"):
        return None
    flag = re.match(r"^--?([A-Za-z][\w.-]*)$", prev)
    if flag:
        return in_env(flag.group(1), a)
    m = SHAPES.search(a)
    if m:
        if m.group(0) == a or "BEGIN" not in m.group(0):
            return Hit("arg", a[: m.start()], m.group(0), a[m.end():])
    return None
