"""Read-time redaction for the role read-only Magickit tools (ADR-2026-12-06-26).

Every result the ``mindwire-readonly`` server returns to a role session passes through
:func:`redact_result` first. The point is that a real infrastructure value — a hostname, an
address, an endpoint, a host-identifying filesystem path, a token — never enters the role's
context through these tools, so it cannot be quoted back into the chatroom (which is replicated
off the host and read by an external model). It is applied at READ time; the post-time chokepoint
of ``T-agent-context-redaction-and-post-chokepoint`` (E1/E2/E3) is a separate, still-open piece.

The result is walked as parsed JSON. Every string leaf (and every dict key) is rewritten by the
pattern rules below; numbers, booleans and ``null`` are left as they are. A string leaf under a
key that names a host / address / path / secret (:func:`_key_category`) is replaced whole,
whatever it looks like — that is what catches a single-label hostname in a structured field, which
no text pattern can tell from an ordinary word.

Placeholders are ``<HOST_n>`` / ``<IP_n>`` / ``<ENDPOINT_n>`` / ``<PATH_n>`` / ``<EMAIL_n>`` /
``<REDACTED>``. Within one call the same raw value always gets the same placeholder, so a reader
can still see that two fields name the same host; across calls the numbering restarts, so nothing
is learnt by comparing calls.

Chatroom message bodies, tags, ids, authors and timestamps stay readable — reading specs is what
these tools are for — but the same patterns are applied to them.

**Fail closed.** A value that is not a JSON tree (``dict`` / ``list`` / ``str`` / ``int`` /
``float`` / ``bool`` / ``None``), or anything raising inside the walk, makes :func:`redact_result`
raise :class:`RedactionError`; the caller then returns a fixed error string, never the payload.

**Output discipline (C-42 / C-8').** Nothing in this module logs or raises with a raw value; the
error says which category of fault occurred and nothing else.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "REDACTED",
    "RedactionError",
    "Redactor",
    "redact_result",
]

REDACTED = "<REDACTED>"
"""A secret is replaced by this fixed string: unlike a host, there is nothing to correlate."""


class RedactionError(Exception):
    """The result could not be redacted, so it must not be returned (fail closed)."""


# --- secrets ------------------------------------------------------------------------------------

# Whole PEM blocks, including an unterminated one (cut at the end of the string).
_PEM = re.compile(
    r"-----BEGIN [A-Z0-9 ]*(?:PRIVATE KEY|CERTIFICATE|PGP PRIVATE KEY BLOCK)-----"
    r"(?:.*?-----END [A-Z0-9 ]*-----|.*\Z)",
    re.DOTALL,
)

# Well-known token shapes. Deliberately NOT a generic entropy rule: commit SHAs and ULIDs are what
# the chatroom is full of, and they must stay readable.
_TOKEN_SHAPES = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"gh[pousr]_[A-Za-z0-9]{20,}"  # GitHub classic tokens
    r"|github_pat_[A-Za-z0-9_]{20,}"  # GitHub fine-grained tokens
    r"|sk-[A-Za-z0-9_-]{20,}"  # Anthropic / OpenAI style API keys
    r"|AKIA[0-9A-Z]{16}"  # AWS access key id
    r"|xox[abprs]-[A-Za-z0-9-]{10,}"  # Slack tokens
    r"|AIza[0-9A-Za-z_-]{30,}"  # Google API keys
    r"|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"  # JWT
    r")"
)

# ``Authorization: Bearer x`` / ``Bearer x``.
_BEARER = re.compile(r"(?i)\b(Bearer|Basic|token)\s+([A-Za-z0-9._~+/=-]{12,})")

# ``password=x`` / ``api_key: x`` / ``"secret": "x"`` in free text: keep the name, drop the value.
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b([A-Za-z0-9_-]*(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|"
    r"private[_-]?key|credential)s?)"
    r"(\s*[\"']?\s*[:=]\s*[\"']?)"
    r"([^\s\"'<>,;]{4,})"
)

# --- endpoints, addresses, paths, hosts ---------------------------------------------------------

# Any ``scheme://...`` — the whole thing, so a host cannot survive inside a path or query.
# ``chatroom://<project>/<thread>`` is mindwire's own thread locator (no host in it) and is kept.
_URL = re.compile(r"(?i)\b(?!chatroom://)[a-z][a-z0-9+.-]{1,15}://[^\s\"'<>`)\]}]+")

_EMAIL = re.compile(r"(?i)(?<![\w.+-])[\w.+-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+\b")

# Absolute filesystem paths that identify a host or a user: Windows drive paths, UNC paths, and
# POSIX paths under the usual host roots. Repo-relative paths (``src/x.py``) and API routes
# (``/v1/projects/...``) are not touched.
_WINDOWS_PATH = re.compile(r"(?i)(?<![\w/\\])[a-z]:[\\/][^\s\"'<>|*?`]*")
_UNC_PATH = re.compile(r"(?<![\w\\])\\\\[^\s\\\"'<>|]+\\[^\s\"'<>|`]*")
_POSIX_HOST_PATH = re.compile(
    r"(?<![\w./~-])(?:~/[^\s\"'<>|`]*|/(?:home|Users|root|srv|opt|var|etc|mnt|media|data|tmp|"
    r"private|usr/local)(?:/[^\s\"'<>|`]*)?(?=$|[\s\"'<>|`,;)\]}]))"
)

_IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?:/\d{1,2})?(?!\w|\.\d)")
# Candidates only; each is confirmed with :mod:`ipaddress`, so ``12:34:56`` or ``std::x`` stay.
_IPV6 = re.compile(
    r"(?<![\w:.])(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?:%[\w.]+)?(?:/\d{1,3})?(?![\w:])"
)

# Hostnames: dotted names ending in a TLD from this fixed list, plus bare ``localhost``. A generic
# ``a.b`` rule would eat file and module names (``handoff.py``, ``conductor.core``); a single-label
# host is caught by the key rules, not here.
_TLDS = (
    "com|net|org|io|dev|cloud|ai|jp|us|uk|de|eu|"
    "local|localdomain|lan|internal|intranet|corp|arpa|invalid|example"
)
_HOSTNAME = re.compile(
    r"(?i)(?<![\w.@-])(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:" + _TLDS + r")\b"
    r"(?::\d{2,5})?(?![\w-])(?!\.\w)"
    r"|(?<![\w.-])localhost(?::\d{2,5})?\b"
)

# --- keys -----------------------------------------------------------------------------------------

_SECRET_KEY = re.compile(
    r"(?i)^(?:.*[_-])?(?:token|secret|password|passwd|api[_-]?key|access[_-]?key|"
    r"private[_-]?key|credentials?|authorization|cookie)s?$"
)
_ENDPOINT_KEY = re.compile(r"(?i)^(?:.*[_-])?(?:url|uri|endpoint|webhook)s?$")
_HOST_KEY = re.compile(r"(?i)^(?:.*[_-])?(?:host|hostname|fqdn|server)s?$")
_IP_KEY = re.compile(r"(?i)^(?:.*[_-])?(?:ip|ips|ip_address|address|addr)$")
_PATH_KEY = re.compile(r"(?i)^(?:.*[_-])?(?:path|paths|dir|directory|cwd|root|file|filename)$")

# Keys whose value is a chatroom locator, never an endpoint (``chatroom_uri`` on a thread).
_LOCATOR_KEYS = frozenset({"chatroom_uri"})


def _key_category(key: str) -> str | None:
    """The placeholder category for every string under ``key``, or ``None`` for pattern rules."""
    if key in _LOCATOR_KEYS:
        return None
    if _SECRET_KEY.match(key):
        return "SECRET"
    if _ENDPOINT_KEY.match(key):
        return "ENDPOINT"
    if _HOST_KEY.match(key):
        return "HOST"
    if _IP_KEY.match(key):
        return "IP"
    if _PATH_KEY.match(key):
        return "PATH"
    return None


@dataclass
class Redactor:
    """One call's redaction state: raw value → placeholder, numbered per category."""

    _seen: dict[tuple[str, str], str] = field(default_factory=dict)
    _counts: dict[str, int] = field(default_factory=dict)

    def placeholder(self, category: str, raw: str) -> str:
        if category == "SECRET":
            return REDACTED
        key = (category, raw)
        found = self._seen.get(key)
        if found is not None:
            return found
        n = self._counts.get(category, 0) + 1
        self._counts[category] = n
        value = f"<{category}_{n}>"
        self._seen[key] = value
        return value

    def _sub(self, pattern: re.Pattern[str], category: str, text: str) -> str:
        return pattern.sub(lambda m: self.placeholder(category, m.group(0)), text)

    def text(self, value: str) -> str:
        """Apply every pattern rule to one string."""
        out = _PEM.sub(REDACTED, value)
        out = _TOKEN_SHAPES.sub(REDACTED, out)
        out = _BEARER.sub(lambda m: f"{m.group(1)} {REDACTED}", out)
        out = _URL.sub(lambda m: self._url(m.group(0)), out)
        out = _SECRET_ASSIGNMENT.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", out)
        out = self._sub(_EMAIL, "EMAIL", out)
        out = self._sub(_WINDOWS_PATH, "PATH", out)
        out = self._sub(_UNC_PATH, "PATH", out)
        out = self._sub(_POSIX_HOST_PATH, "PATH", out)
        out = _IPV6.sub(self._ipv6, out)
        out = _IPV4.sub(self._ipv4, out)
        return self._sub(_HOSTNAME, "HOST", out)

    def _url(self, raw: str) -> str:
        # Trailing sentence punctuation is not part of the URL.
        stripped = raw.rstrip(".,;:!?")
        return self.placeholder("ENDPOINT", stripped) + raw[len(stripped) :]

    def _ipv4(self, match: re.Match[str]) -> str:
        raw = match.group(0)
        try:
            ipaddress.ip_network(raw, strict=False)
        except ValueError:
            return raw  # e.g. a four-part version number with an octet over 255
        return self.placeholder("IP", raw)

    def _ipv6(self, match: re.Match[str]) -> str:
        raw = match.group(0)
        if not any(c in "0123456789abcdefABCDEF" for c in raw):
            return raw  # a bare ``::`` (C++ / Rust scope operator), not an address
        address = raw.split("%", 1)[0].split("/", 1)[0]
        try:
            ipaddress.IPv6Address(address)
        except ValueError:
            return raw
        return self.placeholder("IP", raw)

    def walk(self, value: Any, *, under: str | None = None) -> Any:
        """Return a redacted copy of a JSON tree; raise :class:`RedactionError` on anything else."""
        if isinstance(value, str):
            category = None if under is None else _key_category(under)
            if category is not None and value:
                return self.placeholder(category, value)
            return self.text(value)
        if value is None or isinstance(value, bool | int | float):
            return value
        if isinstance(value, list):
            return [self.walk(item, under=under) for item in value]
        if isinstance(value, dict):
            out: dict[str, Any] = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    raise RedactionError("result has a non-string key")
                new_key = self.text(key)
                if new_key in out:
                    raise RedactionError("two keys collapsed to one placeholder")
                out[new_key] = self.walk(item, under=key)
            return out
        raise RedactionError(f"result holds a {type(value).__name__}, not JSON")


def redact_result(value: Any, *, redactor_factory: Callable[[], Redactor] = Redactor) -> Any:
    """Redact one tool result. Raises :class:`RedactionError` (only) if it cannot be done safely."""
    try:
        return redactor_factory().walk(value)
    except RedactionError:
        raise
    except Exception as exc:  # anything else in the walk is still a refusal, never a pass-through
        raise RedactionError(f"redaction failed: {type(exc).__name__}") from exc
