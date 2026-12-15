"""S1 unit tests for the decision-request composer subpackage.

Covers:

- value-object validators (input / output / envelope) — a bad shape is
  caught at construction, not at serialization time.
- lossless envelope round-trip via ``to_json`` / ``from_json``.
- the CLI's ``compose_once`` behaviour:

    * OK path: the stub produces an envelope with populated output.
    * every failure mode of the port maps to the right
      :class:`ComposerStatus`, keeps a non-empty error string, and
      leaves ``output`` = ``None``.
    * a backend that raises a bare :class:`Exception` (a bug in the
      backend) is still caught and reported — I-2 requires that the
      CLI does not let a raise escape and starve the raw ping.
    * a backend that lies about ``tail_used`` is caught before the
      envelope is stamped ``ok``.

- I-3 dedup precondition: the envelope carries a stable ``signature``
  computed from ``stop_reason:last_msg_id``; equal inputs produce equal
  signatures. The wrapper's own dedup is proved in S2 tests, but this
  is the value the wrapper keys on.

The composer identity check (I-5: not one of Bohr / Heisenberg /
Einstein) is a policy attribute of a concrete composer, verified against
the roster at spawn time in the wrapper — the port itself does not know
the roster. What the tests here verify is that ``identity_name`` is
recorded verbatim into the envelope, so an operator can tell if a
future composer accidentally picked a role persona.
"""

from __future__ import annotations

import json
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from _tierc_fixture import TIERC_RULES_FIXTURE

from spirrow_mindwire.decision_request import (
    ComposerStatus,
    DecisionComposerError,
    DecisionOption,
    DecisionRequestEnvelope,
    DecisionRequestInput,
    DecisionRequestOutput,
    StubComposer,
    ThreadTailMessage,
)
from spirrow_mindwire.decision_request.cli import TailFetcher, TailFetchResult, compose_once, main
from spirrow_mindwire.decision_request.ports import DecisionRequestComposer
from spirrow_mindwire.decision_request.stub import (
    DEFAULT_STUB_IDENTITY,
    FailingStubComposer,
)

# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


@pytest.fixture(autouse=True)
def _isolate_rules_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``main`` hashes the Tier-C rule file from the loaded settings
    (T-material-put-sends-rules-hash). Point the data root at an empty tmp dir so no test
    reads the host's real ``mindwire.toml`` or writes a snapshot into the host's real
    ``<data_dir>/decider/rules``."""
    monkeypatch.setenv("MINDWIRE_PATHS__DATA_DIR", str(tmp_path / "mindwire-data"))
    monkeypatch.delenv("MINDWIRE_DECIDER__TIERC__RULES_PATH", raising=False)
    monkeypatch.delenv("MINDWIRE_DECIDER__TIERC__RULES_SNAPSHOT_DIR", raising=False)
    monkeypatch.delenv("MINDWIRE_DECIDER__MODE", raising=False)
    monkeypatch.delenv("MINDWIRE_DECIDER__TIERC__MODE", raising=False)
    # The six articles come from spirrow-docs (Magickit → clone); never reach the host's Magickit.
    monkeypatch.delenv("MINDWIRE_MAGICKIT_MCP_URL", raising=False)
    monkeypatch.delenv("MINDWIRE_DECIDER__TIERC__SOURCE__DOCS_CLONE", raising=False)


def _sample_input(
    *,
    tail: tuple[ThreadTailMessage, ...] = (),
    tail_requested: int = 5,
    total_messages: int = 5,
) -> DecisionRequestInput:
    return DecisionRequestInput(
        project="spirrow-voxelworld",
        thread_id="T-slope-extension-dead-mode",
        last_msg_id="msg-2582",
        stop_reason="human",
        rounds=3,
        thread_title="slope extension dead mode",
        tail=tail,
        tail_requested=tail_requested,
        total_messages=total_messages,
    )


# --------------------------------------------------------------------------- #
# Value-object validators
# --------------------------------------------------------------------------- #


class TestDecisionRequestInput:
    def test_defaults_are_valid(self) -> None:
        inp = _sample_input()
        assert inp.omitted_count == 5  # tail=() with total=5

    def test_omitted_count_reflects_partial_view(self) -> None:
        inp = _sample_input(
            tail=(ThreadTailMessage(msg_id="msg-2581", author="Bohr", body="…"),),
            tail_requested=5,
            total_messages=45,
        )
        assert inp.omitted_count == 44

    def test_rejects_negative_rounds(self) -> None:
        with pytest.raises(ValueError, match="rounds"):
            DecisionRequestInput(
                project="p",
                thread_id="t",
                last_msg_id="m",
                stop_reason="human",
                rounds=-1,
                thread_title="",
                tail=(),
                tail_requested=0,
                total_messages=0,
            )

    def test_rejects_tail_longer_than_requested(self) -> None:
        # A caller that hands over more messages than it claimed to bound
        # itself to is silently expanding the surface (I-4).
        msg = ThreadTailMessage(msg_id="m", author="a", body="b")
        with pytest.raises(ValueError, match="tail is longer"):
            DecisionRequestInput(
                project="p",
                thread_id="t",
                last_msg_id="m",
                stop_reason="human",
                rounds=0,
                thread_title="",
                tail=(msg, msg),
                tail_requested=1,
                total_messages=5,
            )

    def test_rejects_tail_longer_than_total(self) -> None:
        msg = ThreadTailMessage(msg_id="m", author="a", body="b")
        with pytest.raises(ValueError, match="total_messages"):
            DecisionRequestInput(
                project="p",
                thread_id="t",
                last_msg_id="m",
                stop_reason="human",
                rounds=0,
                thread_title="",
                tail=(msg, msg),
                tail_requested=2,
                total_messages=1,
            )


class TestDecisionOption:
    def test_rejects_multi_char_id(self) -> None:
        with pytest.raises(ValueError, match="single uppercase letter"):
            DecisionOption(id="AA", label="l", gain="g", loss="l")

    def test_rejects_lowercase_id(self) -> None:
        with pytest.raises(ValueError, match="single uppercase letter"):
            DecisionOption(id="a", label="l", gain="g", loss="l")

    def test_rejects_blank_label(self) -> None:
        with pytest.raises(ValueError, match="label"):
            DecisionOption(id="A", label="  ", gain="g", loss="l")


class TestDecisionRequestOutput:
    def test_valid_full_shape(self) -> None:
        DecisionRequestOutput(
            question="q?",
            options=(
                DecisionOption(id="A", label="l", gain="g", loss="l"),
                DecisionOption(id="B", label="l2", gain="g2", loss="l2"),
            ),
            recommendation="A",
            recommendation_reason="because",
            unknowns=("something",),
            tail_used=3,
        )

    def test_rejects_blank_question(self) -> None:
        with pytest.raises(ValueError, match="question"):
            DecisionRequestOutput(
                question="",
                options=(),
                recommendation=None,
                recommendation_reason=None,
                unknowns=(),
                tail_used=0,
            )

    def test_rejects_duplicate_option_id(self) -> None:
        with pytest.raises(ValueError, match="duplicate option id"):
            DecisionRequestOutput(
                question="q?",
                options=(
                    DecisionOption(id="A", label="l", gain="g", loss="l"),
                    DecisionOption(id="A", label="l2", gain="g2", loss="l2"),
                ),
                recommendation=None,
                recommendation_reason=None,
                unknowns=(),
                tail_used=0,
            )

    def test_rejects_recommendation_absent_from_options(self) -> None:
        with pytest.raises(ValueError, match="recommendation"):
            DecisionRequestOutput(
                question="q?",
                options=(DecisionOption(id="A", label="l", gain="g", loss="l"),),
                recommendation="B",
                recommendation_reason="because",
                unknowns=(),
                tail_used=0,
            )

    def test_recommendation_requires_reason(self) -> None:
        with pytest.raises(ValueError, match="recommendation_reason"):
            DecisionRequestOutput(
                question="q?",
                options=(DecisionOption(id="A", label="l", gain="g", loss="l"),),
                recommendation="A",
                recommendation_reason="",
                unknowns=(),
                tail_used=0,
            )

    def test_reason_without_recommendation_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="recommendation_reason is set"):
            DecisionRequestOutput(
                question="q?",
                options=(),
                recommendation=None,
                recommendation_reason="orphan reason",
                unknowns=(),
                tail_used=0,
            )


class TestDecisionRequestEnvelope:
    def _make_ok(self) -> DecisionRequestEnvelope:
        output = DecisionRequestOutput(
            question="q?",
            options=(DecisionOption(id="A", label="l", gain="g", loss="loss"),),
            recommendation="A",
            recommendation_reason="because",
            unknowns=("u1",),
            tail_used=2,
        )
        return DecisionRequestEnvelope(
            project="p",
            thread_id="t",
            signature="human:msg-1",
            composed_at="2026-08-21T09:22:00Z",
            composer_status=ComposerStatus.OK,
            identity_used=DEFAULT_STUB_IDENTITY,
            last_msg_id="msg-1",
            stop_reason="human",
            rounds=3,
            tail_requested=5,
            tail_used=2,
            omitted_count=0,
            output=output,
            error=None,
            extras={"model": "stub"},
        )

    def test_ok_shape_round_trips_losslessly(self) -> None:
        env = self._make_ok()
        row = env.to_json()
        # Round-trip via JSON to guarantee we do not accidentally rely on
        # a Python-only object in the on-disk shape.
        decoded = json.loads(json.dumps(row, ensure_ascii=False))
        recovered = DecisionRequestEnvelope.from_json(decoded)
        assert recovered == env

    def test_ok_requires_output(self) -> None:
        with pytest.raises(ValueError, match="requires a populated output"):
            DecisionRequestEnvelope(
                project="p",
                thread_id="t",
                signature="s",
                composed_at="t",
                composer_status=ComposerStatus.OK,
                identity_used="i",
                last_msg_id="m",
                stop_reason="r",
                rounds=0,
                tail_requested=0,
                tail_used=0,
                omitted_count=0,
                output=None,
                error=None,
            )

    def test_error_forbids_output(self) -> None:
        output = DecisionRequestOutput(
            question="q?",
            options=(),
            recommendation=None,
            recommendation_reason=None,
            unknowns=(),
            tail_used=0,
        )
        with pytest.raises(ValueError, match="must not carry an output"):
            DecisionRequestEnvelope(
                project="p",
                thread_id="t",
                signature="s",
                composed_at="t",
                composer_status=ComposerStatus.ERROR,
                identity_used="i",
                last_msg_id="m",
                stop_reason="r",
                rounds=0,
                tail_requested=0,
                tail_used=0,
                omitted_count=0,
                output=output,
                error="…",
            )

    def test_error_requires_error_string(self) -> None:
        with pytest.raises(ValueError, match="requires a non-empty error"):
            DecisionRequestEnvelope(
                project="p",
                thread_id="t",
                signature="s",
                composed_at="t",
                composer_status=ComposerStatus.ERROR,
                identity_used="i",
                last_msg_id="m",
                stop_reason="r",
                rounds=0,
                tail_requested=0,
                tail_used=0,
                omitted_count=0,
                output=None,
                error=None,
            )

    def test_tail_used_may_not_exceed_tail_requested(self) -> None:
        output = DecisionRequestOutput(
            question="q?",
            options=(),
            recommendation=None,
            recommendation_reason=None,
            unknowns=(),
            tail_used=6,
        )
        with pytest.raises(ValueError, match="tail_used"):
            DecisionRequestEnvelope(
                project="p",
                thread_id="t",
                signature="s",
                composed_at="t",
                composer_status=ComposerStatus.OK,
                identity_used="i",
                last_msg_id="m",
                stop_reason="r",
                rounds=0,
                tail_requested=5,
                tail_used=6,
                omitted_count=0,
                output=output,
                error=None,
            )


# --------------------------------------------------------------------------- #
# StubComposer
# --------------------------------------------------------------------------- #


class TestStubComposer:
    def test_is_deterministic(self) -> None:
        # A-3 (I-3) rests on the wrapper caching a composer's output.
        # Determinism here means the cache key can be a shape hash if
        # ever wanted; the wrapper actually keys on the input signature,
        # not the output, so this is a cheap belt-and-braces.
        composer = StubComposer()
        req = _sample_input()
        out_a = composer.compose(req)
        out_b = composer.compose(req)
        assert out_a == out_b

    def test_records_tail_used_honestly(self) -> None:
        composer = StubComposer()
        tail = (
            ThreadTailMessage(msg_id="m-1", author="Bohr", body="…"),
            ThreadTailMessage(msg_id="m-2", author="Einstein", body="…"),
        )
        req = _sample_input(tail=tail, tail_requested=5, total_messages=45)
        out = composer.compose(req)
        assert out.tail_used == len(tail) == 2

    def test_identity_is_not_a_role_persona(self) -> None:
        # I-5: the default stub identity must not shadow one of the
        # design-roster role personas. A concrete production composer
        # is checked at spawn time against the loaded roster; here we
        # only pin the stub's default.
        assert DEFAULT_STUB_IDENTITY not in {"Bohr", "Heisenberg", "Einstein"}
        assert StubComposer().identity_name == DEFAULT_STUB_IDENTITY


# --------------------------------------------------------------------------- #
# CLI / compose_once
# --------------------------------------------------------------------------- #


class TestComposeOnce:
    def test_ok_envelope_shape(self) -> None:
        env = compose_once(StubComposer(), _sample_input())
        assert env.composer_status is ComposerStatus.OK
        assert env.output is not None
        assert env.error is None
        assert env.signature == "human:msg-2582"

    def test_signature_is_stable_across_calls(self) -> None:
        # I-3 rests on this — the wrapper compares signatures, and if
        # two identical inputs produce two different signatures the
        # dedup falls apart.
        env_a = compose_once(StubComposer(), _sample_input())
        env_b = compose_once(StubComposer(), _sample_input())
        assert env_a.signature == env_b.signature

    @pytest.mark.parametrize(
        ("kind", "expected"),
        [
            ("timeout", ComposerStatus.TIMEOUT),
            ("empty", ComposerStatus.EMPTY),
            ("error", ComposerStatus.ERROR),
        ],
    )
    def test_each_failure_kind_maps_to_the_matching_status(
        self, kind: str, expected: ComposerStatus
    ) -> None:
        env = compose_once(FailingStubComposer(kind=kind), _sample_input())  # type: ignore[arg-type]
        assert env.composer_status is expected
        assert env.output is None
        assert env.error, "envelope must carry a non-empty error string"

    def test_bare_exception_from_backend_is_still_captured(self) -> None:
        # I-2 requires that a broken backend does not sink the pipeline.
        # A production-safe backend raises DecisionComposerError; this
        # test proves that a *broken* backend (anything else) still
        # produces an envelope, so the wrapper's raw ping keeps firing.

        class KaboomComposer:
            identity_name = "composer-stub"

            def compose(self, request: DecisionRequestInput) -> DecisionRequestOutput:
                raise RuntimeError("something went terribly wrong")

        env = compose_once(KaboomComposer(), _sample_input())
        assert env.composer_status is ComposerStatus.ERROR
        assert env.output is None
        assert env.error is not None and "RuntimeError" in env.error

    def test_backend_lying_about_tail_used_is_rejected(self) -> None:
        # A composer that returns tail_used=10 when it was given 2
        # messages is claiming to have used context it never received.
        # Recording the lie would defeat the F-1 diagnostic ("was N
        # enough?"); we downgrade the envelope to ERROR instead.

        class LyingComposer:
            identity_name = "composer-stub"

            def compose(self, request: DecisionRequestInput) -> DecisionRequestOutput:
                return DecisionRequestOutput(
                    question="q?",
                    options=(),
                    recommendation=None,
                    recommendation_reason=None,
                    unknowns=(),
                    tail_used=10,  # was given 0
                )

        env = compose_once(LyingComposer(), _sample_input())
        assert env.composer_status is ComposerStatus.ERROR
        assert env.output is None
        assert env.error is not None and "tail_used" in env.error


class TestCliMain:
    def _payload(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "project": "spirrow-voxelworld",
            "thread_id": "T-slope-extension-dead-mode",
            "last_msg_id": "msg-2582",
            "stop_reason": "human",
            "rounds": 3,
            "thread_title": "slope extension dead mode",
            "tail_requested": 5,
            "total_messages": 45,
            "tail": [
                {"msg_id": "msg-2581", "author": "Bohr", "body": "…"},
            ],
        }

    def test_writes_envelope_to_stdout_on_stub(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr("sys.stdin", StringIO(json.dumps(self._payload())))
        rc = main(["--backend", "stub"])
        assert rc == 0
        out = capsys.readouterr().out.strip()
        row = json.loads(out)
        assert row["composer_status"] == "ok"
        assert row["signature"] == "human:msg-2582"
        # tail_used cannot exceed 1 (that's what was in the payload).
        assert row["tail_used"] == 1
        assert row["omitted_count"] == 44

    def test_writes_error_envelope_on_failing_backend(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # I-2 at the CLI boundary: a failed composer still leaves rc=0
        # and a well-formed envelope. That is what lets the wrapper
        # keep firing the raw ping.
        monkeypatch.setattr("sys.stdin", StringIO(json.dumps(self._payload())))
        rc = main(["--backend", "fail-error"])
        assert rc == 0
        row = json.loads(capsys.readouterr().out)
        assert row["composer_status"] == "error"
        assert row["error"]
        assert row["output"] is None

    def test_unknown_backend_is_a_usage_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("sys.stdin", StringIO(json.dumps(self._payload())))
        with pytest.raises(SystemExit) as exc:
            main(["--backend", "nonsense"])
        # Usage errors exit non-zero — see cli.py docstring.
        assert exc.value.code != 0

    def test_bad_schema_version_is_a_usage_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        payload = self._payload()
        payload["schema_version"] = 999
        monkeypatch.setattr("sys.stdin", StringIO(json.dumps(payload)))
        with pytest.raises(SystemExit) as exc:
            main([])
        assert exc.value.code != 0

    def test_identity_flag_is_recorded_in_envelope(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr("sys.stdin", StringIO(json.dumps(self._payload())))
        rc = main(["--backend", "stub", "--identity", "Composer"])
        assert rc == 0
        row = json.loads(capsys.readouterr().out)
        assert row["identity_used"] == "Composer"

    def test_cli_stdout_is_ascii_only_pins_d33(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """D-33 (msg-1394 §14.3): the JSON written to stdout is pure ASCII.

        A NON-``capsys`` test on purpose. ``capsys`` captures at the io layer where the
        encoding is unconditionally UTF-8, so the previous ``ensure_ascii=False`` regression
        looked correct in every existing CLI test (msg-1394 §14.2). The invariant we actually
        care about is a property of the string the CLI writes: if it is ASCII-only, encoding
        it to any ASCII-superset (cp932, UTF-8, cp1252, latin-1, …) produces byte-identical
        output — which is exactly what makes the wrapper's UTF-8 read side robust to the
        deploy host's Windows console code page (cp932). ``StubComposer.compose`` emits
        Japanese in ``question`` and ``unknowns``; without D-33 the string this test captures
        contains those characters verbatim and ``.isascii()`` returns ``False``. With D-33,
        json.dumps emits ``\\uXXXX`` escapes and every byte is ASCII.
        """
        monkeypatch.setattr("sys.stdin", StringIO(json.dumps(self._payload())))
        # StringIO captures the string BEFORE any encoding step, so ``.isascii()`` on it
        # is a direct test of ``ensure_ascii=True`` at the ``json.dump`` call site.
        captured = StringIO()
        monkeypatch.setattr("sys.stdout", captured)
        rc = main(["--backend", "stub"])
        assert rc == 0
        emitted = captured.getvalue()
        # Sanity: the stub really did emit its Japanese payload — otherwise the assertion
        # below would be trivially true. The parsed envelope still round-trips.
        row = json.loads(emitted)
        assert "停止しました" in row["output"]["question"], (
            "stub composer output no longer contains Japanese — this test's premise is "
            "invalid; pick a different Japanese-bearing field to gate on"
        )
        assert emitted.isascii(), (
            "stdout JSON contains non-ASCII characters — D-33 (msg-1394 §14.3) "
            "requires ensure_ascii=True at cli.py's json.dump call. The failure mode "
            "this pin prevents: on the deploy host (Windows, cp932 console) the child's "
            "stdout encoder mojibakes the payload while the JSON structure characters "
            "remain valid, so the wrapper sees a parseable envelope with garbled "
            f"question text. First 200 chars of the offending output: {emitted[:200]!r}"
        )


# --------------------------------------------------------------------------- #
# Protocol conformance (a duck-typed protocol test)
# --------------------------------------------------------------------------- #


def _accept_composer(c: DecisionRequestComposer) -> str:
    return c.identity_name


def test_stub_composer_satisfies_protocol() -> None:
    assert _accept_composer(StubComposer()) == DEFAULT_STUB_IDENTITY


def test_failing_stub_composer_satisfies_protocol() -> None:
    assert _accept_composer(FailingStubComposer()) == DEFAULT_STUB_IDENTITY


def test_direct_exception_raise_shape_is_a_decision_composer_error() -> None:
    # Belt-and-braces: the exception hierarchy is one-rooted, so a
    # broad ``except DecisionComposerError`` catches every declared
    # subclass. If a future refactor slipped an outside-hierarchy
    # exception in, this test would flag it.
    from spirrow_mindwire.decision_request.exceptions import (
        DecisionComposerEmptyError,
        DecisionComposerTimeoutError,
    )

    assert issubclass(DecisionComposerTimeoutError, DecisionComposerError)
    assert issubclass(DecisionComposerEmptyError, DecisionComposerError)


# --------------------------------------------------------------------------- #
# S3 CLI wiring — --backend claude-code + --tail N fetch
# --------------------------------------------------------------------------- #
#
# These exercise the CLI seams S3 adds. They do NOT spawn the real ``claude``
# binary: the composer's ``runner`` is a fake, and the CLI's ``DEFAULT_TAIL_FETCHER``
# is monkey-patched to a synchronous coroutine.


class TestCliClaudeCodeBackend:
    def _payload(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "project": "spirrow-voxelworld",
            "thread_id": "T-slope-extension-dead-mode",
            "last_msg_id": "msg-2582",
            "stop_reason": "human",
            "rounds": 3,
            "thread_title": "slope extension dead mode",
            "tail_requested": 0,
            "total_messages": 0,
            "tail": [],
        }

    def _fake_composer_cli_bytes(self) -> bytes:
        """Bytes a real ``claude`` CLI would emit under ``--output-format json``."""
        composer_payload = {
            "question": "案 A と案 B のどちらを採るか?",
            "options": [
                {"id": "A", "label": "採用する", "gain": "問いが届く", "loss": "コスト増"},
                {"id": "B", "label": "見送る", "gain": "コストゼロ", "loss": "問いが届かない"},
            ],
            "recommendation": "A",
            "recommendation_reason": "msg-2582 の実測遅延を根拠に",
            "unknowns": ["夜間停止頻度の実測"],
        }
        cli_payload = {
            "result": json.dumps(composer_payload, ensure_ascii=False),
            "duration_ms": 12345,
            "total_cost_usd": 0.021,
            "num_turns": 1,
            "model": "claude-3-5-sonnet-20241022",
        }
        return json.dumps(cli_payload, ensure_ascii=False).encode("utf-8")

    def test_backend_claude_code_writes_ok_envelope_with_extras(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # Inject a fake runner into ClaudeCodeComposer by monkey-patching the
        # default runner used when a composer is constructed without ``runner=``.
        from spirrow_mindwire.decision_request import claude_code as cc_mod
        from spirrow_mindwire.decision_request.claude_code import SubprocessResult

        def fake_default_runner(**_: object) -> SubprocessResult:
            return SubprocessResult(0, self._fake_composer_cli_bytes(), b"")

        monkeypatch.setattr(cc_mod, "_default_runner", fake_default_runner)

        monkeypatch.setattr("sys.stdin", StringIO(json.dumps(self._payload())))
        rc = main(["--backend", "claude-code", "--identity", "Composer"])
        assert rc == 0
        row = json.loads(capsys.readouterr().out)
        assert row["composer_status"] == "ok"
        assert row["identity_used"] == "Composer"
        assert row["extras"]["backend"] == "claude-code"
        assert row["extras"]["model"] == "claude-3-5-sonnet-20241022"
        assert row["extras"]["duration_ms"] == "12345"
        assert row["extras"]["prompt_version"]  # PROMPT_VERSION populated

    def test_tail_n_replaces_payload_tail_via_fetcher(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # Fake the tail fetcher so we never hit the network. It returns 3
        # messages, one of them longer than the body cap so we can assert
        # ``tail_truncated == "true"``.
        from spirrow_mindwire.decision_request import claude_code as cc_mod
        from spirrow_mindwire.decision_request import cli as cli_mod
        from spirrow_mindwire.decision_request.claude_code import SubprocessResult

        async def fake_fetch(
            project: str, thread_id: str, count: int, body_cap: int
        ) -> TailFetchResult:
            assert project == "spirrow-voxelworld"
            assert thread_id == "T-slope-extension-dead-mode"
            assert count == 3
            assert body_cap == 100
            bodies = [
                "short body",
                "medium body " * 3,
                "x" * 250,  # exceeds body_cap=100 => truncated
            ]

            def _cap(text: str) -> str:
                return text[:body_cap] + ("… (省略)" if len(text) > body_cap else "")

            msgs = tuple(
                ThreadTailMessage(msg_id=f"msg-{i}", author=f"a-{i}", body=_cap(b))
                for i, b in enumerate(bodies)
            )
            total_chars = sum(len(m.body) for m in msgs)
            return msgs, 42, total_chars, True, bodies[-1]

        monkeypatch.setattr(cli_mod, "DEFAULT_TAIL_FETCHER", fake_fetch)

        def fake_default_runner(**_: object) -> SubprocessResult:
            return SubprocessResult(0, self._fake_composer_cli_bytes(), b"")

        monkeypatch.setattr(cc_mod, "_default_runner", fake_default_runner)

        monkeypatch.setattr("sys.stdin", StringIO(json.dumps(self._payload())))
        rc = main(
            [
                "--backend",
                "claude-code",
                "--tail",
                "3",
                "--body-cap",
                "100",
            ]
        )
        assert rc == 0
        row = json.loads(capsys.readouterr().out)
        assert row["composer_status"] == "ok"
        # tail_requested reflects --tail N (D-38).
        assert row["tail_requested"] == 3
        # total_messages was updated from the fetch.
        assert row["omitted_count"] >= 0  # 42 - 3 = 39, but at least non-negative
        # Fetch telemetry in extras.
        assert row["extras"]["tail_count"] == "3"
        assert row["extras"]["tail_truncated"] == "true"
        # Composer telemetry also present.
        assert row["extras"]["backend"] == "claude-code"

    def test_tail_n_fetch_failure_is_recorded_but_does_not_sink_the_envelope(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # I-2 at the tail-fetch layer: a chatroom outage must not stop the
        # composer path. We fall back to the payload tail (which is empty
        # here), record the failure in extras, and let the composer proceed.
        from spirrow_mindwire.decision_request import claude_code as cc_mod
        from spirrow_mindwire.decision_request import cli as cli_mod
        from spirrow_mindwire.decision_request.claude_code import SubprocessResult

        async def failing_fetch(*_args: object, **_kwargs: object) -> TailFetchResult:
            raise RuntimeError("chatroom is on fire")

        monkeypatch.setattr(cli_mod, "DEFAULT_TAIL_FETCHER", failing_fetch)

        def fake_default_runner(**_: object) -> SubprocessResult:
            return SubprocessResult(0, self._fake_composer_cli_bytes(), b"")

        monkeypatch.setattr(cc_mod, "_default_runner", fake_default_runner)

        monkeypatch.setattr("sys.stdin", StringIO(json.dumps(self._payload())))
        rc = main(["--backend", "claude-code", "--tail", "5"])
        assert rc == 0
        row = json.loads(capsys.readouterr().out)
        # The composer still ran (empty tail is legal).
        assert row["composer_status"] == "ok"
        # Fetch failure surfaced in extras (visible degradation, I-2).
        assert row["extras"]["tail_fetch_error"].startswith("RuntimeError:")

    def test_zero_tail_default_keeps_payload_tail_untouched(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # S2 backward-compat: --tail 0 (the default) means "use payload tail
        # as-is" — the fetcher is NEVER called. Pin this so a future refactor
        # cannot silently start fetching for the stub path.
        from spirrow_mindwire.decision_request import cli as cli_mod

        async def must_not_be_called(*_args: object, **_kwargs: object) -> TailFetchResult:
            pytest.fail("--tail 0 must not call the fetcher")

        monkeypatch.setattr(cli_mod, "DEFAULT_TAIL_FETCHER", must_not_be_called)
        monkeypatch.setattr("sys.stdin", StringIO(json.dumps(self._payload())))
        rc = main(["--backend", "stub"])
        assert rc == 0
        row = json.loads(capsys.readouterr().out)
        assert row["composer_status"] == "ok"
        # No tail_count key when fetch did not run.
        assert "tail_count" not in row["extras"]

    # --------------------------------------------------------------------- #
    # I-16 pin (T-decision-material-push msg-1443 §3 / msg-1445 §DM-4)
    # --------------------------------------------------------------------- #
    #
    # The wrapper's material push reads envelope.extras["head_msg_id_read"]
    # AND ONLY THAT KEY to decide the head_msg_id it sends to magickit. Two
    # invariants must hold on the CLI side:
    #
    #   (a) When the fetcher returns a non-empty tail, the key is present
    #       and equals the msg_id of the LAST element (chatroom_get_thread
    #       in mode="full" returns messages in msg_id-ascending order, so
    #       the tail's last element IS the thread head at the moment of
    #       the fetch — the SOT the composer actually read).
    #   (b) When the fetch raises OR returns an empty tuple, the key is
    #       ABSENT — never falls back to last_msg_id (the conductor stop
    #       line, not what the composer read). This is what the wrapper
    #       depends on to skip the PUT and produce J-absent instead of
    #       claiming a fresh head the composer never observed. The
    #       receiver cannot detect that lie, so the pin lives here.

    def test_head_msg_id_read_is_the_last_fetched_msg_id(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from spirrow_mindwire.decision_request import claude_code as cc_mod
        from spirrow_mindwire.decision_request import cli as cli_mod
        from spirrow_mindwire.decision_request.claude_code import SubprocessResult

        async def fake_fetch(
            project: str, thread_id: str, count: int, body_cap: int
        ) -> TailFetchResult:
            # Ascending msg_id order — the head is msg-2702, the last
            # element. Any tuple order regression would flip this pin.
            msgs = (
                ThreadTailMessage(msg_id="msg-2700", author="a", body="b0"),
                ThreadTailMessage(msg_id="msg-2701", author="b", body="b1"),
                ThreadTailMessage(msg_id="msg-2702", author="c", body="b2"),
            )
            return msgs, 42, sum(len(m.body) for m in msgs), False, "b2"

        monkeypatch.setattr(cli_mod, "DEFAULT_TAIL_FETCHER", fake_fetch)
        monkeypatch.setattr(
            cc_mod,
            "_default_runner",
            lambda **_: SubprocessResult(0, self._fake_composer_cli_bytes(), b""),
        )
        monkeypatch.setattr("sys.stdin", StringIO(json.dumps(self._payload())))

        rc = main(["--backend", "claude-code", "--tail", "3"])
        assert rc == 0
        row = json.loads(capsys.readouterr().out)
        assert row["composer_status"] == "ok"
        # I-16: the head the composer read is the LAST fetched msg_id, not
        # the payload's last_msg_id. The payload sets last_msg_id="msg-2582"
        # (see _payload), so a regression that copies last_msg_id in place
        # would silently ship the wrong head — this assertion is what
        # forces the read-time value to travel to the wrapper.
        assert row["extras"]["head_msg_id_read"] == "msg-2702"
        assert row["last_msg_id"] == "msg-2582"

    def test_head_msg_id_read_absent_when_fetch_fails(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from spirrow_mindwire.decision_request import claude_code as cc_mod
        from spirrow_mindwire.decision_request import cli as cli_mod
        from spirrow_mindwire.decision_request.claude_code import SubprocessResult

        async def failing_fetch(*_args: object, **_kwargs: object) -> TailFetchResult:
            raise RuntimeError("chatroom outage")

        monkeypatch.setattr(cli_mod, "DEFAULT_TAIL_FETCHER", failing_fetch)
        monkeypatch.setattr(
            cc_mod,
            "_default_runner",
            lambda **_: SubprocessResult(0, self._fake_composer_cli_bytes(), b""),
        )
        monkeypatch.setattr("sys.stdin", StringIO(json.dumps(self._payload())))
        rc = main(["--backend", "claude-code", "--tail", "5"])
        assert rc == 0
        row = json.loads(capsys.readouterr().out)
        # The composer ran (empty tail is legal) and the failure surfaced.
        assert row["composer_status"] == "ok"
        assert row["extras"]["tail_fetch_error"].startswith("RuntimeError:")
        # The KEY MUST BE ABSENT. Not "empty string", not "None" — absent.
        # The wrapper reads only this key; if it were present-but-empty a
        # defensive check downstream would still let the wrong head slip
        # through under a future refactor. The pin here is the strongest
        # form the CLI can offer.
        assert "head_msg_id_read" not in row["extras"]

    def test_head_msg_id_read_absent_when_fetch_returns_empty_tuple(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # Defensive branch (Einstein msg-1446 §1): a well-behaved fetcher
        # that returned an EMPTY tuple without raising must not crash the
        # composer with IndexError, and must not write a bogus head. The
        # composer path continues; the key stays absent for the same reason
        # as the fetch-failure case above.
        from spirrow_mindwire.decision_request import claude_code as cc_mod
        from spirrow_mindwire.decision_request import cli as cli_mod
        from spirrow_mindwire.decision_request.claude_code import SubprocessResult

        async def empty_fetch(*_args: object, **_kwargs: object) -> TailFetchResult:
            return (), 0, 0, False, None

        monkeypatch.setattr(cli_mod, "DEFAULT_TAIL_FETCHER", empty_fetch)
        monkeypatch.setattr(
            cc_mod,
            "_default_runner",
            lambda **_: SubprocessResult(0, self._fake_composer_cli_bytes(), b""),
        )
        monkeypatch.setattr("sys.stdin", StringIO(json.dumps(self._payload())))
        rc = main(["--backend", "claude-code", "--tail", "5"])
        assert rc == 0
        row = json.loads(capsys.readouterr().out)
        assert row["composer_status"] == "ok"
        # tail_count telemetry is written (fetch did not raise), but the
        # head-read key is not — no head was actually read.
        assert row["extras"]["tail_count"] == "0"
        assert "head_msg_id_read" not in row["extras"]


# --------------------------------------------------------------------------- #
# Parked-lane classification on the head the composer read
# (T-decision-material-parked-lane-push, Bohr msg-6236 §2-§6, Einstein msg-6237)
# --------------------------------------------------------------------------- #


def _marked_stand_down(reason_name: str, notice: str) -> str:
    """A stand-down notice carrying the conductor's real stop marker (core._with_stop_marker)."""
    from spirrow_mindwire.conductor.core import _with_stop_marker
    from spirrow_mindwire.conductor.stand_down import (
        StandDownReason,
        UnresolvedItem,
        stand_down_event,
    )

    event = stand_down_event(
        unresolved=UnresolvedItem.IDENTITY,
        reason=StandDownReason[reason_name],
        project="p",
        thread="t",
        detail="d",
    )
    return _with_stop_marker(notice, event)


_OPERATOR_TAIL = "OPERATOR-TASK: re-run the deploy by hand\nTIER-C-CHECK: none\nNEXT: operator"


def _fetch_of(head_body: str) -> TailFetcher:
    """A fetcher honouring the TailFetcher contract: capped tail body, raw 5th element."""

    async def fetch(project: str, thread_id: str, count: int, body_cap: int) -> TailFetchResult:
        capped = head_body
        truncated = len(capped) > body_cap
        if truncated:
            capped = capped[:body_cap] + "… (省略)"
        msgs = (
            ThreadTailMessage(msg_id="msg-1", author="a", body="earlier"),
            ThreadTailMessage(msg_id="msg-2", author="b", body=capped),
        )
        return msgs, 2, sum(len(m.body) for m in msgs), truncated, head_body

    return fetch


async def _failing_fetch(
    project: str, thread_id: str, count: int, body_cap: int
) -> TailFetchResult:
    raise RuntimeError("down")


async def _empty_fetch(project: str, thread_id: str, count: int, body_cap: int) -> TailFetchResult:
    return (), 0, 0, False, None


class TestCliParkedLaneExtras:
    def _run(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        fetch: TailFetcher,
        *,
        composer_extras: dict[str, str] | None = None,
    ) -> dict[str, str]:
        from spirrow_mindwire.decision_request import cli as cli_mod

        monkeypatch.setattr(cli_mod, "DEFAULT_TAIL_FETCHER", fetch)
        if composer_extras is not None:
            original = cli_mod._build_composer
            injected = dict(composer_extras)

            def build(backend: str, identity: str, **kwargs: Any) -> DecisionRequestComposer:
                composer = original(backend, identity, **kwargs)
                composer.last_extras = injected  # type: ignore[attr-defined]
                return composer

            monkeypatch.setattr(cli_mod, "_build_composer", build)
        payload = TestCliClaudeCodeBackend()._payload()
        monkeypatch.setattr("sys.stdin", StringIO(json.dumps(payload)))
        rc = main(["--backend", "stub", "--tail", "3", "--body-cap", "4000"])
        assert rc == 0
        row = json.loads(capsys.readouterr().out)
        assert row["composer_status"] == "ok"
        extras: dict[str, str] = row["extras"]
        return extras

    def test_long_operator_head_is_classified_on_the_pre_cap_body(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # P-2 regression pin: the 3 operator lines sit past the 4000-char cap. The head is read
        # as it was before the operator cutoff (PR-3, msg-10484), so the cutoff is unset here.
        monkeypatch.setattr("spirrow_mindwire.conductor.handoff.OPERATOR_MALFORMED_AFTER", None)
        body = "x" * 5000 + "\n\n" + _OPERATOR_TAIL
        extras = self._run(monkeypatch, capsys, _fetch_of(body))
        assert extras["tail_truncated"] == "true"
        assert extras["head_msg_id_read"] == "msg-2"
        assert extras["parked_lane"] == "operator_work"
        assert extras["operator_task"] == "re-run the deploy by hand"
        assert extras["protocol_violation"] == "false"

    def test_production_fetcher_returns_the_pre_cap_head_body(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The production fetcher honours its own contract (Einstein msg-6237): the 5th element
        # is the LAST appended message's body before the cap, skipping a trailing non-dict item.
        import asyncio

        from spirrow_mindwire.decision_request import cli as cli_mod
        from spirrow_mindwire.magickit import client as client_mod

        long_body = "y" * 50 + "\n" + _OPERATOR_TAIL

        class FakeMcp:
            def __init__(self, _cfg: object) -> None:
                pass

            async def call_tool(self, name: str, args: dict[str, object]) -> object:
                return {
                    "messages": [
                        {"msg_id": "msg-1", "author": "a", "content": "first"},
                        {"msg_id": "msg-2", "author": "b", "content": long_body},
                        "not-a-dict",
                    ]
                }

        monkeypatch.setattr(client_mod, "StreamableHttpChatroomMcp", FakeMcp)
        msgs, total, _chars, truncated, raw = asyncio.run(
            cli_mod._default_fetch_tail("p", "t", 3, 10)
        )
        assert total == 3
        assert truncated is True
        assert msgs[-1].msg_id == "msg-2"
        assert msgs[-1].body.endswith("… (省略)")
        assert raw == long_body

    def test_identity_unresolved_stand_down_is_misroute(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        body = _marked_stand_down("IDENTITY_UNRESOLVED", "could not route\n\nNEXT: human")
        extras = self._run(monkeypatch, capsys, _fetch_of(body))
        assert extras["parked_lane"] == "misroute"
        assert extras["protocol_violation"] == "false"
        assert "operator_task" not in extras

    def test_operator_tier_c_conflict_is_a_decision_with_protocol_violation(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        body = _marked_stand_down("OPERATOR_TIER_C_CONFLICT", "tier-c + operator\n\nNEXT: human")
        extras = self._run(monkeypatch, capsys, _fetch_of(body))
        assert extras["parked_lane"] == "decision"
        assert extras["protocol_violation"] == "true"
        assert "operator_task" not in extras

    def test_fetch_failure_writes_no_parked_lane_keys(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        extras = self._run(monkeypatch, capsys, _failing_fetch)
        assert "tail_fetch_error" in extras
        for key in ("parked_lane", "operator_task", "protocol_violation"):
            assert key not in extras

    def test_empty_tail_writes_no_parked_lane_keys(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        extras = self._run(monkeypatch, capsys, _empty_fetch)
        assert "head_msg_id_read" not in extras
        for key in ("parked_lane", "operator_task", "protocol_violation"):
            assert key not in extras

    def test_fetch_side_classification_wins_over_composer_extras(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        extras = self._run(
            monkeypatch,
            capsys,
            _fetch_of("plain decision\n\nNEXT: human"),
            composer_extras={
                "parked_lane": "misroute",
                "operator_task": "bogus",
                "protocol_violation": "true",
                "backend": "stub-x",
            },
        )
        assert extras["parked_lane"] == "decision"
        assert extras["protocol_violation"] == "false"
        assert "operator_task" not in extras
        assert extras["backend"] == "stub-x"  # other composer keys still merge

    def test_composer_parked_keys_dropped_when_fetch_failed(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        extras = self._run(
            monkeypatch,
            capsys,
            _failing_fetch,
            composer_extras={"parked_lane": "misroute", "protocol_violation": "false"},
        )
        assert "parked_lane" not in extras
        assert "protocol_violation" not in extras


def _fetch_head(author: str, head_body: str) -> TailFetcher:
    """Like :func:`_fetch_of`, with the head's author chosen (the human stop reads it)."""

    async def fetch(project: str, thread_id: str, count: int, body_cap: int) -> TailFetchResult:
        capped = head_body if len(head_body) <= body_cap else head_body[:body_cap] + "… (省略)"
        msgs = (
            ThreadTailMessage(msg_id="msg-1", author="Heisenberg", body="earlier"),
            ThreadTailMessage(msg_id="msg-2", author=author, body=capped),
        )
        return msgs, 2, sum(len(m.body) for m in msgs), capped != head_body, head_body

    return fetch


def _recording(fetch: TailFetcher, seen: list[str]) -> TailFetcher:
    """Wrap ``fetch`` and record the head body the CLI's tail actually received (post-cap).

    PR #684 gate round 2 advisory: the over-cap tests read the truncation from the real call
    (whatever ``body_cap`` the CLI passed), not from a hard-coded 4000.
    """

    async def wrapped(project: str, thread_id: str, count: int, body_cap: int) -> TailFetchResult:
        result = await fetch(project, thread_id, count, body_cap)
        seen.append(result[0][-1].body)
        return result

    return wrapped


class TestCliHumanStopExtras:
    """magickit "判例による一次対応" §C: ``human_stop`` / ``human_stop_pr_ref`` on the envelope."""

    def _run(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        fetch: TailFetcher,
        *,
        composer_extras: dict[str, str] | None = None,
    ) -> dict[str, str]:
        return TestCliParkedLaneExtras()._run(
            monkeypatch, capsys, fetch, composer_extras=composer_extras
        )

    def _r6_body(self) -> str:
        from spirrow_mindwire.conductor.gate_records import (
            render_admission_heading,
            render_admission_line,
        )
        from spirrow_mindwire.gate_admission import GateAdmission

        return (
            f"{render_admission_heading('acme/widgets#7')}\n\n"
            f"{render_admission_line(GateAdmission.ALREADY_REVIEWED, 'R6')}\n\n"
            "reason\n\nNEXT: human"
        )

    def test_r6_head_carries_kind_and_pr_ref(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        extras = self._run(monkeypatch, capsys, _fetch_head("pr-gate-relay", self._r6_body()))
        assert extras["human_stop"] == "already_reviewed"
        assert extras["human_stop_pr_ref"] == "acme/widgets#7"
        assert extras["parked_lane"] == "decision"  # the lane is classified independently

    def test_guard_i_head_carries_kind_only(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from spirrow_mindwire.conductor.core import GUARD_I_REDIRECT_TITLE

        body = f"{GUARD_I_REDIRECT_TITLE} (design→implement Tier-C gate)\n\nx\n\nNEXT: human"
        extras = self._run(monkeypatch, capsys, _fetch_head("conductor-relay", body))
        assert extras["human_stop"] == "guard_i_redirect"
        assert "human_stop_pr_ref" not in extras

    def test_plain_head_carries_no_human_stop_keys(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        extras = self._run(monkeypatch, capsys, _fetch_head("Bohr", "decide\n\nNEXT: human"))
        assert "human_stop" not in extras and "human_stop_pr_ref" not in extras

    def test_r6_text_by_another_author_carries_no_kind(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        extras = self._run(monkeypatch, capsys, _fetch_head("Bohr", self._r6_body()))
        assert "human_stop" not in extras

    @pytest.mark.parametrize(
        "case",
        [
            "promotion_merge_wait",
            "promotion_merge",
            "merge_wait_note",
            "markerless_merge_self",
            "guard_i_to_author",
            "guard_i_other_author",
        ],
    )
    def test_heads_that_are_no_human_stop_carry_no_keys(
        self, case: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # T-human-stop-classification-for-decision-material v0.3 D4: every "both keys absent" row
        # of the acceptance table, at the envelope boundary, from real post bodies.
        from spirrow_mindwire.conductor.core import GUARD_I_REDIRECT_TITLE
        from spirrow_mindwire.conductor.gate_records import (
            MERGE_WAIT_LINE,
            render_advisory_promoted_marker,
        )

        r6 = self._r6_body().removesuffix("NEXT: human")
        head = "0123456789abcdef0123456789abcdef01234567"
        guard = f"{GUARD_I_REDIRECT_TITLE} (design→implement Tier-C gate)\n\nx\n\n"
        author, body = {
            "promotion_merge_wait": (
                "pr-gate-relay",
                f"{r6}{MERGE_WAIT_LINE}\nNEXT: human\n\n"
                + render_advisory_promoted_marker(head=head, route="merge_wait"),
            ),
            "promotion_merge": (
                "pr-gate-relay",
                f"{r6}MERGE-SELF: merge it\nNEXT: Heisenberg\n\n"
                + render_advisory_promoted_marker(head=head, route="merge"),
            ),
            "merge_wait_note": ("pr-gate-relay", f"{r6}{MERGE_WAIT_LINE}\nNEXT: human"),
            "markerless_merge_self": (
                "pr-gate-relay",
                f"{r6}MERGE-SELF: merge it\nNEXT: Heisenberg",
            ),
            "guard_i_to_author": ("conductor-relay", f"{guard}NEXT: Bohr"),
            "guard_i_other_author": ("Bohr", f"{guard}NEXT: human"),
        }[case]
        extras = self._run(monkeypatch, capsys, _fetch_head(author, body))
        assert "human_stop" not in extras and "human_stop_pr_ref" not in extras

    def test_composer_human_stop_keys_are_dropped(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        bogus = {"human_stop": "already_reviewed", "human_stop_pr_ref": "x/y#1", "backend": "b"}
        extras = self._run(
            monkeypatch,
            capsys,
            _fetch_head("Bohr", "decide\n\nNEXT: human"),
            composer_extras=bogus,
        )
        assert "human_stop" not in extras and "human_stop_pr_ref" not in extras
        assert extras["backend"] == "b"
        extras = self._run(monkeypatch, capsys, _failing_fetch, composer_extras=bogus)
        assert "human_stop" not in extras and "human_stop_pr_ref" not in extras

    @staticmethod
    def _no_human_stop_key(extras: dict[str, str]) -> bool:
        return not any(k.casefold() in ("human_stop", "human_stop_pr_ref") for k in extras)

    def test_mixed_case_composer_keys_are_dropped(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # PR #684 gate round 1 Obj-1-1: the wrapper's PowerShell property lookup ignores case, so
        # a composer ``Human_Stop`` must not survive the CLI's ownership filter either — on an
        # unrelated head, on a failed fetch, and against a head that does carry a kind.
        bogus = {
            "Human_Stop": "already_reviewed",
            "HUMAN_STOP_PR_REF": "x/y#1",
            "backend": "b",
        }
        extras = self._run(
            monkeypatch,
            capsys,
            _fetch_head("Bohr", "decide\n\nNEXT: human"),
            composer_extras=bogus,
        )
        assert self._no_human_stop_key(extras)
        assert extras["backend"] == "b"
        extras = self._run(monkeypatch, capsys, _failing_fetch, composer_extras=bogus)
        assert self._no_human_stop_key(extras)
        extras = self._run(
            monkeypatch,
            capsys,
            _fetch_head("conductor-relay", self._guard_i_body()),
            composer_extras=bogus,
        )
        assert extras["human_stop"] == "guard_i_redirect"
        assert [k for k in extras if k.casefold().startswith("human_stop")] == ["human_stop"]

    def _guard_i_body(self) -> str:
        from spirrow_mindwire.conductor.core import GUARD_I_REDIRECT_TITLE

        return f"{GUARD_I_REDIRECT_TITLE} (design→implement Tier-C gate)\n\nx\n\nNEXT: human"

    def test_r6_handoff_beyond_the_cap_is_still_classified(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # PR #684 gate round 1 Obj-1-2: the final ``NEXT: human`` sits past the CLI's --body-cap, so
        # only the pre-cap body carries it; classifying the capped tail body would lose the kind.
        r6 = self._r6_body().removesuffix("NEXT: human")
        body = f"{r6}{'x' * 5000}\n\nNEXT: human"
        seen: list[str] = []
        fetch = _recording(_fetch_head("pr-gate-relay", body), seen)
        extras = self._run(monkeypatch, capsys, fetch)
        (capped,) = seen  # the head body the tail really got, at the CLI's own --body-cap
        assert "NEXT: human" not in capped  # the fixture really puts the handoff past the cap
        from spirrow_mindwire.conductor.human_stop import classify_human_stop

        assert classify_human_stop("pr-gate-relay", capped).kind is None  # capped body loses it
        assert extras["human_stop"] == "already_reviewed"
        assert extras["human_stop_pr_ref"] == "acme/widgets#7"

    def test_promotion_marker_beyond_the_cap_still_excludes(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # PR #684 gate round 1 Obj-1-2: the human handoff is inside the cap but the promotion
        # marker is past it; the pre-cap body still excludes the note.
        from spirrow_mindwire.conductor.gate_records import render_advisory_promoted_marker

        head = "0123456789abcdef0123456789abcdef01234567"
        r6 = self._r6_body().removesuffix("NEXT: human")
        body = f"{r6}NEXT: human\n\n{'x' * 5000}\n\n" + render_advisory_promoted_marker(
            head=head, route="merge_wait"
        )
        seen: list[str] = []
        fetch = _recording(_fetch_head("pr-gate-relay", body), seen)
        extras = self._run(monkeypatch, capsys, fetch)
        (capped,) = seen  # the head body the tail really got, at the CLI's own --body-cap
        assert "NEXT: human" in capped and "advisory-promoted" not in capped
        from spirrow_mindwire.conductor.human_stop import classify_human_stop

        # The capped body alone would pass as an ordinary R6 note: the test discriminates.
        assert classify_human_stop("pr-gate-relay", capped).kind == "already_reviewed"
        assert self._no_human_stop_key(extras)

    def test_fetch_side_kind_wins_over_composer(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        extras = self._run(
            monkeypatch,
            capsys,
            _fetch_head("pr-gate-relay", self._r6_body()),
            composer_extras={"human_stop": "guard_i_redirect", "human_stop_pr_ref": "x/y#1"},
        )
        assert extras["human_stop"] == "already_reviewed"
        assert extras["human_stop_pr_ref"] == "acme/widgets#7"


# --------------------------------------------------------------------------- #
# T-material-put-sends-rules-hash: extras.rules_hash / rules_hash_error / rules_snapshot
# (Bohr msg-9992 §1-§4, msg-9994 Obj-1-1..1-3; Einstein msg-9993 / approved)
# --------------------------------------------------------------------------- #
_RULES_TOML = (
    b'[[rule]]\nid = "rule_1"\ntext = "cost"\n\n[[rule]]\nid = "rule_2"\ntext = "irreversible"\n'
)


class TestCliRulesHashExtras:
    def _data_dir(self, tmp_path: Path) -> Path:
        return tmp_path / "mindwire-data"

    def _config_toml(self, tmp_path: Path) -> Path:
        cfg = self._data_dir(tmp_path) / "config" / "mindwire.toml"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        return cfg

    def _write_rules(self, tmp_path: Path, data: bytes = _RULES_TOML) -> Path:
        """Publish ``data`` to spirrow-docs ``main`` and make the read-only clone at
        ``<data_dir>/spirrow-docs-ro`` (T-tierc-rules-source-in-spirrow-docs). Returns the
        published file (same bytes) so a test can hash it."""
        from test_tierc_rules_source import Docs

        from spirrow_mindwire.decider.rules_source import DEFAULT_DOCS_PATH

        docs = Docs(tmp_path / "docs-src")
        docs.publish(data)
        docs.clone = self._data_dir(tmp_path) / "spirrow-docs-ro"
        docs.clone.parent.mkdir(parents=True, exist_ok=True)
        docs.make_clone()
        self.docs = docs
        return docs.work / DEFAULT_DOCS_PATH

    def _run(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        *,
        composer_extras: dict[str, str] | None = None,
    ) -> dict[str, str]:
        # Asserts rc == 0 and composer_status == "ok" (the envelope survives every failure).
        # Magickit is unreachable here, so the read goes to the spirrow-docs clone.
        monkeypatch.delenv("MINDWIRE_MAGICKIT_MCP_URL", raising=False)
        return TestCliParkedLaneExtras()._run(
            monkeypatch,
            capsys,
            _fetch_of("plain decision\n\nNEXT: human"),
            composer_extras=composer_extras,
        )

    def test_hash_equals_the_decider_loader_and_snapshot_is_saved(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        import hashlib

        from spirrow_mindwire.decider.questions import load_tierc_rules

        path = self._write_rules(tmp_path)
        extras = self._run(monkeypatch, capsys)
        sha = load_tierc_rules(path).sha256
        assert sha == hashlib.sha256(_RULES_TOML).hexdigest()
        assert extras["rules_hash"] == sha
        assert extras["rules_snapshot"] == "saved"
        assert "rules_hash_error" not in extras
        snap = self._data_dir(tmp_path) / "decider" / "rules" / f"{sha}.toml"
        assert snap.read_bytes() == _RULES_TOML

    def test_hash_is_sent_with_the_decider_off(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        from spirrow_mindwire.config import load_settings

        path = self._write_rules(tmp_path)
        self._config_toml(tmp_path).write_text(
            '[decider]\nmode = "off"\n\n[decider.tierc]\nmode = "off"\n', encoding="utf-8"
        )
        settings = load_settings()
        assert settings.decider.mode == "off"
        assert settings.decider.tierc.mode == "off"
        extras = self._run(monkeypatch, capsys)
        assert extras["rules_hash"] == load_tierc_rules_sha(path)

    def test_missing_rules_file_omits_the_hash(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        extras = self._run(monkeypatch, capsys)
        assert "rules_hash" not in extras
        assert "rules_snapshot" not in extras
        assert extras["rules_hash_error"].startswith("TierCRulesSourceError:")

    def test_malformed_rules_file_omits_the_hash(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        self._write_rules(tmp_path, b"this is = = not toml")
        extras = self._run(monkeypatch, capsys)
        assert "rules_hash" not in extras
        assert extras["rules_hash_error"].startswith("TierCRulesSourceError:")

    def test_settings_load_failure_omits_the_hash(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        from spirrow_mindwire.decision_request import cli as cli_mod

        self._write_rules(tmp_path)

        def boom() -> Any:
            raise ValueError("bad mindwire.toml")

        monkeypatch.setattr(cli_mod, "_load_rules_settings", boom)
        extras = self._run(monkeypatch, capsys)
        assert "rules_hash" not in extras
        assert extras["rules_hash_error"] == "ValueError: bad mindwire.toml"

    def test_real_settings_load_failure_omits_the_hash(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        # No seam: an unknown key in the real mindwire.toml (extra="forbid") fails load_settings.
        self._write_rules(tmp_path)
        self._config_toml(tmp_path).write_text("no_such_key = 1\n", encoding="utf-8")
        extras = self._run(monkeypatch, capsys)
        assert "rules_hash" not in extras
        assert extras["rules_hash_error"].startswith("ValidationError:")

    def test_path_resolution_failure_omits_the_hash(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        from spirrow_mindwire import config as config_mod

        self._write_rules(tmp_path)

        def boom(_settings: object) -> Path:
            raise RuntimeError("cannot resolve")

        monkeypatch.setattr(config_mod, "resolve_tierc_docs_clone", boom)
        extras = self._run(monkeypatch, capsys)
        assert "rules_hash" not in extras
        assert extras["rules_hash_error"] == "RuntimeError: cannot resolve"

    def test_rules_load_failure_omits_the_hash(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        from spirrow_mindwire.decider import rules_source as rules_source_mod

        self._write_rules(tmp_path)

        def boom(_self: object) -> Any:
            raise rules_source_mod.TierCRulesSourceError("injected")

        monkeypatch.setattr(rules_source_mod.TierCRulesSource, "load", boom)
        extras = self._run(monkeypatch, capsys)
        assert "rules_hash" not in extras
        assert extras["rules_hash_error"] == "TierCRulesSourceError: injected"

    def test_unwritable_snapshot_dir_still_sends_the_hash(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        path = self._write_rules(tmp_path)
        # A regular FILE where the snapshot directory's parent should be: mkdir fails everywhere.
        (self._data_dir(tmp_path) / "decider").write_text("not a dir", encoding="utf-8")
        extras = self._run(monkeypatch, capsys)
        assert extras["rules_hash"] == load_tierc_rules_sha(path)
        assert extras["rules_snapshot"] == "failed"
        assert "rules_hash_error" not in extras

    def test_snapshot_returning_false_still_sends_the_hash(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        from spirrow_mindwire.adapters import decider_lexora

        path = self._write_rules(tmp_path)
        monkeypatch.setattr(decider_lexora, "snapshot_tierc_rules", lambda *_a, **_k: False)
        extras = self._run(monkeypatch, capsys)
        assert extras["rules_hash"] == load_tierc_rules_sha(path)
        assert extras["rules_snapshot"] == "failed"

    def test_snapshot_dir_resolution_failure_still_sends_the_hash(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        # PR-gate REQUEST_CHANGES on #607: resolving the snapshot directory is snapshot work, so
        # a throwing resolver degrades only the snapshot, never the already-computed hash.
        from spirrow_mindwire import config as config_mod

        path = self._write_rules(tmp_path)

        def boom(_settings: object) -> Path:
            raise RuntimeError("cannot resolve snapshot dir")

        monkeypatch.setattr(config_mod, "resolve_tierc_rules_snapshot_dir", boom)
        extras = self._run(monkeypatch, capsys)
        assert extras["rules_hash"] == load_tierc_rules_sha(path)
        assert extras["rules_snapshot"] == "failed"
        assert "rules_hash_error" not in extras

    def test_composer_keys_of_the_same_name_are_dropped_on_success(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        path = self._write_rules(tmp_path)
        extras = self._run(
            monkeypatch,
            capsys,
            composer_extras={
                "rules_hash": "bogus",
                "rules_hash_error": "bogus",
                "rules_snapshot": "bogus",
                "backend": "stub-x",
            },
        )
        assert extras["rules_hash"] == load_tierc_rules_sha(path)
        assert extras["rules_snapshot"] == "saved"
        assert "rules_hash_error" not in extras
        assert extras["backend"] == "stub-x"  # other composer keys still merge

    def test_composer_keys_of_the_same_name_are_dropped_on_failure(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        extras = self._run(
            monkeypatch,
            capsys,
            composer_extras={"rules_hash": "bogus", "rules_snapshot": "saved"},
        )
        assert "rules_hash" not in extras
        assert "rules_snapshot" not in extras
        assert extras["rules_hash_error"].startswith("TierCRulesSourceError:")


# --------------------------------------------------------------------------- #
# T-material-put-sends-rules-list: extras.rules_json / rules_list_error
# (Bohr msg-11053 §1-§2, msg-11055 §1' rev.2; Einstein go on rev.2)
# --------------------------------------------------------------------------- #
_CATALOG_FIXTURE = Path(__file__).parent / "fixtures" / "tierc_rules_catalog_v1.toml"
_CATALOG_FIXTURE_SHA256 = "c8713e136471a23fded53c9b22f9004f9b67a6e07990b187988c368e5d807d0b"
_CATALOG_FIXTURE_JSON = (
    '[{"id":"rule_1","text":"leading and trailing spaces"},'
    '{"id":"rule_2","text":"multi-line text\\nsecond line"},'
    '{"id":"rule_3","text":"日本語の条文：取り消せない操作の承認。二文目もある。"},'  # noqa: RUF001 (the fixture's full-width colon)
    '{"id":"rule_4","text":"tab-led and newline-trailed"},'
    '{"id":"rule_5","text":"literal string with \\"quotes\\" and \\\\backslash"},'
    '{"id":"rule_6","text":"全角を含む 末尾空白"}]'
)


def _catalog_json(catalog: list[dict[str, str]]) -> str:
    """The exact encoding the CLI puts in ``rules_json``."""
    return json.dumps(catalog, ensure_ascii=False, separators=(",", ":"))


class TestRulesCatalogConversionPin:
    """Layer A (Bohr msg-11055 §1'): the conversion raw bytes -> catalog is FROZEN.

    If this test fails, the conversion rule changed. Rewriting the expected values to make it pass
    is FORBIDDEN: magickit stores the first catalog it receives per ``rules_hash`` and answers 409
    ``RuleCatalogConflict`` (material dropped) when the same hash later arrives with a different
    catalog. A change has to be agreed with magickit first and shipped as a new version
    (spirrow-magickit/T-decision-label-form-missing-article-6). The fixture bytes are pinned too
    (``.gitattributes``: ``-text``), so an edited fixture is caught, not silently re-baselined.
    """

    def test_fixture_bytes_are_unchanged(self) -> None:
        import hashlib

        assert hashlib.sha256(_CATALOG_FIXTURE.read_bytes()).hexdigest() == _CATALOG_FIXTURE_SHA256

    def test_catalog_from_the_fixture_is_pinned(self) -> None:
        from spirrow_mindwire.decider.questions import build_rules_catalog, load_tierc_rules

        rules = load_tierc_rules(_CATALOG_FIXTURE)
        assert rules.sha256 == _CATALOG_FIXTURE_SHA256
        assert _catalog_json(build_rules_catalog(rules)) == _CATALOG_FIXTURE_JSON

    def test_catalog_carries_only_id_and_text(self) -> None:
        from spirrow_mindwire.decider.questions import build_rules_catalog, load_tierc_rules

        rules = load_tierc_rules(_CATALOG_FIXTURE)
        assert any(r.note for r in rules.rules)  # the fixture does have notes to leave out
        assert all(set(item) == {"id", "text"} for item in build_rules_catalog(rules))


class TestRulesCatalogTemplate:
    """Layer B (Bohr msg-11055 §1'): the shipped template builds a valid catalog. No exact
    expected value: editing the template changes its hash, so it is a new version, not a 409."""

    def test_template_builds_a_valid_catalog_of_every_rule(self) -> None:
        from spirrow_mindwire.decider.questions import (
            build_rules_catalog,
            load_tierc_rules,
            validate_rules_catalog,
        )

        rules = load_tierc_rules(TIERC_RULES_FIXTURE)
        catalog = build_rules_catalog(rules)
        assert validate_rules_catalog(catalog) is None
        assert len(catalog) == len(rules.rules)
        assert [c["id"] for c in catalog] == [r.id for r in rules.rules]


def _catalog(n: int = 2) -> list[dict[str, str]]:
    return [{"id": f"rule_{i}", "text": f"text {i}"} for i in range(1, n + 1)]


class TestValidateRulesCatalog:
    """Same conditions as magickit ``_rules_payload_error`` (f3b3f36), Fermi msg-10956."""

    def test_valid_catalog_passes(self) -> None:
        from spirrow_mindwire.decider.questions import validate_rules_catalog

        assert validate_rules_catalog(_catalog(1)) is None
        assert validate_rules_catalog(_catalog(50)) is None
        assert validate_rules_catalog([{"id": "rule_1", "text": "x" * 4000}]) is None

    @pytest.mark.parametrize(
        "catalog",
        [
            pytest.param({"id": "rule_1", "text": "x"}, id="not-a-list"),
            pytest.param([], id="empty"),
            pytest.param(_catalog(51), id="51-items"),
            pytest.param(["rule_1"], id="item-not-object"),
            pytest.param([{"id": "rule_01", "text": "x"}], id="id-leading-zero"),
            pytest.param([{"id": "rule_1\n", "text": "x"}], id="id-trailing-newline"),
            pytest.param([{"id": 1, "text": "x"}], id="id-not-str"),
            pytest.param([{"id": "rule_1", "text": "x"}, {"id": "rule_1", "text": "y"}], id="dup"),
            pytest.param([{"id": "rule_1", "text": " \n "}], id="text-blank"),
            pytest.param([{"id": "rule_1", "text": None}], id="text-null"),
            pytest.param([{"id": "rule_1", "text": "x" * 4001}], id="text-4001"),
        ],
    )
    def test_receiver_violations_are_reported(self, catalog: Any) -> None:
        from spirrow_mindwire.decider.questions import validate_rules_catalog

        assert validate_rules_catalog(catalog)


class TestCliRulesListExtras:
    """The CLI's ``rules_json`` / ``rules_list_error`` (Bohr msg-11053 §2)."""

    def _base(self) -> TestCliRulesHashExtras:
        return TestCliRulesHashExtras()

    def test_rules_json_is_built_from_the_same_load_as_the_hash(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        from spirrow_mindwire.decider import rules_source as rules_source_mod

        base = self._base()
        base._write_rules(tmp_path, _CATALOG_FIXTURE.read_bytes())
        real = rules_source_mod.TierCRulesSource.load
        calls: list[object] = []

        def counting(self: Any) -> Any:
            calls.append(self)
            return real(self)

        monkeypatch.setattr(rules_source_mod.TierCRulesSource, "load", counting)
        extras = base._run(monkeypatch, capsys)
        assert len(calls) == 1  # the list does not re-read the file
        assert extras["rules_hash"] == _CATALOG_FIXTURE_SHA256
        assert extras["rules_json"] == _CATALOG_FIXTURE_JSON
        assert "rules_list_error" not in extras

    def test_trailing_newline_id_withholds_the_list_but_keeps_the_hash(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        # parse_tierc_rules's `^...$` + match lets "rule_1\n" through; the receiver would 400.
        base = self._base()
        path = base._write_rules(tmp_path, b'[[rule]]\nid = "rule_1\\n"\ntext = "cost"\n')
        extras = base._run(monkeypatch, capsys)
        assert extras["rules_hash"] == load_tierc_rules_sha(path)
        assert "rules_json" not in extras
        assert "is not rule_<number>" in extras["rules_list_error"]

    def test_51_rules_withholds_the_list_but_keeps_the_hash(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        base = self._base()
        data = "".join(f'[[rule]]\nid = "rule_{i}"\ntext = "t{i}"\n' for i in range(1, 52))
        path = base._write_rules(tmp_path, data.encode("utf-8"))
        extras = base._run(monkeypatch, capsys)
        assert extras["rules_hash"] == load_tierc_rules_sha(path)
        assert "rules_json" not in extras
        assert "51 items" in extras["rules_list_error"]

    def test_4001_char_text_withholds_the_list_but_keeps_the_hash(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        base = self._base()
        data = f'[[rule]]\nid = "rule_1"\ntext = "{"x" * 4001}"\n'
        path = base._write_rules(tmp_path, data.encode("utf-8"))
        extras = base._run(monkeypatch, capsys)
        assert extras["rules_hash"] == load_tierc_rules_sha(path)
        assert "rules_json" not in extras
        assert "4001 chars" in extras["rules_list_error"]

    def test_build_failure_withholds_the_list_but_keeps_the_hash(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        from spirrow_mindwire.decider import questions as questions_mod

        base = self._base()
        path = base._write_rules(tmp_path)

        def boom(_rules: object) -> Any:
            raise RuntimeError("cannot build")

        monkeypatch.setattr(questions_mod, "build_rules_catalog", boom)
        extras = base._run(monkeypatch, capsys)
        assert extras["rules_hash"] == load_tierc_rules_sha(path)
        assert "rules_json" not in extras
        assert extras["rules_list_error"] == "RuntimeError: cannot build"

    def test_hash_failure_sends_neither_list_key(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        extras = self._base()._run(monkeypatch, capsys)
        assert extras["rules_hash_error"].startswith("TierCRulesSourceError:")
        assert "rules_json" not in extras
        assert "rules_list_error" not in extras

    def test_composer_list_keys_are_dropped(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        base = self._base()
        base._write_rules(tmp_path, _CATALOG_FIXTURE.read_bytes())
        extras = base._run(
            monkeypatch,
            capsys,
            composer_extras={"rules_json": "[]", "rules_list_error": "bogus"},
        )
        assert extras["rules_json"] == _CATALOG_FIXTURE_JSON
        assert "rules_list_error" not in extras

    def test_composer_list_keys_are_dropped_when_the_hash_fails(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        extras = self._base()._run(
            monkeypatch,
            capsys,
            composer_extras={"rules_json": "[]", "rules_list_error": "bogus"},
        )
        assert "rules_json" not in extras
        assert "rules_list_error" not in extras


class TestCliRulesOrigin:
    """T11 (T-tierc-rules-source-in-spirrow-docs, Bohr msg-11809 Obj-1-2): the PUT carries the
    version Jev judged with (``rules_origin=judged``) even when ``main`` has moved since, reads
    the current version only when there is no judgement (``fetched``), and never fetches."""

    _V2 = _RULES_TOML + b'\n[[rule]]\nid = "rule_3"\ntext = "new article"\n'
    _KEY = ("spirrow-voxelworld", "T-slope-extension-dead-mode", "msg-2")  # head_msg_id_read

    def _base(self) -> TestCliRulesHashExtras:
        return TestCliRulesHashExtras()

    def _annotate(self, tmp_path: Path, *, commit: str | None, sha: str | None) -> None:
        from spirrow_mindwire.decider.annotation import TierCAnnotation, append_annotation

        append_annotation(
            self._base()._data_dir(tmp_path) / "state" / "tierc_annotations.jsonl",
            TierCAnnotation(
                project=self._KEY[0],
                thread_id=self._KEY[1],
                msg_id=self._KEY[2],
                ask_score=0.7,
                matched_rule="rule_1",
                questions_version="tierc-v5",
                decision_id="d-1",
                logged_at="2026-12-11T00:00:00+00:00",
                rules_sha256=sha,
                rules_commit=commit,
                rules_via="clone",
            ),
        )

    def _judged_setup(
        self, tmp_path: Path, *, snapshot: bool
    ) -> tuple[TestCliRulesHashExtras, str, str]:
        from test_tierc_rules_source import _git

        from spirrow_mindwire.decider.questions import parse_tierc_rules

        base = self._base()
        base._write_rules(tmp_path)
        commit = _git(base.docs.clone, "rev-parse", "refs/remotes/origin/main")
        sha = parse_tierc_rules(_RULES_TOML, source="t").sha256
        self._annotate(tmp_path, commit=commit, sha=sha)
        if snapshot:
            snaps = base._data_dir(tmp_path) / "decider" / "rules"
            snaps.mkdir(parents=True, exist_ok=True)
            (snaps / f"{sha}.toml").write_bytes(_RULES_TOML)
        # main moves on, and the Conductor's clone has fetched it.
        base.docs.publish(self._V2, "v2")
        _git(base.docs.clone, "fetch", "-q", "origin", "+refs/heads/main:refs/remotes/origin/main")
        return base, commit, sha

    def test_judged_version_is_sent_after_main_moved(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        base, commit, sha = self._judged_setup(tmp_path, snapshot=True)
        extras = base._run(monkeypatch, capsys)
        assert (extras["rules_hash"], extras["rules_commit"], extras["rules_origin"]) == (
            sha,
            commit,
            "judged",
        )
        assert [r["id"] for r in json.loads(extras["rules_json"])] == ["rule_1", "rule_2"]

    def test_judged_without_snapshot_sends_the_version_but_no_list(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        base, commit, sha = self._judged_setup(tmp_path, snapshot=False)
        extras = base._run(monkeypatch, capsys)
        assert (extras["rules_hash"], extras["rules_commit"]) == (sha, commit)
        assert extras["rules_origin"] == "judged" and extras["rules_snapshot"] == "missing"
        assert "rules_json" not in extras and "rules_list_error" in extras

    def test_judged_with_a_tampered_snapshot_sends_no_list(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        base, _commit, sha = self._judged_setup(tmp_path, snapshot=True)
        snap = base._data_dir(tmp_path) / "decider" / "rules" / f"{sha}.toml"
        snap.write_bytes(self._V2)
        extras = base._run(monkeypatch, capsys)
        assert extras["rules_hash"] == sha and extras["rules_snapshot"] == "mismatch"
        assert "rules_json" not in extras

    def test_judgement_without_a_rules_version_withholds_current_rules(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        """#694 PR-gate round 1 Obj-1: a pre-migration annotation (no ``rules_sha256`` / no
        ``rules_commit``) is a judgement whose version is unknown — the current rules are not
        sent in its place."""
        base = self._base()
        base._write_rules(tmp_path)
        self._annotate(tmp_path, commit=None, sha=None)
        extras = base._run(monkeypatch, capsys)
        assert "rules_hash_error" in extras
        for key in ("rules_hash", "rules_commit", "rules_origin", "rules_json"):
            assert key not in extras

    def test_judgement_with_hash_but_no_commit_keeps_the_judged_hash(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        """#694 PR-gate round 1 Obj-1: a known judged hash is kept; no commit is invented."""
        from test_tierc_rules_source import _git

        base = self._base()
        base._write_rules(tmp_path)
        sha = load_tierc_rules_sha_bytes(_RULES_TOML)
        self._annotate(tmp_path, commit=None, sha=sha)
        snaps = base._data_dir(tmp_path) / "decider" / "rules"
        snaps.mkdir(parents=True, exist_ok=True)
        (snaps / f"{sha}.toml").write_bytes(_RULES_TOML)
        base.docs.publish(self._V2, "v2")
        _git(base.docs.clone, "fetch", "-q", "origin", "+refs/heads/main:refs/remotes/origin/main")
        extras = base._run(monkeypatch, capsys)
        assert (extras["rules_hash"], extras["rules_origin"]) == (sha, "judged")
        assert "rules_commit" not in extras
        assert [r["id"] for r in json.loads(extras["rules_json"])] == ["rule_1", "rule_2"]

    def test_unreadable_annotation_store_withholds_current_rules(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        """#694 PR-gate round 1 Obj-1: an annotation store that exists but cannot be read is not
        confirmed absence."""
        base = self._base()
        base._write_rules(tmp_path)
        store = base._data_dir(tmp_path) / "state" / "tierc_annotations.jsonl"
        store.mkdir(parents=True)  # exists, but opening it raises OSError
        extras = base._run(monkeypatch, capsys)
        assert "annotation store unreadable" in extras["rules_hash_error"]
        for key in ("rules_hash", "rules_commit", "rules_origin", "rules_json"):
            assert key not in extras

    def test_no_judgement_reads_the_clone_without_fetching(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        from test_tierc_rules_source import _git

        base = self._base()
        path = base._write_rules(tmp_path)
        before = _git(base.docs.clone, "rev-parse", "refs/remotes/origin/main")
        base.docs.publish(self._V2, "v2")  # on the remote only: the CLI must not fetch it
        extras = base._run(monkeypatch, capsys)
        assert extras["rules_origin"] == "fetched"
        assert extras["rules_commit"] == before
        assert extras["rules_hash"] == load_tierc_rules_sha_bytes(_RULES_TOML)
        assert path.read_bytes() == self._V2  # (the work tree moved on; the clone did not)
        assert _git(base.docs.clone, "rev-parse", "refs/remotes/origin/main") == before

    def test_local_rules_file_is_never_read(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        """T6 (PUT side): ``<data_dir>/config/tierc_rules.toml`` is not the source."""
        base = self._base()
        base._write_rules(tmp_path)
        local = base._config_toml(tmp_path).with_name("tierc_rules.toml")
        local.write_bytes(self._V2)
        extras = base._run(monkeypatch, capsys)
        assert extras["rules_hash"] == load_tierc_rules_sha_bytes(_RULES_TOML)


def load_tierc_rules_sha_bytes(data: bytes) -> str:
    from spirrow_mindwire.decider.questions import parse_tierc_rules

    return parse_tierc_rules(data, source="t").sha256


def load_tierc_rules_sha(path: Path) -> str:
    """The Decider's own hash of ``path`` — what ``rules_hash`` must equal."""
    from spirrow_mindwire.decider.questions import load_tierc_rules

    return load_tierc_rules(path).sha256


class TestCliSpawnBlockedExtras:
    """The CLI's ``spawn_blocked_json`` / ``spawn_blocked_error`` (Bohr msg-11446 §2 / msg-11448).

    The shipped list itself is asserted only in
    ``tests/test_spawn_blocked_material.py::test_shipped_default_is_fermi_only``; here only the
    CLI's three outcomes and the composer-key drop are pinned.
    """

    def _base(self) -> TestCliRulesHashExtras:
        return TestCliRulesHashExtras()

    def _write_toml(self, tmp_path: Path, text: str) -> None:
        cfg = self._base()._data_dir(tmp_path) / "config" / "mindwire.toml"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(text, encoding="utf-8")

    def test_map_from_the_operator_table_and_shipped_default(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        from spirrow_mindwire.identity.embodiment import (
            blocked_identities,
            normalize_embodiment_table,
        )

        self._write_toml(
            tmp_path,
            '[conductor.identity_embodiment]\nSagan = "unknown"\nCurie = "terminal_coding_agent"\n',
        )
        extras = self._base()._run(monkeypatch, capsys)
        assert "spawn_blocked_error" not in extras
        sent = json.loads(extras["spawn_blocked_json"])
        expected = blocked_identities(
            normalize_embodiment_table({"Sagan": "unknown", "Curie": "terminal_coding_agent"})
        )
        assert sent == expected
        assert "sagan" in sent and "curie" not in sent

    def test_empty_map_is_sent_as_braces(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from spirrow_mindwire.identity import embodiment as embodiment_mod

        monkeypatch.setattr(embodiment_mod, "blocked_identities", lambda _table: {})
        extras = self._base()._run(monkeypatch, capsys)
        assert extras["spawn_blocked_json"] == "{}"
        assert "spawn_blocked_error" not in extras

    def test_settings_load_failure_sends_an_error_and_no_map(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from spirrow_mindwire.decision_request import cli as cli_mod

        def boom() -> Any:
            raise ValueError("bad mindwire.toml")

        monkeypatch.setattr(cli_mod, "_load_spawn_settings", boom)
        extras = self._base()._run(monkeypatch, capsys)
        assert "spawn_blocked_json" not in extras
        assert extras["spawn_blocked_error"] == "ValueError: bad mindwire.toml"

    def test_refused_table_sends_an_error_and_no_map(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        # A shipped default made spawnable is refused by normalize_embodiment_table: never `{}`.
        self._write_toml(
            tmp_path, '[conductor.identity_embodiment]\nFermi = "terminal_coding_agent"\n'
        )
        extras = self._base()._run(monkeypatch, capsys)
        assert "spawn_blocked_json" not in extras
        assert extras["spawn_blocked_error"].startswith("ValueError:")

    def test_composer_keys_are_dropped(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        extras = self._base()._run(
            monkeypatch,
            capsys,
            composer_extras={"spawn_blocked_json": '{"x":"y"}', "spawn_blocked_error": "bogus"},
        )
        from spirrow_mindwire.identity.embodiment import (
            blocked_identities,
            normalize_embodiment_table,
        )

        expected = blocked_identities(normalize_embodiment_table({}))
        assert json.loads(extras["spawn_blocked_json"]) == expected
        assert "spawn_blocked_error" not in extras

    def test_composer_keys_are_dropped_when_the_load_fails(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from spirrow_mindwire.decision_request import cli as cli_mod

        def boom() -> Any:
            raise ValueError("bad")

        monkeypatch.setattr(cli_mod, "_load_spawn_settings", boom)
        extras = self._base()._run(
            monkeypatch, capsys, composer_extras={"spawn_blocked_json": "{}"}
        )
        assert "spawn_blocked_json" not in extras
        assert extras["spawn_blocked_error"] == "ValueError: bad"
