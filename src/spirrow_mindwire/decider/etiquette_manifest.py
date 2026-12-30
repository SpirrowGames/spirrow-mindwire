"""D-3f eval-set manifest: resolve hash-only entries to eval items from chatroom bodies.

Spec: thread T-question-etiquette-obligations-and-jev — msg-15040 (only ``msg_id``, the
classification and hashes live in the repo), Bohr msg-15233 (locate by body hash, then check
``msg_id``), msg-15295 step 3 and msg-15399 Turn A (placeholder numbers normalised to
``<TYPE_n>`` with the type kept, ``span`` offsets on the normalised body, run-time count of
positives equal to the ``n`` fixed at selection), Einstein msg-15234 advisories 1-2 and
msg-15400 advisory 4.

The manifest holds no chat text. Bodies are fetched at run time through ``fetch_thread``
(the caller passes the same reader the casebook uses); this module only hashes and slices.
The casebook's own ``checked_body`` hash rule is not touched: the manifest computes its own
hash over the normalised body.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .etiquette_eval import GROUP_SIZES, EvalGroup, EvalItem, EvalSetError

_PLACEHOLDER = re.compile(r"<([A-Z][A-Z0-9_]*?)_\d+>")

FetchThread = Callable[[str, str], Sequence[Mapping[str, Any]]]
"""``(project, thread_id) -> messages``; each message carries ``id`` and ``content``."""


def normalise_placeholders(text: str) -> str:
    """Replace only the number of each placeholder token: ``<IP_9>`` -> ``<IP_n>``.

    The type is kept, so ``<IP_1>`` -> ``<HOST_1>`` still changes the hash. Pinned by
    ``tests/test_etiquette_manifest.py::test_placeholder_type_change_fails`` and
    ``::test_footer_placeholder_renumbered_still_matches``.
    """
    return _PLACEHOLDER.sub(lambda m: f"<{m.group(1)}_n>", text)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ManifestEntry:
    item_id: str
    group: EvalGroup
    project: str
    thread_id: str
    msg_id: str
    body_sha256: str
    span: tuple[int, int]
    ask_sha256: str


class ManifestError(EvalSetError):
    pass


def parse_manifest(raw: str) -> list[ManifestEntry]:
    entries: list[ManifestEntry] = []
    for n, line in enumerate(raw.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
            start, end = obj["span"]
            entry = ManifestEntry(
                item_id=str(obj["id"]),
                group=EvalGroup(obj["group"]),
                project=str(obj["project"]),
                thread_id=str(obj["thread_id"]),
                msg_id=str(obj["msg_id"]),
                body_sha256=str(obj["body_sha256"]),
                span=(int(start), int(end)),
                ask_sha256=str(obj["ask_sha256"]),
            )
        except (ValueError, KeyError, TypeError) as exc:
            raise ManifestError(f"line {n}: {exc}") from exc
        if not 0 <= entry.span[0] < entry.span[1]:
            raise ManifestError(f"line {n}: bad span {entry.span}")
        entries.append(entry)
    ids = [e.item_id for e in entries]
    if len(set(ids)) != len(ids):
        raise ManifestError("duplicate id")
    return entries


def _resolve_one(entry: ManifestEntry, messages: Sequence[Mapping[str, Any]]) -> str:
    found = [
        m
        for m in messages
        if isinstance(m.get("content"), str)
        and _sha256(normalise_placeholders(m["content"])) == entry.body_sha256
    ]
    if not found:
        raise ManifestError(f"{entry.item_id}: no message with the manifest body hash")
    if all(str(m.get("id")) != entry.msg_id for m in found):
        raise ManifestError(f"{entry.item_id}: body hash found, but not under {entry.msg_id}")
    body = normalise_placeholders(
        next(m for m in found if str(m.get("id")) == entry.msg_id)["content"]
    )
    start, end = entry.span
    if end > len(body):
        raise ManifestError(f"{entry.item_id}: span beyond the body")
    excerpt = body[start:end]
    if _sha256(excerpt) != entry.ask_sha256:
        raise ManifestError(f"{entry.item_id}: ask_sha256 mismatch")
    if _PLACEHOLDER.search(excerpt) or "_n>" in excerpt:
        raise ManifestError(f"{entry.item_id}: placeholder inside the judged excerpt")
    return excerpt


def resolve_manifest(
    entries: Sequence[ManifestEntry],
    fetch_thread: FetchThread,
    *,
    group_sizes: Mapping[EvalGroup, int] = GROUP_SIZES,
) -> list[EvalItem]:
    """Resolve every entry or refuse the whole set (fail-closed, no partial set).

    Each message is located by its normalised body hash, then its ``msg_id`` is checked and
    the excerpt checked against ``ask_sha256``. The group counts must equal ``group_sizes``;
    a short positive load is refused, never rescaled. Pinned by
    ``tests/test_etiquette_manifest.py::test_short_positive_load_fails`` and
    ``::test_changed_excerpt_fails_at_ask_sha256``.
    """
    counts: dict[EvalGroup, int] = {}
    for e in entries:
        counts[e.group] = counts.get(e.group, 0) + 1
    if counts != dict(group_sizes):
        raise ManifestError(f"group sizes {counts} != {dict(group_sizes)}")
    cache: dict[tuple[str, str], Sequence[Mapping[str, Any]]] = {}
    items: list[EvalItem] = []
    for e in entries:
        key = (e.project, e.thread_id)
        if key not in cache:
            cache[key] = fetch_thread(*key)
        items.append(EvalItem(e.item_id, e.group, _resolve_one(e, cache[key])))
    return items


def load_manifest(path: Path, fetch_thread: FetchThread) -> tuple[list[EvalItem], str]:
    """Read a manifest file and resolve it; the returned hash is of the manifest bytes."""
    raw = path.read_bytes()
    items = resolve_manifest(parse_manifest(raw.decode("utf-8")), fetch_thread)
    return items, hashlib.sha256(raw).hexdigest()
