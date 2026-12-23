"""Read-time redaction for the role read-only Magickit tools (ADR-2026-12-06-26).

Every result the ``mindwire-readonly`` server returns to a role session passes through
:func:`redact_result` first. The point is that a real infrastructure value — a hostname, an
address, an endpoint, a host-identifying filesystem path, a token — never enters the role's
context through these tools, so it cannot be quoted back into the chatroom (which is replicated
off the host and read by an external model). It is applied at READ time; the post-time chokepoint
of ``T-agent-context-redaction-and-post-chokepoint`` (E1/E2/E3) is a separate, still-open piece.

The result is walked as parsed JSON. Every string leaf and every dict key is rewritten by the
pattern rules below, JSON embedded in a key included
(``tests/test_readonly_redact.py::test_embedded_json_in_dict_key_is_walked``); numbers,
booleans and ``null`` are left as they are. A string leaf under a key that names a host /
address / path / secret (:func:`_key_category`) is replaced whole, whatever it looks like — that
is what catches a single-label hostname in a structured field, which no text pattern can tell
from an ordinary word.

Placeholders are ``<HOST_n>`` / ``<IP_n>`` / ``<ENDPOINT_n>`` / ``<PATH_n>`` / ``<EMAIL_n>`` /
``<REDACTED>``. Within one call the same raw value always gets the same placeholder, so a reader
can still see that two fields name the same host; across calls the numbering restarts, so nothing
is learnt by comparing calls.

JSON inside a string (an MCP ``text`` envelope, a message body quoting a config) is parsed and
walked with the same key rules, recursively, within :data:`MAX_DEPTH` / :data:`MAX_EMBED_LEVELS` /
:data:`MAX_JSON_CANDIDATES`; past any bound the call fails closed. Hostnames in free text are
dotted names whose last label is in the bundled TLD snapshot (``data/tlds.txt``), except a plain
``name.ext`` whose extension is in :data:`FILE_EXTENSIONS`. A ``name.ext`` with a port
(``name.ext:NN``) is kept only as the last element of a path (``src/x.py:12``, a line reference);
on its own it is a host and port and is hidden
(``tests/test_readonly_redact.py::test_filename_exemption_refused_with_port``). A dotless
single-label hostname in free text is NOT detectable and remains a residual risk (only the key
rules catch it).

Chatroom message bodies, tags, ids, authors and timestamps stay readable — reading specs is what
these tools are for — but the same patterns are applied to them.

**Boundaries are ASCII; values are Unicode.** Where a pattern asks "is the neighbouring character
a word character" (``\b`` and the look-arounds), it asks with a scoped ``(?a:...)``, so Japanese
text written right against a value does not hide it, and ``(?i)`` cannot make U+212A KELVIN SIGN,
U+017F, U+0131 or U+0130 count as a word character there
(``tests/test_readonly_redact.py::test_japanese_adjacent_values_are_redacted``,
``tests/test_readonly_redact.py::test_ignorecase_extra_letters_do_not_block_boundary``). The
classes that read the value itself (an e-mail local part and its left look-behind, the digits of
an address, an IPv6 zone) stay Unicode, so a non-ASCII local part is still hidden
(``tests/test_readonly_redact.py::test_unicode_local_part_email_is_redacted``). A blanket
``re.ASCII`` would have narrowed those and is deliberately not used.

**Fail closed.** A value that is not a JSON tree (``dict`` / ``list`` / ``str`` / ``int`` /
``float`` / ``bool`` / ``None``), or anything raising inside the walk, makes :func:`redact_result`
raise :class:`RedactionError`; the caller then returns a fixed error string, never the payload.

**Output discipline (C-42 / C-8').** Nothing in this module logs or raises with a raw value; the
error says which category of fault occurred and nothing else.
"""

from __future__ import annotations

import ipaddress
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from importlib import resources
from typing import Any

__all__ = [
    "FILE_EXTENSIONS",
    "MAX_DEPTH",
    "MAX_EMBED_LEVELS",
    "MAX_JSON_CANDIDATES",
    "REDACTED",
    "TLDS",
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
_BEARER = re.compile(r"(?i)(?<!(?a:\w))(Bearer|Basic|token)\s+([A-Za-z0-9._~+/=-]{12,})")

# ``password=x`` / ``api_key: x`` / ``"secret": "x"`` in free text: keep the name, drop the value.
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)(?<!(?a:\w))([A-Za-z0-9_-]*(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|"
    r"private[_-]?key|credential)s?)"
    r"(\s*[\"']?\s*[:=]\s*[\"']?)"
    r"([^\s\"'<>,;]{4,})"
)

# --- endpoints, addresses, paths, hosts ---------------------------------------------------------

# Any ``scheme://...`` — the whole thing, so a host cannot survive inside a path or query.
# ``chatroom://<project>/<thread>`` is mindwire's own thread locator (no host in it) and is kept.
_URL = re.compile(r"(?i)(?<!(?a:\w))(?!chatroom://)[a-z][a-z0-9+.-]{1,15}://[^\s\"'<>`)\]}]+")

_EMAIL = re.compile(r"(?i)(?<![\w.+-])[\w.+-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+(?!(?a:\w))")

# Absolute filesystem paths that identify a host or a user: Windows drive paths, UNC paths, and
# POSIX paths under the usual host roots. Repo-relative paths (``src/x.py``) and API routes
# (``/v1/projects/...``) are not touched.
_WINDOWS_PATH = re.compile(r"(?i)(?<!(?a:[\w/\\]))[a-z]:[\\/][^\s\"'<>|*?`]*")
_UNC_PATH = re.compile(r"(?<!(?a:[\w\\]))\\\\[^\s\\\"'<>|]+\\[^\s\"'<>|`]*")
_POSIX_HOST_PATH = re.compile(
    r"(?<!(?a:[\w./~-]))(?:~/[^\s\"'<>|`]*|/(?:home|Users|root|srv|opt|var|etc|mnt|media|data|tmp|"
    r"private|usr/local)(?:/[^\s\"'<>|`]*)?(?=$|[\s\"'<>|`,;)\]}]))"
)

_IPV4 = re.compile(r"(?<!(?a:[\w.]))(?:\d{1,3}\.){3}\d{1,3}(?:/\d{1,2})?(?!(?a:\w)|\.\d)")
# Candidates only; each is confirmed with :mod:`ipaddress`, so ``12:34:56`` or ``std::x`` stay.
_IPV6 = re.compile(
    r"(?<!(?a:[\w:.]))(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?:%[\w.]+)?(?:/\d{1,3})?"
    r"(?!(?a:[\w:]))"
)


# Hostnames: any dotted name whose last label is a top-level domain from the bundled snapshot
# (``data/tlds.txt``; source and date in its header and in ADR-2026-12-06-26 §D-4), plus bare
# ``localhost``. Read from the installed package at import; never fetched at runtime.
def _load_tlds() -> frozenset[str]:
    text = (resources.files(__package__) / "data" / "tlds.txt").read_text(encoding="utf-8")
    tlds = frozenset(
        line.strip().lower() for line in text.splitlines() if line.strip() and line[0] != "#"
    )
    if not tlds:
        raise RuntimeError("readonly_redact: the bundled TLD snapshot is empty")
    return tlds


# Names that are not delegated in the root zone, so no TLD list carries them, but that name real
# hosts on private networks: special-use names (RFC 2606 / RFC 6761 / RFC 6762 / RFC 9476), ICANN's
# private-use ``.internal``, and suffixes in common private use. Added, never subtracted: toward
# hiding.
SPECIAL_USE_TLDS: frozenset[str] = frozenset(
    {
        "example", "invalid", "test", "localhost", "local", "onion", "alt", "internal",
        "localdomain", "lan", "home", "corp", "intranet", "private",
    }
)  # fmt: skip

TLDS: frozenset[str] = _load_tlds() | SPECIAL_USE_TLDS

# File-name carve-out (ADR-2026-12-06-26 §D-4). Many file extensions are also TLDs (``.py``,
# ``.md``, ``.sh``, ``.rs``, ``.zip``, ``.mov``, ``.pl``, ``.so``, ...). A name is kept as a FILE
# only when it is exactly ``name.ext`` — ONE dot — and ``ext`` is in this set. More dotted
# structure (``host.example.py``) is treated as a hostname: when it is ambiguous, hide it. With a
# port, ``name.ext:NN`` is kept only right after ``/`` or ``\`` (a line reference such as
# ``src/x.py:12``); a bare ``server.py:232`` is hidden as a host and port
# (``tests/test_readonly_redact.py::test_bare_filename_line_reference_is_hidden``).
# Extensions that are not TLDs never match the hostname rule at all and need no entry; they are
# listed anyway so the set reads as "file extensions", not as a TLD subset that can silently drift.
FILE_EXTENSIONS: frozenset[str] = frozenset(
    {
        "py", "pyi", "md", "rst", "txt", "sh", "bash", "ps1", "psm1", "bat", "cmd", "rs", "go",
        "ts", "tsx", "js", "jsx", "mjs", "json", "yaml", "yml", "toml", "ini", "cfg", "conf",
        "lock", "log", "csv", "xml", "html", "css", "sql", "c", "h", "cc", "cpp", "hpp", "cs",
        "java", "kt", "rb", "php", "pl", "pm", "lua", "swift", "zip", "gz", "tar", "mov", "mp4",
        "png", "jpg", "svg", "pdf", "so", "dll", "exe", "bin", "dat", "uasset", "umap", "ipynb",
    }
)  # fmt: skip

_DOTTED_NAME = re.compile(
    # The label classes are ASCII-scoped too: under a Unicode ``(?i)`` ``[a-z]`` would also take
    # U+0130 / U+0131 / U+017F / U+212A, and ``invalid\u212a`` would miss the TLD set and stay raw
    # (``tests/test_readonly_redact.py::test_ignorecase_extra_letters_after_tld_do_not_block``).
    r"(?i)(?<!(?a:[\w.@-]))(?a:(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+([a-z][a-z0-9-]{0,62}))"
    r"(?::\d{1,5})?(?!(?a:[\w-]))(?!\.(?a:\w))"
)
_PORT_AFTER = re.compile(r":\d")
_LOCALHOST = re.compile(r"(?i)(?<!(?a:[\w.-]))localhost(?::\d{2,5})?(?!(?a:\w))")

# Bounds on JSON found inside strings (an MCP text envelope, a message body holding a config).
# Exceeding any of them FAILS CLOSED with RedactionError — never a raw pass-through.
MAX_DEPTH = 64
"""Nesting depth of one walk, counting containers inside embedded JSON too."""
MAX_EMBED_LEVELS = 8
"""JSON inside a string inside JSON inside a string ... at most this many times."""
MAX_JSON_CANDIDATES = 10_000
"""``{`` / ``[`` positions tried as JSON starts in one string."""


def _refuse_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """``object_pairs_hook``: a duplicate key fails closed (PR #661 gate, round 2).

    Python's decoder keeps only the LAST value of a repeated key, so an earlier value would never
    be inspected. Embedded JSON is always re-serialised from what was inspected (see
    :meth:`Redactor.string`), so a dropped value could not reach the session anyway; refusing the
    duplicate makes the loss loud instead of silent, at every depth, keys included.
    """
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise RedactionError("embedded JSON repeats a key")
        out[key] = value
    return out


_DECODER = json.JSONDecoder(object_pairs_hook=_refuse_duplicate_keys)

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
        out = _DOTTED_NAME.sub(self._dotted, out)
        return self._sub(_LOCALHOST, "HOST", out)

    def _dotted(self, match: re.Match[str]) -> str:
        raw = match.group(0)
        last = match.group(1).lower()
        if last not in TLDS:
            return raw  # ``conductor.handoff``, ``settings.local.json``: not a TLD at the end
        name = raw.split(":", 1)[0]
        is_filename = last in FILE_EXTENSIONS and name.count(".") == 1
        # A port is any ``:`` + digit right after the name, also one the match did not take
        # (``x.zip:123456``):
        # ``tests/test_readonly_redact.py::test_overlong_port_refuses_the_exemption``.
        has_port = ":" in raw or _PORT_AFTER.match(match.string, match.end()) is not None
        # ``start > 0`` / ``start > 1`` first: at index 0, ``[-1]`` would read the END of the
        # string. ``//name.ext`` is a protocol-relative authority, with or without a port,
        # never a file name
        # (``tests/test_readonly_redact.py::test_protocol_relative_authority_is_hidden``).
        start = match.start()
        text = match.string
        after_sep = start > 0 and text[start - 1] in "/\\"
        after_double_sep = after_sep and start > 1 and text[start - 2] in "/\\"
        if is_filename and not after_double_sep and (not has_port or after_sep):
            return raw  # plain ``name.ext``, or ``dir/name.ext:NN`` (a line reference): a file
        return self.placeholder("HOST", raw)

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

    def walk(self, value: Any, *, under: str | None = None, depth: int = 0, embed: int = 0) -> Any:
        """Return a redacted copy of a JSON tree; raise :class:`RedactionError` on anything else."""
        if depth > MAX_DEPTH:
            raise RedactionError("result nests deeper than the redaction bound")
        if isinstance(value, str):
            category = None if under is None else _key_category(under)
            if category is not None and value:
                return self.placeholder(category, value)
            return self.string(value, embed=embed, depth=depth)
        if value is None or isinstance(value, bool | int | float):
            return value
        if isinstance(value, list):
            return [self.walk(item, under=under, depth=depth + 1, embed=embed) for item in value]
        if isinstance(value, dict):
            out: dict[str, Any] = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    raise RedactionError("result has a non-string key")
                # A key gets the same embedded-JSON walk as a value (magickit gate Obj-1-9),
                # carrying this walk's depth / embed counters so the bounds still hold.
                new_key = self.string(key, embed=embed, depth=depth)
                if new_key in out:
                    raise RedactionError("two keys collapsed to one placeholder")
                out[new_key] = self.walk(item, under=key, depth=depth + 1, embed=embed)
            return out
        raise RedactionError(f"result holds a {type(value).__name__}, not JSON")

    def string(self, value: str, *, embed: int = 0, depth: int = 0) -> str:
        """Redact one free-text string, checking any JSON object / array inside it structurally.

        A JSON value inside text (an MCP ``text`` envelope, a message body that quotes a config)
        is parsed and walked with the same key rules as the outer result, so ``{"host": "x"}``
        loses ``x`` even though the enclosing key is ``text`` or ``body``. The text around it gets
        the plain-text rules. The JSON is always re-serialised from the inspected value.
        """
        if "{" not in value and "[" not in value:
            return self.text(value)
        if embed >= MAX_EMBED_LEVELS:
            raise RedactionError("JSON is embedded in strings deeper than the redaction bound")
        pieces: list[str] = []
        plain_from = 0
        pos = 0
        tried = 0
        while True:
            starts = [i for i in (value.find("{", pos), value.find("[", pos)) if i >= 0]
            if not starts:
                break
            start = min(starts)
            tried += 1
            if tried > MAX_JSON_CANDIDATES:
                raise RedactionError("too many JSON candidates in one string")
            try:
                parsed, end = _DECODER.raw_decode(value, start)
            except ValueError:
                pos = start + 1
                continue
            except RecursionError as exc:
                raise RedactionError("embedded JSON nests deeper than the parser allows") from exc
            if not isinstance(parsed, dict | list):
                pos = start + 1
                continue
            redacted = self.walk(parsed, depth=depth + 1, embed=embed + 1)
            pieces.append(self.text(value[plain_from:start]))
            # ALWAYS the re-serialised inspected value, never ``value[start:end]`` (PR #661 gate,
            # round 2). Keeping the original substring is safe only if the decoder loses nothing it
            # read, and it does lose things: an earlier duplicate key's value, number spellings,
            # escape sequences, whitespace. Serialising what was walked makes the output a
            # function of inspected values only. Cost: embedded JSON loses its original layout.
            pieces.append(json.dumps(redacted, ensure_ascii=False))
            plain_from = pos = end
        pieces.append(self.text(value[plain_from:]))
        return "".join(pieces)


def redact_result(value: Any, *, redactor_factory: Callable[[], Redactor] = Redactor) -> Any:
    """Redact one tool result. Raises :class:`RedactionError` (only) if it cannot be done safely."""
    try:
        return redactor_factory().walk(value)
    except RedactionError:
        raise
    except Exception as exc:  # anything else in the walk is still a refusal, never a pass-through
        raise RedactionError(f"redaction failed: {type(exc).__name__}") from exc
