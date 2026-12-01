"""T-unified-stop-watchdog A-1: the stall-ledger reads PRs of a private repository.

Measured 2026-11-30..12-01: every open PR of ``SpirrowGames/Spirrow-VoxelWorld`` (private) was
``unrecognized`` on every tick (62 ticks). The ledger's per-PR read asked GraphQL for
``statusCheckRollup.contexts``, which a fine-grained PAT is refused on a private repository -- the
answer is partial data plus ``FORBIDDEN`` ("Resource not accessible by personal access token"),
so ``fetch_check_rollup`` returned ``None`` and the PR was unobservable. More token permissions
do not fix it. The read now asks only for the aggregate state (``fetch_head_summary``).

The fake GitHub below answers GraphQL the way a private repository does: any query that asks for
``contexts`` gets the FORBIDDEN half-answer.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any

import httpx

from spirrow_mindwire.github.client import GitHubClient, PrRef
from spirrow_mindwire.stall_ledger.adapters import GitHubOpenPrAdapter
from spirrow_mindwire.stall_ledger.heartbeat import FetchOutcome

OWNER, REPO = "SpirrowGames", "Spirrow-VoxelWorld"
HEAD = "45a45d77ca9aad631580e8aee8d4ae037a7cfdd6"


def _commit(rollup: dict[str, Any] | None) -> dict[str, Any]:
    return {"committedDate": "2026-11-30T11:20:00Z", "statusCheckRollup": rollup}


def _private_repo_graphql(query: str, rollup_state: str | None) -> dict[str, Any]:
    if "contexts" in query:
        return {
            "data": {
                "repository": {
                    "pullRequest": {
                        "headRefOid": HEAD,
                        "updatedAt": "2026-11-30T12:00:00Z",
                        "mergeable": "MERGEABLE",
                        "baseRefOid": "b",
                        "commits": {"nodes": [{"commit": _commit(None)}]},
                    }
                }
            },
            "errors": [
                {
                    "type": "FORBIDDEN",
                    "path": ["repository", "pullRequest", "commits", "nodes", 0, "commit"],
                    "message": "Resource not accessible by personal access token",
                }
            ],
        }
    rollup = {"state": rollup_state} if rollup_state else None
    return {
        "data": {
            "repository": {
                "pullRequest": {
                    "headRefOid": HEAD,
                    "commits": {"nodes": [{"commit": _commit(rollup)}]},
                }
            }
        }
    }


def _handler(rollup_state: str | None = "SUCCESS") -> Any:
    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.endswith("/graphql"):
            body = json.loads(request.content)
            return httpx.Response(200, json=_private_repo_graphql(body["query"], rollup_state))
        if path == f"/repos/{OWNER}/{REPO}/pulls":
            if request.url.params.get("page") not in (None, "1"):
                return httpx.Response(200, json=[])
            row = {
                "number": 624,
                "draft": False,
                "head": {"sha": HEAD},
                "created_at": "2026-11-30T11:30:24Z",
            }
            return httpx.Response(200, json=[row])
        if path == f"/repos/{OWNER}/{REPO}/pulls/624/reviews":
            if request.url.params.get("page") not in (None, "1"):
                return httpx.Response(200, json=[])
            review = {
                "id": 1,
                "user": {"login": "spirrowgames-ops"},
                "state": "APPROVED",
                "commit_id": HEAD,
                "submitted_at": "2026-11-30T13:00:00Z",
            }
            return httpx.Response(200, json=[review])
        if path == f"/repos/{OWNER}/{REPO}/pulls/624":
            return httpx.Response(
                200,
                json={
                    "number": 624,
                    "state": "open",
                    "merged": False,
                    "draft": False,
                    "head": {"sha": HEAD},
                    "mergeable_state": "clean",
                },
            )
        return httpx.Response(404, json={"message": f"unexpected {request.method} {path}"})

    return handle


def _client(rollup_state: str | None = "SUCCESS") -> GitHubClient:
    return GitHubClient("tok", transport=httpx.MockTransport(_handler(rollup_state)))


def test_the_old_read_cannot_see_a_private_repo() -> None:
    """The cause, pinned: the contexts read is refused, so it can never be the ledger's read."""

    async def run() -> Any:
        async with _client() as client:
            return await client.fetch_check_rollup(PrRef(OWNER, REPO, 624))

    assert asyncio.run(run()) is None


def test_head_summary_reads_a_private_repo() -> None:
    async def run() -> Any:
        async with _client() as client:
            return await client.fetch_head_summary(PrRef(OWNER, REPO, 624))

    head = asyncio.run(run())
    assert head is not None
    assert head.head_sha == HEAD
    assert head.head_committed_date == datetime(2026, 11, 30, 11, 20, tzinfo=UTC)
    assert head.rollup_state == "SUCCESS"


def test_head_summary_without_checks_is_a_measured_none_state() -> None:
    async def run() -> Any:
        async with _client(rollup_state=None) as client:
            return await client.fetch_head_summary(PrRef(OWNER, REPO, 624))

    head = asyncio.run(run())
    assert head is not None and head.rollup_state is None


def test_head_summary_refuses_an_errors_answer() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": None, "errors": [{"type": "FORBIDDEN"}]})

    async def run() -> Any:
        async with GitHubClient("tok", transport=httpx.MockTransport(handle)) as client:
            return await client.fetch_head_summary(PrRef(OWNER, REPO, 624))

    assert asyncio.run(run()) is None


def test_the_ledger_recognizes_every_pr_of_a_private_repo() -> None:
    """The production symptom, replayed: ``examined=1, unrecognized=1`` becomes ``recognized=1``."""

    async def run() -> Any:
        async with _client() as client:
            return await GitHubOpenPrAdapter(client, OWNER, REPO).fetch()

    result = asyncio.run(run())
    report = result.report
    assert report.fetch_outcome == FetchOutcome.OK
    assert (report.examined, report.recognized, report.unrecognized) == (1, 1, 0)
    (obs,) = result.observations
    assert obs.unit.key == f"pr:{OWNER}/{REPO}#624"
    # APPROVED on the head and mergeable: waiting for the human merge, not a stop.
    assert obs.needs_actor is False
