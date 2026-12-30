"""D-3f manifest loader: placeholder normalisation, body-hash location, msg_id and ask checks.

Spec: thread T-question-etiquette-obligations-and-jev — Bohr msg-15295 step 3 and msg-15399
Turn A, Einstein msg-15234 advisories 1-2 and msg-15400 advisory 4. Bodies here are synthetic;
no chat text is stored.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.decider.etiquette_eval import GROUP_SIZES, EvalGroup
from spirrow_mindwire.decider.etiquette_manifest import (
    ManifestEntry,
    ManifestError,
    load_manifest,
    normalise_placeholders,
    parse_manifest,
    resolve_manifest,
)

_ASK = "Which outcome do we keep? Recommend A because it keeps the goal."
_ONE = {EvalGroup.CONFORMS: 1}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _body(prefix: str = "", footer: str = "") -> str:
    return f"{prefix}intro\n{_ASK}\nNEXT: human\n{footer}"


def _entry(
    body: str,
    *,
    item_id: str = "c1",
    project: str = "p",
    msg_id: str = "msg-1",
    group: EvalGroup = EvalGroup.CONFORMS,
) -> ManifestEntry:
    norm = normalise_placeholders(body)
    start = norm.index(_ASK)
    return ManifestEntry(
        item_id=item_id,
        group=group,
        project=project,
        thread_id="T-x",
        msg_id=msg_id,
        body_sha256=_sha(norm),
        span=(start, start + len(_ASK)),
        ask_sha256=_sha(_ASK),
    )


def _fetch(threads: Mapping[tuple[str, str], Sequence[Mapping[str, Any]]]):  # type: ignore[no-untyped-def]
    def fetch(project: str, thread_id: str) -> Sequence[Mapping[str, Any]]:
        return threads[(project, thread_id)]

    return fetch


def test_normalise_keeps_type_and_drops_number() -> None:
    assert normalise_placeholders("<IP_9> <IP_10> <INFRA_HOST_3>") == (
        "<IP_n> <IP_n> <INFRA_HOST_n>"
    )


def test_footer_placeholder_renumbered_still_matches() -> None:
    entry = _entry(_body(footer="route=<HOST_1>"))
    fetched = _body(footer="route=<HOST_7>")
    items = resolve_manifest(
        [entry], _fetch({("p", "T-x"): [{"id": "msg-1", "content": fetched}]}), group_sizes=_ONE
    )
    assert items[0].ask == _ASK


def test_placeholder_renumbered_across_digits_before_excerpt_keeps_span() -> None:
    entry = _entry(_body(prefix="see <IP_9>\n"))
    fetched = _body(prefix="see <IP_10>\n")
    items = resolve_manifest(
        [entry], _fetch({("p", "T-x"): [{"id": "msg-1", "content": fetched}]}), group_sizes=_ONE
    )
    assert items[0].ask == _ASK


def test_placeholder_type_change_fails() -> None:
    entry = _entry(_body(footer="route=<IP_1>"))
    fetched = _body(footer="route=<HOST_1>")
    with pytest.raises(ManifestError, match="no message with the manifest body hash"):
        resolve_manifest(
            [entry],
            _fetch({("p", "T-x"): [{"id": "msg-1", "content": fetched}]}),
            group_sizes=_ONE,
        )


def test_same_msg_id_in_two_projects_is_told_apart() -> None:
    body_a = _body(footer="a")
    body_b = _body(footer="b")
    entries = [
        _entry(body_a, item_id="c1", project="pa"),
        _entry(body_b, item_id="c2", project="pb"),
    ]
    threads = {
        ("pa", "T-x"): [{"id": "msg-1", "content": body_a}],
        ("pb", "T-x"): [{"id": "msg-1", "content": body_b}],
    }
    items = resolve_manifest(entries, _fetch(threads), group_sizes={EvalGroup.CONFORMS: 2})
    assert [i.item_id for i in items] == ["c1", "c2"]
    swapped = {("pa", "T-x"): threads[("pb", "T-x")], ("pb", "T-x"): threads[("pa", "T-x")]}
    with pytest.raises(ManifestError, match="c1: no message"):
        resolve_manifest(entries, _fetch(swapped), group_sizes={EvalGroup.CONFORMS: 2})


def test_body_hash_under_another_msg_id_fails() -> None:
    body = _body()
    with pytest.raises(ManifestError, match="not under msg-1"):
        resolve_manifest(
            [_entry(body)],
            _fetch({("p", "T-x"): [{"id": "msg-2", "content": body}]}),
            group_sizes=_ONE,
        )


def test_changed_excerpt_fails_at_ask_sha256() -> None:
    # Einstein msg-15400 advisory 4: the body hash is the changed body's own, so the lookup
    # succeeds and the failure must come from the excerpt check.
    changed = _body().replace("keeps the goal", "keeps the gaol")
    norm = normalise_placeholders(changed)
    start = norm.index("Which outcome")
    entry = ManifestEntry(
        item_id="c1",
        group=EvalGroup.CONFORMS,
        project="p",
        thread_id="T-x",
        msg_id="msg-1",
        body_sha256=_sha(norm),
        span=(start, start + len(_ASK)),
        ask_sha256=_sha(_ASK),
    )
    with pytest.raises(ManifestError, match="ask_sha256 mismatch"):
        resolve_manifest(
            [entry],
            _fetch({("p", "T-x"): [{"id": "msg-1", "content": changed}]}),
            group_sizes=_ONE,
        )


def test_placeholder_inside_excerpt_is_refused() -> None:
    body = "intro\nsee <IP_1> now\nNEXT: human\n"
    norm = normalise_placeholders(body)
    excerpt = "see <IP_n> now"
    start = norm.index(excerpt)
    entry = ManifestEntry(
        "c1",
        EvalGroup.CONFORMS,
        "p",
        "T-x",
        "msg-1",
        _sha(norm),
        (start, start + len(excerpt)),
        _sha(excerpt),
    )
    with pytest.raises(ManifestError, match="placeholder inside"):
        resolve_manifest(
            [entry], _fetch({("p", "T-x"): [{"id": "msg-1", "content": body}]}), group_sizes=_ONE
        )


def test_short_positive_load_fails() -> None:
    entries = [_entry(_body(), item_id=f"c{i}") for i in range(GROUP_SIZES[EvalGroup.CONFORMS] - 1)]
    with pytest.raises(ManifestError, match="group sizes"):
        resolve_manifest(entries, _fetch({}))


def test_default_sizes_are_d3f_n14() -> None:
    assert GROUP_SIZES[EvalGroup.CONFORMS] == 14


def test_load_manifest_reads_file(tmp_path: Path) -> None:
    body = _body(footer="<HOST_2>")
    e = _entry(body)
    line = {
        "id": e.item_id,
        "group": e.group.value,
        "project": e.project,
        "thread_id": e.thread_id,
        "msg_id": e.msg_id,
        "body_sha256": e.body_sha256,
        "span": list(e.span),
        "ask_sha256": e.ask_sha256,
    }
    path = tmp_path / "m.jsonl"
    path.write_text(json.dumps(line) + "\n", encoding="utf-8")
    assert parse_manifest(path.read_text(encoding="utf-8"))[0] == e
    with pytest.raises(ManifestError, match="group sizes"):
        load_manifest(path, _fetch({("p", "T-x"): [{"id": "msg-1", "content": body}]}))
