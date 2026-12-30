"""Tests for ``NaysayerSdkAdapter`` — the naysayer as a Gemini-backed loop agent.

The Claude Agent SDK session is replaced by a fake client injected via
``client_factory``; the ``ClaudeAgentOptions`` passed to the factory are captured
so we can assert the independence wiring (``ANTHROPIC_BASE_URL`` + model) and the
verbatim 5-principles injection (ADR-17 D-1).
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock

from spirrow_mindwire.adapters._connect_budget import DEFAULT_CONNECT_TIMEOUT_SECONDS
from spirrow_mindwire.adapters.naysayer_sdk import (
    NaysayerSdkAdapter,
    NaysayerSdkDeliveryError,
    NaysayerSdkHaltError,
    NaysayerSdkShutdownError,
    NaysayerSdkSpawnError,
    build_naysayer_system_prompt,
    design_time_tier_decision,
)
from spirrow_mindwire.naysayer.preflight import (
    CUSTOM_HEADERS_ENV,
    TRACE_READ_LIMIT,
    PreflightError,
    custom_headers_env_value,
)
from spirrow_mindwire.obligations import load_manifest
from spirrow_mindwire.ports import RoleAdapter, SpawnContext
from spirrow_mindwire.value_objects import (
    AttestationRecord,
    Capability,
    ChatroomEvent,
    Event,
    EventType,
    NewMessagePayload,
    ReplyDraft,
    Role,
    SessionHandle,
    SessionState,
    ThreadRef,
)

_TS = datetime(2026, 6, 4, tzinfo=UTC)
_BASE_URL = "http://lexora.local:8110"

# Loop-readable obligations manifest — required by the adapter and the prompt
# builder now that the verdict-constraint clause has been MOVED to it (§N.4).
# Loaded once at import time; the manifest is immutable.
_OBLIGATIONS = load_manifest()


def _assistant(text: str) -> AssistantMessage:
    return AssistantMessage(content=[TextBlock(text=text)], model="gemini")


def _result(*, is_error: bool = False, result: str | None = "ok") -> ResultMessage:
    return ResultMessage(
        subtype="success",
        duration_ms=10,
        duration_api_ms=10,
        is_error=is_error,
        num_turns=1,
        session_id="test",
        stop_reason="end_turn",
        result=result,
    )


class _FakeClient:
    def __init__(self, responses: list[Any]) -> None:
        self._responses = responses
        self.connected = False
        self.queries: list[str] = []

    async def connect(self) -> None:
        self.connected = True

    async def query(self, prompt: str) -> None:
        self.queries.append(prompt)

    async def receive_response(self) -> AsyncIterator[Any]:
        for message in self._responses:
            yield message

    async def interrupt(self) -> None:
        return None

    async def disconnect(self) -> None:
        return None


def _factory(client: _FakeClient, captured_options: list[Any]) -> Callable[[Any], Any]:
    def make(options: Any) -> _FakeClient:
        captured_options.append(options)
        return client

    return make


def _ctx(captured: list[ReplyDraft]) -> SpawnContext:
    async def on_reply(draft: ReplyDraft) -> None:
        captured.append(draft)

    async def on_event_log(_event: Event) -> None:
        return None

    return SpawnContext(
        on_reply=on_reply,
        on_event_log=on_event_log,
        own_role=Role.NAYSAYER,
        own_instance_id="naysayer-1",
    )


def _thread_ref() -> ThreadRef:
    return ThreadRef(project_id="spirrow-mindwire", thread_id="T-design", chatroom_uri="mc://t/1")


def _event(*, author: str = "Bohr", body: str = "proposing X", msg_id: str = "m1") -> ChatroomEvent:
    return ChatroomEvent(
        event_id="01JEVENT",
        event_type=EventType.NEW_MESSAGE,
        thread_ref=_thread_ref(),
        occurred_at=_TS,
        payload=NewMessagePayload(msg_id=msg_id, author=author, body=body, parent_msg_id=None),
    )


def test_capabilities_naysayer_qualified_no_execute() -> None:
    caps = NaysayerSdkAdapter.capabilities
    assert Capability.NAYSAYER_QUALIFIED in caps
    assert Capability.EXECUTE_CODE not in caps
    assert Capability.READ_THREAD in caps
    assert Capability.POST_REPLY in caps


def test_satisfies_roleadapter_protocol(tmp_path: Path) -> None:
    adapter: RoleAdapter = NaysayerSdkAdapter(
        cwd=tmp_path, obligations=_OBLIGATIONS, inference_base_url=_BASE_URL
    )
    assert adapter.adapter_id == "naysayer-sdk"


def test_system_prompt_injects_principles_verbatim() -> None:
    prompt = build_naysayer_system_prompt(obligations=_OBLIGATIONS)
    assert "silence is negligence" in prompt  # the SOT, verbatim
    assert "principles_version=" in prompt
    assert "independent naysayer" in prompt  # role instructions follow


def test_system_prompt_injects_handoff_protocol() -> None:
    # PR-2b-1: the naysayer ends each critique with a NEXT: line so the conductor can chain.
    prompt = build_naysayer_system_prompt(obligations=_OBLIGATIONS)
    assert "Conductor handoff protocol" in prompt
    assert "NEXT:" in prompt
    # The verdict-constraint clause is now delivered via OBL-VERDICT-CONSTRAINT
    # (moved out of source, injected from the manifest). The assertion is on the
    # rendered prompt so the injection wiring itself is under test, not just the
    # manifest text — repointed at the assembled prompt per the Tier-C GO
    # ("existing tests: repoint at the rendered prompt, do not delete").
    assert "advisory, not a veto" in prompt
    assert "[OBL-VERDICT-CONSTRAINT]" in prompt


def test_system_prompt_injects_adr_index_from_a_fixture_manifest(tmp_path: Path) -> None:
    # N-2: the deterministic in-repo ADR index is injected so the agent's worldview is
    # not bounded by what the thread happens to cite. ``repo_root`` is a TEST affordance
    # for pointing at a fixture manifest — see the regression test below for why
    # production callers must never pass it.
    (tmp_path / "spec").mkdir()
    (tmp_path / "spec" / "adr_index.yaml").write_text(
        'adrs:\n  - id: ADR-2026-05-31-15\n    title: "independence gradation"\n',
        encoding="utf-8",
    )
    prompt = build_naysayer_system_prompt(obligations=_OBLIGATIONS, repo_root=tmp_path)
    assert "ADR index (id + title + body locator)" in prompt
    # The fixture omits ``body:``, so this also pins the loader fail-open value — ``unknown``
    # since the 2026-09-11 canonicity move (it was ``drive``, which now names a medium the
    # amendment says the body is not in).
    assert "ADR-2026-05-31-15 — independence gradation [body: unknown]" in prompt


def test_system_prompt_defaults_to_mindwires_own_manifest() -> None:
    # The default must resolve to THIS repo's committed manifest, not the caller's cwd.
    prompt = build_naysayer_system_prompt(obligations=_OBLIGATIONS)
    assert "ADR index (id + title + body locator)" in prompt
    assert "UNAVAILABLE" not in prompt


def test_adapter_injects_the_index_even_though_the_reviewed_repo_has_none(
    tmp_path: Path,
) -> None:
    """Regression: the reviewed repo never carries MindWire's ADR manifest.

    ``tmp_path`` stands in for the repo under review — like the real one, it has no
    ``spec/adr_index.yaml``. The adapter used to pass this cwd through as ``repo_root``,
    so ``load_adr_index`` fail-opened to ``()`` and EVERY design-time review ran with the
    "ADR index — UNAVAILABLE" block. It was invisible because the old version of this
    test planted a manifest inside ``tmp_path`` first, asserting a condition the
    conductor path can never satisfy.

    Asserting on the constructed prompt (not on a helper) is the point: the defect lived
    in the wiring between the two, which is precisely what a helper-level test misses.
    """
    assert not (tmp_path / "spec" / "adr_index.yaml").exists()  # as in production

    adapter = NaysayerSdkAdapter(
        cwd=tmp_path, obligations=_OBLIGATIONS, inference_base_url=_BASE_URL
    )

    prompt = adapter._system_prompt
    assert "ADR index (id + title + body locator)" in prompt
    assert "UNAVAILABLE" not in prompt
    # A real entry from the committed manifest — proves it is MindWire's, not a stub.
    assert "ADR-2026-05-31-15" in prompt


@pytest.mark.anyio
async def test_spawn_fails_closed_without_base_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MINDWIRE_NAYSAYER_BASE_URL", raising=False)
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path, obligations=_OBLIGATIONS, inference_base_url=""
    )  # no URL, no env
    with pytest.raises(NaysayerSdkSpawnError):
        await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))


@pytest.mark.anyio
async def test_options_route_to_the_codex_tier_with_the_n3_classification_kept(
    tmp_path: Path,
) -> None:
    opts: list[Any] = []
    client = _FakeClient([_assistant("…"), _result()])
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=_factory(client, opts),
        preflight=_preflight_ok(),
        turn_rows=_turn_rows_ok(),
    )
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))
    # 1-turn-1-session
    # (T-naysayer-sdk-session-carries-the-whole-conversation-every-turn): the
    # client factory is no longer called at spawn — the SDK subprocess is per
    # turn. The ``ClaudeAgentOptions`` is stored on the session at spawn and
    # exposed for the harness marker via ``source_marker_options``; reading it
    # from there pins the wiring without depending on when ``deliver_event``
    # happens to run.
    stored_opts = adapter.source_marker_options(handle)
    # Independence: inference is pinned to a Lexora tier, never api.anthropic.com.
    assert stored_opts.env["ANTHROPIC_BASE_URL"] == _BASE_URL
    # ADR-14 §7.6 / §10: decided by route_tier — the codex tier, although the design-time
    # marker is not read. The old §7.3 fail-safe still classifies that as N-3, and the
    # decision's reason keeps saying so.
    assert stored_opts.model == "naysayer"
    decision = design_time_tier_decision()
    assert decision.tier == stored_opts.model
    assert decision.allowed_backends == frozenset({"codex"})
    assert "N-3 classified" in decision.reason
    assert "marker not read" in decision.reason
    # Principles injected (D-1). The prompt reaches the CLI as a file (``_command_line``).
    prompt_text = Path(stored_opts.system_prompt["path"]).read_text(encoding="utf-8")
    assert "silence is negligence" in prompt_text
    # The per-turn factory receives a COPY of the stored options that differs in
    # exactly one place — the trace header env (T-per-turn-backend-attestation) —
    # so the marker and the subprocess cannot drift on anything the marker says.
    await adapter.deliver_event(handle, _event())
    assert len(opts) == 1
    assert opts[0] is not stored_opts
    assert replace(opts[0], env=stored_opts.env) == stored_opts
    assert CUSTOM_HEADERS_ENV not in stored_opts.env  # spawn options untouched


@pytest.mark.anyio
async def test_deliver_event_posts_critique(tmp_path: Path) -> None:
    captured: list[ReplyDraft] = []
    client = _FakeClient(
        [_assistant("This over-scopes. "), _assistant("VERDICT: object."), _result()]
    )
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=_factory(client, []),
        preflight=_preflight_ok(),
        turn_rows=_turn_rows_ok(),
    )
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx(captured))
    await adapter.deliver_event(handle, _event())
    assert len(captured) == 1
    assert captured[0].body == "This over-scopes. VERDICT: object."
    assert captured[0].adapter_metadata["adapter_id"] == "naysayer-sdk"
    assert (await adapter.health(handle)).state is SessionState.IDLE


# --------------------------------------------------------------------------- #
# P-1c — stop discarding the ResultMessage (msg-953 §2 P-1c, Tier-C msg-954 §3)
# --------------------------------------------------------------------------- #


@pytest.mark.anyio
async def test_reply_metadata_retains_sdk_session_facts(tmp_path: Path) -> None:
    """``_drain_reply`` no longer throws the ``ResultMessage`` away.

    Before this change the adapter read ``is_error`` and dropped the rest, so
    ``session_id`` / ``duration_ms`` / ``num_turns`` never reached the event
    log and a turn left no operational trace at all (msg-950 §2 / msg-951 §5).
    """
    captured: list[ReplyDraft] = []
    client = _FakeClient([_assistant("critique"), _result()])
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=_factory(client, []),
        preflight=_preflight_ok(),
        turn_rows=_turn_rows_ok(),
    )
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx(captured))
    await adapter.deliver_event(handle, _event())

    meta = captured[0].adapter_metadata
    assert meta["sdk_session_id"] == "test"
    assert meta["sdk_duration_ms"] == 10
    assert meta["sdk_num_turns"] == 1


@pytest.mark.anyio
async def test_reply_metadata_never_carries_the_model_echo(tmp_path: Path) -> None:
    """★ The ``model`` field is deliberately NOT retained.

    Tier-C msg-954 §3: "``.model`` は tier のエコーなので provenance に使わ
    ない". Lexora answers an Anthropic-compatible request by echoing the tier
    alias (``"naysayer"``), never the concrete backend model — measured in
    msg-950 §2. Recording it would put a value that LOOKS like provenance
    into the event log's ``model_id`` field, which is precisely the overclaim
    this whole thread exists to remove. The value of P-1c is operational
    observability, not proof of independence.

    An ``AssistantMessage`` in this fake carries ``model="gemini"``, so a
    naive "keep everything" implementation would leak exactly the misleading
    datum. Pinning the absence is the point of this test.
    """
    captured: list[ReplyDraft] = []
    client = _FakeClient([_assistant("critique"), _result()])
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=_factory(client, []),
        preflight=_preflight_ok(),
        turn_rows=_turn_rows_ok(),
    )
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx(captured))
    await adapter.deliver_event(handle, _event())

    meta = captured[0].adapter_metadata
    assert "model" not in meta
    assert "model_id" not in meta
    assert "sdk_model" not in meta
    assert "gemini" not in repr(meta)


@pytest.mark.anyio
async def test_reply_body_is_unchanged_by_result_retention(tmp_path: Path) -> None:
    """Retaining the ``ResultMessage`` must not alter the posted critique text."""
    captured: list[ReplyDraft] = []
    client = _FakeClient([_assistant("a"), _assistant("b"), _result()])
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=_factory(client, []),
        preflight=_preflight_ok(),
        turn_rows=_turn_rows_ok(),
    )
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx(captured))
    await adapter.deliver_event(handle, _event())
    assert captured[0].body == "ab"


@pytest.mark.anyio
async def test_self_post_is_filtered(tmp_path: Path) -> None:
    captured: list[ReplyDraft] = []
    client = _FakeClient([_assistant("x"), _result()])
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=_factory(client, []),
        preflight=_preflight_ok(),
        turn_rows=_turn_rows_ok(),
    )
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx(captured))
    await adapter.deliver_event(handle, _event(author="naysayer-1"))  # our own echoed post
    assert captured == []
    assert client.queries == []


# --------------------------------------------------------------------------- #
# P-2 — spawn-time preflight attestation (msg-953 §3 / Tier-C msg-954 §3)
# --------------------------------------------------------------------------- #


def _attestation(*, backend: str = "gemini") -> AttestationRecord:
    # ADR-14 §7.3: design-time routes to the Gemini-only tier until its inputs are wired.
    return AttestationRecord(
        tier="naysayer-gemini",
        backend=backend,
        expected="gemini",
        route="lexora.local:8110",
        probe="cost-row#6032",
        scope="probe",
        at=_TS,
    )


def _preflight_ok(calls: list[int] | None = None) -> Callable[[], Any]:
    async def run() -> AttestationRecord:
        if calls is not None:
            calls.append(1)
        return _attestation()

    return run


def _turn_rows_ok(
    seen: list[str] | None = None, *, backend: str = "gemini", row_id: int = 7001
) -> Callable[[str], Any]:
    """Fake ``/stats/costs/recent?trace_id=`` reader: one row for the asked trace.

    ``seen`` collects the trace ids the adapter asked for, so a test can join
    them to the header the turn's subprocess was configured with.
    """

    async def read(trace_id: str) -> list[dict[str, Any]]:
        if seen is not None:
            seen.append(trace_id)
        return [
            {
                "id": row_id,
                "trace_id": trace_id,
                "backend": backend,
                "tier": "naysayer",
                "endpoint": "/v1/messages",
            }
        ]

    return read


def _preflight_failing(exc: Exception) -> Callable[[], Any]:
    async def run() -> AttestationRecord:
        raise exc

    return run


@pytest.mark.anyio
async def test_spawn_runs_a_dry_run_preflight_and_discards_the_record(
    tmp_path: Path,
) -> None:
    """1-turn-1-session
    (T-naysayer-sdk-session-carries-the-whole-conversation-every-turn): spawn
    still probes so an unroutable / mis-credentialed configuration fails at
    attach time (protects the orchestrator + human from a mysterious
    first-turn failure), but the observation itself is DISCARDED. Stamping the
    spawn-time probe onto later posts is exactly the per-process independence
    claim D-2 rejects. The record only appears once
    :meth:`deliver_event` runs its own per-verdict preflight.
    """
    calls: list[int] = []
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=_factory(_FakeClient([_assistant("x"), _result()]), []),
        preflight=_preflight_ok(calls),
        turn_rows=_turn_rows_ok(),
    )
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))
    # Dry-run happened (fail-loud at attach time is the whole point of keeping it)…
    assert calls == [1]
    # …but the record is NOT retained — attestation is per-verdict, not per-process.
    assert adapter.attestation_record(handle) is None


@pytest.mark.anyio
async def test_per_turn_preflight_populates_the_record_deliver_event_reads(
    tmp_path: Path,
) -> None:
    """The record the dispatcher's ``attestation_record`` reads comes from the
    per-turn preflight, not the dry-run at spawn.

    The dispatcher looks up ``attestation_record(handle)`` after ``on_reply``
    (see ``dispatcher/core.py``); ``on_reply`` fires inside ``deliver_event``,
    which sets ``session.attestation`` at the top of the turn. So even though
    spawn discards its probe, a naysayer post always carries an ``attest:``
    line stamped with the CURRENT turn's observation.
    """
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=_factory(_FakeClient([_assistant("x"), _result()]), []),
        preflight=_preflight_ok(),
        turn_rows=_turn_rows_ok(),
    )
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))
    assert adapter.attestation_record(handle) is None  # dry-run was discarded
    await adapter.deliver_event(handle, _event())
    record = adapter.attestation_record(handle)
    assert record is not None
    assert record.backend == "gemini"


@pytest.mark.anyio
async def test_spawn_refuses_when_the_preflight_fails(tmp_path: Path) -> None:
    """★ Fail-closed: no session, therefore no turn, therefore no post.

    ``docs/deploy.md:73`` has always claimed the naysayer "refuses to spawn"
    without a working independent route; before P-2 the only thing checked was
    whether the env var was a non-empty string. This is the check that makes the
    refusal about the route actually resolving to the expected backend.
    """
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=_factory(_FakeClient([_assistant("x"), _result()]), []),
        preflight=_preflight_failing(PreflightError("backend mismatch: got vllm, expected gemini")),
    )
    with pytest.raises(NaysayerSdkSpawnError) as excinfo:
        await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))
    assert "backend mismatch" in str(excinfo.value)


@pytest.mark.anyio
async def test_failed_preflight_leaves_no_session_behind(tmp_path: Path) -> None:
    """A refused spawn must not leave a half-built session the loop could reuse."""
    client = _FakeClient([_assistant("x"), _result()])
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=_factory(client, []),
        preflight=_preflight_failing(PreflightError("unreachable")),
    )
    with pytest.raises(NaysayerSdkSpawnError):
        await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))
    assert adapter._sessions == {}


@pytest.mark.anyio
async def test_preflight_runs_before_the_sdk_session_is_connected(tmp_path: Path) -> None:
    """Order matters: a failing preflight must not leave an SDK subprocess running.

    The SDK client is a real subprocess in production. Connecting first and then
    refusing would leak one per refused spawn, and ``halt`` is never called for a
    session that was never returned.
    """
    client = _FakeClient([_assistant("x"), _result()])
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=_factory(client, []),
        preflight=_preflight_failing(PreflightError("unreachable")),
    )
    with pytest.raises(NaysayerSdkSpawnError):
        await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))
    assert client.connected is False


@pytest.mark.anyio
async def test_attestation_record_is_none_for_an_unknown_handle(tmp_path: Path) -> None:
    """Duck-typed getter contract: unknown handle → ``None``, matched-and-attested
    handle → the current record. Post-deliver_event we know the record is set
    (per-turn preflight writes it); an unknown handle must never fall through
    to return someone else's record.
    """
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=_factory(_FakeClient([_assistant("x"), _result()]), []),
        preflight=_preflight_ok(),
        turn_rows=_turn_rows_ok(),
    )
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))
    await adapter.deliver_event(handle, _event())  # populates session.attestation
    other = SessionHandle(
        session_id="01JOTHER",
        instance_id="naysayer-1",
        adapter_id="naysayer-sdk",
        thread_ref=_thread_ref(),
        role=Role.NAYSAYER,
        started_at=_TS,
    )
    assert adapter.attestation_record(handle) is not None
    assert adapter.attestation_record(other) is None


@pytest.mark.anyio
async def test_missing_base_url_is_refused_without_burning_a_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cheap check stays first: no URL → refuse without paying for a probe."""
    monkeypatch.delenv("MINDWIRE_NAYSAYER_BASE_URL", raising=False)
    calls: list[int] = []
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url="",
        preflight=_preflight_ok(calls),
        turn_rows=_turn_rows_ok(),
    )
    with pytest.raises(NaysayerSdkSpawnError):
        await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))
    assert calls == []


def test_adapters_do_not_import_the_marker_builder() -> None:
    """msg-834 §2 (c) — including transitively, now that P-2 adds a module.

    ``naysayer/preflight.py`` needs the same credential-guarded route reducer
    the ``source:`` line uses. Importing it FROM ``source_marker`` would drag the
    marker builder into the adapter's import graph through the back door, so the
    reducer was extracted to its own module and both sides import that instead.

    Checked over the parsed import statements, not over the file text: the
    adapter legitimately *mentions* ``source_marker`` — its getter is called
    ``source_marker_options`` and its comments discuss the marker at length. A
    substring check would call that an import and be wrong.
    """
    import ast

    import spirrow_mindwire.adapters.naysayer_sdk as sdk_mod
    import spirrow_mindwire.naysayer.preflight as preflight_mod

    for module in (sdk_mod, preflight_mod):
        tree = ast.parse(Path(module.__file__ or "").read_text(encoding="utf-8"))
        imported: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module is not None:
                imported.append(node.module)
            elif isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
        offenders = [name for name in imported if name.split(".")[-1] == "source_marker"]
        assert offenders == [], f"{module.__name__} imports the marker builder: {offenders}"


# --------------------------------------------------------------------------- #
# T-sdk-is-error-loses-the-reason — the naysayer side of the same fix
# --------------------------------------------------------------------------- #


@pytest.mark.anyio
async def test_naysayer_sdk_is_error_carries_the_reason_and_the_specific_code(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Naysayer turns are the most expensive to lose — they burn paid Lexora tier.

    Fixing only ``claude_code_sdk`` would leave the very failure category with
    the largest per-incident cost still opaque. This asserts the naysayer path
    also emits the structured marker AND uses ``adapter.sdk_is_error`` as its
    ``ErrorInfo.code``.
    """
    err_result = ResultMessage(
        subtype="error_during_execution",
        duration_ms=250,
        duration_api_ms=200,
        is_error=True,
        num_turns=1,
        session_id="nay-sid",
        stop_reason=None,
        result="Gemini backend returned 500",
    )
    client = _FakeClient([_assistant("started"), err_result])
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=_factory(client, []),
        preflight=_preflight_ok(),
        turn_rows=_turn_rows_ok(),
    )
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))
    with pytest.raises(NaysayerSdkDeliveryError) as excinfo:
        await adapter.deliver_event(handle, _event())
    hs = await adapter.health(handle)
    assert hs.state is SessionState.FAILED
    assert hs.error is not None
    assert hs.error.code == "adapter.sdk_is_error"
    assert "Gemini backend returned 500" in hs.error.message
    assert "Gemini backend returned 500" in str(excinfo.value)

    out = capsys.readouterr().out
    assert "sdk_error_detail=" in out
    assert '"reason_source": "result"' in out


@pytest.mark.anyio
async def test_naysayer_on_reply_failure_uses_the_on_reply_code(tmp_path: Path) -> None:
    """The dispatcher callback raising is a separate branch from an SDK failure."""

    async def on_reply(_draft: ReplyDraft) -> None:
        raise RuntimeError("magickit post failed")

    async def on_event_log(_event: Event) -> None:
        return None

    ctx = SpawnContext(
        on_reply=on_reply,
        on_event_log=on_event_log,
        own_role=Role.NAYSAYER,
        own_instance_id="naysayer-1",
    )
    client = _FakeClient([_assistant("VERDICT: object."), _result()])
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=_factory(client, []),
        preflight=_preflight_ok(),
        turn_rows=_turn_rows_ok(),
    )
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, ctx)
    with pytest.raises(NaysayerSdkDeliveryError):
        await adapter.deliver_event(handle, _event())
    hs = await adapter.health(handle)
    assert hs.state is SessionState.FAILED
    assert hs.error is not None
    # Distinct from ``adapter.sdk_is_error`` and from ``adapter.delivery_failed``:
    # the operator's next hand is "look at the chatroom post path", not "look at
    # the SDK stream".
    assert hs.error.code == "adapter.on_reply_failed"


@pytest.mark.anyio
async def test_end_to_end_a_naysayer_post_carries_both_marker_lines(tmp_path: Path) -> None:
    """★ The real adapter through the real dispatcher, onto a real posted body.

    Every other test here checks one hop. This one checks that the hops are
    joined: ``NaysayerSdkAdapter`` is the sole ``NAYSAYER_QUALIFIED`` adapter the
    registry hands the naysayer slot to, so this is the production path, and the
    thing being pinned is that a naysayer reply now leaves with BOTH lines —

        <!-- source: … route=… tier=… -->   what the session was configured to do
        <!-- attest: … backend=… -->        what the gateway's ledger said it did

    A unit test on the getter cannot see a dispatcher that fails to call it. The
    getter existed and returned records for a whole release while nothing read
    them; that is precisely the defect msg-960 caught, and only an end-to-end
    assertion would have caught it earlier.
    """
    from spirrow_mindwire.dispatcher.core import Dispatcher
    from spirrow_mindwire.dispatcher.registry import InMemoryAdapterRegistry

    class _Gateway:
        def __init__(self) -> None:
            self.posts: list[str] = []

        async def post_reply(
            self,
            thread_ref: ThreadRef,
            *,
            author: str,
            body: str,
            reply_to_msg_id: str | None,
            idempotency_key: str,
            role: Role | None = None,
        ) -> str:
            self.posts.append(body)
            return "posted-1"

    async def codex_preflight() -> AttestationRecord:
        # ADR-14 §10: the turn goes to the codex tier, so the probe and the turn's own row are
        # the codex tier's. The shared stubs answer for the Gemini tier, which route_tier no
        # longer picks; with them the attest line would name a tier the source line does not.
        return replace(_attestation(backend="codex"), tier="naysayer", expected="codex")

    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url="http://{{IP_SERVICES}}:8110",
        client_factory=_factory(_FakeClient([_assistant("VERDICT: object."), _result()]), []),
        preflight=codex_preflight,
        turn_rows=_turn_rows_ok(backend="codex"),
    )
    registry = InMemoryAdapterRegistry()
    registry.register(adapter)
    gateway = _Gateway()
    disp = Dispatcher(registry=registry, gateway=gateway)

    handle = await disp.spawn_instance(_thread_ref(), Role.NAYSAYER, "naysayer-1")
    await disp.dispatch(handle, _event(msg_id="m42"))

    lines = gateway.posts[0].rstrip().splitlines()
    assert lines[0] == "VERDICT: object."
    assert lines[-2] == (
        "<!-- source: tools=0 · mcp=0 · setting_sources=empty "
        "· route={{IP_SERVICES}}:8110 · tier=naysayer -->"
    )
    # The stamp is the TURN's attestation: its own row (7001, from the trace-id
    # read-back), ``scope=turn`` — not the preflight probe's row 6032.
    assert re.fullmatch(
        r"<!-- attest: tier=naysayer · backend=codex · expected=codex "
        r"· route=lexora\.local:8110 · probe=cost-row#7001 · scope=turn "
        r"· at=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ -->",
        lines[-1],
    ), lines[-1]


@pytest.mark.anyio
async def test_spawn_isolates_host_settings_and_mcp_config(tmp_path: Path) -> None:
    """The naysayer session inherits neither host settings nor host MCP servers.

    ``tools=[]`` disables the built-ins and says nothing about MCP, so without
    these two the session still holds this host account's claude.ai connector
    tools. No naysayer failure has been observed from that — the observed one
    was the proposer's — but the exposure is the same, and for an independent
    reviewer it also widens what the review can touch.
    """
    captured: list[Any] = []
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url="http://{{IP_SERVICES}}:8110",
        client_factory=_factory(_FakeClient([_assistant("VERDICT: object."), _result()]), captured),
        preflight=_preflight_ok(),
        turn_rows=_turn_rows_ok(),
    )
    # 1-turn-1-session: the factory is called per turn in ``deliver_event``,
    # not at spawn. Inspect the stored options directly for the invariant
    # (options is built at spawn and handed unchanged to every per-turn factory).
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))
    stored = adapter.source_marker_options(handle)
    assert stored.setting_sources == []
    assert stored.strict_mcp_config is True


# --------------------------------------------------------------------------- #
# T-naysayer-sdk-session-carries-the-whole-conversation-every-turn
#   — 1-turn-1-session lifecycle: per-turn client, shutdown-failure contract
# --------------------------------------------------------------------------- #


class _ShutdownRecordingClient(_FakeClient):
    """``_FakeClient`` that records interrupt/disconnect calls so tests can
    assert the per-turn ``try/finally`` actually shuts the client down."""

    def __init__(self, responses: list[Any]) -> None:
        super().__init__(responses)
        self.interrupted = 0
        self.disconnected = 0

    async def interrupt(self) -> None:
        self.interrupted += 1

    async def disconnect(self) -> None:
        self.disconnected += 1


class _CountingFactory:
    """Client-factory that returns a fresh :class:`_ShutdownRecordingClient` on
    every call and records the call count + options each call received."""

    def __init__(self, responses_per_turn: list[list[Any]]) -> None:
        self._responses_per_turn = list(responses_per_turn)
        self.calls: list[Any] = []
        self.clients: list[_ShutdownRecordingClient] = []

    def __call__(self, options: Any) -> _ShutdownRecordingClient:
        self.calls.append(options)
        responses = self._responses_per_turn.pop(0)
        client = _ShutdownRecordingClient(responses)
        self.clients.append(client)
        return client


@pytest.mark.anyio
async def test_deliver_event_builds_a_fresh_client_per_turn_and_shuts_it_down(
    tmp_path: Path,
) -> None:
    """Two consecutive turns each build their own subprocess and shut it down.

    This is the whole point of the 1-turn-1-session change: bounding the
    SDK-side conversation buffer to one turn is what stops the O(n²)
    input-token growth. Pin it by counting factory calls, then confirm both
    per-turn clients were fully shut down (interrupt + disconnect on each).
    """
    factory = _CountingFactory(
        [
            [_assistant("first"), _result()],
            [_assistant("second"), _result()],
        ]
    )
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=factory,
        preflight=_preflight_ok(),
        turn_rows=_turn_rows_ok(),
    )
    captured: list[ReplyDraft] = []
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx(captured))
    # No client is built at spawn — the per-turn lifecycle is the whole point.
    assert factory.calls == []
    await adapter.deliver_event(handle, _event(msg_id="m1"))
    await adapter.deliver_event(handle, _event(msg_id="m2"))
    assert len(factory.calls) == 2
    assert len(captured) == 2
    for client in factory.clients:
        # Each per-turn client received ``interrupt`` AND ``disconnect`` from the
        # try/finally shutdown path — no leaked subprocess between turns.
        assert client.interrupted == 1
        assert client.disconnected == 1
    # Each per-turn factory call gets its own copy of the stored options, equal to
    # it in everything but the trace header (msg-834 §2 (a) still holds for every
    # field the marker renders), and the two turns carry DIFFERENT trace ids.
    stored = adapter.source_marker_options(handle)
    for call in factory.calls:
        assert replace(call, env=stored.env) == stored
    assert factory.calls[0].env[CUSTOM_HEADERS_ENV] != factory.calls[1].env[CUSTOM_HEADERS_ENV]


class _RaisingConnectClient(_ShutdownRecordingClient):
    """SDK client whose ``connect`` raises to exercise partial init safety."""

    async def connect(self) -> None:
        raise RuntimeError("connect failed")


@pytest.mark.anyio
async def test_partial_init_safe_when_connect_raises(tmp_path: Path) -> None:
    """AC #2 (msg-4098): ``factory`` / ``connect`` / ``query`` / ``drain`` can each
    raise; the ``finally`` shutdown must not fall over trying to shut down a
    partially-initialised client. Regression against
    ``UnboundLocalError`` on the ``client`` name and against ``AttributeError``
    from calling ``_shutdown(None)``.

    We assert that the caller gets the wrapped ``NaysayerSdkDeliveryError`` and
    the session reaches ``FAILED`` — the exact contract of the main ``except``
    blocks. If ``finally`` swallowed the original with an ``UnboundLocalError``
    the caller would see the wrong exception instead.
    """
    client = _RaisingConnectClient([_assistant("never yielded"), _result()])

    def factory(options: Any) -> _RaisingConnectClient:
        return client

    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=factory,
        preflight=_preflight_ok(),
        turn_rows=_turn_rows_ok(),
    )
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))
    with pytest.raises(NaysayerSdkDeliveryError) as excinfo:
        await adapter.deliver_event(handle, _event())
    # Original cause preserved (not replaced by an UnboundLocalError):
    assert "connect failed" in str(excinfo.value)
    hs = await adapter.health(handle)
    assert hs.state is SessionState.FAILED
    assert hs.error is not None
    assert hs.error.code == "adapter.delivery_failed"


@pytest.mark.anyio
async def test_partial_init_safe_when_factory_raises(tmp_path: Path) -> None:
    """AC #2 (msg-4098) — factory side of the same guarantee.

    If the factory itself throws, ``client`` never binds. A naive ``finally``
    that referred to a bare ``client`` name would ``UnboundLocalError`` here.
    Assert the original factory error propagates wrapped as a delivery error
    with the session in ``FAILED``.
    """

    def factory(options: Any) -> Any:
        raise RuntimeError("factory blew up")

    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=factory,
        preflight=_preflight_ok(),
        turn_rows=_turn_rows_ok(),
    )
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))
    with pytest.raises(NaysayerSdkDeliveryError) as excinfo:
        await adapter.deliver_event(handle, _event())
    assert "factory blew up" in str(excinfo.value)
    hs = await adapter.health(handle)
    assert hs.state is SessionState.FAILED


class _ShutdownFailingClient(_FakeClient):
    """SDK client whose ``interrupt`` succeeds but ``disconnect`` raises.

    Chosen because ``_shutdown`` calls ``interrupt`` then ``disconnect``; the
    tested failure mode is "shutdown itself throws after the main body ran",
    which is what happens when the subprocess died between drain and shutdown
    or when the pipe was already closed.
    """

    async def disconnect(self) -> None:
        raise RuntimeError("disconnect failed")


@pytest.mark.anyio
async def test_shutdown_failure_after_successful_turn_is_propagated(
    tmp_path: Path,
) -> None:
    """AC #5a (msg-4102): on the ``body_success + shutdown fails`` path the
    caller receives a wrapped :class:`NaysayerSdkDeliveryError` with
    ``session.state == FAILED`` and ``session.error.code == "adapter.shutdown_failed"``.

    A silent-swallow implementation would let this test pass its ``on_reply``
    step (the reply was already emitted) and return normally from
    ``deliver_event``. Fail-loud is the point: an un-shut-down subprocess in
    the Codex Pro tier burns the 5-hour quota, so a leak must never be
    hidden.
    """

    class _RaisingDisconnectFactory:
        def __init__(self) -> None:
            self.clients: list[_ShutdownFailingClient] = []

        def __call__(self, options: Any) -> _ShutdownFailingClient:
            c = _ShutdownFailingClient([_assistant("critique text"), _result()])
            self.clients.append(c)
            return c

    factory = _RaisingDisconnectFactory()
    captured: list[ReplyDraft] = []
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=factory,
        preflight=_preflight_ok(),
        turn_rows=_turn_rows_ok(),
    )
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx(captured))
    with pytest.raises(NaysayerSdkDeliveryError) as excinfo:
        await adapter.deliver_event(handle, _event())
    # The main body (query→drain) DID complete — that is exactly why
    # ``body_success`` was flipped. But shutdown runs in the main try's
    # ``finally`` before the separate ``on_reply`` try block, so a shutdown
    # failure interrupts delivery ahead of the post. That is the confirmed
    # design (msg-4102): a leaked subprocess is treated as a whole-turn
    # failure, not a "post the reply anyway" degradation.
    assert captured == []
    # Contract match with the main ``except`` blocks:
    assert "subprocess may have leaked" in str(excinfo.value)
    # The exception carries the same code as session.error so the conductor's ``error_code=`` can
    # name it (T-successful-turn-quarantined-on-sdk-lifecycle-failure, msg-4440). ``code`` is
    # declared on the base ``AdapterDeliveryError`` (msg-4910), so this is a typed read.
    assert excinfo.value.code == "adapter.shutdown_failed"
    # The code lives on the class (one place); session.error reads the same attribute,
    # and the subclass still satisfies every ``except NaysayerSdkDeliveryError`` site.
    assert type(excinfo.value) is NaysayerSdkShutdownError
    assert isinstance(excinfo.value, NaysayerSdkDeliveryError)
    assert NaysayerSdkShutdownError.code == "adapter.shutdown_failed"
    assert isinstance(excinfo.value.__cause__, RuntimeError)
    assert "disconnect failed" in str(excinfo.value.__cause__)
    hs = await adapter.health(handle)
    assert hs.state is SessionState.FAILED
    assert hs.error is not None
    assert hs.error.code == "adapter.shutdown_failed"
    assert "disconnect failed" in hs.error.message


class _QueryFailsAndDisconnectFailsClient(_FakeClient):
    """SDK client where the main path (query) raises AND shutdown (disconnect)
    also raises. Exercises the ``body_success is False`` branch of the
    ``finally`` — the ORIGINAL exception must reach the caller, the shutdown
    failure must be logged only.
    """

    async def query(self, prompt: str) -> None:
        raise RuntimeError("query failed")

    async def disconnect(self) -> None:
        raise RuntimeError("disconnect also failed")


@pytest.mark.anyio
async def test_shutdown_failure_during_error_unwinding_does_not_mask_original(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """AC #5b (msg-4102): when the main path is already raising and shutdown
    ALSO fails, the caller must receive the ORIGINAL error (not the shutdown
    error), ``session.error.code`` must reflect the main-path failure (not
    ``adapter.shutdown_failed``), and the shutdown failure must be recorded in
    the log — no path is silent.

    A ``raise`` inside a ``finally`` while another exception is propagating
    replaces the in-flight exception. The intended behaviour is the opposite:
    the root cause (why the turn failed) is more informative than the fact
    that cleanup also stumbled. Log-only for the secondary preserves
    diagnostics without hiding the primary.
    """
    client = _QueryFailsAndDisconnectFailsClient([_assistant("never sent"), _result()])

    def factory(options: Any) -> _QueryFailsAndDisconnectFailsClient:
        return client

    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=factory,
        preflight=_preflight_ok(),
        turn_rows=_turn_rows_ok(),
    )
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))
    with (
        caplog.at_level("ERROR", logger="spirrow_mindwire.adapters.naysayer_sdk"),
        pytest.raises(NaysayerSdkDeliveryError) as excinfo,
    ):
        await adapter.deliver_event(handle, _event())
    # Caller receives the ORIGINAL failure, not the shutdown error:
    assert "query failed" in str(excinfo.value)
    hs = await adapter.health(handle)
    assert hs.state is SessionState.FAILED
    assert hs.error is not None
    # Main-path code, NOT ``adapter.shutdown_failed`` — the shutdown failure
    # must not overwrite the primary diagnosis.
    assert hs.error.code == "adapter.delivery_failed"
    # Nothing was silent: the shutdown failure was logged.
    assert any(
        "shutdown failed while unwinding another error" in rec.getMessage()
        for rec in caplog.records
    )


@pytest.mark.anyio
async def test_halt_after_a_successful_turn_needs_no_subprocess(
    tmp_path: Path,
) -> None:
    """Between turns there is no live per-turn client, so ``halt`` reads
    ``session.client is None`` on its steal-swap and skips shutdown — the
    turn's ``deliver_event`` finally already owned and disposed of the
    subprocess. Steal semantics (see ``_Session`` docstring): whichever
    coroutine reads a non-``None`` client under ``client_lock`` owns the
    shutdown; the other reads ``None`` and knows the shutdown is not
    theirs to do. Assert exactly one shutdown per per-turn client.
    """
    factory = _CountingFactory([[_assistant("critique"), _result()]])
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=factory,
        preflight=_preflight_ok(),
        turn_rows=_turn_rows_ok(),
    )
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))
    await adapter.deliver_event(handle, _event())
    await adapter.halt(handle)
    hs = await adapter.health(handle)
    assert hs.state is SessionState.HALTED
    # Each per-turn client was already fully shut down by deliver_event; halt
    # must not add a second shutdown.
    for client in factory.clients:
        assert client.interrupted == 1
        assert client.disconnected == 1


# --------------------------------------------------------------------------- #
# PR-gate feedback (PR-338 @ e26288a): halt() must interrupt an in-flight turn.
# The earlier 1-turn-1-session commit stripped halt of its cancellation power,
# letting a running subprocess keep burning tokens after halt returned and
# letting the turn still post its reply. These tests pin the fix.
# --------------------------------------------------------------------------- #


class _MidDrainPausingClient(_ShutdownRecordingClient):
    """A client that blocks inside ``receive_response`` until an external
    event is set, letting a test invoke :meth:`halt` while the turn is
    mid-drain and observe the effect on the subprocess and the reply path.

    ``interrupt`` releases the pause event so a halt-triggered
    :func:`_shutdown` unblocks the drain rather than deadlocking the
    ``deliver_event`` task — this matches the real SDK contract that
    ``interrupt`` causes any pending ``receive_response`` to unwind.
    """

    def __init__(self, responses: list[Any]) -> None:
        super().__init__(responses)
        self.mid_drain = asyncio.Event()
        self.release = asyncio.Event()

    async def receive_response(self) -> AsyncIterator[Any]:
        self.mid_drain.set()
        await self.release.wait()
        for msg in self._responses:
            yield msg

    async def interrupt(self) -> None:
        await super().interrupt()
        # Real ClaudeSDKClient.interrupt unblocks the pending
        # receive_response; simulate that so the deliver_event task can
        # unwind after halt cancels the turn.
        self.release.set()


@pytest.mark.anyio
async def test_halt_during_a_running_turn_actively_shuts_down_the_subprocess(
    tmp_path: Path,
) -> None:
    """PR-gate blocking (PR-338 @ e26288a): if ``halt`` is called while
    ``deliver_event`` is mid-drain, the running per-turn subprocess must
    actually be interrupted+disconnected — flipping ``state = HALTED``
    while leaving the client alive was the regression.

    The pausing client parks the drain until an external signal; the test
    calls ``halt`` while the drain is parked; ``halt`` must steal the
    client, call ``interrupt`` (which the fake uses to unblock the drain)
    and ``disconnect``, and reach ``HALTED``.
    """
    client = _MidDrainPausingClient([_assistant("critique"), _result()])

    def factory(options: Any) -> _MidDrainPausingClient:
        return client

    captured: list[ReplyDraft] = []
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=factory,
        preflight=_preflight_ok(),
        turn_rows=_turn_rows_ok(),
    )
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx(captured))

    deliver_task = asyncio.create_task(adapter.deliver_event(handle, _event()))
    # Wait until deliver_event is parked inside receive_response — that is
    # the state the pr-gate cared about (subprocess live, not between turns).
    await asyncio.wait_for(client.mid_drain.wait(), timeout=2.0)

    await adapter.halt(handle)

    # halt owned the swap and drove interrupt+disconnect on the live client.
    assert client.interrupted == 1
    assert client.disconnected == 1

    # deliver_event must unwind and NOT post the reply — a halted turn is
    # not the naysayer's to speak. It may either return silently (drain
    # completed after the interrupt) or raise (halted mid-drain), but
    # either way ``on_reply`` was not called.
    with contextlib.suppress(NaysayerSdkDeliveryError):
        await asyncio.wait_for(deliver_task, timeout=2.0)
    assert captured == []

    hs = await adapter.health(handle)
    assert hs.state is SessionState.HALTED


@pytest.mark.anyio
async def test_halt_during_a_running_turn_is_exactly_one_shutdown(
    tmp_path: Path,
) -> None:
    """Steal semantics: the read-and-swap under ``client_lock`` guarantees
    that exactly one coroutine (halt or deliver_event's finally) calls
    ``_shutdown`` on the per-turn client — no double-shutdown even when
    halt races with the drain.

    Concretely: after both ``halt`` returns and the ``deliver_event`` task
    finishes, ``interrupted`` and ``disconnected`` are each exactly 1.
    """
    client = _MidDrainPausingClient([_assistant("critique"), _result()])

    def factory(options: Any) -> _MidDrainPausingClient:
        return client

    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=factory,
        preflight=_preflight_ok(),
        turn_rows=_turn_rows_ok(),
    )
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))
    deliver_task = asyncio.create_task(adapter.deliver_event(handle, _event()))
    await asyncio.wait_for(client.mid_drain.wait(), timeout=2.0)
    await adapter.halt(handle)
    with contextlib.suppress(NaysayerSdkDeliveryError):
        await asyncio.wait_for(deliver_task, timeout=2.0)
    assert client.interrupted == 1
    assert client.disconnected == 1


class _HangingShutdownClient(_ShutdownRecordingClient):
    """Client that never returns from ``disconnect``, so halt's grace
    timeout is the only thing that gets us out."""

    async def disconnect(self) -> None:
        await asyncio.Event().wait()  # never set


@pytest.mark.anyio
async def test_halt_grace_timeout_fires_halt_failed(tmp_path: Path) -> None:
    """The pre-existing halt contract (before the 1-turn-1-session change)
    honoured ``grace`` via :func:`asyncio.wait_for` and raised
    :class:`NaysayerSdkHaltError` with ``session.error.code =
    "adapter.halt_failed"`` on timeout. Restore that guarantee now that
    ``halt`` runs shutdown again.
    """
    client = _MidDrainPausingClient([_assistant("critique"), _result()])

    # Swap disconnect for the hanging variant on this one instance.
    async def _hanging_disconnect() -> None:
        await asyncio.Event().wait()

    client.disconnect = _hanging_disconnect  # type: ignore[method-assign]

    def factory(options: Any) -> _MidDrainPausingClient:
        return client

    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=factory,
        preflight=_preflight_ok(),
        turn_rows=_turn_rows_ok(),
    )
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))
    deliver_task = asyncio.create_task(adapter.deliver_event(handle, _event()))
    await asyncio.wait_for(client.mid_drain.wait(), timeout=2.0)
    with pytest.raises(NaysayerSdkHaltError):
        await adapter.halt(handle, grace=timedelta(milliseconds=50))
    hs = await adapter.health(handle)
    assert hs.state is SessionState.FAILED
    assert hs.error is not None
    assert hs.error.code == "adapter.halt_failed"
    # Unblock the paused drain so the deliver task can finish; halt already
    # called interrupt so release is set, but be defensive.
    client.release.set()
    with contextlib.suppress(NaysayerSdkDeliveryError):
        await asyncio.wait_for(deliver_task, timeout=2.0)


@pytest.mark.anyio
async def test_halt_between_turns_is_a_pure_state_transition(
    tmp_path: Path,
) -> None:
    """When no turn is in flight, ``session.client`` is ``None``; halt reads
    that under the swap lock and skips shutdown entirely — no factory call,
    no subprocess touched. State advances IDLE → HALTED directly.
    """
    factory = _CountingFactory([[_assistant("critique"), _result()]])
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=factory,
        preflight=_preflight_ok(),
        turn_rows=_turn_rows_ok(),
    )
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))
    # No deliver_event has run — session.client is None from spawn.
    await adapter.halt(handle)
    hs = await adapter.health(handle)
    assert hs.state is SessionState.HALTED
    # halt did not construct any client.
    assert factory.calls == []


# --------------------------------------------------------------------------- #
# PR-gate on PR-338 @ 5a3d99b:
#   (1) deliver_event's own shutdown must be bounded, and a halt that arrives
#       while that shutdown is in flight must not report a clean halt;
#   (2) a fast halt that reaches HALTED before deliver_event's except block
#       runs must not be clobbered to FAILED.
# --------------------------------------------------------------------------- #


class _DisconnectBlocksClient(_ShutdownRecordingClient):
    """``disconnect`` signals that it started, then blocks until released
    (never, unless the test sets ``release_disconnect``)."""

    def __init__(self, responses: list[Any]) -> None:
        super().__init__(responses)
        self.disconnect_started = asyncio.Event()
        self.release_disconnect = asyncio.Event()

    async def disconnect(self) -> None:
        self.disconnect_started.set()
        await self.release_disconnect.wait()
        self.disconnected += 1


def _adapter_with(tmp_path: Path, client: Any, *, shutdown_grace: timedelta) -> NaysayerSdkAdapter:
    def factory(options: Any) -> Any:
        return client

    return NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=factory,
        preflight=_preflight_ok(),
        turn_rows=_turn_rows_ok(),
        shutdown_grace=shutdown_grace,
    )


@pytest.mark.anyio
async def test_deliver_owned_shutdown_is_bounded_by_shutdown_grace(
    tmp_path: Path,
) -> None:
    """A hung ``disconnect`` after a successful turn no longer parks
    deliver_event forever: ``shutdown_grace`` expires and the turn fails with
    ``adapter.shutdown_failed`` (the AC 5a contract); no reply is posted."""
    client = _DisconnectBlocksClient([_assistant("critique"), _result()])
    adapter = _adapter_with(tmp_path, client, shutdown_grace=timedelta(milliseconds=50))
    captured: list[ReplyDraft] = []
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx(captured))

    with pytest.raises(NaysayerSdkDeliveryError) as exc_info:
        await asyncio.wait_for(adapter.deliver_event(handle, _event()), timeout=2.0)
    assert isinstance(exc_info.value.__cause__, TimeoutError)
    hs = await adapter.health(handle)
    assert hs.state is SessionState.FAILED
    assert hs.error is not None
    assert hs.error.code == "adapter.shutdown_failed"
    assert captured == []


@pytest.mark.anyio
async def test_halt_during_deliver_owned_shutdown_reports_the_failure(
    tmp_path: Path,
) -> None:
    """Rescue-halt scenario: deliver_event's finally already swapped the
    client out and its shutdown hangs. halt reads ``client is None`` but must
    NOT return a clean HALTED — it waits for the in-flight shutdown and, when
    deliver_event records ``adapter.shutdown_failed``, raises."""
    client = _DisconnectBlocksClient([_assistant("critique"), _result()])
    adapter = _adapter_with(tmp_path, client, shutdown_grace=timedelta(milliseconds=100))
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))

    deliver_task = asyncio.create_task(adapter.deliver_event(handle, _event()))
    await asyncio.wait_for(client.disconnect_started.wait(), timeout=2.0)

    with pytest.raises(NaysayerSdkHaltError):
        await adapter.halt(handle, grace=timedelta(seconds=2))
    with pytest.raises(NaysayerSdkDeliveryError):
        await asyncio.wait_for(deliver_task, timeout=2.0)
    hs = await adapter.health(handle)
    assert hs.state is SessionState.FAILED
    assert hs.error is not None
    assert hs.error.code == "adapter.shutdown_failed"
    # halt did not run a second shutdown on the client deliver_event owned.
    assert client.interrupted == 1


@pytest.mark.anyio
async def test_halt_grace_bounds_its_wait_on_a_deliver_owned_shutdown(
    tmp_path: Path,
) -> None:
    """halt's ``grace`` bounds its wait on a shutdown it did not steal:
    shorter than the deliver-side bound → ``adapter.halt_failed``."""
    client = _DisconnectBlocksClient([_assistant("critique"), _result()])
    adapter = _adapter_with(tmp_path, client, shutdown_grace=timedelta(seconds=1))
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))

    deliver_task = asyncio.create_task(adapter.deliver_event(handle, _event()))
    await asyncio.wait_for(client.disconnect_started.wait(), timeout=2.0)

    with pytest.raises(NaysayerSdkHaltError):
        await adapter.halt(handle, grace=timedelta(milliseconds=50))
    hs = await adapter.health(handle)
    assert hs.state is SessionState.FAILED
    assert hs.error is not None
    assert hs.error.code == "adapter.halt_failed"
    client.release_disconnect.set()
    with contextlib.suppress(NaysayerSdkDeliveryError):
        await asyncio.wait_for(deliver_task, timeout=2.0)


@pytest.mark.anyio
async def test_halt_during_deliver_owned_shutdown_that_succeeds_is_halted(
    tmp_path: Path,
) -> None:
    """If the in-flight deliver-owned shutdown completes, halt ends HALTED
    and the turn's reply is not posted."""
    client = _DisconnectBlocksClient([_assistant("critique"), _result()])
    adapter = _adapter_with(tmp_path, client, shutdown_grace=timedelta(seconds=2))
    captured: list[ReplyDraft] = []
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx(captured))

    deliver_task = asyncio.create_task(adapter.deliver_event(handle, _event()))
    await asyncio.wait_for(client.disconnect_started.wait(), timeout=2.0)
    halt_task = asyncio.create_task(adapter.halt(handle, grace=timedelta(seconds=2)))
    await asyncio.sleep(0.01)
    assert not halt_task.done()  # halt is waiting on the in-flight shutdown
    client.release_disconnect.set()
    await asyncio.wait_for(halt_task, timeout=2.0)
    await asyncio.wait_for(deliver_task, timeout=2.0)
    hs = await adapter.health(handle)
    assert hs.state is SessionState.HALTED
    assert captured == []
    assert client.disconnected == 1


class _QueryRaisesLaterClient(_ShutdownRecordingClient):
    """``query`` parks until the test lets it go, then raises — modelling an
    interrupted stream whose error surfaces only after halt has finished."""

    def __init__(self, responses: list[Any]) -> None:
        super().__init__(responses)
        self.query_started = asyncio.Event()
        self.proceed = asyncio.Event()

    async def query(self, prompt: str) -> None:
        self.query_started.set()
        await self.proceed.wait()
        raise RuntimeError("stream closed by interrupt")


@pytest.mark.anyio
async def test_fast_halt_reaching_halted_is_not_clobbered_by_deliver_except(
    tmp_path: Path,
) -> None:
    """halt steals the client, shuts it down quickly and reaches HALTED
    before the interrupted query's exception reaches deliver_event's except
    block. That block must yield to halt for any shutdown state — not only
    HALTING — so the session stays HALTED with no delivery_failed error."""
    client = _QueryRaisesLaterClient([])
    adapter = _adapter_with(tmp_path, client, shutdown_grace=timedelta(seconds=2))
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))

    deliver_task = asyncio.create_task(adapter.deliver_event(handle, _event()))
    await asyncio.wait_for(client.query_started.wait(), timeout=2.0)
    await adapter.halt(handle)
    assert (await adapter.health(handle)).state is SessionState.HALTED

    client.proceed.set()
    with pytest.raises(NaysayerSdkDeliveryError):
        await asyncio.wait_for(deliver_task, timeout=2.0)
    hs = await adapter.health(handle)
    assert hs.state is SessionState.HALTED
    assert hs.error is None
    assert client.interrupted == 1
    assert client.disconnected == 1


# --------------------------------------------------------------------------- #
# PR-gate on PR-338 @ cc91962 (advisory, human-selected option A): a session
# that is already halted must not burn a per-turn preflight on deliver_event.
# --------------------------------------------------------------------------- #


@pytest.mark.anyio
async def test_deliver_event_on_a_halted_session_skips_the_preflight(
    tmp_path: Path,
) -> None:
    """The shutdown-state check at the top of ``deliver_event`` runs BEFORE the
    per-turn preflight, with no ``await`` between them, so a halted session
    refuses delivery without a network probe and without a factory call.
    """
    calls: list[int] = []
    factory = _CountingFactory([[_assistant("critique"), _result()]])
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=factory,
        preflight=_preflight_ok(calls),
        turn_rows=_turn_rows_ok(),
    )
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))
    assert calls == [1]  # spawn's dry-run
    await adapter.halt(handle)
    with pytest.raises(NaysayerSdkDeliveryError, match="cannot deliver"):
        await adapter.deliver_event(handle, _event())
    assert calls == [1]  # no per-turn preflight was run
    assert factory.calls == []
    hs = await adapter.health(handle)
    assert hs.state is SessionState.HALTED
    assert adapter.attestation_record(handle) is None


@pytest.mark.anyio
async def test_halt_during_a_failing_preflight_is_not_clobbered(
    tmp_path: Path,
) -> None:
    """``halt`` lands while the per-turn preflight is awaiting (no client yet,
    so halt is a pure state transition to HALTED); the preflight then fails.
    The preflight's except must yield to halt's authority exactly as the
    body's except blocks do — state stays HALTED, ``session.error`` stays empty.
    """
    started = asyncio.Event()
    release = asyncio.Event()
    spawned = False

    async def preflight() -> AttestationRecord:
        if not spawned:
            return _attestation()
        started.set()
        await release.wait()
        raise PreflightError("unreachable")

    factory = _CountingFactory([[_assistant("critique"), _result()]])
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=factory,
        preflight=preflight,
    )
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))
    spawned = True
    deliver_task = asyncio.create_task(adapter.deliver_event(handle, _event()))
    await asyncio.wait_for(started.wait(), timeout=2.0)
    await adapter.halt(handle)
    release.set()
    with pytest.raises(NaysayerSdkDeliveryError):
        await asyncio.wait_for(deliver_task, timeout=2.0)
    hs = await adapter.health(handle)
    assert hs.state is SessionState.HALTED
    assert adapter._sessions[handle].error is None
    assert factory.calls == []


@pytest.mark.anyio
async def test_halt_during_a_succeeding_preflight_spawns_no_subprocess(
    tmp_path: Path,
) -> None:
    """``halt`` lands while the per-turn preflight is awaiting and the
    preflight then *succeeds* (PR-gate on PR-342 @ 0090ce3). The halt must not
    be lost: the re-check of ``session.state`` under ``client_lock`` —
    immediately before the factory is called, with no await in between —
    refuses to publish a client. No subprocess is spawned, no reply is
    posted, state stays HALTED and ``session.error`` stays empty.
    """
    started = asyncio.Event()
    release = asyncio.Event()
    spawned = False

    async def preflight() -> AttestationRecord:
        if not spawned:
            return _attestation()
        started.set()
        await release.wait()
        return _attestation()

    captured: list[ReplyDraft] = []
    factory = _CountingFactory([[_assistant("critique"), _result()]])
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=factory,
        preflight=preflight,
    )
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx(captured))
    spawned = True
    deliver_task = asyncio.create_task(adapter.deliver_event(handle, _event()))
    await asyncio.wait_for(started.wait(), timeout=2.0)
    await adapter.halt(handle)
    release.set()
    with pytest.raises(NaysayerSdkDeliveryError, match="halted before"):
        await asyncio.wait_for(deliver_task, timeout=2.0)
    hs = await adapter.health(handle)
    assert hs.state is SessionState.HALTED
    assert adapter._sessions[handle].error is None
    assert adapter._sessions[handle].client is None
    assert factory.calls == []
    assert captured == []


# --------------------------------------------------------------------------- #
# the per-turn connect is bounded (Einstein msg-5054 advisory, T43 follow-up)
# --------------------------------------------------------------------------- #


class _HangingConnectClient(_ShutdownRecordingClient):
    """SDK client whose ``connect`` never returns."""

    async def connect(self) -> None:
        await asyncio.Event().wait()


@pytest.mark.anyio
async def test_a_per_turn_connect_that_hangs_fails_the_turn_inside_the_budget(
    tmp_path: Path,
) -> None:
    """The naysayer connects per turn, so a hung connect is not a spawn timeout and
    is not retried by the conductor. It must still end: the turn fails with the
    budget named, the session is FAILED, the abandoned client is shut down, and
    nothing is posted."""
    client = _HangingConnectClient([_assistant("never yielded"), _result()])

    def factory(options: Any) -> _HangingConnectClient:
        return client

    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=factory,
        preflight=_preflight_ok(),
        turn_rows=_turn_rows_ok(),
        connect_timeout_seconds=0.05,
    )
    captured: list[ReplyDraft] = []
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx(captured))

    with pytest.raises(NaysayerSdkDeliveryError) as excinfo:
        await asyncio.wait_for(adapter.deliver_event(handle, _event()), timeout=5.0)

    assert "SDK connect did not finish inside 0.05s" in str(excinfo.value)
    hs = await adapter.health(handle)
    assert hs.state is SessionState.FAILED
    assert hs.error is not None and hs.error.code == "adapter.delivery_failed"
    assert client.queries == []  # never reached the model
    assert client.disconnected == 1  # the abandoned client was torn down
    assert captured == []


def test_the_naysayer_connect_budget_is_the_shared_one() -> None:
    default = inspect.signature(NaysayerSdkAdapter.__init__).parameters["connect_timeout_seconds"]
    assert default.default is DEFAULT_CONNECT_TIMEOUT_SECONDS


# --------------------------------------------------------------------------- #
# T-per-turn-backend-attestation — the post is stamped from the turn's OWN rows
# --------------------------------------------------------------------------- #


def _turn_adapter(
    tmp_path: Path,
    *,
    opts: list[Any],
    client: _FakeClient | None = None,
    turn_rows: Callable[[str], Any] | None = None,
    model: str | None = None,
) -> NaysayerSdkAdapter:
    pinned: dict[str, Any] = {} if model is None else {"model": model}
    return NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=_factory(client or _FakeClient([_assistant("x"), _result()]), opts),
        preflight=_preflight_ok(),
        turn_rows=turn_rows if turn_rows is not None else _turn_rows_ok(),
        **pinned,
    )


@pytest.mark.anyio
async def test_the_turn_is_read_back_by_the_trace_id_its_own_subprocess_sent(
    tmp_path: Path,
) -> None:
    """★ The join: the id read back IS the id the turn's subprocess was told to send.

    The subprocess env carries ``ANTHROPIC_CUSTOM_HEADERS="X-Mindwire-Trace: <id>"``
    (the single format D-0a measured the production CLI to accept), and the
    turn attestation asks the ledger for exactly that ``<id>``. Break either side
    — a different id minted for the read, or a different header format — and
    this reds.
    """
    opts: list[Any] = []
    asked: list[str] = []
    adapter = _turn_adapter(tmp_path, opts=opts, turn_rows=_turn_rows_ok(asked))
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))
    await adapter.deliver_event(handle, _event())

    assert len(asked) == 1
    # The default adapter's tier comes from ``route_tier``, so the turn also carries the
    # ADR-14 §7.3 routing declaration as a second line (thread msg-6982).
    assert opts[0].env[CUSTOM_HEADERS_ENV] == custom_headers_env_value(asked[0], n3_routed=True)
    assert opts[0].env[CUSTOM_HEADERS_ENV] == (
        f"X-Mindwire-Trace: {asked[0]}\nX-Mindwire-N3-Route: v1"
    )
    record = adapter.attestation_record(handle)
    assert record is not None
    assert record.scope == "turn"
    assert record.probe == "cost-row#7001"  # the turn's row, not the probe's 6032


@pytest.mark.anyio
async def test_a_pinned_tier_turn_carries_no_n3_route_declaration(tmp_path: Path) -> None:
    """ADR-14 §7.3 (msg-6982): a pinned ``model`` was not classified by ``route_tier``.

    So the turn sends the trace header only; Lexora then serves a codex-backed tier from its
    unrouted backend instead of codex.
    """
    opts: list[Any] = []
    asked: list[str] = []
    adapter = _turn_adapter(tmp_path, opts=opts, turn_rows=_turn_rows_ok(asked), model="naysayer")
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))
    await adapter.deliver_event(handle, _event())
    assert opts[0].env[CUSTOM_HEADERS_ENV] == f"X-Mindwire-Trace: {asked[0]}"


@pytest.mark.anyio
async def test_a_routed_adapter_declares_v1_on_every_turn_whatever_tier_route_tier_picks(
    tmp_path: Path,
) -> None:
    """ADR-14 §7.3, human decision B (thread msg-7068 / msg-7070 follow-up).

    The v1 declaration is fixed per adapter, set through ``ANTHROPIC_CUSTOM_HEADERS``, and kept
    on every turn of a routed adapter — including a turn ``route_tier`` sent to
    ``naysayer-gemini`` (Lexora ignores it on a tier without codex, msg-6984). The turn's tier
    still follows ``route_tier``, turn by turn.
    """
    from spirrow_mindwire.naysayer.n3_routing import TierDecision
    from spirrow_mindwire.naysayer.principles import allowed_backends

    tiers = ["naysayer", "naysayer-gemini", "naysayer"]
    decisions = iter(TierDecision(t, allowed_backends(t), "test sequence") for t in tiers)
    order: list[str] = []

    async def turn_tier(
        _event: Any, _prompt: str, *, system_prompt: str | None = None
    ) -> TierDecision:
        decision = next(decisions)
        order.append(decision.tier)
        return decision

    opts: list[Any] = []
    asked: list[str] = []
    # The injected preflight stub and row reader do not follow the tier (attestation is
    # covered elsewhere); this test is about the header and the per-turn tier.
    adapter = _turn_adapter(tmp_path, opts=opts, turn_rows=_turn_rows_ok(asked))
    adapter._turn_tier = turn_tier  # type: ignore[method-assign,assignment]
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))
    for i in range(3):
        await adapter.deliver_event(handle, _event(msg_id=f"m{i}"))

    assert order == tiers
    turn_opts = [o for o in opts if CUSTOM_HEADERS_ENV in o.env]
    assert [o.model for o in turn_opts] == tiers
    assert [o.env[CUSTOM_HEADERS_ENV] for o in turn_opts] == [
        f"X-Mindwire-Trace: {trace}\nX-Mindwire-N3-Route: v1" for trace in asked
    ]


@pytest.mark.anyio
async def test_a_pinned_adapter_never_declares_v1_across_turns(tmp_path: Path) -> None:
    """Human decision B, the other half: a pinned adapter sends no v1 on any turn."""
    opts: list[Any] = []
    asked: list[str] = []
    adapter = _turn_adapter(tmp_path, opts=opts, turn_rows=_turn_rows_ok(asked), model="naysayer")
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))
    for i in range(3):
        await adapter.deliver_event(handle, _event(msg_id=f"m{i}"))
    headers = [o.env[CUSTOM_HEADERS_ENV] for o in opts if CUSTOM_HEADERS_ENV in o.env]
    assert len(headers) == 3
    assert headers == [f"X-Mindwire-Trace: {trace}" for trace in asked]


@pytest.mark.anyio
async def test_a_turn_whose_own_row_names_another_backend_is_not_posted(
    tmp_path: Path,
) -> None:
    """★ The gap this thread closes. The probe said gemini; the turn did not.

    The preflight passes (``_preflight_ok``), so before this change the verdict
    would have been posted stamped ``backend=gemini``. Now the turn's own row is
    judged, says ``anthropic``, and the verdict is refused — fail-closed, no
    ``on_reply``, FAILED, one :class:`NaysayerSdkDeliveryError`.
    """
    captured: list[ReplyDraft] = []
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=_factory(_FakeClient([_assistant("x"), _result()]), []),
        preflight=_preflight_ok(),
        turn_rows=_turn_rows_ok(backend="anthropic"),
    )
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx(captured))
    with pytest.raises(NaysayerSdkDeliveryError, match="turn attestation failed"):
        await adapter.deliver_event(handle, _event())
    assert captured == []
    assert adapter.attestation_record(handle) is None
    health = await adapter.health(handle)
    assert health.state is SessionState.FAILED
    assert health.error is not None
    assert "anthropic" in health.error.message


@pytest.mark.anyio
async def test_a_mismatching_turn_row_is_judged_once_not_re_read(tmp_path: Path) -> None:
    reads: list[str] = []
    adapter = _turn_adapter(tmp_path, opts=[], turn_rows=_turn_rows_ok(reads, backend="anthropic"))
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))
    with pytest.raises(NaysayerSdkDeliveryError):
        await adapter.deliver_event(handle, _event())
    assert len(reads) == 1


@pytest.mark.anyio
async def test_a_turn_attested_on_a_full_read_is_refused(tmp_path: Path) -> None:
    """A read that comes back at the limit may hide a mismatching sibling."""

    async def full(trace_id: str) -> list[dict[str, Any]]:
        return [
            {"id": 9000 + i, "trace_id": trace_id, "backend": "gemini"}
            for i in range(TRACE_READ_LIMIT)
        ]

    captured: list[ReplyDraft] = []
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=_factory(_FakeClient([_assistant("x"), _result()]), []),
        preflight=_preflight_ok(),
        turn_rows=full,
    )
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx(captured))
    with pytest.raises(NaysayerSdkDeliveryError, match="came back full"):
        await adapter.deliver_event(handle, _event())
    assert captured == []


@pytest.mark.anyio
async def test_a_previous_turns_record_does_not_survive_a_failed_turn(tmp_path: Path) -> None:
    """Turn 1 attests; turn 2's read-back fails. The record must not still say turn 1."""
    calls = {"n": 0}

    async def rows(trace_id: str) -> list[dict[str, Any]]:
        calls["n"] += 1
        backend = "gemini" if calls["n"] == 1 else "anthropic"
        return [{"id": calls["n"], "trace_id": trace_id, "backend": backend}]

    adapter = _turn_adapter(
        tmp_path,
        opts=[],
        client=_FakeClient([_assistant("x"), _result()]),
        turn_rows=rows,
    )
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))
    await adapter.deliver_event(handle, _event(msg_id="m1"))
    assert adapter.attestation_record(handle) is not None
    with pytest.raises(NaysayerSdkDeliveryError):
        await adapter.deliver_event(handle, _event(msg_id="m2"))
    assert adapter.attestation_record(handle) is None


def test_extra_env_may_not_claim_the_trace_header_variable(tmp_path: Path) -> None:
    """The adapter owns ``ANTHROPIC_CUSTOM_HEADERS``; a caller's value is refused, not merged."""
    with pytest.raises(ValueError, match=CUSTOM_HEADERS_ENV):
        NaysayerSdkAdapter(
            cwd=tmp_path,
            obligations=_OBLIGATIONS,
            inference_base_url=_BASE_URL,
            extra_env={CUSTOM_HEADERS_ENV: "X-Other: 1"},
        )


@pytest.mark.anyio
@pytest.mark.parametrize("in_band", [True, False])
async def test_a_design_time_turn_in_the_codex_limit_band_is_marked_for_the_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_band: bool
) -> None:
    from spirrow_mindwire.naysayer.n3_routing import TierDecision, is_codex_limit_band_trace_id

    asked: list[str] = []
    adapter = _turn_adapter(tmp_path, opts=[], turn_rows=_turn_rows_ok(asked))

    async def decide(*_: object, system_prompt: str | None = None) -> TierDecision:
        return TierDecision(
            "naysayer-gemini", frozenset({"gemini"}), "over limit", in_codex_limit_band=in_band
        )

    monkeypatch.setattr(adapter, "_turn_tier", decide)
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))
    await adapter.deliver_event(handle, _event())
    assert is_codex_limit_band_trace_id(asked[0]) is in_band


@pytest.mark.anyio
async def test_options_blank_every_daemon_token_including_the_ops_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """I-4 (T-gate-records-submitted-review-id msg-9923)."""
    monkeypatch.setenv("MINDWIRE_NAYSAYER_GITHUB_TOKEN", "ops-secret")
    monkeypatch.setenv("MINDWIRE_GITHUB_TOKEN", "author-secret")
    monkeypatch.setenv("MINDWIRE_NOTIFY_DISCORD_WEBHOOK", "https://hook-secret")  # I-4b
    opts: list[Any] = []
    client = _FakeClient([_assistant("…"), _result()])
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=_factory(client, opts),
        preflight=_preflight_ok(),
        turn_rows=_turn_rows_ok(),
    )
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _ctx([]))
    env = adapter.source_marker_options(handle).env
    assert env["MINDWIRE_NAYSAYER_GITHUB_TOKEN"] == ""
    assert env["MINDWIRE_GITHUB_TOKEN"] == ""
    assert env["MINDWIRE_NOTIFY_DISCORD_WEBHOOK"] == ""
    assert "PATH" not in env
