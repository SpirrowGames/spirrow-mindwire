"""D-3f eval-set manifest: a public hash-only file joined to a private file by ``sha256``.

Spec: thread T-question-etiquette-obligations-and-jev — Takahito msg-15040 (only msg-id, the
classification and sha256 in the public repo; derived negatives stay outside it), Bohr
msg-15224 design 1-3, msg-15227 (``sha256`` is the only key, ``msg_id`` is a label, duplicate
keys stop the run, a derived item's ``msg_id`` equals its source's), msg-15228 (the single §4
verbatim ``both`` item carries ``msg_id: null`` and ``derived_from: null``), msg-15295 /
msg-15399 Turn A (placeholder numbers normalised to ``<TYPE_n>``, ``span`` on the normalised
body, locate by body hash then check ``msg_id``) and msg-15575 step R; Einstein msg-15234
advisories 1-2, msg-15400 advisory 4 and the msg-15575-round advisories 1-2.

Public file (``eval/etiquette/manifest.jsonl``): each line is exactly
``{msg_id, group, sha256}``.

Private file (``<data_dir>/eval/etiquette/private.jsonl``), keyed by the public ``sha256``:

- ``conforms``: ``{sha256, project, thread, span, ask_sha256}``; the public ``sha256`` is that of
  the whole normalised body, fetched read-only at run time.
- derived: ``{sha256, derived_from, ask}``; the public ``sha256`` is that of ``ask``.

This module only hashes, joins and slices. It writes nothing; the caller stores the two
file hashes it returns in the pass record.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from spirrow_mindwire.magickit.readonly_redact import redact_result

from .etiquette_eval import GROUP_SIZES, EvalGroup, EvalItem, EvalSetError

# One placeholder type grammar for both the normaliser and the refusal check.
_PLACEHOLDER_TYPE = r"[A-Z][A-Z0-9_]*?"
_PLACEHOLDER = re.compile(rf"<({_PLACEHOLDER_TYPE})_\d+>")
_ANY_PLACEHOLDER = re.compile(rf"<{_PLACEHOLDER_TYPE}_(?:\d+|n)>")


def has_placeholder(text: str) -> bool:
    """True for a numbered (``<IP_9>``) or a normalised (``<IP_n>``) placeholder token.

    One predicate for the conforms excerpt and the derived ask. Pinned by
    ``tests/test_etiquette_manifest.py::test_derived_ask_with_placeholder_is_refused``. Text
    with ``_n>`` outside that grammar (``<sample_n>``) is not a placeholder; pinned by
    ``tests/test_etiquette_manifest.py::test_ordinary_n_suffix_is_not_a_placeholder``.
    """
    return bool(_ANY_PLACEHOLDER.search(text))


FetchThread = Callable[[str, str], Sequence[Mapping[str, Any]]]
"""``(project, thread_id) -> messages``; each message carries ``id`` and ``content``."""

_PUBLIC_KEYS = frozenset({"msg_id", "group", "sha256"})
_CONFORMS_KEYS = frozenset({"sha256", "project", "thread", "span", "ask_sha256"})
_DERIVED_KEYS = frozenset({"sha256", "derived_from", "ask"})


def normalise_placeholders(text: str) -> str:
    """Replace only the number of each placeholder token: ``<IP_9>`` -> ``<IP_n>``.

    The type is kept, so ``<IP_1>`` -> ``<HOST_1>`` still changes the hash. Pinned by
    ``tests/test_etiquette_manifest.py::test_placeholder_type_change_fails`` and
    ``::test_footer_placeholder_renumbered_still_matches``.
    """
    return _PLACEHOLDER.sub(lambda m: f"<{m.group(1)}_n>", text)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class ManifestError(EvalSetError):
    pass


_SECTION_HEADING = re.compile(r"^## (\d+)\.", re.M)
_SECTION4_BAD = re.compile("悪い例\uff1a「([^」]*)」")


def section4_sha256(canonical_text: str) -> str:
    """sha256 of the §4 bad example: the text inside 「」 after the 悪い例 label (msg-15592).

    Only the §4 section (from its ``## 4.`` heading to the next ``## `` heading) is searched;
    the list marker, the label and the brackets are excluded. No §4 heading, more than one, or
    a passage found zero or several times is a refusal (fail-closed). mindwire keeps no copy of
    the text (§7). Pinned by ``tests/test_etiquette_manifest.py::test_section4_sha256_*``.
    """
    heads = [m for m in _SECTION_HEADING.finditer(canonical_text) if m.group(1) == "4"]
    if len(heads) != 1:
        raise ManifestError(f"§4 heading found {len(heads)} times, expected 1")
    start = heads[0].end()
    nxt = re.search(r"^## ", canonical_text[start:], re.M)
    section = canonical_text[start : start + nxt.start()] if nxt else canonical_text[start:]
    found = _SECTION4_BAD.findall(section)
    if len(found) != 1:
        raise ManifestError(f"§4 bad example found {len(found)} times, expected 1")
    return sha256_text(found[0])


def chatroom_thread_fetcher(
    call_tool: Callable[[str, dict[str, Any]], Coroutine[Any, Any, Any]],
    *,
    redact: Callable[[Any], Any] = redact_result,
) -> FetchThread:
    """A :data:`FetchThread` over ``chatroom_get_thread(mode="full")``, one call per thread.

    The whole reply goes through the read-only tools' redaction first, so bodies carry the same
    placeholders as the read-only view the manifest hashes were taken from (measured on
    2026-12-31 on this host against msg-14467, msg-12820 and msg-3699: redacted hashes equal,
    unredacted ones differ). Each message is returned as ``{"id": msg_id, "content": content}``;
    a reply without a message list is a refusal. Pinned by
    ``tests/test_etiquette_manifest.py::test_chatroom_thread_fetcher_maps_messages`` and
    ``::test_chatroom_thread_fetcher_redacts_by_default``.
    """

    def fetch(project: str, thread: str) -> list[dict[str, Any]]:
        result = redact(
            asyncio.run(
                call_tool(
                    "chatroom_get_thread",
                    {"project": project, "thread_id": thread, "mode": "full"},
                )
            )
        )
        messages = result.get("messages") if isinstance(result, dict) else None
        if not isinstance(messages, list):
            raise ManifestError(f"{project}/{thread}: no message list in reply")
        return [
            {"id": m.get("msg_id"), "content": m.get("content")}
            for m in messages
            if isinstance(m, dict)
        ]

    return fetch


@dataclass(frozen=True)
class PublicEntry:
    msg_id: str | None
    group: EvalGroup
    sha256: str


@dataclass(frozen=True)
class PrivateConforms:
    sha256: str
    project: str
    thread: str
    span: tuple[int, int]
    ask_sha256: str


@dataclass(frozen=True)
class PrivateDerived:
    sha256: str
    derived_from: str | None
    ask: str


PrivateEntry = PrivateConforms | PrivateDerived


@dataclass(frozen=True)
class LoadedManifest:
    items: list[EvalItem]
    eval_set_sha256: str
    """sha256 of the public file's bytes."""
    private_sha256: str
    """sha256 of the private file's bytes (msg-15224 design 3)."""


def _lines(raw: str, what: str) -> list[tuple[int, dict[str, Any]]]:
    out: list[tuple[int, dict[str, Any]]] = []
    for n, line in enumerate(raw.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError as exc:
            raise ManifestError(f"{what} line {n}: {exc}") from exc
        if not isinstance(obj, dict):
            raise ManifestError(f"{what} line {n}: not an object")
        out.append((n, obj))
    return out


def _no_duplicate(keys: list[str], what: str) -> None:
    if len(set(keys)) != len(keys):
        raise ManifestError(f"{what}: duplicate sha256")


def parse_public(raw: str) -> list[PublicEntry]:
    """Parse the public file; any key other than ``msg_id``/``group``/``sha256`` is refused.

    Pinned by ``tests/test_etiquette_manifest.py::test_public_extra_key_is_refused`` and
    ``::test_duplicate_public_key_is_refused``.
    """
    entries: list[PublicEntry] = []
    for n, obj in _lines(raw, "public"):
        if set(obj) != _PUBLIC_KEYS:
            raise ManifestError(f"public line {n}: keys {sorted(obj)} != {sorted(_PUBLIC_KEYS)}")
        msg_id = obj["msg_id"]
        if msg_id is not None and not isinstance(msg_id, str):
            raise ManifestError(f"public line {n}: msg_id must be a string or null")
        try:
            group = EvalGroup(obj["group"])
        except ValueError as exc:
            raise ManifestError(f"public line {n}: {exc}") from exc
        if not isinstance(obj["sha256"], str):
            raise ManifestError(f"public line {n}: sha256 must be a string")
        entries.append(PublicEntry(msg_id, group, obj["sha256"]))
    _no_duplicate([e.sha256 for e in entries], "public")
    return entries


def parse_private(raw: str) -> dict[str, PrivateEntry]:
    """Parse the private file; each line is exactly the conforms or the derived key set.

    Pinned by ``tests/test_etiquette_manifest.py::test_duplicate_private_key_is_refused`` and
    ``::test_private_unknown_shape_is_refused``.
    """
    entries: list[PrivateEntry] = []
    for n, obj in _lines(raw, "private"):
        keys = set(obj)
        try:
            if keys == _CONFORMS_KEYS:
                span = obj["span"]
                if (
                    not isinstance(span, list)
                    or len(span) != 2
                    or not all(type(v) is int for v in span)
                ):
                    raise ManifestError(f"private line {n}: span must be two JSON integers")
                start, end = span
                if not 0 <= start < end:
                    raise ManifestError(f"private line {n}: bad span {(start, end)}")
                entry: PrivateEntry = PrivateConforms(
                    sha256=str(obj["sha256"]),
                    project=str(obj["project"]),
                    thread=str(obj["thread"]),
                    span=(start, end),
                    ask_sha256=str(obj["ask_sha256"]),
                )
            elif keys == _DERIVED_KEYS:
                derived_from = obj["derived_from"]
                if derived_from is not None and not isinstance(derived_from, str):
                    raise ManifestError(f"private line {n}: derived_from must be string or null")
                if not isinstance(obj["ask"], str) or not obj["ask"].strip():
                    raise ManifestError(f"private line {n}: ask must be a non-empty string")
                entry = PrivateDerived(str(obj["sha256"]), derived_from, obj["ask"])
            else:
                raise ManifestError(f"private line {n}: unknown key set {sorted(keys)}")
        except (ValueError, TypeError) as exc:
            if isinstance(exc, ManifestError):
                raise
            raise ManifestError(f"private line {n}: {exc}") from exc
        entries.append(entry)
    _no_duplicate([e.sha256 for e in entries], "private")
    return {e.sha256: e for e in entries}


def _resolve_conforms(
    pub: PublicEntry, priv: PrivateConforms, messages: Sequence[Mapping[str, Any]]
) -> str:
    key = pub.sha256[:12]
    found = [
        m
        for m in messages
        if isinstance(m.get("content"), str)
        and sha256_text(normalise_placeholders(m["content"])) == pub.sha256
    ]
    if not found:
        raise ManifestError(f"{key}: no message with the manifest body hash")
    match = [m for m in found if str(m.get("id")) == pub.msg_id]
    if not match:
        raise ManifestError(f"{key}: body hash found, but not under {pub.msg_id}")
    body = normalise_placeholders(match[0]["content"])
    start, end = priv.span
    if end > len(body):
        raise ManifestError(f"{key}: span beyond the body")
    excerpt = body[start:end]
    if sha256_text(excerpt) != priv.ask_sha256:
        raise ManifestError(f"{key}: ask_sha256 mismatch")
    if has_placeholder(excerpt):
        raise ManifestError(f"{key}: placeholder inside the judged excerpt")
    return excerpt


def _check_derived(
    pub: PublicEntry,
    priv: PrivateDerived,
    public: Mapping[str, PublicEntry],
    section4_sha256: str,
) -> bool:
    """Check one derived item; return True when it is the §4 verbatim exception."""
    key = pub.sha256[:12]
    if sha256_text(priv.ask) != pub.sha256:
        raise ManifestError(f"{key}: derived ask does not match its public sha256")
    if has_placeholder(priv.ask):
        raise ManifestError(f"{key}: placeholder inside the derived ask")
    if pub.msg_id is None or priv.derived_from is None:
        if pub.msg_id is not None or priv.derived_from is not None:
            raise ManifestError(f"{key}: msg_id and derived_from must both be null or neither")
        if pub.group is not EvalGroup.BOTH:
            raise ManifestError(f"{key}: a sourceless item must be in group both")
        if pub.sha256 != section4_sha256:
            raise ManifestError(f"{key}: sourceless item is not the §4 verbatim example")
        return True
    source = public.get(priv.derived_from)
    if source is None or source.group is not EvalGroup.CONFORMS:
        raise ManifestError(f"{key}: derived_from does not point to a conforms item")
    if source.msg_id != pub.msg_id:
        raise ManifestError(f"{key}: msg_id {pub.msg_id} != its source's {source.msg_id}")
    return False


def resolve_manifest(
    public_entries: Sequence[PublicEntry],
    private: Mapping[str, PrivateEntry],
    fetch_thread: FetchThread,
    *,
    section4_sha256: str,
    group_sizes: Mapping[EvalGroup, int] = GROUP_SIZES,
) -> list[EvalItem]:
    """Join and resolve every entry, or refuse the whole set (fail-closed, no partial set).

    Refusals, each pinned in ``tests/test_etiquette_manifest.py``: group counts other than
    ``group_sizes`` (``::test_short_positive_load_fails``, ``::test_short_violation_load_fails``);
    differing key sets (``::test_key_sets_must_match``); a private shape that does not fit the
    public group (``::test_private_shape_must_fit_group``); a source used twice in one group
    (``::test_source_twice_in_one_group_is_refused``); and the §4 exception cases
    (``::test_section4_*``). The item id is the public ``sha256``.
    """
    counts: dict[EvalGroup, int] = {}
    for e in public_entries:
        counts[e.group] = counts.get(e.group, 0) + 1
    if counts != {g: n for g, n in group_sizes.items() if n}:
        raise ManifestError(f"group sizes {counts} != {dict(group_sizes)}")
    _no_duplicate([e.sha256 for e in public_entries], "public")
    public = {e.sha256: e for e in public_entries}
    if set(public) != set(private):
        raise ManifestError(
            f"key sets differ: {len(set(public) - set(private))} public-only, "
            f"{len(set(private) - set(public))} private-only"
        )
    cache: dict[tuple[str, str], Sequence[Mapping[str, Any]]] = {}
    sources: dict[EvalGroup, set[str]] = {}
    section4 = 0
    items: list[EvalItem] = []
    for pub in public_entries:
        priv = private[pub.sha256]
        if pub.group is EvalGroup.CONFORMS:
            if not isinstance(priv, PrivateConforms) or pub.msg_id is None:
                raise ManifestError(f"{pub.sha256[:12]}: conforms needs a msg_id and a span")
            loc = (priv.project, priv.thread)
            if loc not in cache:
                cache[loc] = fetch_thread(*loc)
            ask = _resolve_conforms(pub, priv, cache[loc])
        else:
            if not isinstance(priv, PrivateDerived):
                raise ManifestError(f"{pub.sha256[:12]}: derived group needs a derived entry")
            if _check_derived(pub, priv, public, section4_sha256):
                section4 += 1
            else:
                assert priv.derived_from is not None
                used = sources.setdefault(pub.group, set())
                if priv.derived_from in used:
                    raise ManifestError(
                        f"{pub.sha256[:12]}: source {priv.derived_from[:12]} used twice "
                        f"in group {pub.group}"
                    )
                used.add(priv.derived_from)
            ask = priv.ask
        items.append(EvalItem(pub.sha256, pub.group, ask))
    wanted = 1 if group_sizes.get(EvalGroup.BOTH, 0) else 0
    if section4 != wanted:
        raise ManifestError(f"§4 verbatim items: {section4}, expected {wanted}")
    return items


def load_eval_manifest(
    public_path: Path,
    private_path: Path,
    fetch_thread: FetchThread,
    *,
    section4_sha256: str,
    group_sizes: Mapping[EvalGroup, int] = GROUP_SIZES,
) -> LoadedManifest:
    """Read both files and resolve them; a missing or unreadable file is a refusal.

    Pinned by ``tests/test_etiquette_manifest.py::test_load_returns_both_file_hashes`` and
    ``::test_missing_private_file_is_refused``.
    """
    try:
        public_raw = public_path.read_bytes()
        private_raw = private_path.read_bytes()
    except OSError as exc:
        raise ManifestError(f"manifest file unreadable: {exc}") from exc
    items = resolve_manifest(
        parse_public(public_raw.decode("utf-8")),
        parse_private(private_raw.decode("utf-8")),
        fetch_thread,
        section4_sha256=section4_sha256,
        group_sizes=group_sizes,
    )
    return LoadedManifest(
        items,
        hashlib.sha256(public_raw).hexdigest(),
        hashlib.sha256(private_raw).hexdigest(),
    )
