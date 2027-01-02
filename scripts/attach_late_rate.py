"""LATE rate per eligible review, before versus after the attach activation (PR 1c item 5).

T-naysayer-reads-the-repo-read-only, msg-15797 Obj-26-4 (fix_cut), msg-15851 round-27
advisories 4-5, round 29 advisories 3-4, scope msg-15982. Read-only: it reads files and prints
one JSON report.

Inputs:

- ``--reviews``: verdict lines in the ``attach-reviews.jsonl`` shape (``repo``, ``pr``,
  ``head``, ``at``, ``comment_id``, ``attach_enabled``, ``attached``). Give the file more than
  once to add a historical baseline made from verdict posts in the same shape. Each repository +
  PR + head counts once, as the verdict :func:`~spirrow_mindwire.naysayer.attach_gate.
  current_verdicts` picks (highest chatroom msg number).
- ``--late``: JSONL of ``{"repo", "pr", "head", "late"}``: the LATE objections that concern the
  verdict for that PR + head (compiled from the gate posts, e.g. with
  ``scripts/naysayer_round_stats.py``). A line whose PR + head has no counted verdict is reported
  as ``unjoined`` and counts nowhere.
- ``--activation``: the activation time (``activation`` in the tick summary /
  ``attach-notice.json``).

A verdict is in the *after* period when it was posted at or after the activation and the
driver loaded ``attach_enabled=true`` for it (the driver's value decides, round-27 advisory 4);
every other verdict is *before*. The stop rule: ``stop`` when the after rate is higher than the
before rate, ``continue`` otherwise, ``indeterminate`` when either side has no eligible review.
The attached-only rate is diagnostic only, ``indeterminate`` when nothing was attached.

Usage::

    uv run python scripts/attach_late_rate.py --reviews <data_dir>/state/attach-reviews.jsonl \\
        --late late.jsonl --activation 2027-01-10T03:00:00+00:00
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from spirrow_mindwire.naysayer.attach_tick import counted_verdicts, is_after, parse_at

Key = tuple[str, int, str]


class InputError(ValueError):
    """An explicitly given input is missing or not in the documented shape."""


def read_jsonl_strict(path: Path) -> list[dict[str, Any]]:
    """Every non-blank line of ``path`` as a JSON object. A missing file, or any line that is not
    a JSON object, is :class:`InputError` (round 1 Obj-1-2); an empty file is an empty list.
    Pinned by ``tests/test_attach_late_rate.py::test_missing_or_malformed_input_is_refused``.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise InputError(f"{path}: cannot read ({type(exc).__name__})") from exc
    out: list[dict[str, Any]] = []
    for n, raw in enumerate(text.splitlines(), start=1):
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw)
        except ValueError as exc:
            raise InputError(f"{path}:{n}: not JSON") from exc
        if not isinstance(obj, dict):
            raise InputError(f"{path}:{n}: not a JSON object")
        out.append(obj)
    return out


def late_count(line: Mapping[str, Any]) -> int:
    """The ``late`` count of a LATE line: present, an ``int`` (not ``bool``) and not negative,
    else :class:`InputError` (round 1 Obj-1-3). Pinned by
    ``tests/test_attach_late_rate.py::test_invalid_late_count_is_refused``.
    """
    value = line.get("late")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise InputError(f"late count {value!r} is not a nonnegative integer")
    return value


def _key(line: Mapping[str, Any], what: str) -> Key:
    repo, pr, head = line.get("repo"), line.get("pr"), line.get("head")
    if not isinstance(repo, str) or not repo:
        raise InputError(f"{what}: repo {repo!r} is not a nonempty string")
    if isinstance(pr, bool) or not isinstance(pr, int):
        raise InputError(f"{what}: pr {pr!r} is not an integer")
    if not isinstance(head, str) or not head:
        raise InputError(f"{what}: head {head!r} is not a nonempty string")
    return (repo, pr, head)


def validate_verdict(line: Mapping[str, Any]) -> None:
    """Refuse a verdict line the report cannot classify (round 2 Obj-2-1): ``repo``/``pr``/
    ``head`` as in :func:`_key`, a parseable ``at``, a string ``comment_id``, and boolean
    ``attach_enabled`` and ``attached``. Runs on every line before deduplication. Pinned by
    ``tests/test_attach_late_rate.py::test_unclassifiable_verdict_is_refused``.
    """
    _key(line, "verdict")
    if parse_at(line.get("at")) is None:
        raise InputError(f"verdict: at {line.get('at')!r} is not an ISO time")
    if not isinstance(line.get("comment_id"), str):
        raise InputError("verdict: comment_id is not a string")
    for flag in ("attach_enabled", "attached"):
        if not isinstance(line.get(flag), bool):
            raise InputError(f"verdict: {flag} {line.get(flag)!r} is not a boolean")


def _rate(late: int, n: int) -> float | None:
    return late / n if n else None


def compare(
    reviews: Iterable[Mapping[str, Any]],
    late_lines: Iterable[Mapping[str, Any]],
    activation: datetime,
) -> dict[str, Any]:
    """The report. Every verdict and every LATE line is validated first, joined or not
    (round 2 Obj-2-1, Obj-2-2). Pinned by ``tests/test_attach_late_rate.py``."""
    reviews = list(reviews)
    for v in reviews:
        validate_verdict(v)
    verdicts = counted_verdicts(reviews)
    late: dict[Key, int] = {}
    unjoined = 0
    for line in late_lines:
        key = _key(line, "late line")
        count = late_count(line)
        if key not in verdicts:
            unjoined += 1
            continue
        late[key] = late.get(key, 0) + count
    side = {"before": [0, 0], "after": [0, 0], "attached": [0, 0]}
    for key, v in verdicts.items():
        after = is_after(v, activation)
        n_late = late.get(key, 0)
        bucket = side["after" if after else "before"]
        bucket[0] += 1
        bucket[1] += n_late
        if after and v.get("attached") is True:
            side["attached"][0] += 1
            side["attached"][1] += n_late
    before = _rate(side["before"][1], side["before"][0])
    after_rate = _rate(side["after"][1], side["after"][0])
    if before is None or after_rate is None:
        decision = "indeterminate"
    else:
        decision = "stop" if after_rate > before else "continue"
    attached = _rate(side["attached"][1], side["attached"][0])
    return {
        "activation": activation.isoformat(),
        "before": {"reviews": side["before"][0], "late": side["before"][1], "rate": before},
        "after": {"reviews": side["after"][0], "late": side["after"][1], "rate": after_rate},
        "attached_only": {
            "reviews": side["attached"][0],
            "late": side["attached"][1],
            "rate": attached if attached is not None else "indeterminate",
        },
        "unjoined_late_lines": unjoined,
        "decision": decision,
    }


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="attach_late_rate")
    p.add_argument("--reviews", type=Path, action="append", required=True)
    p.add_argument("--late", type=Path, required=True)
    p.add_argument("--activation", required=True)
    args = p.parse_args(argv)
    activation = parse_at(args.activation)
    if activation is None:
        print("--activation is not an ISO time", file=sys.stderr)
        return 2
    try:
        reviews: list[dict[str, Any]] = []
        for path in args.reviews:
            reviews.extend(read_jsonl_strict(path))
        report = compare(reviews, read_jsonl_strict(args.late), activation)
    except (InputError, KeyError, TypeError, ValueError) as exc:
        print(f"input refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
