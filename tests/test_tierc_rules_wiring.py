"""六ヶ条の読み込み経路を Decider / Conductor に配線する (T-tierc-rules-source-in-spirrow-docs
PR-B2a、Bohr msg-11809 §3-4・§4・Obj-1-3・Obj-1-4)。

本物の git を使う: :class:`test_tierc_rules_source.Docs` の bare remote と ``--no-checkout`` clone。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from test_decider_tierc_v2 import FakeClient, _state
from test_decider_tierc_v2 import _payload as _decide_payload
from test_tierc_rules_source import RULES_V1, RULES_V2, Clock, Docs, _down, _git, _payload

from spirrow_mindwire.adapters.decider_lexora import (
    MAGICKIT_WARN_INTERVAL_S,
    DeciderLexoraAdapter,
    build_decider,
)
from spirrow_mindwire.decider.questions import parse_tierc_rules
from spirrow_mindwire.decider.rules_source import (
    MAGICKIT_TOOL,
    TierCRulesSource,
    magickit_mcp_fetcher,
)
from spirrow_mindwire.magickit.client import MagickitMcpError


@pytest.fixture
def docs(tmp_path: Path) -> Docs:
    d = Docs(tmp_path)
    d.publish(RULES_V1)
    d.make_clone()
    return d


def _source(docs: Docs, **kw: Any) -> TierCRulesSource:
    kw.setdefault("magickit", _down)
    kw.setdefault("fetch_min_interval_s", 0.0)
    return TierCRulesSource(clone=docs.clone, **kw)


def _build(source: TierCRulesSource, snapshot_dir: Path | None = None) -> DeciderLexoraAdapter:
    adapter = build_decider(
        config_backend="lexora",
        tierc_mode="shadow",
        client_factory=lambda: FakeClient(_decide_payload()),
        rules_source=source,
        snapshot_dir=snapshot_dir,
    )
    assert adapter is not None
    return adapter


class TestBuildDecider:
    def test_missing_clone_refuses_even_when_magickit_answers(self, tmp_path: Path) -> None:
        """§3-4: the fallback route is a start condition (T4)."""
        good = _payload(RULES_V1, "a" * 40)
        source = TierCRulesSource(clone=tmp_path / "absent", magickit=lambda: good)
        with pytest.raises(ValueError, match="does not exist"):
            _build(source)

    def test_builds_from_clone_and_snapshots(
        self, docs: Docs, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        snaps = tmp_path / "snaps"
        with caplog.at_level(logging.INFO):
            adapter = _build(_source(docs), snaps)
        sha = parse_tierc_rules(RULES_V1, source="x").sha256
        assert adapter.rules is not None and adapter.rules.sha256 == sha
        assert (snaps / f"{sha}.toml").read_bytes() == RULES_V1
        assert any("via=clone rules_commit=" in r.getMessage() for r in caplog.records)

    def test_broken_main_at_start_refuses(self, docs: Docs) -> None:
        docs.publish(b"not = [valid", "broken")
        with pytest.raises(ValueError, match="tierc rules source"):
            _build(_source(docs))


class TestPerJudgementRules:
    def test_judgement_is_stamped_with_its_version(self, docs: Docs) -> None:
        """Obj-1-4: every judgement carries commit / sha256 / via / fetched_at."""
        adapter = _build(_source(docs))
        dr = asyncio.run(adapter.evaluate(_state()))
        assert dr is not None
        assert dr.rules_commit == _git(docs.clone, "rev-parse", "refs/remotes/origin/main")
        assert dr.rules_via == "clone" and dr.rules_fetched_at is not None
        assert dr.rules_sha256 == parse_tierc_rules(RULES_V1, source="x").sha256

    def test_new_commit_is_used_from_the_next_judgement(
        self, docs: Docs, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """D-6 / T7: no restart; the change is logged and snapshotted."""
        snaps = tmp_path / "snaps"
        adapter = _build(_source(docs), snaps)
        new_commit = docs.publish(RULES_V2, "v2")
        with caplog.at_level(logging.INFO):
            dr = asyncio.run(adapter.evaluate(_state()))
        v2 = parse_tierc_rules(RULES_V2, source="x").sha256
        assert dr is not None and dr.rules_commit == new_commit and dr.rules_sha256 == v2
        assert (snaps / f"{v2}.toml").read_bytes() == RULES_V2
        assert any(
            "tierc rules changed" in r.getMessage() and new_commit in r.getMessage()
            for r in caplog.records
        )

    def test_no_valid_version_skips_the_judgement(
        self, docs: Docs, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Obj-1-3 cut / T12: a broken main → not judged (``None``, so never bounced), ERROR per
        escalation, Lexora not called, no fallback to the version judged before."""
        calls: list[int] = []

        def factory() -> FakeClient:
            calls.append(1)
            return FakeClient(_decide_payload())

        adapter = build_decider(
            config_backend="lexora",
            tierc_mode="bounce",
            client_factory=factory,
            rules_source=_source(docs),
        )
        assert adapter is not None
        docs.publish(b"not = [valid", "broken")
        with caplog.at_level(logging.ERROR):
            assert asyncio.run(adapter.evaluate(_state())) is None
            assert asyncio.run(adapter.clear_proceed(_state())) is None
        assert calls == []
        errors = [r for r in caplog.records if "tierc rules unavailable" in r.getMessage()]
        assert len(errors) == 2

    def test_proceed_first_on_a_source_only_adapter_is_judged(self, docs: Docs) -> None:
        """#695 round 1 Obj-1-1: an adapter built with only ``rules_source`` (no ``rules`` /
        ``initial``) acquires rules for a proceed handoff that comes before any escalation, judges
        it, and stamps the version it used."""
        clients: list[FakeClient] = []

        def factory() -> FakeClient:
            c = FakeClient(_decide_payload())
            clients.append(c)
            return c

        adapter = DeciderLexoraAdapter(
            tierc_mode="shadow", client_factory=factory, rules_source=_source(docs)
        )
        assert adapter.rules is None
        dr = asyncio.run(adapter.clear_proceed(_state()))
        assert dr is not None and len(clients) == 1 and len(clients[0].bodies) == 1
        assert dr.rules_commit == _git(docs.clone, "rev-parse", "refs/remotes/origin/main")
        assert dr.rules_via == "clone" and dr.rules_fetched_at is not None
        assert dr.rules_sha256 == parse_tierc_rules(RULES_V1, source="x").sha256

    def test_proceed_picks_up_a_new_commit(self, docs: Docs) -> None:
        """D-6 on the proceed path: the next proceed judgement uses the new commit."""
        adapter = _build(_source(docs))
        new_commit = docs.publish(RULES_V2, "v2")
        dr = asyncio.run(adapter.clear_proceed(_state()))
        assert dr is not None and dr.rules_commit == new_commit
        assert dr.rules_sha256 == parse_tierc_rules(RULES_V2, source="x").sha256

    def test_proceed_off_mode_does_not_acquire(self, docs: Docs) -> None:
        calls: list[int] = []

        class _Src:
            last_magickit_error = None

            def load(self) -> Any:
                calls.append(1)
                raise AssertionError("must not be read in mode off")

        adapter = DeciderLexoraAdapter(
            tierc_mode="off",
            client_factory=lambda: FakeClient(_decide_payload()),
            rules_source=_Src(),  # type: ignore[arg-type]
        )
        assert asyncio.run(adapter.clear_proceed(_state())) is None
        assert calls == []

    def test_stale_read_carries_the_note(self, docs: Docs) -> None:
        source = _source(docs)
        adapter = _build(source)
        _git(docs.clone, "remote", "set-url", "origin", str(docs.tmp / "gone.git"))
        dr = asyncio.run(adapter.evaluate(_state()))
        assert dr is not None and dr.rules_via == "clone-stale"
        assert dr.rules_note is not None and dr.rules_note.startswith("fetch 失敗、コミット ")

    def test_magickit_warning_is_throttled(
        self, docs: Docs, caplog: pytest.LogCaptureFixture
    ) -> None:
        clock = Clock()
        adapter = DeciderLexoraAdapter(
            tierc_mode="shadow",
            client_factory=lambda: FakeClient(_decide_payload()),
            rules_source=_source(docs),
            monotonic=clock,
        )
        with caplog.at_level(logging.WARNING):
            for _ in range(3):
                asyncio.run(adapter.evaluate(_state()))
            clock.t += MAGICKIT_WARN_INTERVAL_S
            asyncio.run(adapter.evaluate(_state()))
        warned = [r for r in caplog.records if "Magickit not used" in r.getMessage()]
        assert len(warned) == 2


class _Result:
    def __init__(self, structured: Any, is_error: bool = False) -> None:
        self.structuredContent = structured
        self.isError = is_error
        self.content: list[Any] = []


class _Caller:
    def __init__(self, result: Any = None, delay: float = 0.0) -> None:
        self.result = result
        self.delay = delay
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, arguments))
        if self.delay:
            await asyncio.sleep(self.delay)
        return self.result


class TestMagickitMcpFetcher:
    def test_returns_the_payload(self) -> None:
        body = _payload(RULES_V1, "b" * 40)
        caller = _Caller(_Result(body))
        assert magickit_mcp_fetcher(lambda: caller)() == body
        assert caller.calls == [(MAGICKIT_TOOL, {})]

    def test_is_error_raises(self) -> None:
        with pytest.raises(MagickitMcpError):
            magickit_mcp_fetcher(lambda: _Caller(_Result({}, is_error=True)))()

    def test_timeout_raises(self) -> None:
        with pytest.raises(TimeoutError):
            magickit_mcp_fetcher(lambda: _Caller(_Result({}), delay=5.0), timeout_s=0.05)()

    def test_error_reply_falls_back_to_clone(self, docs: Docs) -> None:
        """Magickit's ``{error_type, error}`` reply is not a version → the clone is read."""
        reply: Mapping[str, Any] = {"error_type": "TierCRulesUnavailable", "error": "x"}
        fetch = magickit_mcp_fetcher(lambda: _Caller(_Result(reply)))
        loaded = _source(docs, magickit=fetch).load()
        assert loaded.via == "clone"


class TestBuildConductor:
    def _settings(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
        from test_loop_runner import _conductor_settings

        from spirrow_mindwire.config import DeciderConfig, DeciderTierCConfig, PathsConfig

        monkeypatch.delenv("MINDWIRE_DECIDER_BACKEND", raising=False)
        monkeypatch.setenv("MINDWIRE_LEXORA_URL", "http://lexora.test")
        monkeypatch.delenv("MINDWIRE_MAGICKIT_MCP_URL", raising=False)
        return _conductor_settings().model_copy(
            update={
                "paths": PathsConfig(data_dir=tmp_path),
                "decider": DeciderConfig(
                    backend="lexora",
                    tierc=DeciderTierCConfig(mode="annotate", questions="tierc-v2"),
                ),
            }
        )

    def test_missing_clone_refuses_startup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from test_tierc_gate_enforce import _build as build_conductor

        with pytest.raises(SystemExit, match="spirrow-docs clone"):
            build_conductor(self._settings(tmp_path, monkeypatch))

    def test_reads_the_clone_not_the_local_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The judging rules are the clone's, whatever ``<data_dir>/config/tierc_rules.toml``
        says (T6, judging side)."""
        from test_tierc_gate_enforce import _build as build_conductor

        docs = Docs(tmp_path / "docs")
        docs.publish(RULES_V1)
        docs.clone = tmp_path / "spirrow-docs-ro"
        docs.make_clone()
        local = tmp_path / "config" / "tierc_rules.toml"
        local.parent.mkdir(parents=True)
        local.write_bytes(RULES_V2)
        cond = build_conductor(self._settings(tmp_path, monkeypatch)).conductor
        decider = cond._decider
        assert decider is not None and decider.rules is not None
        assert decider.rules.sha256 == parse_tierc_rules(RULES_V1, source="x").sha256


class TestAnnotationCarriesTheVersion:
    def test_round_trip(self, docs: Docs, tmp_path: Path) -> None:
        """Obj-1-2: the version Jev judged with is written to the annotation and read back."""
        from datetime import UTC, datetime

        from spirrow_mindwire.decider.annotation import (
            annotation_from_result,
            append_annotation,
            read_annotations,
        )

        adapter = _build(_source(docs))
        dr = asyncio.run(adapter.evaluate(_state()))
        ann = annotation_from_result(
            dr, project="p", thread_id="T", msg_id="m-1", now=datetime.now(UTC)
        )
        assert ann is not None and dr is not None
        path = tmp_path / "ann.jsonl"
        append_annotation(path, ann)
        got, skipped = read_annotations(path)
        back = got[("p", "T", "m-1")]
        assert skipped == 0 and back == ann
        assert (back.rules_commit, back.rules_sha256, back.rules_via) == (
            dr.rules_commit,
            dr.rules_sha256,
            "clone",
        )

    def test_wrong_type_line_is_skipped(self, tmp_path: Path) -> None:
        import json

        from spirrow_mindwire.decider.annotation import read_annotations

        line = {
            "project": "p",
            "thread_id": "T",
            "msg_id": "m",
            "ask_score": 0.5,
            "questions_version": "tierc-v5",
            "rules_commit": 123,
        }
        path = tmp_path / "ann.jsonl"
        path.write_text(json.dumps(line) + "\n", encoding="utf-8")
        assert read_annotations(path) == ({}, 1)
