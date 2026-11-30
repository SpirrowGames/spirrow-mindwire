"""Why a unit is stopped, in words a person can act on -- or "理由不明" when nothing says.

Spec: T-unified-stop-watchdog (Takahito, 2026-11-30): "拾ったら必ず通知する。
理由が分かればその理由を、分からなければ「理由不明」と明記して出す".

The watchdog does not need to know a stop's cause to detect it (the predicate is "needs an
actor, no motion for N"); this module only labels it, from the conductor's own state files. It
reads, never writes, and never raises: a file it cannot read just contributes nothing.

Sources, all under ``<data-dir>/state`` (written by the conductor wrapper):

* ``quarantine.json`` -- ``project/thread`` -> the quarantine entry (class, exit, stop reason).
* ``retry-pending.json`` -- ``pending`` -> ``project/thread`` -> the failed run awaiting its retry.
* ``dirty-clones.json`` -- repo key -> ``{repo_dir, reason, since, detail}`` of a parked clone.
* ``head_skip.json`` -- thread id -> the sweep's last decision (``terminal_stop_reason``,
  ``launches_same_head``, ``last_launch_at``).
* ``conductor-inflight.json`` -- run id -> ``{key, started_at}`` of a role run in progress.

and the head cache of the ledger store (the head's group and detail), and the sweep scope.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from spirrow_mindwire.stall_ledger.scope import LoopScope

UNKNOWN = "理由不明"

#: Detail of a head (``heads.HeadClass.detail``) -> the words for it.
_HEAD_DETAIL: dict[str, str] = {
    "no_next": "head に NEXT: 行が無い",
    "field_body_mismatch": "next_participant 欄と本文の NEXT: が食い違っている",
    "refused_terminal_form": "STOP:/BLOCKED-ON: の書き方が受け付けられていない",
    "legacy_none_after_cutoff": "廃止済みの NEXT: none で止まっている",
    "operator_retired": "廃止された operator を指名している (誰も起こせない)",
    "head_missing": "head のメッセージが読めない",
    "head_malformed": "head のメッセージが壊れている",
}

#: ``head_skip.json`` ``terminal_stop_reason`` -> the words for it.
_TERMINAL: dict[str, str] = {
    "no_progress_to_human": "起動した role が何も投稿せずに終わり、conductor が駐機した",
    "stalled_to_human": "同じ head で起動を繰り返したため conductor が駐機した",
    "no_handoff_to_human": "head の指名を conductor が読めず駐機した",
    "self_handoff_to_human": "自分自身への指名で conductor が駐機した",
    "malformed_handoff": "制御行の書き方が誤っていて conductor が駐機した",
}


@dataclass(frozen=True)
class StateFiles:
    quarantine: Mapping[str, Any]
    retry_pending: Mapping[str, Any]
    dirty_clones: Mapping[str, Any]
    head_skip: Mapping[str, Any]
    inflight: Mapping[str, Any]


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
    )


def _norm_dir(path: str) -> str:
    return path.replace("\\", "/").rstrip("/").casefold()


def _quarantine_words(entry: Mapping[str, Any]) -> str:
    parts = [f"failure_class={entry.get('failure_class') or '?'}"]
    if entry.get("exit_code") is not None:
        parts.append(f"exit={entry.get('exit_code')}")
    if entry.get("stop_reason"):
        parts.append(f"stop_reason={entry.get('stop_reason')}")
    return "隔離 (quarantine) 中: " + ", ".join(parts) + "。解除は deploy/Clear-Quarantine.ps1"


def explain_thread(
    project: str,
    thread_id: str,
    *,
    head: Mapping[str, Any] | None,
    files: StateFiles,
    scope: LoopScope,
    now: datetime,
) -> str:
    """The reason for a stopped thread. Several causes can hold; they are joined with " / "."""
    key = f"{project}/{thread_id}"
    found: list[str] = []
    if head is not None:
        group = head.get("group")
        detail = str(head.get("detail") or "")
        if group == "D" and head.get("trigger"):
            found.append(f"BLOCKED-ON: {head.get('trigger')} の待ちが期限 (72h) を超えた")
        elif group == "C":
            found.append(_HEAD_DETAIL.get(detail, f"head の制御行が読めない ({detail})"))
    entry = files.quarantine.get(key)
    if isinstance(entry, dict):
        found.append(_quarantine_words(entry))
    retry = files.retry_pending.get(key)
    if isinstance(retry, dict):
        found.append(
            f"異常終了して再試行待ち ({retry.get('error_code') or retry.get('stop_reason')})"
        )
    clone = scope.clone_by_project.get(project)
    if clone is not None:
        for parked in files.dirty_clones.values():
            if isinstance(parked, dict) and _norm_dir(str(parked.get("repo_dir", ""))) == _norm_dir(
                clone
            ):
                why, since = parked.get("reason"), parked.get("since")
                found.append(f"共有 clone が汚れていて起動できない ({why}、{since} から)")
    skip = files.head_skip.get(thread_id)
    if isinstance(skip, dict):
        terminal = str(skip.get("terminal_stop_reason") or "")
        if terminal:
            found.append(_TERMINAL.get(terminal, f"conductor が駐機した ({terminal})"))
    for run in files.inflight.values():
        if isinstance(run, dict) and run.get("key") == key:
            found.append(f"role の実行が終わっていない ({run.get('started_at')} 開始)")
            break
    if not found and scope.registered and key not in scope.registered:
        found.append("sweep.json に登録されておらず、ループが起動しない (intake の対象外の可能性)")
    if not found:
        hint = ""
        if isinstance(skip, dict) and skip.get("last_launch_at"):
            hint = f" (最後の起動: {skip.get('last_launch_at')})"
        return UNKNOWN + hint
    return " / ".join(dict.fromkeys(found))


def explain(
    unit_key: str,
    *,
    evidence: Mapping[str, Any],
    heads: Mapping[str, Any],
    files: StateFiles,
    scope: LoopScope,
    now: datetime,
) -> str:
    """The reason for any stopped unit: ``thread:``, ``pr:``, ``quarantine:`` or ``conductor:``."""
    kind, _, identifier = unit_key.partition(":")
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
        )
    if kind == "pr":
        note = evidence.get("note")
        return str(note) if note else UNKNOWN
    if kind == "quarantine":
        entry = files.quarantine.get(identifier)
        return _quarantine_words(entry) if isinstance(entry, dict) else "隔離 (quarantine) 中"
    if kind == "conductor":
        running = [
            f"{run.get('key')} ({run.get('started_at')} 開始)"
            for run in files.inflight.values()
            if isinstance(run, dict) and run.get("key")
        ]
        base = "conductor の tick が完了していない (タスクの停止・tick 中の例外・ホストの停止など)"
        if running:
            return base + "。実行中の記録: " + "、".join(running[:3])
        return base + "。" + UNKNOWN
    return UNKNOWN


__all__ = ["UNKNOWN", "StateFiles", "explain", "explain_thread", "load_state_files"]
