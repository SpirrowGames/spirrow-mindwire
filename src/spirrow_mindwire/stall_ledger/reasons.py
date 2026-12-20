"""Why a unit is stopped and what clears it -- or "理由不明" / "次の一手: 不明" when nothing says.

Spec: T-unified-stop-watchdog (Takahito, 2026-11-30): "拾ったら必ず通知する。
理由が分かればその理由を、分からなければ「理由不明」と明記して出す".

The watchdog does not need to know a stop's cause to detect it (the predicate is "needs an
actor, no motion for N"); this module only labels it, from the conductor's own state files. It
reads, never writes, and never raises: a file it cannot read just contributes nothing. It only
picks :data:`~.playbook.PLAYBOOK` codes; the words and the next steps are in the playbook.

Sources, all under ``<data-dir>/state`` (written by the conductor wrapper):

* ``quarantine.json`` -- ``project/thread`` -> the quarantine entry (class, exit, stop reason).
* ``retry-pending.json`` -- ``pending`` -> ``project/thread`` -> the failed run awaiting its retry.
* ``dirty-clones.json`` -- repo key -> ``{repo_dir, reason, since, detail}`` of a parked clone.
* ``head_skip.json`` -- thread id -> the sweep's last decision (``terminal_stop_reason``,
  ``launches_same_head``, ``last_launch_at``).
* ``conductor-inflight.json`` -- run id -> ``{key, started_at}`` of a role run in progress.
* ``spawn-refused.json`` -- ``project/thread`` -> the launch deferral of a spawn refused before
  start (``first_at``, ``next_at``, ``attempts``, ``role``, ``exc_type``, ``detail``).
* ``launch-deferred.json`` -- ``thread:<project/thread>`` / ``host:<cause>`` -> a launch the sweep
  holds back (``cause``, ``since``, ``last_at``, ``detail``; T-unified-stop-watchdog PR-2b).

and the head cache of the ledger store (the head's group and detail), and the sweep scope.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from spirrow_mindwire.conductor.session_board import (
    HOLDER_LOCAL_ALIVE,
    HOLDER_LOCAL_DEAD,
    HOLDER_UNKNOWN,
    ClaimVerdict,
)
from spirrow_mindwire.stall_ledger.playbook import (
    PLAYBOOK,
    UNKNOWN_REASON,
    Diagnosis,
    Finding,
    detail_words,
    diagnose,
)
from spirrow_mindwire.stall_ledger.scope import LoopScope

UNKNOWN = UNKNOWN_REASON

#: Detail of a head (``heads.HeadClass.detail``) -> its playbook code.
_HEAD_DETAIL: dict[str, str] = {
    "no_next": "head_no_next",
    "field_body_mismatch": "head_field_body_mismatch",
    "refused_terminal_form": "head_refused_terminal_form",
    "legacy_none_after_cutoff": "head_legacy_none",
    "operator_retired": "head_operator_retired",
    "head_missing": "head_missing",
    "head_malformed": "head_malformed",
}

#: ``head_skip.json`` ``terminal_stop_reason`` -> its playbook code.
_TERMINAL: dict[str, str] = {
    "no_progress_to_human": "park_no_progress",
    "stalled_to_human": "park_stalled",
    "no_handoff_to_human": "park_no_handoff",
    "self_handoff_to_human": "park_self_handoff",
    "malformed_handoff": "park_malformed",
}

#: Where a reader looks when nothing explains a thread's stop.
_THREAD_FILES = "state/head_skip.json・state/conductor-inflight.json・logs/conductor-<日付>.log"


@dataclass(frozen=True)
class StateFiles:
    quarantine: Mapping[str, Any]
    retry_pending: Mapping[str, Any]
    dirty_clones: Mapping[str, Any]
    head_skip: Mapping[str, Any]
    inflight: Mapping[str, Any]
    #: ``state/spawn-refused.json`` (T-naysayer-attestation-preflight-counts-toward-stall).
    spawn_refused: Mapping[str, Any] = field(default_factory=dict)
    #: ``state/launch-deferred.json`` (T-unified-stop-watchdog PR-2b).
    launch_deferred: Mapping[str, Any] = field(default_factory=dict)


def _read(path: Path) -> Mapping[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig") or "{}")
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def load_state_files(state_dir: Path) -> StateFiles:
    retry = _read(state_dir / "retry-pending.json")
    pending = retry.get("pending") if isinstance(retry.get("pending"), dict) else {}
    return StateFiles(
        quarantine=_read(state_dir / "quarantine.json"),
        retry_pending=pending or {},
        dirty_clones=_read(state_dir / "dirty-clones.json"),
        head_skip=_read(state_dir / "head_skip.json"),
        inflight=_read(state_dir / "conductor-inflight.json"),
        spawn_refused=_read(state_dir / "spawn-refused.json"),
        launch_deferred=_read(state_dir / "launch-deferred.json"),
    )


def _norm_dir(path: str) -> str:
    return path.replace("\\", "/").rstrip("/").casefold()


def _head_finding(detail: str) -> Finding:
    code = _HEAD_DETAIL.get(detail)
    if code is not None:
        return Finding(code)
    if detail == "none_stop_absent":
        return Finding("head_none_without_stop")
    if detail.startswith("none_stop_"):
        return Finding("head_none_stop_unreadable", {"detail": detail_words(detail)})
    if detail.startswith("blocked_on_"):
        return Finding("head_blocked_on_malformed", {"detail": detail_words(detail)})
    return Finding("head_unreadable", {"detail": detail_words(detail)})


def deferral_applies(row: Mapping[str, Any], head: Mapping[str, Any] | None) -> bool:
    """Does a thread's ``launch-deferred.json`` row still explain it? Not once the thread's head
    has moved past the head it was held back on (PR #640 gate rounds 1-2): that reason is old.
    A row or a head without the msg id cannot be compared, and still applies."""
    at = row.get("head")
    current = head.get("last_msg_id") if head is not None else None
    return not at or current is None or current == at


def deferred_finding(entry: Mapping[str, Any]) -> Finding:
    """The finding of one ``launch-deferred.json`` row (a thread's or the whole sweep's)."""
    cause = str(entry.get("cause") or "")
    params = {"detail": entry.get("detail") or "-", "since": entry.get("since"), "cause": cause}
    code = f"deferred_{cause}"
    return Finding(code if code in PLAYBOOK else "deferred_other", params)


def _quarantine(entry: Mapping[str, Any]) -> Finding:
    parts = [detail_words(entry.get("failure_class"))]
    if entry.get("stop_reason"):
        parts.append(detail_words(entry.get("stop_reason")))
    if entry.get("exit_code") is not None:
        parts.append(f"exit={entry.get('exit_code')}")
    return Finding("quarantined", {"words": ", ".join(parts)})


def explain_thread(
    project: str,
    thread_id: str,
    *,
    head: Mapping[str, Any] | None,
    files: StateFiles,
    scope: LoopScope,
    now: datetime,
    motion_at: str | None = None,
) -> Diagnosis:
    """The reason and next step of a stopped thread. Every cause that holds is named."""
    key = f"{project}/{thread_id}"
    found: list[Finding] = []
    if head is not None:
        group = head.get("group")
        detail = str(head.get("detail") or "")
        if group == "D" and head.get("trigger"):
            found.append(Finding("blocked_on_expired", {"trigger": head.get("trigger")}))
        elif group == "C":
            found.append(_head_finding(detail))
    entry = files.quarantine.get(key)
    if isinstance(entry, dict):
        found.append(_quarantine(entry))
    retry = files.retry_pending.get(key)
    if isinstance(retry, dict):
        error = retry.get("error_code") or retry.get("stop_reason")
        found.append(Finding("retry_pending", {"error": detail_words(error)}))
    clone = scope.clone_by_project.get(project)
    if clone is not None:
        for parked in files.dirty_clones.values():
            if isinstance(parked, dict) and _norm_dir(str(parked.get("repo_dir", ""))) == _norm_dir(
                clone
            ):
                params = {"why": detail_words(parked.get("reason")), "since": parked.get("since")}
                found.append(Finding("clone_dirty_for_thread", params))
    skip = files.head_skip.get(thread_id)
    if isinstance(skip, dict):
        terminal = str(skip.get("terminal_stop_reason") or "")
        if terminal:
            code = _TERMINAL.get(terminal)
            found.append(
                Finding(code)
                if code
                else Finding("park_other", {"terminal": detail_words(terminal)})
            )
    if isinstance(skip, dict):
        claim = claim_refusal_finding(skip.get("terminal_claim_refusal"), head)
        if claim is not None:
            found.append(claim)
    refused = files.spawn_refused.get(key)
    if isinstance(refused, dict):
        params = {
            "role": refused.get("role") or "?",
            "since": refused.get("first_at"),
            "next_at": refused.get("next_at"),
        }
        found.append(Finding("spawn_refused_thread", params))
    deferred = files.launch_deferred.get(f"thread:{key}")
    if isinstance(deferred, dict) and deferral_applies(deferred, head):
        found.append(deferred_finding(deferred))
    for run in files.inflight.values():
        if isinstance(run, dict) and run.get("key") == key:
            found.append(Finding("run_unfinished", {"started": run.get("started_at")}))
            break
    if not found and scope.registered and key not in scope.registered:
        found.append(Finding("not_in_sweep"))
    facts: list[str] = []
    if not found:
        launched = skip.get("last_launch_at") if isinstance(skip, dict) else None
        facts.append(f"最後の起動 {launched}" if launched else "起動の記録なし")
        if head is not None and head.get("last_msg_id"):
            facts.append(f"最後の msg {head.get('last_msg_id')} ({head.get('last_activity_at')})")
        if motion_at:
            facts.append(f"最後に動いた時刻 {motion_at}")
        facts.append("見る場所 " + _THREAD_FILES)
    return diagnose(found, unknown_facts=facts)


#: The refusal verdicts of ``conductor.session_board.ClaimVerdict`` (every value but ``clear``).
_REFUSAL_VERDICTS = frozenset(v.value for v in ClaimVerdict if v is not ClaimVerdict.CLEAR)


def claim_refusal_finding(refusal: object, head: Mapping[str, Any] | None) -> Finding | None:
    """The finding of a ``head_skip.json`` ``terminal_claim_refusal``, or ``None``.

    T-stall-ledger-shows-symptoms-not-roots (Bohr msg-12955 item 3, msg-12957 Obj-2-5). Used
    only while the refusal was recorded on the thread's current head (Obj-1-12): no head, no
    recorded head, or another head → ``None``; so is a verdict that is not a ``ClaimVerdict``
    refusal value. Another refusal verdict is ``park_claim_other``. On a duplicate the holders
    are sorted by uuid, every one is named with its class, and the code is chosen on the safe
    side first: any ``local_alive`` → ``park_claim_dup_alive``; else any ``unknown`` class, or no
    holder at all → ``park_claim_dup_unknown``; only when every holder is ``local_dead`` →
    ``park_claim_dup_dead``.
    Pinned by tests/test_claim_refusal_reason.py::test_holder_mix_picks_the_safe_step,
    ::test_refusal_on_another_head_is_not_used and
    ::test_a_stored_verdict_outside_the_refusal_vocabulary_is_not_shown.
    """
    if not isinstance(refusal, dict) or head is None:
        return None
    at = str(refusal.get("head_msg_id") or "")
    current = str(head.get("last_msg_id") or "")
    if not at or not current or at != current:
        return None
    verdict = str(refusal.get("verdict") or "")
    if verdict not in _REFUSAL_VERDICTS:
        return None
    if verdict != ClaimVerdict.DUPLICATE.value:
        return Finding("park_claim_other", {"verdict": detail_words(verdict)})
    raw = refusal.get("holders")
    holders = [
        (str(h.get("uuid") or "?"), str(h.get("class") or HOLDER_UNKNOWN))
        for h in (raw if isinstance(raw, list) else [])
        if isinstance(h, dict)
    ]
    holders.sort()
    classes = {klass for _, klass in holders}
    if HOLDER_LOCAL_ALIVE in classes:
        code = "park_claim_dup_alive"
    elif not holders or classes != {HOLDER_LOCAL_DEAD}:
        code = "park_claim_dup_unknown"
    else:
        code = "park_claim_dup_dead"
    words = "、".join(f"{uuid}: {klass}" for uuid, klass in holders) or "holder の記録なし"
    return Finding(code, {"holders": words})


def _pr_finding(note: str, identifier: str) -> Finding | None:
    code, _, param = note.partition(":")
    if code == "pr_unmergeable":
        return Finding(code, {"state": param or "?", "ref": identifier})
    return Finding(code, {"ref": identifier}) if code in PLAYBOOK else None


def explain(
    unit_key: str,
    *,
    evidence: Mapping[str, Any],
    heads: Mapping[str, Any],
    files: StateFiles,
    scope: LoopScope,
    now: datetime,
) -> Diagnosis:
    """The diagnosis of a stopped ``thread:``, ``pr:``, ``quarantine:`` or ``conductor:`` unit."""
    kind, _, identifier = unit_key.partition(":")
    motion_raw = evidence.get("motion_at_open")
    motion = str(motion_raw) if motion_raw else None
    if kind == "thread":
        project, _, thread_id = identifier.partition("/")
        head = heads.get(unit_key)
        return explain_thread(
            project,
            thread_id,
            head=head if isinstance(head, dict) else None,
            files=files,
            scope=scope,
            now=now,
            motion_at=motion,
        )
    if kind == "pr":
        note = str(evidence.get("note") or "")
        finding = _pr_finding(note, identifier) if note else None
        if finding is not None:
            return diagnose([finding])
        facts = [
            f"最後に動いた時刻 {motion}" if motion else "",
            "PR の画面で head・review・CI を見る",
        ]
        unknown = diagnose([], unknown_facts=facts)
        # A note written before the playbook keeps its words until the next tick refreshes it.
        return Diagnosis(note, unknown.next_action, ()) if note else unknown
    if kind == "quarantine":
        entry = files.quarantine.get(identifier)
        if isinstance(entry, dict):
            return diagnose([_quarantine(entry)])
        return diagnose([Finding("quarantined", {"words": "?"})])
    if kind == "conductor":
        running = [
            f"{run.get('key')} ({run.get('started_at')} 開始)"
            for run in files.inflight.values()
            if isinstance(run, dict) and run.get("key")
        ]
        tail = "。実行中の記録: " + "、".join(running[:3]) if running else "。" + UNKNOWN
        return diagnose([Finding("conductor_silent", {"running": tail})])
    return diagnose([], unknown_facts=[f"unit {unit_key}"])


__all__ = [
    "UNKNOWN",
    "StateFiles",
    "claim_refusal_finding",
    "deferral_applies",
    "deferred_finding",
    "explain",
    "explain_thread",
    "load_state_files",
]
