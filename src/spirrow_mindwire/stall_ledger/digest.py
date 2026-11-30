"""D-16d-2: the stall section of the daily digest -- render, then ack what was delivered.

Spec: T-stalled-pr-has-no-detector msg-10257 §2-§4, as amended by msg-10259 (Obj-8-1..8-5) and
msg-10261 (Obj-9-1..9-3); accepted at msg-10262.

**Two steps, two writers.** :func:`render` reads the ledger store, the notice state and the newest
heartbeat line, and returns the message text and the list of records it put in that text. It
writes nothing. The wrapper (``deploy/lib/StallDigest.ps1``) posts the text as its own Discord
message and calls :func:`ack` with that list ONLY when the post landed. :func:`ack` is the only
writer of the notice state file (:data:`STATE_FILENAME`), which is a different file from the
ledger store: the tick never reads or writes it, and this module never writes the store, so
neither can lose the other's update (Obj-8-2).

**Who reads it, and what happens when it does not arrive.** The reader is the digest's human
reader on the Discord webhook the daily digest already uses (no chatroom thread is posted to, so
OBL-CHATROOM-PRODUCER-READER-SURFACE's thread fallback does not arise). A post that fails, an ack
that fails and an ack that cannot take its lock all leave the notice state where it was, so the
same records are candidates again at the next digest: a failure repeats a notice, it never drops
one.

**Which records are candidates** (Obj-8-1, Obj-9-2). Notice state is per record,
``(key, stall_epoch_start)`` -- a record that closed and opened again is a new record. A candidate
is an open record that was never noticed (``first``; on the first run that is every open record),
or one that crossed a new :data:`MILESTONE` since it was last shown (``milestone``). Two boxes are
counted and never listed: a ``T-pr-review-*`` ``no_next`` thread whose PR the latest tick's
complete listing does not hold (``pr_gone``), and one whose repository the tick does not list at
all (``pr_state_unknown``). A ``T-pr-review-*`` thread whose repository's listing was NOT complete
on the latest tick is an ordinary C line: an earlier ``pr_gone`` is never carried over
(Obj-8-4; the store keeps the latest tick's listing only, ``store.PR_LISTING_KEY``).

**Order** (Obj-9-1, Obj-9-3): group first -- :data:`GROUP_ORDER`, then any group not in it --
then ``first`` before ``milestone``, then the oldest ``stall_epoch_start`` first. So a flood of new
C lines cannot push out an A, ``not_thread`` or D line. Within one group a ``first`` still goes
before a ``milestone``, so a steady stream of new C can keep deferring C's milestone lines; they
are not lost -- the omission line counts them.

**Size** (Obj-8-3). The whole message is held to ``budget`` (the wrapper passes ``$DigestBudget``,
measured as PowerShell measures ``.Length``: UTF-16 code units). The fixed part -- the warnings,
the per-group counts, the count-only boxes, and room for the omission line -- is laid out first;
the record lines fill what is left, in order, and stop at the first that does not fit. A record
that does not fit is not acked, so it stays a candidate. If the fixed part alone exceeds the
budget the result is ``degraded``: the wrapper sends ``New-DegradedDigestMessage`` and nothing is
acked.

**What ack writes** (Obj-9-2). Each delivered entry carries ``kind`` and ``milestone`` as they were
at render time, and ack writes exactly those -- it computes nothing from its own clock except
``first_notified_at``. A record rendered at 6d23h59m and acked after 7d keeps ``last_milestone=0``
and comes back as its 7-day milestone at the next digest.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from spirrow_mindwire.stall_ledger.heartbeat import T_HEARTBEAT
from spirrow_mindwire.stall_ledger.report import NOT_THREAD, build_report, read_store_readonly
from spirrow_mindwire.stall_ledger.store import PR_LISTING_KEY, utc_iso

STATE_FILENAME = "stall_digest_state.json"
STATE_LOCK_FILENAME = "stall_digest_state.lock"
STATE_SCHEMA_VERSION = 1

#: The streak interval: an open record is shown again each time it crosses a multiple of this.
MILESTONE = timedelta(days=7)

#: Group priority (msg-10261 Obj-9-1). A group not in this tuple goes after all of them.
GROUP_ORDER: tuple[str, ...] = ("A", NOT_THREAD, "D", "C", "B")

#: The longest id a record line shows; a longer one is cut and ends in ``…``.
ID_MAX = 80

KIND_FIRST = "first"
KIND_MILESTONE = "milestone"

PR_GONE = "pr_gone"
PR_STATE_UNKNOWN = "pr_state_unknown"
PR_LISTING_INCOMPLETE = "pr_listing_incomplete"
PR_OPEN = "pr_open"

_PR_REVIEW_RE = re.compile(r"T-pr-review-(?P<repo>.+)-(?P<number>\d+)")


def message_length(text: str) -> int:
    """The length PowerShell's ``.Length`` reports: UTF-16 code units."""
    return len(text.encode("utf-16-le")) // 2


def _parse_ts(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return value if value.tzinfo is not None else None


def notice_id(key: str, epoch: str) -> str:
    return f"{key}@{epoch}"


# ─── pr_gone (msg-10259 Obj-8-4) ───────────────────────────────────────────────────────


def pr_review_state(key: str, pr_listing: Mapping[str, Any]) -> str | None:
    """What the latest tick's listing says about a ``T-pr-review-<repo>-<n>`` thread.

    ``None`` when ``key`` is not such a thread. ``pr_state_unknown`` when no listed repository has
    that name (the tick does not list it); ``pr_listing_incomplete`` when it does but that listing
    was not complete, or when two listed repositories share the name (the id cannot say which);
    ``pr_open`` / ``pr_gone`` from a complete listing.
    """
    _, _, identifier = key.partition(":")
    thread_id = identifier.rpartition("/")[2]
    match = _PR_REVIEW_RE.fullmatch(thread_id)
    if match is None:
        return None
    repo_lower = match["repo"].lower()
    number = int(match["number"])
    found = [
        value
        for repo, value in pr_listing.items()
        if isinstance(repo, str) and repo.rpartition("/")[2].lower() == repo_lower
    ]
    if not found:
        return PR_STATE_UNKNOWN
    if len(found) > 1:
        return PR_LISTING_INCOMPLETE
    entry = found[0]
    if not isinstance(entry, Mapping) or entry.get("complete") is not True:
        return PR_LISTING_INCOMPLETE
    open_numbers = entry.get("open")
    if not isinstance(open_numbers, list):
        return PR_LISTING_INCOMPLETE
    return PR_OPEN if number in open_numbers else PR_GONE


# ─── Notice state ──────────────────────────────────────────────────────────────────────


def load_state(path: Path) -> tuple[dict[str, dict[str, Any]], str]:
    """``(notified, status)``; ``status`` is ``ok`` / ``absent`` / ``corrupt``.

    A corrupt file reads as "nothing noticed yet" -- every open record is shown again, the loud
    side -- and the render says so.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, "absent"
    except (OSError, ValueError):
        return {}, "corrupt"
    if not isinstance(data, dict) or not isinstance(data.get("notified"), dict):
        return {}, "corrupt"
    notified = {k: v for k, v in data["notified"].items() if isinstance(v, dict)}
    return notified, "ok"


def _last_milestone(entry: Mapping[str, Any]) -> int:
    value = entry.get("last_milestone")
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


# ─── Heartbeat ─────────────────────────────────────────────────────────────────────────


def latest_heartbeat(logs_dir: Path) -> dict[str, Any] | None:
    """The newest ``heartbeat`` line that carries ``evaluated_at``, from the two newest logs.

    The tick writes ``<data-dir>/logs/stall-ledger-YYYY-MM-DD.jsonl`` (one file a UTC day); a
    ``tick_skipped=locked`` line has no ``evaluated_at`` and is passed over.
    """
    try:
        files = sorted(logs_dir.glob("stall-ledger-*.jsonl"), reverse=True)[:2]
    except OSError:
        return None
    for path in files:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for raw in reversed(lines):
            raw = raw.strip()
            if not raw.startswith("{"):
                continue
            try:
                line = json.loads(raw)
            except ValueError:
                continue
            if (
                isinstance(line, dict)
                and line.get("kind") == "heartbeat"
                and _parse_ts(line.get("evaluated_at")) is not None
            ):
                return line
    return None


# ─── Render ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Candidate:
    group: str
    key: str
    epoch: str
    kind: str
    milestone: int
    age: timedelta | None

    def sort_key(self) -> tuple[int, int, int, float, str]:
        rank = GROUP_ORDER.index(self.group) if self.group in GROUP_ORDER else len(GROUP_ORDER)
        start = _parse_ts(self.epoch)
        # An unparseable start sorts after every parseable one of its kind (still listed).
        unparsed, when = (0, start.timestamp()) if start is not None else (1, 0.0)
        return (rank, 0 if self.kind == KIND_FIRST else 1, unparsed, when, self.key)

    def line(self) -> str:
        _, sep, rest = self.key.partition(":")
        shown = rest if sep and self.key.startswith("thread:") else self.key
        if len(shown) > ID_MAX:
            shown = shown[: ID_MAX - 1] + "…"
        days = f"{self.age.days}d" if self.age is not None else "?d"
        return f"{self.group} {shown} {days}"

    def ack_entry(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "epoch": self.epoch,
            "kind": self.kind,
            "milestone": self.milestone,
        }


@dataclass(frozen=True)
class RenderResult:
    text: str | None
    degraded: bool
    posted: tuple[Candidate, ...]
    omitted_first: int
    omitted_milestone: int
    open_total: int

    def to_json(self) -> dict[str, Any]:
        return {
            "kind": "stall_digest",
            "degraded": self.degraded,
            "text": self.text,
            "length": message_length(self.text) if self.text is not None else 0,
            "open_total": self.open_total,
            "posted": [c.ack_entry() for c in self.posted],
            "omitted_first": self.omitted_first,
            "omitted_milestone": self.omitted_milestone,
        }


def _omission_line(total: int, first: int, milestone: int) -> str:
    return f"…ほか {total} 件 (未通知 {first} / 節目 {milestone})"


def _health_lines(
    *,
    heartbeat: Mapping[str, Any] | None,
    now: datetime,
    store_state: str,
    notice_status: str,
    lock_present: bool,
    incomplete_repos: Sequence[str],
) -> tuple[list[str], str]:
    """``(warnings, status_line)``. Warnings go first in the message (msg-10257 §2 health)."""
    warnings: list[str] = []
    if heartbeat is None:
        warnings.append("⚠ ledger が止まっている可能性: heartbeat が見つかりません")
        status = "ledger: heartbeat なし"
    else:
        at = _parse_ts(heartbeat.get("evaluated_at"))
        assert at is not None  # latest_heartbeat only returns lines that carry it
        hours = (now - at).total_seconds() / 3600
        state = heartbeat.get("state")
        if now - at > T_HEARTBEAT:
            warnings.append(f"⚠ ledger が止まっている: 最後の heartbeat は {hours:.1f}h 前")
        status = f"ledger: state={state} · heartbeat {hours:.1f}h 前"
    if not store_state.startswith("schema_version="):
        warnings.append(f"⚠ ledger store を読めません ({store_state})")
    if incomplete_repos:
        warnings.append(
            "⚠ PR listing 不完全: " + ", ".join(incomplete_repos) + " — その PR-review は C で表示"
        )
    if notice_status == "corrupt":
        warnings.append("⚠ 通知状態ファイルが読めません — 全件を未通知として扱います")
    if lock_present:
        warnings.append(
            f"⚠ ack ロックが残っています ({STATE_LOCK_FILENAME}) — 通知状態が進みません"
        )
    return warnings, status


def render(
    *,
    envelope: Mapping[str, Any] | None,
    store_state: str,
    notified: Mapping[str, Mapping[str, Any]],
    notice_status: str,
    heartbeat: Mapping[str, Any] | None,
    lock_present: bool,
    now: datetime,
    budget: int,
) -> RenderResult:
    """The stall message and the records it shows (module docstring). Pure."""
    report = build_report(envelope, store_state=store_state)
    pr_listing_raw = (envelope or {}).get(PR_LISTING_KEY)
    pr_listing: Mapping[str, Any] = pr_listing_raw if isinstance(pr_listing_raw, Mapping) else {}

    candidates: list[Candidate] = []
    counts: dict[str, int] = {}
    boxes: dict[str, list[str]] = {PR_GONE: [], PR_STATE_UNKNOWN: []}
    incomplete: set[str] = set()
    open_total = 0
    for group, entries in report["open_records_by_group"].items():
        counts[group] = len(entries)
        for entry in entries:
            open_total += 1
            key = entry["key"]
            raw_epoch = entry.get(
                "first_detected_at" if entry.get("quarantined") else "stall_epoch_start"
            )
            epoch = raw_epoch if isinstance(raw_epoch, str) else ""
            if group == "C" and entry.get("detail") == "no_next":
                state = pr_review_state(key, pr_listing)
                if state in boxes:
                    boxes[state].append(epoch)
                    continue
                if state == PR_LISTING_INCOMPLETE:
                    _, _, ident = key.partition(":")
                    incomplete.update(_incomplete_repos(ident, pr_listing))
            start = _parse_ts(epoch)
            age = now - start if start is not None else None
            reached = age // MILESTONE if age is not None and age >= timedelta(0) else 0
            seen = notified.get(notice_id(key, epoch))
            if seen is None:
                kind = KIND_FIRST
            elif reached > _last_milestone(seen):
                kind = KIND_MILESTONE
            else:
                continue
            candidates.append(Candidate(group, key, epoch, kind, reached, age))
    candidates.sort(key=Candidate.sort_key)

    warnings, status = _health_lines(
        heartbeat=heartbeat,
        now=now,
        store_state=store_state,
        notice_status=notice_status,
        lock_present=lock_present,
        incomplete_repos=sorted(incomplete),
    )
    others = sorted(g for g in counts if g not in GROUP_ORDER)
    count_line = "開いている記録: " + " ".join(
        f"{g}={counts.get(g, 0)}" for g in (*GROUP_ORDER, *others)
    )
    fixed = [
        *warnings,
        f"MindWire stall ledger ({now.strftime('%Y-%m-%d %H:%MZ')}) — {status}",
        count_line,
    ]
    box_starts = [s for s in boxes[PR_GONE] + boxes[PR_STATE_UNKNOWN] if s]
    if boxes[PR_GONE] or boxes[PR_STATE_UNKNOWN]:
        oldest = min(box_starts, key=lambda s: _parse_ts(s) or now) if box_starts else "?"
        fixed.append(
            f"T-pr-review no_next (行に出さない): PR なし {len(boxes[PR_GONE])} / "
            f"PR 状態不明 {len(boxes[PR_STATE_UNKNOWN])} / 最古 {oldest}"
        )

    n = len(candidates)
    reserve = 1 + message_length(_omission_line(n, n, n)) if n else 0
    if message_length("\n".join(fixed)) + reserve > budget:
        return RenderResult(None, True, (), 0, 0, open_total)

    shown: list[Candidate] = []
    lines = list(fixed)
    used = message_length("\n".join(lines))
    for cand in candidates:
        extra = 1 + message_length(cand.line())
        if used + extra + reserve > budget:
            break
        lines.append(cand.line())
        used += extra
        shown.append(cand)
    rest = candidates[len(shown) :]
    omitted_first = sum(1 for c in rest if c.kind == KIND_FIRST)
    omitted_milestone = len(rest) - omitted_first
    if rest:
        lines.append(_omission_line(len(rest), omitted_first, omitted_milestone))
    text = "\n".join(lines)
    assert message_length(text) <= budget
    return RenderResult(text, False, tuple(shown), omitted_first, omitted_milestone, open_total)


def _incomplete_repos(identifier: str, pr_listing: Mapping[str, Any]) -> list[str]:
    match = _PR_REVIEW_RE.fullmatch(identifier.rpartition("/")[2])
    if match is None:
        return []
    repo_lower = match["repo"].lower()
    return [
        r for r in pr_listing if isinstance(r, str) and r.rpartition("/")[2].lower() == repo_lower
    ]


def render_from_dir(state_dir: Path, logs_dir: Path, *, now: datetime, budget: int) -> RenderResult:
    envelope, store_state = read_store_readonly(state_dir / "stall-ledger.json")
    notified, notice_status = load_state(state_dir / STATE_FILENAME)
    return render(
        envelope=envelope,
        store_state=store_state,
        notified=notified,
        notice_status=notice_status,
        heartbeat=latest_heartbeat(logs_dir),
        lock_present=(state_dir / STATE_LOCK_FILENAME).exists(),
        now=now,
        budget=budget,
    )


# ─── Ack ───────────────────────────────────────────────────────────────────────────────


class AckLockHeldError(RuntimeError):
    """Another ack holds (or a crashed one left) the lock; nothing was written."""


def _valid_entry(raw: object) -> tuple[str, str, str, int] | None:
    if not isinstance(raw, Mapping):
        return None
    key, epoch, kind, milestone = (
        raw.get("key"),
        raw.get("epoch"),
        raw.get("kind"),
        raw.get("milestone"),
    )
    if not isinstance(key, str) or not key or not isinstance(epoch, str):
        return None
    if kind not in (KIND_FIRST, KIND_MILESTONE):
        return None
    if not isinstance(milestone, int) or isinstance(milestone, bool) or milestone < 0:
        return None
    return key, epoch, kind, milestone


def _open_ids(envelope: Mapping[str, Any]) -> set[str]:
    ids: set[str] = set()
    records = envelope.get("records")
    if isinstance(records, Mapping):
        for key, raw in records.items():
            epoch = raw.get("stall_epoch_start") if isinstance(raw, Mapping) else None
            ids.add(notice_id(key, epoch if isinstance(epoch, str) else ""))
    quarantined = envelope.get("quarantined_records")
    if isinstance(quarantined, Mapping):
        for key, raw in quarantined.items():
            epoch = raw.get("first_detected_at") if isinstance(raw, Mapping) else None
            ids.add(notice_id(key, epoch if isinstance(epoch, str) else ""))
    return ids


def ack(state_dir: Path, entries: Sequence[object], *, now: datetime) -> dict[str, Any]:
    """Write the delivered entries into the notice state (module docstring).

    Takes :data:`STATE_LOCK_FILENAME` by exclusive create and raises :class:`AckLockHeldError`
    if it exists. Prunes ids that are no longer open in the store before writing; a store that
    cannot be read prunes nothing. Writes a temp file and renames it over the state.
    """
    state_dir.mkdir(parents=True, exist_ok=True)
    lock = state_dir / STATE_LOCK_FILENAME
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        raise AckLockHeldError(str(lock)) from exc
    try:
        os.write(fd, json.dumps({"pid": os.getpid(), "at": utc_iso(now)}).encode("ascii"))
        os.close(fd)
        fd = -1
        path = state_dir / STATE_FILENAME
        notified, status = load_state(path)
        applied = invalid = 0
        for raw in entries:
            parsed = _valid_entry(raw)
            if parsed is None:
                invalid += 1
                continue
            # ``kind`` was validated; the write is the same for both: a record not in the state
            # (a first notice, or a milestone after the state was lost) gets ``first_notified_at``.
            key, epoch, _kind, milestone = parsed
            nid = notice_id(key, epoch)
            seen = notified.get(nid)
            if seen is None:
                notified[nid] = {
                    "key": key,
                    "epoch": epoch,
                    "first_notified_at": utc_iso(now),
                    "last_milestone": milestone,
                }
            else:
                # Never move a milestone back (an ack file older than the last one).
                seen["last_milestone"] = max(_last_milestone(seen), milestone)
            applied += 1
        envelope, _ = read_store_readonly(state_dir / "stall-ledger.json")
        pruned = 0
        if envelope is not None:
            open_ids = _open_ids(envelope)
            for nid in [k for k in notified if k not in open_ids]:
                del notified[nid]
                pruned += 1
        data = {"schema_version": STATE_SCHEMA_VERSION, "notified": dict(sorted(notified.items()))}
        tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}-{secrets.token_hex(4)}")
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        return {
            "kind": "stall_digest_ack",
            "applied": applied,
            "invalid": invalid,
            "pruned": pruned,
            "previous_state": status,
            "store_read": envelope is not None,
        }
    finally:
        if fd >= 0:
            os.close(fd)
        with contextlib.suppress(FileNotFoundError):
            lock.unlink()


__all__ = [
    "GROUP_ORDER",
    "KIND_FIRST",
    "KIND_MILESTONE",
    "MILESTONE",
    "PR_GONE",
    "PR_LISTING_INCOMPLETE",
    "PR_OPEN",
    "PR_STATE_UNKNOWN",
    "STATE_FILENAME",
    "STATE_LOCK_FILENAME",
    "AckLockHeldError",
    "Candidate",
    "RenderResult",
    "ack",
    "latest_heartbeat",
    "load_state",
    "message_length",
    "pr_review_state",
    "render",
    "render_from_dir",
]
