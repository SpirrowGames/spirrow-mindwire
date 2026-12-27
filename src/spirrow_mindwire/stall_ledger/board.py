"""Put the open stops on the Operator board (T-unified-stop-watchdog, Takahito 2026-11-30).

Every tick replaces this host's set on magickit with ``PUT /v1/stops/{host}``. The board shows the
stops and -- because it runs on another machine -- shows a red band when the puts stop arriving:
that is how a whole-host outage of the loop host becomes visible (option (b), Takahito
2026-11-30). ``stale_after_seconds`` is therefore three ticks: one missed tick is not an outage.

The call goes straight to the tailnet host (``MINDWIRE_DECISION_DASHBOARD_URL``), never through
the notification proxy, as the conductor's material PUT does (msg-1445 §6). A put that fails is
returned to the caller, which reports the board as a source it cannot reach -- so a board that
stops receiving is itself noticed on Discord.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

from spirrow_mindwire.stall_ledger.notify import OpenStop
from spirrow_mindwire.stall_ledger.playbook import blind_step

ENV_BASE_URL = "MINDWIRE_DECISION_DASHBOARD_URL"
SCHEMA = 1
#: Three ledger ticks (15 min each): one late tick does not turn the board red.
STALE_AFTER = timedelta(minutes=45)

Putter = Callable[[str, dict[str, Any]], "PutResult"]


@dataclass(frozen=True)
class PutResult:
    ok: bool
    detail: str


def _z(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stop_row(s: OpenStop) -> dict[str, Any]:
    row: dict[str, Any] = {
        "unit": s.unit,
        "since": _z(s.since),
        "next": s.next_token,
        "reason": s.reason,
        "next_action": s.next_action,
    }
    # Optional key (msg-3854): left out when unknown or mixed, so the receiver counts it as
    # undecidable rather than reading a guess.
    if s.next_who is not None:
        row["next_who"] = s.next_who.wire
    return row


def payload(
    stops: Sequence[OpenStop],
    blind: Mapping[str, tuple[str, datetime]],
    *,
    now: datetime,
) -> dict[str, Any]:
    """The body of ``PUT /v1/stops/{host}``."""
    return {
        "schema": SCHEMA,
        "generated_at": _z(now),
        "stale_after_seconds": int(STALE_AFTER.total_seconds()),
        "stops": [_stop_row(s) for s in stops],
        "blind": [
            {
                "source": name,
                "outcome": outcome,
                "since": _z(since),
                "next_action": blind_step(name),
            }
            for name, (outcome, since) in sorted(blind.items())
        ],
    }


def url_for(base_url: str, host: str) -> str:
    return f"{base_url.rstrip('/')}/v1/stops/{quote(host, safe='')}"


def http_putter(*, timeout: float = 20.0) -> Putter:
    import httpx

    def put(url: str, body: dict[str, Any]) -> PutResult:
        try:
            # trust_env=False: never through HTTPS_PROXY / the notification proxy.
            with httpx.Client(timeout=timeout, trust_env=False) as client:
                response = client.put(url, json=body)
        except httpx.HTTPError as exc:
            return PutResult(False, type(exc).__name__)
        if 200 <= response.status_code < 300:
            return PutResult(True, f"http_{response.status_code}")
        return PutResult(False, f"http_{response.status_code}")

    return put


def push(
    *,
    base_url: str | None,
    host: str,
    stops: Sequence[OpenStop],
    blind: Mapping[str, tuple[str, datetime]],
    now: datetime,
    putter: Putter | None = None,
) -> PutResult:
    """One put. ``base_url`` unset is a failure too (the board would never hear from us)."""
    if not base_url or not base_url.strip():
        return PutResult(False, f"{ENV_BASE_URL} unset")
    put = putter if putter is not None else http_putter()
    return put(url_for(base_url, host), payload(stops, blind, now=now))


__all__ = ["ENV_BASE_URL", "STALE_AFTER", "PutResult", "http_putter", "payload", "push", "url_for"]
