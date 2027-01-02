"""Consistency checks for the S0 transition-table documents in ``spec/process/``.

Thread T-conductor-owns-thread-state-machine (Bohr msg-14651 DECIDED, which replaces the
first DECIDED of msg-14649; Einstein go on msg-14651). These checks used to live in a
throwaway script in one slot's ``.git/mindwire-scratch/``; here they run in every full gate.

What is checked (msg-14651):
- parent / child rules (a) and (b) of ``transitions.yaml`` (the comment above
  ``old_rule_map``): (a) a parent's ``maps_to`` equals the union of the ``maps_to`` of the
  children that carry a ``maps_to`` key — a ``retired`` child adds nothing; (b) a parent
  carries ``partial: true`` while any child is pending;
- a child has exactly one of the keys ``maps_to`` / ``retired`` / ``pending`` (judged by
  key presence, not by value, so ``maps_to: []`` next to ``pending: true`` fails);
- a ``maps_to`` key, wherever it appears, is a non-empty list of row ids of this file;
- every row input is an evidence kind id of ``evidence.yaml``; the one exception is the
  pair (row ``T-UNKNOWN``, input ``none``), skipped only when both the row id and the input
  match;
- the id sets of ``rules-inventory.yaml`` and ``old_rule_map`` are equal, with no duplicate.

Pending counts are deliberately NOT compared with a fixed number: a non-zero count is the
correct state while S0 is open. ``test_report_counts`` prints them from the same data the
checks use; read it with ``python -m pytest -q -s tests/test_spec_process_tables.py``.
Columns that no structured value carries (for example "how far a pending child has been
investigated", which lives only in free ``note`` / ``pending`` text) are not printed.
"""

from __future__ import annotations

import collections
from pathlib import Path
from typing import Any

import pytest
import yaml

SPEC_DIR = Path(__file__).resolve().parents[1] / "spec" / "process"

# The single allowed (row id, input) pair whose input is not an evidence kind id.
_INPUT_EXCEPTION = ("T-UNKNOWN", "none")

_CHILD_FORMS = ("maps_to", "retired", "pending")


def _load(name: str) -> dict[str, Any]:
    with (SPEC_DIR / name).open(encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    assert isinstance(data, dict), f"{name}: top level is not a mapping"
    return data


@pytest.fixture(scope="module")
def transitions() -> dict[str, Any]:
    return _load("transitions.yaml")


@pytest.fixture(scope="module")
def evidence() -> dict[str, Any]:
    return _load("evidence.yaml")


@pytest.fixture(scope="module")
def inventory() -> dict[str, Any]:
    return _load("rules-inventory.yaml")


def _row_ids(transitions: dict[str, Any]) -> list[str]:
    return [row["id"] for row in transitions["rows"]]


def _parents(transitions: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        key: value
        for key, value in transitions["old_rule_map"].items()
        if isinstance(value, dict) and "r_rows" in value
    }


def _entry_is_pending(value: Any) -> bool:
    # transitions.yaml: pending := partial == true OR (no maps_to AND no retired);
    # a plain-string entry counts as pending.
    if not isinstance(value, dict):
        return True
    return value.get("partial") is True or ("maps_to" not in value and "retired" not in value)


def _child_form(child: Any) -> str | None:
    if not isinstance(child, dict):
        return None
    present = [form for form in _CHILD_FORMS if form in child]
    return present[0] if len(present) == 1 else None


def _maps_to_errors(where: str, value: Any, row_ids: set[str]) -> list[str]:
    if not isinstance(value, list) or not value:
        return [f"{where}: maps_to is not a non-empty list: {value!r}"]
    return [f"{where}: maps_to names unknown row {x!r}" for x in value if x not in row_ids]


def test_row_ids_unique(transitions: dict[str, Any]) -> None:
    ids = _row_ids(transitions)
    dups = [x for x, n in collections.Counter(ids).items() if n > 1]
    assert dups == []


def test_row_inputs_are_evidence_kinds(
    transitions: dict[str, Any], evidence: dict[str, Any]
) -> None:
    kinds = {kind["id"] for kind in evidence["kinds"]}
    bad: list[tuple[str, Any]] = []
    for row in transitions["rows"]:
        inputs = row.get("input")
        for item in inputs if isinstance(inputs, list) else [inputs]:
            if item in kinds or (row["id"], item) == _INPUT_EXCEPTION:
                continue
            bad.append((row["id"], item))
    assert bad == []


def test_input_exception_pair_is_the_only_non_kind_input(
    transitions: dict[str, Any], evidence: dict[str, Any]
) -> None:
    # The exception is counted, not assumed: it exists exactly once.
    kinds = {kind["id"] for kind in evidence["kinds"]}
    hits = [
        row["id"]
        for row in transitions["rows"]
        for item in (row.get("input") if isinstance(row.get("input"), list) else [row.get("input")])
        if item not in kinds
    ]
    assert hits == [_INPUT_EXCEPTION[0]]


def test_entry_maps_to_rows_exist(transitions: dict[str, Any]) -> None:
    row_ids = set(_row_ids(transitions))
    errors: list[str] = []
    for key, value in transitions["old_rule_map"].items():
        if isinstance(value, dict) and "maps_to" in value:
            errors += _maps_to_errors(key, value["maps_to"], row_ids)
    assert errors == []


def test_children_have_exactly_one_form(transitions: dict[str, Any]) -> None:
    bad = [
        f"{parent}.{child_id}"
        for parent, value in _parents(transitions).items()
        for child_id, child in value["r_rows"].items()
        if _child_form(child) is None
    ]
    assert bad == []


def test_child_maps_to_rows_exist(transitions: dict[str, Any]) -> None:
    row_ids = set(_row_ids(transitions))
    errors: list[str] = []
    for parent, value in _parents(transitions).items():
        for child_id, child in value["r_rows"].items():
            if isinstance(child, dict) and "maps_to" in child:
                errors += _maps_to_errors(f"{parent}.{child_id}", child["maps_to"], row_ids)
    assert errors == []


def test_parent_rule_a_maps_to_is_union_of_child_maps_to(transitions: dict[str, Any]) -> None:
    bad: list[str] = []
    for parent, value in _parents(transitions).items():
        union: set[str] = set()
        for child in value["r_rows"].values():
            if isinstance(child, dict) and "maps_to" in child:
                union |= set(child["maps_to"] or [])
        if set(value.get("maps_to") or []) != union:
            bad.append(parent)
    assert bad == []


def test_parent_rule_b_partial_while_a_child_is_pending(transitions: dict[str, Any]) -> None:
    bad = [
        parent
        for parent, value in _parents(transitions).items()
        if any(_child_form(c) == "pending" for c in value["r_rows"].values())
        and value.get("partial") is not True
    ]
    assert bad == []


def test_inventory_and_map_ids_match(
    transitions: dict[str, Any], inventory: dict[str, Any]
) -> None:
    inv_ids = [entry["id"] for entry in inventory["entries"]]
    map_ids = list(transitions["old_rule_map"].keys())
    assert [x for x, n in collections.Counter(inv_ids).items() if n > 1] == []
    assert set(inv_ids) == set(map_ids)


def test_report_counts(transitions: dict[str, Any], evidence: dict[str, Any]) -> None:
    """Print the counts used for the ready decision (run with ``-s``). Asserts nothing fixed."""
    entries = transitions["old_rule_map"]
    pending = [key for key, value in entries.items() if _entry_is_pending(value)]
    print()
    print(f"entries: {len(entries)}")
    print(f"pending entries: {len(pending)} {pending}")
    forms: collections.Counter[str] = collections.Counter()
    print("parent | children | decided (retired) | pending")
    for parent, value in _parents(transitions).items():
        kids = [_child_form(c) for c in value["r_rows"].values()]
        forms.update(k or "invalid" for k in kids)
        decided = sum(1 for k in kids if k in ("maps_to", "retired"))
        retired = kids.count("retired")
        print(f"{parent} | {len(kids)} | {decided} ({retired}) | {kids.count('pending')}")
    print(f"children by form: {dict(forms)}")
    sc1 = [
        key
        for key, value in entries.items()
        if isinstance(value, dict) and value.get("switch_blocker") == "SC-1"
    ]
    print(f"SC-1 members: {sc1}")
    checks = [(check["id"], check.get("status")) for check in evidence["s0_checks"]]
    print(f"s0_checks: {checks}")
