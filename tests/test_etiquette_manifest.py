"""D-3f manifest loader: public/private join, placeholder normalisation, source and §4 checks.

Spec: thread T-question-etiquette-obligations-and-jev — msg-15040, Bohr msg-15224 design 1-3,
msg-15227, msg-15228, msg-15295 step 3, msg-15399 Turn A and msg-15575 step R; Einstein
msg-15234 advisories 1-2, msg-15400 advisory 4 and the msg-15575-round advisory 2. Bodies and
asks here are synthetic; no chat text is stored.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.decider.etiquette_eval import GROUP_SIZES, EvalGroup, EvalItem
from spirrow_mindwire.decider.etiquette_manifest import (
    ManifestError,
    PrivateConforms,
    PrivateDerived,
    PrivateEntry,
    PublicEntry,
    chatroom_thread_fetcher,
    has_placeholder,
    load_eval_manifest,
    normalise_placeholders,
    parse_private,
    parse_public,
    resolve_manifest,
    section4_sha256,
    sha256_text,
)

_ASK = "Which outcome do we keep? Recommend A because it keeps the goal."
_S4 = "Section four bad example (synthetic)."
_S4_SHA = sha256_text(_S4)
_ONE = {EvalGroup.CONFORMS: 1}

C = EvalGroup.CONFORMS
M = EvalGroup.MEANS_ONLY
R = EvalGroup.NO_RECOMMENDATION
B = EvalGroup.BOTH


def _body(prefix: str = "", footer: str = "") -> str:
    return f"{prefix}intro\n{_ASK}\nNEXT: human\n{footer}"


def _conforms(
    body: str, *, msg_id: str = "msg-1", project: str = "p", ask: str = _ASK
) -> tuple[PublicEntry, PrivateConforms]:
    norm = normalise_placeholders(body)
    start = norm.index(ask)
    sha = sha256_text(norm)
    return (
        PublicEntry(msg_id, C, sha),
        PrivateConforms(sha, project, "T-x", (start, start + len(ask)), sha256_text(ask)),
    )


def _derived(
    ask: str, group: EvalGroup, source: PublicEntry | None
) -> tuple[PublicEntry, PrivateDerived]:
    sha = sha256_text(ask)
    return (
        PublicEntry(source.msg_id if source else None, group, sha),
        PrivateDerived(sha, source.sha256 if source else None, ask),
    )


def _fetch(threads: Mapping[tuple[str, str], Sequence[Mapping[str, Any]]]):  # type: ignore[no-untyped-def]
    def fetch(project: str, thread_id: str) -> Sequence[Mapping[str, Any]]:
        return threads[(project, thread_id)]

    return fetch


def _resolve(
    pairs: Sequence[tuple[PublicEntry, PrivateEntry]],
    threads: Mapping[tuple[str, str], Sequence[Mapping[str, Any]]],
    sizes: Mapping[EvalGroup, int],
) -> list[EvalItem]:
    return resolve_manifest(
        [p for p, _ in pairs],
        {q.sha256: q for _, q in pairs},
        _fetch(threads),
        section4_sha256=_S4_SHA,
        group_sizes=sizes,
    )


def _one(body: str, fetched: str, msg: str = "msg-1") -> list[EvalItem]:
    return _resolve([_conforms(body)], {("p", "T-x"): [{"id": msg, "content": fetched}]}, _ONE)


# --- the six step-3 tests, moved to the public/private shape -------------------------------


def test_normalise_keeps_type_and_drops_number() -> None:
    assert normalise_placeholders("<IP_9> <IP_10> <INFRA_HOST_3>") == (
        "<IP_n> <IP_n> <INFRA_HOST_n>"
    )


def test_footer_placeholder_renumbered_still_matches() -> None:
    items = _one(_body(footer="route=<HOST_1>"), _body(footer="route=<HOST_7>"))
    assert items[0].ask == _ASK


def test_placeholder_renumbered_across_digits_before_excerpt_keeps_span() -> None:
    items = _one(_body(prefix="see <IP_9>\n"), _body(prefix="see <IP_10>\n"))
    assert items[0].ask == _ASK


def test_placeholder_type_change_fails() -> None:
    with pytest.raises(ManifestError, match="no message with the manifest body hash"):
        _one(_body(footer="route=<IP_1>"), _body(footer="route=<HOST_1>"))


def test_same_msg_id_in_two_projects_is_told_apart() -> None:
    body_a, body_b = _body(footer="a"), _body(footer="b")
    pairs = [_conforms(body_a, project="pa"), _conforms(body_b, project="pb")]
    threads = {
        ("pa", "T-x"): [{"id": "msg-1", "content": body_a}],
        ("pb", "T-x"): [{"id": "msg-1", "content": body_b}],
    }
    items = _resolve(pairs, threads, {C: 2})
    assert [i.item_id for i in items] == [pairs[0][0].sha256, pairs[1][0].sha256]
    swapped = {("pa", "T-x"): threads[("pb", "T-x")], ("pb", "T-x"): threads[("pa", "T-x")]}
    with pytest.raises(ManifestError, match="no message"):
        _resolve(pairs, swapped, {C: 2})


def test_body_hash_under_another_msg_id_fails() -> None:
    with pytest.raises(ManifestError, match="not under msg-1"):
        _one(_body(), _body(), msg="msg-2")


def test_changed_excerpt_fails_at_ask_sha256() -> None:
    # Einstein msg-15400 advisory 4: the public hash is the changed body's own, so the lookup
    # succeeds and the failure must come from the excerpt check.
    changed = _body().replace("keeps the goal", "keeps the gaol")
    norm = normalise_placeholders(changed)
    start = norm.index("Which outcome")
    sha = sha256_text(norm)
    pair = (
        PublicEntry("msg-1", C, sha),
        PrivateConforms(sha, "p", "T-x", (start, start + len(_ASK)), sha256_text(_ASK)),
    )
    with pytest.raises(ManifestError, match="ask_sha256 mismatch"):
        _resolve([pair], {("p", "T-x"): [{"id": "msg-1", "content": changed}]}, _ONE)


def test_placeholder_inside_excerpt_is_refused() -> None:
    body = "intro\nsee <IP_1> now\nNEXT: human\n"
    with pytest.raises(ManifestError, match="placeholder inside"):
        _resolve(
            [_conforms(body, ask="see <IP_n> now")],
            {("p", "T-x"): [{"id": "msg-1", "content": body}]},
            _ONE,
        )


def test_short_positive_load_fails() -> None:
    pairs = [_conforms(_body(footer=str(i))) for i in range(GROUP_SIZES[C] - 1)]
    with pytest.raises(ManifestError, match="group sizes"):
        _resolve(pairs, {}, GROUP_SIZES)


def test_default_sizes_are_d3f_n14() -> None:
    assert GROUP_SIZES == {C: 14, M: 8, R: 8, B: 4}


# --- public and private files ------------------------------------------------------------


def test_public_extra_key_is_refused() -> None:
    line = {"msg_id": "msg-1", "group": "conforms", "sha256": "a", "project": "p"}
    with pytest.raises(ManifestError, match="keys"):
        parse_public(json.dumps(line))


def test_duplicate_public_key_is_refused() -> None:
    line = json.dumps({"msg_id": "msg-1", "group": "conforms", "sha256": "a"})
    with pytest.raises(ManifestError, match="public: duplicate sha256"):
        parse_public(f"{line}\n{line}\n")


def test_duplicate_private_key_is_refused() -> None:
    line = json.dumps({"sha256": "a", "derived_from": "b", "ask": "x"})
    with pytest.raises(ManifestError, match="private: duplicate sha256"):
        parse_private(f"{line}\n{line}\n")


def test_private_unknown_shape_is_refused() -> None:
    line = {"sha256": "a", "derived_from": "b", "ask": "x", "project": "p"}
    with pytest.raises(ManifestError, match="unknown key set"):
        parse_private(json.dumps(line))


def test_key_sets_must_match() -> None:
    body = _body()
    pub, priv = _conforms(body)
    with pytest.raises(ManifestError, match="key sets differ"):
        resolve_manifest(
            [pub],
            {priv.sha256: priv, "extra": PrivateDerived("extra", None, "x")},
            _fetch({}),
            section4_sha256=_S4_SHA,
            group_sizes=_ONE,
        )


def test_private_shape_must_fit_group() -> None:
    src_pub, _ = _conforms(_body())
    pub, _priv = _derived("means only text", M, src_pub)
    wrong = PrivateConforms(pub.sha256, "p", "T-x", (0, 1), "x")
    with pytest.raises(ManifestError, match="derived group needs a derived entry"):
        resolve_manifest(
            [pub], {pub.sha256: wrong}, _fetch({}), section4_sha256=_S4_SHA, group_sizes={M: 1}
        )


# --- derived items -----------------------------------------------------------------------


def _base() -> tuple[list[tuple[PublicEntry, PrivateEntry]], dict[tuple[str, str], Any]]:
    body_a, body_b = _body(footer="a"), _body(footer="b")
    a, b = _conforms(body_a, msg_id="msg-1"), _conforms(body_b, msg_id="msg-2")
    threads = {
        ("p", "T-x"): [{"id": "msg-1", "content": body_a}, {"id": "msg-2", "content": body_b}]
    }
    return [a, b], threads


def test_source_reused_in_another_group_is_accepted() -> None:
    pairs, threads = _base()
    src = pairs[0][0]
    pairs += [_derived("means A", M, src), _derived("no rec A", R, src)]
    items = _resolve(pairs, threads, {C: 2, M: 1, R: 1})
    assert [i.group for i in items] == [C, C, M, R]
    assert items[2].ask == "means A"


def test_source_twice_in_one_group_is_refused() -> None:
    pairs, threads = _base()
    src = pairs[0][0]
    pairs += [_derived("means A1", M, src), _derived("means A2", M, src)]
    with pytest.raises(ManifestError, match="used twice in group means_only"):
        _resolve(pairs, threads, {C: 2, M: 2})


def test_short_violation_load_fails() -> None:
    pairs, threads = _base()
    pairs += [_derived("means A", M, pairs[0][0])]
    with pytest.raises(ManifestError, match="group sizes"):
        _resolve(pairs, threads, {C: 2, M: 2})


def test_derived_ask_must_match_public_hash() -> None:
    pairs, threads = _base()
    pub, priv = _derived("means A", M, pairs[0][0])
    pairs += [(pub, PrivateDerived(priv.sha256, priv.derived_from, "means A, edited"))]
    with pytest.raises(ManifestError, match="does not match its public sha256"):
        _resolve(pairs, threads, {C: 2, M: 1})


def test_derived_from_must_point_to_a_conforms_item() -> None:
    pairs, threads = _base()
    first = _derived("means A", M, pairs[0][0])
    pairs += [first, _derived("no rec of a means item", R, first[0])]
    with pytest.raises(ManifestError, match="does not point to a conforms item"):
        _resolve(pairs, threads, {C: 2, M: 1, R: 1})


def test_derived_msg_id_must_equal_its_source() -> None:
    pairs, threads = _base()
    pub, priv = _derived("means A", M, pairs[0][0])
    pairs += [(PublicEntry("msg-2", M, pub.sha256), priv)]
    with pytest.raises(ManifestError, match="!= its source's msg-1"):
        _resolve(pairs, threads, {C: 2, M: 1})


# --- the single §4 verbatim exception (Einstein msg-15575-round advisory 2) -----------------


def _with_both(
    extra: Sequence[tuple[PublicEntry, PrivateEntry]],
) -> tuple[
    list[tuple[PublicEntry, PrivateEntry]], dict[tuple[str, str], Any], dict[EvalGroup, int]
]:
    pairs, threads = _base()
    pairs += [_derived("both A", B, pairs[0][0]), *extra]
    return pairs, threads, {C: 2, B: 1 + len(extra)}


def test_section4_verbatim_item_is_accepted() -> None:
    pairs, threads, sizes = _with_both([_derived(_S4, B, None)])
    items = _resolve(pairs, threads, sizes)
    assert items[-1].ask == _S4


def test_section4_missing_is_refused() -> None:
    pairs, threads, sizes = _with_both([])
    pairs += [_derived("both B", B, pairs[1][0])]
    with pytest.raises(ManifestError, match="§4 verbatim items: 0, expected 1"):
        _resolve(pairs, threads, {**sizes, B: 2})


def test_section4_twice_is_refused() -> None:
    s4 = _derived(_S4, B, None)
    pairs, threads, sizes = _with_both([s4])
    # The verbatim match fixes the key, so a second §4 item is always a duplicate key.
    with pytest.raises(ManifestError, match="public: duplicate sha256"):
        _resolve([*pairs, s4], threads, {**sizes, B: sizes[B] + 1})


def test_section4_lookalike_with_other_text_is_refused() -> None:
    pairs, threads, sizes = _with_both([_derived("any other text", B, None)])
    with pytest.raises(ManifestError, match="not the §4 verbatim example"):
        _resolve(pairs, threads, sizes)


def test_section4_null_outside_both_is_refused() -> None:
    pairs, threads = _base()
    pairs += [_derived(_S4, M, None)]
    with pytest.raises(ManifestError, match="must be in group both"):
        _resolve(pairs, threads, {C: 2, M: 1})


@pytest.mark.parametrize("null_side", ["msg_id", "derived_from"])
def test_section4_one_side_null_is_refused(null_side: str) -> None:
    pairs, threads = _base()
    src = pairs[0][0]
    sha = _S4_SHA
    if null_side == "msg_id":
        pair = (PublicEntry(None, B, sha), PrivateDerived(sha, src.sha256, _S4))
    else:
        pair = (PublicEntry(src.msg_id, B, sha), PrivateDerived(sha, None, _S4))
    pairs += [_derived("both A", B, src), pair]
    with pytest.raises(ManifestError, match="both be null or neither"):
        _resolve(pairs, threads, {C: 2, B: 2})


# --- files --------------------------------------------------------------------------------


def _write(tmp_path: Path) -> tuple[Path, Path, Any]:
    pairs, threads = _base()
    pairs += [_derived("means A", M, pairs[0][0])]
    public = tmp_path / "manifest.jsonl"
    private = tmp_path / "private.jsonl"
    public.write_text(
        "".join(
            json.dumps({"msg_id": p.msg_id, "group": p.group.value, "sha256": p.sha256}) + "\n"
            for p, _ in pairs
        ),
        encoding="utf-8",
    )
    rows: list[dict[str, Any]] = []
    for _, q in pairs:
        if isinstance(q, PrivateConforms):
            rows.append(
                {
                    "sha256": q.sha256,
                    "project": q.project,
                    "thread": q.thread,
                    "span": list(q.span),
                    "ask_sha256": q.ask_sha256,
                }
            )
        else:
            rows.append({"sha256": q.sha256, "derived_from": q.derived_from, "ask": q.ask})
    private.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return public, private, _fetch(threads)


def test_load_returns_both_file_hashes(tmp_path: Path) -> None:
    public, private, fetch = _write(tmp_path)
    loaded = load_eval_manifest(
        public, private, fetch, section4_sha256=_S4_SHA, group_sizes={C: 2, M: 1}
    )
    assert [i.group for i in loaded.items] == [C, C, M]
    assert loaded.eval_set_sha256 == hashlib.sha256(public.read_bytes()).hexdigest()
    assert loaded.private_sha256 == hashlib.sha256(private.read_bytes()).hexdigest()
    with pytest.raises(ManifestError, match="group sizes"):
        load_eval_manifest(public, private, fetch, section4_sha256=_S4_SHA)


def test_missing_private_file_is_refused(tmp_path: Path) -> None:
    public, private, fetch = _write(tmp_path)
    private.unlink()
    with pytest.raises(ManifestError, match="unreadable"):
        load_eval_manifest(
            public, private, fetch, section4_sha256=_S4_SHA, group_sizes={C: 2, M: 1}
        )


_S4_DOC = (
    "# t\n\n## 3. x\n\n- 悪い例\uff1a「§3 のもの」\n\n## 4. 到達点\n\n"
    "- 問いは到達点の形で書く。\n  - 悪い例\uff1a「方法 A ですか、方法 B ですか\uff1f」\n"
    "  - 良い例\uff1a「何を良しとしますか」\n\n## 5. y\n\n- 悪い例\uff1a「§5 のもの」\n"
)


def test_section4_sha256_takes_only_the_quoted_bad_example() -> None:
    want = hashlib.sha256("方法 A ですか、方法 B ですか\uff1f".encode()).hexdigest()
    assert section4_sha256(_S4_DOC) == want


@pytest.mark.parametrize(
    "doc",
    [
        _S4_DOC.replace("  - 悪い例\uff1a「方法 A ですか、方法 B ですか\uff1f」\n", ""),
        _S4_DOC.replace("  - 良い例\uff1a", "  - 悪い例\uff1a「二つ目」\n  - 良い例\uff1a"),
        _S4_DOC.replace("## 4. 到達点", "## 6. z"),
        _S4_DOC + "\n## 4. again\n",
    ],
    ids=["none", "twice", "no-heading", "two-headings"],
)
def test_section4_sha256_refuses_unless_found_exactly_once(doc: str) -> None:
    with pytest.raises(ManifestError):
        section4_sha256(doc)


def test_chatroom_thread_fetcher_maps_messages() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(name: str, args: dict[str, Any]) -> Any:
        calls.append((name, args))
        return {"thread": {}, "messages": [{"msg_id": "msg-1", "content": "c", "x": 1}]}

    got = chatroom_thread_fetcher(call_tool, redact=lambda r: r)("proj", "T-a")
    assert got == [{"id": "msg-1", "content": "c"}]
    assert calls == [
        ("chatroom_get_thread", {"project": "proj", "thread_id": "T-a", "mode": "full"})
    ]


def test_chatroom_thread_fetcher_refuses_a_reply_without_messages() -> None:
    async def call_tool(name: str, args: dict[str, Any]) -> Any:
        return {"thread": {}}

    with pytest.raises(ManifestError):
        chatroom_thread_fetcher(call_tool)("proj", "T-a")


def test_chatroom_thread_fetcher_redacts_by_default() -> None:
    async def call_tool(name: str, args: dict[str, Any]) -> Any:
        return {"thread": {}, "messages": [{"msg_id": "msg-1", "content": "at 100.79.1.2 now"}]}

    (got,) = chatroom_thread_fetcher(call_tool)("proj", "T-a")
    assert "100.79.1.2" not in got["content"]
    assert normalise_placeholders(got["content"]) == "at <IP_n> now"


# --- PR #798 gate round 1 (Obj-1-2, Obj-1-3) ------------------------------------------------


@pytest.mark.parametrize("ask", ["see <IP_n> now", "see <IP_7> now"])
def test_derived_ask_with_placeholder_is_refused(ask: str) -> None:
    pairs, threads = _base()
    pairs += [_derived(ask, M, pairs[0][0])]
    with pytest.raises(ManifestError, match="placeholder inside the derived ask"):
        _resolve(pairs, threads, {C: 2, M: 1})


# --- PR #798 gate round 2 (Obj-2-1) -------------------------------------------------------


@pytest.mark.parametrize(
    "text", ["Should we retain <sample_n> as the template variable?", "a_n> b", "<Ip_n>"]
)
def test_ordinary_n_suffix_is_not_a_placeholder(text: str) -> None:
    assert not has_placeholder(text)


@pytest.mark.parametrize("text", ["see <IP_n> now", "see <IP_7> now", "<INFRA_HOST_n>"])
def test_placeholder_tokens_are_recognised(text: str) -> None:
    assert has_placeholder(text)


def test_derived_ask_with_ordinary_n_suffix_is_accepted() -> None:
    ask = "Should we retain <sample_n> as the template variable?"
    pairs, threads = _base()
    pairs += [_derived(ask, M, pairs[0][0])]
    items = _resolve(pairs, threads, {C: 2, M: 1})
    assert items[2].ask == ask


def _conforms_line(span: object) -> str:
    return json.dumps(
        {"sha256": "a", "project": "p", "thread": "T-x", "span": span, "ask_sha256": "b"}
    )


@pytest.mark.parametrize(
    "span", [[0.1, 0.9], [1.9, 5.9], [True, 5], [0, False], [1, 2, 3], [1], "1,2", {"a": 1}]
)
def test_non_integer_span_is_refused(span: object) -> None:
    with pytest.raises(ManifestError, match="span must be two JSON integers"):
        parse_private(_conforms_line(span))


def test_integer_span_is_kept_exactly() -> None:
    entry = parse_private(_conforms_line([1, 5]))["a"]
    assert isinstance(entry, PrivateConforms)
    assert entry.span == (1, 5)
