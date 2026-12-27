"""Stop notices: the one place a stop reaches a person (T-unified-stop-watchdog).

Spec: Takahito 2026-11-30. Every stop the ledger opens is told to a person -- with its reason, or
"理由不明" -- and nothing is retried or excluded silently:

* **first**: a record that was never noticed is sent at the tick that opened it;
* **reminder**: a record still open is sent again every :data:`REMIND_EVERY`;
* **resolved**: a noticed record that closed is sent once, with how long it lasted;
* **blind**: a source the ledger could not read for :data:`SOURCE_BLIND_AFTER` (a chatroom project,
  a repository, the conductor log, the sweep scope) is sent too, because a watchdog that cannot see
  is itself a silent stop. Its recovery is sent once.

**Delivered or not at all.** The notice state (:data:`STATE_FILENAME`) is written for exactly the
entries whose message was delivered; an entry in a message that failed stays a candidate and is
sent again at the next tick. A failure repeats a notice, it never drops one. (The conductor's
``Send-NotificationIfChanged`` records a signature even when the send failed; that is the defect
class this avoids.)

**Modes** (:class:`Mode`): ``off`` does nothing; ``shadow`` composes the same messages and logs
them as ``notify_shadow`` lines without sending, against its own state file, so it can run beside
the old alerts and be compared with them; ``on`` sends to Discord.

The notice state is a different file from the ledger store and is written only by the tick, under
the ledger lock.
"""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from spirrow_mindwire.stall_ledger.playbook import UNKNOWN_STEP, Who, blind_step
from spirrow_mindwire.stall_ledger.reasons import StateFiles, explain
from spirrow_mindwire.stall_ledger.scope import LoopScope
from spirrow_mindwire.stall_ledger.store import utc_iso

STATE_FILENAME = "stall-notify.json"
SHADOW_STATE_FILENAME = "stall-notify-shadow.json"
STATE_VERSION = 1

REMIND_EVERY = timedelta(hours=24)
SOURCE_BLIND_AFTER = timedelta(hours=1)

#: Discord rejects content over 2000 characters; leave room.
MESSAGE_LIMIT = 1900
#: Messages one tick may send. Anything beyond waits for the next tick (still a candidate).
MAX_MESSAGES_PER_TICK = 8

ENV_MODE = "MINDWIRE_STALL_NOTIFY"
ENV_WEBHOOK = "MINDWIRE_NOTIFY_DISCORD_WEBHOOK"
ENV_PROXY = "MINDWIRE_NOTIFY_PROXY"
DEFAULT_PROXY = "http://127.0.0.1:3128"


class Mode(StrEnum):
    OFF = "off"
    SHADOW = "shadow"
    ON = "on"


def mode_from_env(value: str | None) -> Mode:
    """Unset or unrecognised -> ``shadow`` (never silently ``off``)."""
    try:
        return Mode((value or "").strip().lower())
    except ValueError:
        return Mode.SHADOW


def notice_state_filename(mode: Mode) -> str:
    """The notice state of ``mode``: shadow keeps its own, so switching to ``on`` starts fresh."""
    return SHADOW_STATE_FILENAME if mode is Mode.SHADOW else STATE_FILENAME


Sender = Callable[[str], bool]
LogFn = Callable[[dict[str, Any]], None]


# ─── State ─────────────────────────────────────────────────────────────────────────────


@dataclass
class NoticeState:
    records: dict[str, dict[str, Any]] = field(default_factory=dict)
    sources: dict[str, dict[str, Any]] = field(default_factory=dict)

    @staticmethod
    def load(path: Path) -> NoticeState:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return NoticeState()
        if not isinstance(raw, dict) or raw.get("version") != STATE_VERSION:
            return NoticeState()
        records = raw.get("records")
        sources = raw.get("sources")
        return NoticeState(
            records=dict(records) if isinstance(records, dict) else {},
            sources=dict(sources) if isinstance(sources, dict) else {},
        )

    def save(self, path: Path) -> None:
        body = {"version": STATE_VERSION, "records": self.records, "sources": self.sources}
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(body, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)


# ─── What is open now ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class OpenStop:
    notice_id: str
    unit: str
    since: datetime  # last participant motion
    next_token: str | None
    reason: str
    #: How often a still-open stop is repeated; ``None`` = :data:`REMIND_EVERY`.
    remind_every: timedelta | None = None
    #: Who does what to clear it (:mod:`~spirrow_mindwire.stall_ledger.playbook`), or 不明 + facts.
    next_action: str = UNKNOWN_STEP
    #: The playbook codes behind ``reason`` (empty = unknown); kept in the resolution log.
    causes: tuple[str, ...] = ()
    #: Who moves next (:attr:`Diagnosis.next_who`); ``None`` = unknown or mixed causes.
    next_who: Who | None = None


def _parse(raw: object) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return value if value.tzinfo is not None else None


def open_stops(
    envelope: Mapping[str, Any],
    *,
    files: StateFiles,
    scope: LoopScope,
    now: datetime,
) -> list[OpenStop]:
    records = envelope.get("records")
    heads = envelope.get("thread_heads")
    heads = heads if isinstance(heads, dict) else {}
    out: list[OpenStop] = []
    if not isinstance(records, dict):
        return out
    for key, raw in records.items():
        if not isinstance(raw, dict):
            continue
        raw_evidence = raw.get("evidence")
        evidence: dict[str, Any] = raw_evidence if isinstance(raw_evidence, dict) else {}
        since = _parse(evidence.get("motion_at_open")) or now
        epoch = str(raw.get("stall_epoch_start") or "")
        head = heads.get(key)
        next_token = head.get("next_token") if isinstance(head, dict) else None
        diagnosis = explain(key, evidence=evidence, heads=heads, files=files, scope=scope, now=now)
        out.append(
            OpenStop(
                notice_id=f"{key}@{epoch}",
                unit=key,
                since=since,
                next_token=next_token if isinstance(next_token, str) else None,
                reason=diagnosis.reason,
                next_action=diagnosis.next_action,
                next_who=diagnosis.next_who,
                causes=diagnosis.causes,
            )
        )
    out.sort(key=lambda s: (s.since, s.unit))
    return out


# ─── Rendering ─────────────────────────────────────────────────────────────────────────


def _hours(delta: timedelta) -> str:
    h = delta.total_seconds() / 3600
    return f"{h / 24:.1f} 日" if h >= 48 else f"{h:.1f}h"


def _unit_label(unit: str) -> str:
    kind, _, ident = unit.partition(":")
    names = {
        "thread": "スレッド",
        "pr": "PR",
        "quarantine": "隔離",
        "conductor": "conductor",
        "clone": "clone",
        "hold": "hold",
        "spawn-refused": "起動前の拒否",
        "deferred": "起動の見送り",
    }
    return f"{names.get(kind, kind)} `{ident}`"


def _line(stop: OpenStop, now: datetime) -> str:
    nxt = f" — 次: {stop.next_token}" if stop.next_token else ""
    return f"- {_unit_label(stop.unit)}{nxt} — {_hours(now - stop.since)} 動きなし"


@dataclass(frozen=True)
class Message:
    text: str
    #: (kind, id) entries this message carries; recorded only if it is delivered.
    carries: tuple[tuple[str, str], ...]


def _pack(
    title: str,
    groups: Sequence[tuple[str, Sequence[tuple[str, tuple[str, str]]]]],
) -> list[Message]:
    """Pack ``(heading, [(line, entry)])`` groups into messages of at most :data:`MESSAGE_LIMIT`."""
    messages: list[Message] = []
    text = title
    carries: list[tuple[str, str]] = []
    for heading, lines in groups:
        # Only a heading's first line is bold; a second line (the next step) follows it plain.
        first, _, rest = heading.partition("\n")
        block_head = f"\n\n**{first}**" + (f"\n{rest}" if rest else "")
        # The heading moves on with its first line: never a heading alone at a message's end.
        first_line = len(lines[0][0]) + 1 if lines else 0
        if len(text) + len(block_head) + first_line > MESSAGE_LIMIT and carries:
            messages.append(Message(text, tuple(carries)))
            text, carries = title + " (続き)", []
        text += block_head
        for line, entry in lines:
            if len(text) + 1 + len(line) > MESSAGE_LIMIT and carries:
                messages.append(Message(text, tuple(carries)))
                text, carries = title + " (続き)" + block_head, []
            text += "\n" + line[: MESSAGE_LIMIT - len(text) - 1]
            carries.append(entry)
    if carries:
        messages.append(Message(text, tuple(carries)))
    return messages


def _by_reason(
    stops: Sequence[OpenStop], render: Callable[[OpenStop], str], kind: str
) -> list[tuple[str, list[tuple[str, tuple[str, str]]]]]:
    grouped: dict[tuple[str, str], list[tuple[str, tuple[str, str]]]] = {}
    for stop in stops:
        group = (stop.reason, stop.next_action)
        grouped.setdefault(group, []).append((render(stop), (kind, stop.notice_id)))
    return [
        (f"理由: {reason}\n次の一手: {step}", lines) for (reason, step), lines in grouped.items()
    ]


@dataclass
class Plan:
    messages: list[Message]
    first: list[OpenStop]
    reminders: list[OpenStop]
    resolved: list[tuple[str, dict[str, Any]]]
    blind: list[tuple[str, str, datetime]]
    recovered: list[str]


def plan(
    stops: Sequence[OpenStop],
    *,
    state: NoticeState,
    failing_sources: Mapping[str, str],
    now: datetime,
    resolved_by: Mapping[str, str] | None = None,
) -> Plan:
    """Decide what to send this tick. Pure: reads ``state``, changes nothing."""
    open_ids = {s.notice_id for s in stops}
    first = [s for s in stops if s.notice_id not in state.records]
    reminders = []
    for s in stops:
        entry = state.records.get(s.notice_id)
        last = _parse(entry.get("last_sent_at")) if entry else None
        if last is not None and now - last >= (s.remind_every or REMIND_EVERY):
            reminders.append(s)
    resolved = [(nid, e) for nid, e in state.records.items() if nid not in open_ids]

    blind: list[tuple[str, str, datetime]] = []
    for name, outcome in failing_sources.items():
        entry = state.sources.get(name, {})
        since = _parse(entry.get("failing_since")) or now
        if now - since >= SOURCE_BLIND_AFTER and not entry.get("sent_at"):
            blind.append((name, outcome, since))
    recovered = [
        name
        for name, entry in state.sources.items()
        if name not in failing_sources and entry.get("sent_at")
    ]

    messages: list[Message] = []
    if blind or recovered:
        lines = [
            (
                f"- `{name}`: {outcome} ({_hours(now - since)} 前から)"
                f" — 次の一手: {blind_step(name)}",
                ("blind", name),
            )
            for name, outcome, since in blind
        ]
        lines += [(f"- `{name}`: 回復", ("recovered", name)) for name in recovered]
        messages += _pack("⚠️ MindWire 停止監視 — 入力を読めていません", [("監視の入力", lines)])
    if first:
        messages += _pack(
            f"🔴 MindWire 停止 — 新規 {len(first)} 件",
            _by_reason(first, lambda s: _line(s, now), "first"),
        )
    if reminders:
        messages += _pack(
            f"⏰ MindWire 停止が続いています — {len(reminders)} 件",
            _by_reason(reminders, lambda s: _line(s, now), "remind"),
        )
    if resolved:
        lines = []
        for nid, entry in resolved:
            stopped_at = _parse(entry.get("since"))
            took = f" ({_hours(now - stopped_at)} 止まっていた)" if stopped_at else ""
            how = (resolved_by or {}).get(nid)
            by = f" — {how}" if how else ""
            unit = _unit_label(str(entry.get("unit", nid)))
            lines.append((f"- {unit}{took}{by}", ("resolved", nid)))
        messages += _pack(f"✅ MindWire 停止が解消 — {len(resolved)} 件", [("解消", lines)])
    return Plan(messages, first, reminders, resolved, blind, recovered)


def apply_delivered(
    state: NoticeState,
    plan_: Plan,
    delivered: Sequence[Message],
    *,
    stops: Sequence[OpenStop],
    failing_sources: Mapping[str, str],
    now: datetime,
) -> None:
    """Record exactly what was delivered. Source ``failing_since`` is kept current regardless."""
    by_id = {s.notice_id: s for s in stops}
    stamp = utc_iso(now)
    for message in delivered:
        for kind, ident in message.carries:
            if kind in ("first", "remind"):
                stop = by_id[ident]
                entry = state.records.setdefault(
                    ident, {"unit": stop.unit, "since": utc_iso(stop.since), "first_sent_at": stamp}
                )
                entry["last_sent_at"] = stamp
                entry["reason"] = stop.reason
            elif kind == "resolved":
                state.records.pop(ident, None)
            elif kind == "blind":
                state.sources.setdefault(ident, {})["sent_at"] = stamp
            elif kind == "recovered":
                state.sources.pop(ident, None)
    for name in failing_sources:
        state.sources.setdefault(name, {}).setdefault("failing_since", stamp)
    for name in list(state.sources):
        if name not in failing_sources and not state.sources[name].get("sent_at"):
            del state.sources[name]


# ─── Delivery ──────────────────────────────────────────────────────────────────────────


def discord_sender(webhook: str, proxy: str | None, *, timeout: float = 20.0) -> Sender:
    import httpx

    def send(text: str) -> bool:
        try:
            with httpx.Client(proxy=proxy or None, timeout=timeout) as client:
                response = client.post(webhook, json={"content": text})
        except httpx.HTTPError:
            return False
        return 200 <= response.status_code < 300

    return send


def run_notify(
    *,
    mode: Mode,
    state_dir: Path,
    envelope: Mapping[str, Any],
    failing_sources: Mapping[str, str],
    files: StateFiles,
    scope: LoopScope,
    now: datetime,
    log: LogFn,
    sender: Sender | None = None,
    stops: Sequence[OpenStop] | None = None,
    resolved_by: Mapping[str, str] | None = None,
) -> Plan | None:
    """One notify pass. Returns the plan (for tests and the log), ``None`` when ``off``.

    ``stops``: the stops to notify, when the caller has already put them together (the tick adds
    the standing ones, :mod:`~spirrow_mindwire.stall_ledger.standing`); else the ledger's own.
    """
    if mode is Mode.OFF:
        return None
    path = state_dir / notice_state_filename(mode)
    state = NoticeState.load(path)
    if stops is None:
        stops = open_stops(envelope, files=files, scope=scope, now=now)
    stops = list(stops)
    plan_ = plan(
        stops, state=state, failing_sources=failing_sources, now=now, resolved_by=resolved_by
    )
    delivered: list[Message] = []
    failed = 0
    for message in plan_.messages[:MAX_MESSAGES_PER_TICK]:
        if mode is Mode.SHADOW:
            log({"kind": "notify_shadow", "text": message.text})
            delivered.append(message)
            continue
        if sender is None:
            webhook = os.environ.get(ENV_WEBHOOK, "").strip()
            if not webhook:
                log({"kind": "notify_failed", "detail": f"{ENV_WEBHOOK} unset"})
                failed = len(plan_.messages)
                break
            sender = discord_sender(webhook, os.environ.get(ENV_PROXY) or DEFAULT_PROXY)
        if sender(message.text):
            delivered.append(message)
        else:
            failed += 1
    apply_delivered(state, plan_, delivered, stops=stops, failing_sources=failing_sources, now=now)
    with contextlib.suppress(OSError):
        state.save(path)
    log(
        {
            "kind": "notify",
            "mode": mode.value,
            "open": len(stops),
            "first": len(plan_.first),
            "reminders": len(plan_.reminders),
            "resolved": len(plan_.resolved),
            "blind": len(plan_.blind),
            "messages": len(plan_.messages),
            "delivered": len(delivered),
            "failed": failed,
        }
    )
    return plan_


__all__ = [
    "MAX_MESSAGES_PER_TICK",
    "MESSAGE_LIMIT",
    "REMIND_EVERY",
    "SOURCE_BLIND_AFTER",
    "Mode",
    "NoticeState",
    "OpenStop",
    "Plan",
    "apply_delivered",
    "mode_from_env",
    "notice_state_filename",
    "open_stops",
    "plan",
    "run_notify",
]
