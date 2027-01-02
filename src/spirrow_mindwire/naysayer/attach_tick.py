"""Per-tick record of the effective attach switch, and the 14-day / 50-review report notice.

T-naysayer-reads-the-repo-read-only, PR 1c (Bohr msg-15797 Obj-26-1/-2/-3, msg-15851 item 4,
Einstein round 27 Obj-27-1 fix_cut, round 28 advisory 6, round 29 advisory 4; scope msg-15982).

Each wrapper tick runs ``python -m spirrow_mindwire.naysayer.attach_tick tick``. It loads the
settings with the production loader in the wrapper's own process environment, appends one line
to ``<data_dir>/state/attach-effective.jsonl`` (time, effective ``attach_enabled``, and which
source set it: ``file`` or ``env:<variable name>`` — never the value of a variable), and checks
whether the report for the current activation has become due.

Activation (Obj-27-1 fix_cut): with no earlier line in the history, the first line with
``attach_enabled=true`` is the activation; after that only a ``false`` -> ``true`` change is.

Due: whichever comes first, 14 days after the activation or the 50th eligible review (one
verdict per repository + PR + head, the one :func:`~.attach_gate.current_verdicts` picks,
posted at or after the activation). The first crossing is written to
``<data_dir>/state/attach-notice.json`` before any notice is sent and is never moved by a later
tick (round 28 advisory 6, round 29 advisory 4). The notice is marked delivered only by
``mark-notified``, which the wrapper runs after the send succeeded; until then every tick
reports the notice again, so a failed send is retried on the next tick (msg-15797 advisory 7).
An undelivered notice survives a later activation: the stored state for the old activation is
kept, and its notice reported, until it is marked delivered; only then does the state move to
the latest activation, which is read again from the tick history (round 1 Obj-1-4 fix_cut).

The tick never raises out of ``main``: any failure is one summary line with an exception class
name and exit 1, and the sweep goes on.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

#: Same name as ``attach_gate.ATTACH_REVIEWS_FILENAME``; ``attach_gate`` is imported lazily below
#: because importing it first (``python -m ...attach_tick``) closes an import cycle through
#: ``pr_review`` (pinned by ``tests/test_naysayer_attach_tick.py::test_reviews_filename_matches``).
ATTACH_REVIEWS_FILENAME = "attach-reviews.jsonl"
ATTACH_EFFECTIVE_FILENAME = "attach-effective.jsonl"
ATTACH_NOTICE_FILENAME = "attach-notice.json"
ATTACH_ENV_VAR = "MINDWIRE_NAYSAYER_GATING__ATTACH__ENABLED"
DEADLINE = timedelta(days=14)
REVIEW_THRESHOLD = 50
REPORT_THREAD = "T-naysayer-reads-the-repo-read-only"


def parse_at(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Every line of ``path`` that parses as a JSON object; a missing file is empty."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    out: list[dict[str, Any]] = []
    for raw in text.splitlines():
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def effective_source(environ: Mapping[str, str]) -> str:
    """``env:<name>`` when the override variable is set in this process, else ``file``."""
    for name in environ:
        if name.upper() == ATTACH_ENV_VAR:
            return f"env:{name}"
    return "file"


def append_tick(path: Path, *, at: datetime, enabled: bool, source: str) -> None:
    line = json.dumps(
        {"at": at.isoformat(), "attach_enabled": enabled, "source": source}, sort_keys=True
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    # An interrupted earlier write can leave a last line with no newline; start a new record so
    # this one is not glued onto the fragment (round 1 Obj-1-5). Pinned by
    # ``tests/test_naysayer_attach_tick.py::test_partial_last_line_does_not_swallow_next_tick``.
    lead = ""
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            if fh.tell() > 0:
                fh.seek(-1, os.SEEK_END)
                if fh.read(1) != b"\n":
                    lead = "\n"
    except FileNotFoundError:
        pass
    with path.open("a", encoding="utf-8") as fh:
        fh.write(lead + line + "\n")


def activation_time(ticks: Iterable[Mapping[str, Any]]) -> datetime | None:
    """The latest activation in the tick history, or ``None`` when there has been none.

    The first ``true`` line of a history with no earlier line counts (Obj-27-1 fix_cut); after
    that only a ``false`` -> ``true`` change does. Pinned by
    ``tests/test_naysayer_attach_tick.py::test_first_record_true_is_activation`` and
    ``tests/test_naysayer_attach_tick.py::test_only_false_to_true_reactivates``.
    """
    prev: bool | None = None
    act: datetime | None = None
    for t in ticks:
        at = parse_at(t.get("at"))
        enabled = t.get("attach_enabled")
        if at is None or not isinstance(enabled, bool):
            continue
        if enabled and prev is not True:
            act = at
        prev = enabled
    return act


def counted_verdicts(
    reviews: Iterable[Mapping[str, Any]],
) -> dict[tuple[str, int, str], dict[str, Any]]:
    """:func:`~.attach_gate.current_verdicts`, imported here so no caller closes the cycle."""
    from spirrow_mindwire.naysayer import pr_review  # noqa: F401  (loads attach_gate via its cycle)
    from spirrow_mindwire.naysayer.attach_gate import current_verdicts

    return current_verdicts(reviews)


def is_after(verdict: Mapping[str, Any], activation: datetime) -> bool:
    """A counted verdict posted at or after ``activation`` for which the driver loaded
    ``attach_enabled=true``. The one eligibility rule for both the tick's 50-review count and
    the report's *after* period (round 1 Obj-1-1); ``attached`` plays no part, so an enabled
    fallback review counts. Pinned by
    ``tests/test_naysayer_attach_tick.py::test_disabled_verdict_does_not_count_toward_threshold``.
    """
    at = parse_at(verdict.get("at"))
    return at is not None and at >= activation and verdict.get("attach_enabled") is True


def eligible_review_times(
    reviews: Iterable[Mapping[str, Any]], activation: datetime
) -> list[datetime]:
    """Posting times of the counted verdicts at or after ``activation``, oldest first.

    Eligible is :func:`is_after`.
    """
    times: list[datetime] = []
    for line in counted_verdicts(reviews).values():
        at = parse_at(line.get("at"))
        if at is not None and is_after(line, activation):
            times.append(at)
    return sorted(times)


@dataclass(frozen=True)
class NoticeState:
    activation: datetime
    crossed_at: datetime | None = None
    crossed_by: str | None = None
    notified_at: datetime | None = None

    def to_json(self) -> str:
        def iso(d: datetime | None) -> str | None:
            return d.isoformat() if d is not None else None

        return json.dumps(
            {
                "activation": iso(self.activation),
                "crossed_at": iso(self.crossed_at),
                "crossed_by": self.crossed_by,
                "notified_at": iso(self.notified_at),
            },
            sort_keys=True,
        )


def load_state(path: Path) -> NoticeState | None:
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None
    if not isinstance(obj, dict):
        return None
    activation = parse_at(obj.get("activation"))
    if activation is None:
        return None
    crossed_by = obj.get("crossed_by")
    return NoticeState(
        activation=activation,
        crossed_at=parse_at(obj.get("crossed_at")),
        crossed_by=crossed_by if isinstance(crossed_by, str) else None,
        notified_at=parse_at(obj.get("notified_at")),
    )


def save_state(path: Path, state: NoticeState) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(state.to_json() + "\n", encoding="utf-8")
    os.replace(tmp, path)


def keeps_stored_crossing(prior: NoticeState | None, activation: datetime) -> bool:
    """Whether :func:`evaluate` returns ``prior`` unchanged: it has a crossing, and it is for
    ``activation`` or not yet delivered. The one rule both :func:`evaluate` and :func:`run_tick`
    (which then skips the review history) use (round 2 advisory 4)."""
    return (
        prior is not None
        and prior.crossed_at is not None
        and (prior.activation == activation or prior.notified_at is None)
    )


def evaluate(
    prior: NoticeState | None,
    activation: datetime,
    review_times: Sequence[datetime],
    now: datetime,
) -> NoticeState:
    """The notice state for ``activation`` at ``now``; a stored crossing is never moved.

    A state kept for another activation is kept unchanged while its crossing is undelivered
    (round 1 Obj-1-4), and replaced once it is delivered or has not crossed, so an old marker
    never suppresses a later period. Pinned by
    ``tests/test_naysayer_attach_tick.py::test_rerun_after_crossing_keeps_deadline``,
    ``tests/test_naysayer_attach_tick.py::test_new_activation_resets_marker`` and
    ``tests/test_naysayer_attach_tick.py::test_undelivered_notice_survives_reactivation``.
    """
    if keeps_stored_crossing(prior, activation):
        assert prior is not None
        return prior
    state = prior if prior is not None and prior.activation == activation else None
    if state is None:
        state = NoticeState(activation=activation)
    if state.crossed_at is not None:
        return state
    deadline = activation + DEADLINE
    candidates: list[tuple[datetime, str]] = []
    if now >= deadline:
        candidates.append((deadline, "deadline"))
    if len(review_times) >= REVIEW_THRESHOLD:
        nth = review_times[REVIEW_THRESHOLD - 1]
        if nth <= now:
            candidates.append((nth, "reviews"))
    if not candidates:
        return state
    crossed_at, crossed_by = min(candidates)
    return NoticeState(activation, crossed_at, crossed_by, None)


def notice_text(state: NoticeState) -> str:
    assert state.crossed_at is not None
    return (
        f"attach report due — the naysayer code-attachment observation period that started "
        f"{state.activation.isoformat()} reached its {state.crossed_by} threshold at "
        f'{state.crossed_at.isoformat()}. Post "attach report due" in {REPORT_THREAD}, '
        f"ending NEXT: Bohr."
    )


def run_tick(state_dir: Path, *, enabled: bool, source: str, now: datetime) -> dict[str, Any]:
    """Append the tick line, update the notice state, and return the summary the wrapper logs.

    ``notice`` is set while a crossing is stored and not yet marked delivered. Pinned by
    ``tests/test_naysayer_attach_tick.py::test_failed_send_is_retried_with_same_crossing``.
    """
    effective = state_dir / ATTACH_EFFECTIVE_FILENAME
    append_tick(effective, at=now, enabled=enabled, source=source)
    summary: dict[str, Any] = {
        "result": "ok",
        "attach_enabled": enabled,
        "source": source,
        "activation": None,
        "crossed_at": None,
        "crossed_by": None,
        "notified": False,
        "notice": None,
    }
    activation = activation_time(read_jsonl(effective))
    if activation is None:
        return summary
    state_path = state_dir / ATTACH_NOTICE_FILENAME
    prior = load_state(state_path)
    # A crossing already stored for the state evaluate keeps is never moved, so the review
    # history is not read for it (round 1 advisory 7); ``eligible_reviews`` is then ``None``.
    keeps_crossing = keeps_stored_crossing(prior, activation)
    times: list[datetime] | None = None
    if not keeps_crossing:
        times = eligible_review_times(read_jsonl(state_dir / ATTACH_REVIEWS_FILENAME), activation)
    state = evaluate(prior, activation, times or [], now)
    if state != prior:
        save_state(state_path, state)
    # ``activation`` names the state reported (the one ``mark-notified`` must name); while an
    # older undelivered notice is kept it differs from ``latest_activation``.
    summary.update(
        activation=state.activation.isoformat(),
        latest_activation=activation.isoformat(),
        eligible_reviews=len(times) if times is not None else None,
        crossed_at=state.crossed_at.isoformat() if state.crossed_at else None,
        crossed_by=state.crossed_by,
        notified=state.notified_at is not None,
    )
    if state.crossed_at is not None and state.notified_at is None:
        summary["notice"] = notice_text(state)
    return summary


def mark_notified(state_dir: Path, *, activation: str, now: datetime) -> bool:
    """Record delivery for ``activation``; ``False`` (nothing written) for any other state."""
    state_path = state_dir / ATTACH_NOTICE_FILENAME
    state = load_state(state_path)
    act = parse_at(activation)
    if state is None or act is None or state.activation != act or state.crossed_at is None:
        return False
    if state.notified_at is None:
        save_state(
            state_path,
            NoticeState(state.activation, state.crossed_at, state.crossed_by, now),
        )
    return True


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="attach_tick")
    sub = parser.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("tick")
    t.add_argument("--config", type=Path, default=None)
    m = sub.add_parser("mark-notified")
    m.add_argument("--config", type=Path, default=None)
    m.add_argument("--activation", required=True)
    args = parser.parse_args(argv)
    try:
        from spirrow_mindwire.config import load_settings

        settings = load_settings(args.config)
        state_dir = settings.paths.data_dir / "state"
        now = datetime.now(UTC)
        if args.cmd == "tick":
            summary = run_tick(
                state_dir,
                enabled=settings.naysayer_gating.attach.enabled,
                source=effective_source(os.environ),
                now=now,
            )
        else:
            ok = mark_notified(state_dir, activation=args.activation, now=now)
            summary = {"result": "ok" if ok else "no_match"}
    except Exception as exc:  # one summary line, never a traceback into the sweep log
        print(json.dumps({"result": "error", "error_class": type(exc).__name__}))
        return 1
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
