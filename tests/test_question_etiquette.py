"""問いの作法の正本を 3 役のプロンプトに入れる (T-question-etiquette-obligations-and-jev PR-1).

Design: Bohr msg-12842 D-1 / D-2, msg-12873 D-2 (A6 / A8), msg-12875 (A12); endorsed Einstein
msg-12910. Real git: a bare remote and a ``--no-checkout`` clone in tmp, as the six-articles
tests do (``tests/test_tierc_rules_source.py``), and the clone's ``origin/main`` is advanced by
the source's own ``git fetch`` (``fetch_min_interval_s=0``).
"""

from __future__ import annotations

import hashlib
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from test_naysayer_sdk_adapter import (
    _BASE_URL,
    _assistant,
    _event,
    _factory,
    _FakeClient,
    _preflight_ok,
    _result,
    _thread_ref,
    _turn_rows_ok,
)
from test_naysayer_sdk_adapter import _ctx as _naysayer_ctx

from spirrow_mindwire.adapters import claude_code_sdk as proposer_module
from spirrow_mindwire.adapters import implementer as implementer_module
from spirrow_mindwire.adapters import naysayer_sdk as naysayer_module
from spirrow_mindwire.adapters.claude_code_sdk import ClaudeCodeSdkAdapter
from spirrow_mindwire.adapters.implementer import ImplementerSdkAdapter
from spirrow_mindwire.adapters.naysayer_sdk import NaysayerSdkAdapter
from spirrow_mindwire.config import MindwireSettings
from spirrow_mindwire.decider.rules_source import DEFAULT_DOCS_PATH
from spirrow_mindwire.loop_runner import (
    build_canonical_blocks,
    build_human_work_request,
    build_question_etiquette,
)
from spirrow_mindwire.naysayer.n3_routing import route_tier
from spirrow_mindwire.naysayer.pr_review import _build_messages, _build_pass2_messages
from spirrow_mindwire.obligations import Obligation, ObligationsError, load_manifest
from spirrow_mindwire.ports import SpawnContext
from spirrow_mindwire.question_etiquette import (
    ETIQUETTE_DOCS_PATH,
    HUMAN_WORK_REQUEST_DOC_ID,
    HUMAN_WORK_REQUEST_DOCS_PATH,
    HUMAN_WORK_REQUEST_HEADING,
    CanonicalBlocks,
    CanonicalDocSource,
    DocUnavailable,
    LoadedDoc,
    QuestionEtiquette,
    join_prompt,
    render_etiquette_block,
)
from spirrow_mindwire.value_objects import Event, ReplyDraft, Role, ThreadRef

DOC_A = "# 問いの作法 v1.1\n\n## §2 手段\n本文 A。\n"
DOC_B = "# 問いの作法 v1.1\n\n## §2 手段\n本文 B 改訂。\n"
_OBLIGATIONS = load_manifest()


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, check=True, text=True
    )
    return proc.stdout.strip()


class Docs:
    """work repo → bare remote → ``--no-checkout`` clone (the loop's read-only clone)."""

    def __init__(self, tmp: Path) -> None:
        self.remote = tmp / "remote.git"
        self.work = tmp / "work"
        self.clone = tmp / "spirrow-docs-ro"
        subprocess.run(
            ["git", "init", "--bare", "-b", "main", str(self.remote)],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "init", "-b", "main", str(self.work)], check=True, capture_output=True
        )
        for k, v in (("user.name", "t"), ("user.email", "t@example.invalid")):
            _git(self.work, "config", k, v)
        _git(self.work, "config", "core.autocrlf", "false")
        _git(self.work, "remote", "add", "origin", str(self.remote))

    def publish(self, text: str, path: str = ETIQUETTE_DOCS_PATH) -> str:
        target = self.work / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))
        _git(self.work, "add", "-A")
        _git(self.work, "commit", "-q", "-m", "doc")
        _git(self.work, "push", "-q", "origin", "main")
        return _git(self.work, "rev-parse", "HEAD")

    def make_clone(self) -> None:
        subprocess.run(
            ["git", "clone", "-q", "--no-checkout", str(self.remote), str(self.clone)],
            check=True,
            capture_output=True,
        )


@pytest.fixture
def docs(tmp_path: Path) -> Docs:
    d = Docs(tmp_path)
    d.publish(DOC_A)
    d.make_clone()
    return d


def _source(docs: Docs, **kwargs: Any) -> CanonicalDocSource:
    kwargs.setdefault("fetch_min_interval_s", 0.0)
    return CanonicalDocSource(clone=docs.clone, docs_path=ETIQUETTE_DOCS_PATH, **kwargs)


# --------------------------------------------------------------------------- source


def test_clone_read_returns_whole_text_commit_and_blob_sha(docs: Docs) -> None:
    commit = _git(docs.work, "rev-parse", "HEAD")
    got = _source(docs).load_text()
    assert isinstance(got, LoadedDoc)
    assert (got.commit, got.via, got.text) == (commit, "clone", DOC_A)
    assert got.sha256 == hashlib.sha256(DOC_A.encode("utf-8")).hexdigest()


def test_revised_canonical_is_read_on_next_load_without_restart(docs: Docs) -> None:
    """The source's own fetch advances ``origin/main``: nobody re-copies anything."""
    source = _source(docs)
    first = source.load_text()
    commit_b = docs.publish(DOC_B)
    second = source.load_text()
    assert isinstance(first, LoadedDoc) and isinstance(second, LoadedDoc)
    assert first.text == DOC_A
    assert (second.commit, second.text) == (commit_b, DOC_B)


def test_over_limit_is_unavailable_not_truncated(docs: Docs) -> None:
    docs.publish("x" * 12_001)
    got = _source(docs).load_text()
    assert isinstance(got, DocUnavailable)
    assert "12001 chars" in got.reason
    exact = docs.publish("y" * 12_000)
    ok = _source(docs).load_text()
    assert isinstance(ok, LoadedDoc) and ok.commit == exact


def test_missing_file_is_unavailable(tmp_path: Path) -> None:
    d = Docs(tmp_path)
    d.publish("rules", path=DEFAULT_DOCS_PATH)  # only the six articles, not #56's file
    d.make_clone()
    got = _source(d).load_text()
    assert isinstance(got, DocUnavailable)


def test_missing_clone_is_unavailable(tmp_path: Path) -> None:
    got = CanonicalDocSource(clone=tmp_path / "nope", docs_path=ETIQUETTE_DOCS_PATH).load_text()
    assert isinstance(got, DocUnavailable)
    assert "does not exist" in got.reason


@pytest.mark.parametrize("blank", ["", "   \n\t\n"], ids=["empty", "whitespace"])
def test_blank_document_is_unavailable(docs: Docs, blank: str) -> None:
    """PR #723 round 1 Obj 2: a blanked canonical text is UNAVAILABLE, not a rule-less block."""
    docs.publish(blank)
    got = _source(docs).load_text()
    assert isinstance(got, DocUnavailable)
    assert "is empty" in got.reason
    assert render_etiquette_block(got).startswith("QUESTION ETIQUETTE — UNAVAILABLE (")


def test_revision_waits_for_the_fetch_interval(docs: Docs) -> None:
    """PR #723 round 1 Obj 3: with a positive interval a revision published right after a fetch
    is not read until the interval has passed; then it is read with no restart."""
    clock = [1000.0]
    source = _source(docs, fetch_min_interval_s=60.0, monotonic=lambda: clock[0])
    first = source.load_text()
    commit_b = docs.publish(DOC_B)
    clock[0] += 59.0
    within = source.load_text()
    clock[0] += 2.0
    after = source.load_text()
    assert isinstance(first, LoadedDoc) and isinstance(within, LoadedDoc)
    assert isinstance(after, LoadedDoc)
    assert first.text == within.text == DOC_A
    assert within.commit == first.commit
    assert (after.commit, after.text) == (commit_b, DOC_B)


def test_fetch_failure_reads_stale_with_note(docs: Docs) -> None:
    _git(docs.clone, "remote", "set-url", "origin", str(docs.clone.parent / "gone.git"))
    got = _source(docs).load_text()
    assert isinstance(got, LoadedDoc)
    assert got.via == "clone-stale" and got.text == DOC_A
    assert got.note is not None and "fetch failed" in got.note


# --------------------------------------------------------------------------- block


def test_render_block_loaded() -> None:
    block = render_etiquette_block(
        LoadedDoc(commit="0123456789ab" + "c" * 28, sha256="d" * 64, via="clone", text=DOC_A)
    )
    first, rest = block.split("\n", 1)
    assert first == (
        "QUESTION ETIQUETTE (canonical: platform:question-etiquette @ 0123456789ab, via=clone)"
    )
    assert rest == DOC_A.rstrip()


def test_render_block_unavailable_is_one_line() -> None:
    block = render_etiquette_block(DocUnavailable("clone /x: git show exit 128:\n fatal"))
    assert "\n" not in block
    assert block.startswith("QUESTION ETIQUETTE — UNAVAILABLE (")


def test_provider_never_raises() -> None:
    class Boom(CanonicalDocSource):
        def load_text(self, docs_path: str | None = None) -> LoadedDoc | DocUnavailable:
            raise RuntimeError("unexpected")

    block = QuestionEtiquette(Boom(clone=Path("."))).render()
    assert block == "QUESTION ETIQUETTE — UNAVAILABLE (RuntimeError: unexpected)"


def test_composition_root_reads_from_the_six_articles_clone(tmp_path: Path) -> None:
    settings = MindwireSettings(paths={"data_dir": tmp_path})  # type: ignore[arg-type]
    provider = build_question_etiquette(settings)
    assert provider.source.clone == tmp_path / "spirrow-docs-ro"
    assert provider.source.docs_path == ETIQUETTE_DOCS_PATH
    assert provider.source.magickit is None
    assert (
        provider.source.fetch_min_interval_s == settings.decider.tierc.source.fetch_min_interval_s
    )
    assert provider.render().startswith("QUESTION ETIQUETTE — UNAVAILABLE (")


# --------------------------------------------------------------------------- manifest


class TestManifestRoleList:
    """``role`` takes one name (unchanged) or a list of distinct known names (Einstein A6)."""

    @staticmethod
    def _write(tmp: Path, role_yaml: str) -> Path:
        path = tmp / "obligations.yaml"
        path.write_text(
            f"version: 1\nobligations:\n  - id: OBL-X\n    role: {role_yaml}\n    body: hello\n",
            encoding="utf-8",
        )
        return path

    def test_string_form_unchanged(self, tmp_path: Path) -> None:
        (entry,) = load_manifest(self._write(tmp_path, "implementer")).obligations
        assert entry.role is Role.IMPLEMENTER
        assert entry.roles == (Role.IMPLEMENTER,)

    def test_list_form_reaches_every_listed_role(self, tmp_path: Path) -> None:
        manifest = load_manifest(self._write(tmp_path, "[proposer, naysayer]"))
        assert [o.id for o in manifest.for_role(Role.PROPOSER)] == ["OBL-X"]
        assert [o.id for o in manifest.for_role(Role.NAYSAYER)] == ["OBL-X"]
        assert manifest.for_role(Role.IMPLEMENTER) == ()

    @pytest.mark.parametrize(
        ("role_yaml", "match"),
        [
            ("[implementer, implementer]", "more than once"),
            ("[implementer, reviewer]", "must be one of"),
            ("[]", "list is empty"),
            ("[implementer, 3]", "must be one of"),
            ("reviewer", "must be one of"),
        ],
    )
    def test_bad_role_lists_are_refused(self, tmp_path: Path, role_yaml: str, match: str) -> None:
        with pytest.raises(ObligationsError, match=match):
            load_manifest(self._write(tmp_path, role_yaml))

    def test_body_sha256_checked_once_per_entry(self, tmp_path: Path) -> None:
        body = "hello"
        good = hashlib.sha256(body.encode()).hexdigest()
        path = tmp_path / "o.yaml"
        path.write_text(
            "version: 1\nobligations:\n  - id: OBL-X\n    role: [proposer, implementer]\n"
            f"    body_sha256: {good}\n    body: {body}\n",
            encoding="utf-8",
        )
        (entry,) = load_manifest(path).obligations
        assert entry.body_sha256 == good
        path.write_text(path.read_text(encoding="utf-8").replace(good, "f" * 64), encoding="utf-8")
        with pytest.raises(ObligationsError, match="does not match body_sha256"):
            load_manifest(path)


def test_question_etiquette_obligation_filed_under_three_roles() -> None:
    (entry,) = [o for o in _OBLIGATIONS.obligations if o.id == "OBL-QUESTION-ETIQUETTE"]
    assert entry.roles == (Role.PROPOSER, Role.IMPLEMENTER, Role.NAYSAYER)
    assert entry.origin is None and entry.body_sha256 is not None
    # The rules are not copied into mindwire: the body points at the injected block.
    assert "QUESTION ETIQUETTE block" in entry.body
    assert "HUMAN-TASK:" in entry.body


@pytest.mark.parametrize("role", [Role.PROPOSER, Role.IMPLEMENTER, Role.NAYSAYER])
def test_question_etiquette_obligation_names_only_obligations_its_role_receives(role: Role) -> None:
    """PR #723 round 1 Obj 1: the unavailable fallback must not point at an obligation the
    role's prompt does not carry (OBL-DECLARE-UNREADABLE reaches the implementer only)."""
    (entry,) = [o for o in _OBLIGATIONS.obligations if o.id == "OBL-QUESTION-ETIQUETTE"]
    named = set(re.findall(r"\bOBL-[A-Z0-9-]+", entry.body)) - {entry.id}
    delivered = {o.id for o in _OBLIGATIONS.for_role(role)}
    assert named <= delivered, sorted(named - delivered)
    assert "could not read `platform:question-etiquette`" in entry.body


def test_obligation_role_must_lead_roles() -> None:
    with pytest.raises(ValueError, match="not the first of roles"):
        Obligation(id="OBL-X", role=Role.PROPOSER, body="b", origin=None, roles=(Role.NAYSAYER,))
    ok = Obligation(id="OBL-X", role=Role.NAYSAYER, body="b", origin=None)
    assert ok.roles == (Role.NAYSAYER,)


# --------------------------------------------------------------------------- three roles


class _CapturedError(Exception):
    """Stops a spawn right after its system prompt was rendered."""


def _capturing(monkeypatch: pytest.MonkeyPatch, module: Any) -> list[str]:
    """Record every system prompt text the module renders, then stop the spawn there."""
    seen: list[str] = []
    real = module.system_prompt_file

    def capture(text: str, **kwargs: Any) -> Any:
        seen.append(text)
        return real(text, **kwargs)

    def stop(_options: Any) -> int:
        raise _CapturedError

    monkeypatch.setattr(module, "system_prompt_file", capture)
    monkeypatch.setattr(module, "check_command_line", stop)
    return seen


def _spawn_ctx(role: Role) -> SpawnContext:
    async def on_reply(_draft: ReplyDraft) -> None:
        return None

    async def on_event_log(_event: Event) -> None:
        return None

    return SpawnContext(
        on_reply=on_reply, on_event_log=on_event_log, own_role=role, own_instance_id="x-1"
    )


_REF = ThreadRef(project_id="p", thread_id="T", chatroom_uri="mc://t/1")


async def _spawn_until_captured(adapter: Any, role: Role) -> None:
    """Spawn, and require that it stopped at the capture point: the adapter wraps the sentinel
    in its own spawn error, so the sentinel must be the raised error or its direct cause."""
    with pytest.raises(Exception) as info:
        await adapter.spawn(_REF, role, _spawn_ctx(role))
    stopped = info.value if isinstance(info.value, _CapturedError) else info.value.__cause__
    assert isinstance(stopped, _CapturedError), repr(info.value)


def _obligation_region(prompt: str, role: Role) -> str:
    region = _OBLIGATIONS.render_role_obligations(role)
    assert region and region in prompt
    assert "[OBL-QUESTION-ETIQUETTE]" in region
    return region


@pytest.mark.anyio
async def test_proposer_prompt_carries_obligation_and_revised_block(
    docs: Docs, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _capturing(monkeypatch, proposer_module)
    adapter = ClaudeCodeSdkAdapter(
        cwd=tmp_path, obligations=_OBLIGATIONS, etiquette=QuestionEtiquette(_source(docs))
    )
    await _spawn_until_captured(adapter, Role.PROPOSER)
    docs.publish(DOC_B)
    await _spawn_until_captured(adapter, Role.PROPOSER)
    first, second = seen
    _obligation_region(first, Role.PROPOSER)
    assert "QUESTION ETIQUETTE (canonical: platform:question-etiquette @" in first
    assert "本文 A。" in first and "本文 B" not in first
    assert "本文 B 改訂。" in second and "本文 A。" not in second


def test_proposer_without_obligations_keeps_its_prompt(tmp_path: Path) -> None:
    assert ClaudeCodeSdkAdapter(cwd=tmp_path)._system_prompt == (
        proposer_module._DEFAULT_SYSTEM_PROMPT
    )


@pytest.mark.anyio
async def test_implementer_prompt_carries_obligation_and_revised_block(
    docs: Docs, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _capturing(monkeypatch, implementer_module)
    adapter = ImplementerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url="http://lx",
        etiquette=QuestionEtiquette(_source(docs)),
    )
    await _spawn_until_captured(adapter, Role.IMPLEMENTER)
    docs.publish(DOC_B)
    await _spawn_until_captured(adapter, Role.IMPLEMENTER)
    first, second = seen
    _obligation_region(first, Role.IMPLEMENTER)
    assert first == join_prompt(adapter._system_prompt, first[len(adapter._system_prompt) + 2 :])
    assert "本文 A。" in first and "本文 B 改訂。" in second


@pytest.mark.anyio
async def test_unavailable_block_is_one_line_in_the_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _capturing(monkeypatch, implementer_module)
    source = CanonicalDocSource(clone=tmp_path / "absent", docs_path=ETIQUETTE_DOCS_PATH)
    adapter = ImplementerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url="http://lx",
        etiquette=QuestionEtiquette(source),
    )
    await _spawn_until_captured(adapter, Role.IMPLEMENTER)
    (prompt,) = seen
    tail = prompt[len(adapter._system_prompt) :]
    assert tail.startswith("\n\nQUESTION ETIQUETTE — UNAVAILABLE (")
    assert "\n" not in tail.strip("\n")


def _fresh_clients(options: list[Any]) -> Callable[[Any], _FakeClient]:
    """A new fake client per turn (the adapter builds one per delivered turn)."""

    def make(o: Any) -> _FakeClient:
        options.append(o)
        return _FakeClient([_assistant("critique"), _result()])

    return make


@pytest.mark.anyio
async def test_naysayer_turn_prompt_carries_obligation_and_revised_block(
    docs: Docs, tmp_path: Path
) -> None:
    """Design-time naysayer: the block is read for every delivered turn, not once per adapter."""
    options: list[Any] = []
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=_fresh_clients(options),
        preflight=_preflight_ok(),
        turn_rows=_turn_rows_ok(),
        etiquette=QuestionEtiquette(_source(docs)),
    )
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _naysayer_ctx([]))
    await adapter.deliver_event(handle, _event(msg_id="m1"))
    docs.publish(DOC_B)
    await adapter.deliver_event(handle, _event(msg_id="m2"))
    first, second = (
        Path(o.system_prompt["path"]).read_text(encoding="utf-8") for o in options[-2:]
    )
    _obligation_region(first, Role.NAYSAYER)
    assert first.startswith(adapter._system_prompt)
    assert "本文 A。" in first and "本文 B 改訂。" in second


@pytest.mark.anyio
async def test_naysayer_without_etiquette_is_unchanged(tmp_path: Path) -> None:
    options: list[Any] = []
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=_factory(_FakeClient([_assistant("c"), _result()]), options),
        preflight=_preflight_ok(),
        turn_rows=_turn_rows_ok(),
    )
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _naysayer_ctx([]))
    await adapter.deliver_event(handle, _event())
    body = Path(options[-1].system_prompt["path"]).read_text(encoding="utf-8")
    assert body == adapter._system_prompt


@pytest.mark.anyio
async def test_naysayer_routes_on_the_complete_turn_prompt(
    docs: Docs, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #723 round 1 Obj 4: the routing size is the system prompt the turn is actually sent
    with (adapter prompt + block) plus the event prompt, not the adapter prompt alone."""
    requests: list[Any] = []
    real_route = route_tier

    def capture(request: Any) -> Any:
        requests.append(request)
        return real_route(request)

    monkeypatch.setattr(naysayer_module, "route_tier", capture)
    options: list[Any] = []
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=_fresh_clients(options),
        preflight=_preflight_ok(),
        turn_rows=_turn_rows_ok(),
        etiquette=QuestionEtiquette(_source(docs)),
    )
    assert adapter._routed
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _naysayer_ctx([]))
    event = _event(msg_id="m1")
    await adapter.deliver_event(handle, event)
    sent = Path(options[-1].system_prompt["path"]).read_text(encoding="utf-8")
    request = requests[-1]  # the delivered turn's decision (spawn may route once too)
    turn_prompt = naysayer_module._build_prompt(event, Role.NAYSAYER)
    assert "本文 A。" in sent
    assert request.prompt_chars == len(sent) + len(turn_prompt)
    assert request.prompt_chars > len(adapter._system_prompt) + len(turn_prompt)


@pytest.mark.anyio
async def test_proposer_unavailable_prompt_is_self_contained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #723 round 1 Obj 1: with the clone missing, the proposer's prompt carries the
    UNAVAILABLE line and an obligation whose fallback it can follow from its own prompt."""
    seen = _capturing(monkeypatch, proposer_module)
    source = CanonicalDocSource(clone=tmp_path / "absent", docs_path=ETIQUETTE_DOCS_PATH)
    adapter = ClaudeCodeSdkAdapter(
        cwd=tmp_path, obligations=_OBLIGATIONS, etiquette=QuestionEtiquette(source)
    )
    await _spawn_until_captured(adapter, Role.PROPOSER)
    (prompt,) = seen
    region = _obligation_region(prompt, Role.PROPOSER)
    assert "\n\nQUESTION ETIQUETTE — UNAVAILABLE (" in prompt
    assert "could not read `platform:question-etiquette`" in region
    for named in set(re.findall(r"\bOBL-[A-Z0-9-]+", region)):
        assert f"[{named}]" in prompt, named


# --------------------------------------------------------------------------- HUMAN WORK REQUEST
# T-distribute-human-work-request-to-roles: Bohr msg-15525 DECIDED 1-4, Einstein A1 / A2 / A3.

HWR_A = "# 人に作業を頼む\n\n本文 H。\n"


def _hwr(source: CanonicalDocSource) -> QuestionEtiquette:
    """The production builder on a test source (PR #794 round 1 advisory 2)."""
    return build_human_work_request(QuestionEtiquette(source))


@pytest.fixture
def both_docs(tmp_path: Path) -> Docs:
    d = Docs(tmp_path)
    d.publish(DOC_A)
    d.publish(HWR_A, HUMAN_WORK_REQUEST_DOCS_PATH)
    d.make_clone()
    return d


def test_render_block_for_another_document() -> None:
    commit = "0123456789ab" + "c" * 28
    loaded = LoadedDoc(commit=commit, sha256="d" * 64, via="clone", text=HWR_A)
    block = render_etiquette_block(
        loaded, heading=HUMAN_WORK_REQUEST_HEADING, doc_id=HUMAN_WORK_REQUEST_DOC_ID
    )
    first, rest = block.split("\n", 1)
    assert first == (
        "HUMAN WORK REQUEST (canonical: platform:human-work-request @ 0123456789ab, via=clone)"
    )
    assert rest == HWR_A.rstrip()
    gone = render_etiquette_block(
        DocUnavailable("x\ny"), heading=HUMAN_WORK_REQUEST_HEADING, doc_id=HUMAN_WORK_REQUEST_DOC_ID
    )
    assert gone == "HUMAN WORK REQUEST — UNAVAILABLE (x y)"


def test_canonical_blocks_keep_order(both_docs: Docs) -> None:
    source = _source(both_docs)
    text = CanonicalBlocks([QuestionEtiquette(source), _hwr(source)]).render()
    qe, hwr = text.split("\n\nHUMAN WORK REQUEST (canonical: platform:human-work-request @ ")
    assert qe.startswith("QUESTION ETIQUETTE (canonical: platform:question-etiquette @ ")
    assert qe.endswith(DOC_A.rstrip()) and hwr.endswith(HWR_A.rstrip())


def test_canonical_blocks_isolate_a_raising_provider(both_docs: Docs) -> None:
    class Raising(QuestionEtiquette):
        def render(self) -> str:
            raise RuntimeError("boom")

    source = _source(both_docs)
    raising = Raising(
        source,
        heading=HUMAN_WORK_REQUEST_HEADING,
        doc_id=HUMAN_WORK_REQUEST_DOC_ID,
        docs_path=HUMAN_WORK_REQUEST_DOCS_PATH,
    )
    text = CanonicalBlocks([QuestionEtiquette(source), raising]).render()
    assert text.endswith("\n\nHUMAN WORK REQUEST — UNAVAILABLE (RuntimeError: boom)")
    assert text.startswith("QUESTION ETIQUETTE (canonical: platform:question-etiquette @ ")
    assert DOC_A.rstrip() in text


def test_missing_second_document_leaves_the_first_block(docs: Docs) -> None:
    """The canonical text not yet on main: QUESTION ETIQUETTE loads, HUMAN WORK REQUEST is one
    UNAVAILABLE line naming the git failure (msg-15464 item 1)."""
    source = _source(docs)
    text = CanonicalBlocks([QuestionEtiquette(source), _hwr(source)]).render()
    first, second = text.split("\n\nHUMAN WORK REQUEST — UNAVAILABLE (")
    assert first.startswith("QUESTION ETIQUETTE (canonical:") and first.endswith(DOC_A.rstrip())
    assert "\n" not in second and HUMAN_WORK_REQUEST_DOCS_PATH in second


def test_two_documents_share_one_fetch(both_docs: Docs, monkeypatch: pytest.MonkeyPatch) -> None:
    """Einstein A2: two documents on one source fetch the clone once per interval, not twice."""
    clock = [1000.0]
    source = _source(both_docs, fetch_min_interval_s=60.0, monotonic=lambda: clock[0])
    fetches: list[tuple[str, ...]] = []
    real_git = source._git

    def counting(*args: str) -> bytes:
        if args and args[0] == "fetch":
            fetches.append(args)
        return real_git(*args)

    monkeypatch.setattr(source, "_git", counting)
    blocks = CanonicalBlocks([QuestionEtiquette(source), _hwr(source)])
    blocks.render()
    clock[0] += 1.0
    blocks.render()
    assert len(fetches) == 1
    clock[0] += 60.0
    blocks.render()
    assert len(fetches) == 2


def test_composition_root_builds_both_blocks_on_one_source(tmp_path: Path) -> None:
    settings = MindwireSettings(paths={"data_dir": tmp_path})  # type: ignore[arg-type]
    blocks = build_canonical_blocks(settings)
    qe, hwr = blocks.providers
    assert qe.heading == "QUESTION ETIQUETTE" and qe.docs_path == ETIQUETTE_DOCS_PATH
    assert hwr.source is qe.source
    assert (hwr.heading, hwr.doc_id, hwr.docs_path) == (
        "HUMAN WORK REQUEST",
        "platform:human-work-request",
        "docs/platform/human-work-request.md",
    )
    assert hwr.source.clone == tmp_path / "spirrow-docs-ro"
    lines = blocks.render().split("\n\n")
    assert lines[0].startswith("QUESTION ETIQUETTE — UNAVAILABLE (")
    assert lines[1].startswith("HUMAN WORK REQUEST — UNAVAILABLE (")
    single = build_human_work_request(build_question_etiquette(settings))
    assert single.render().startswith("HUMAN WORK REQUEST — UNAVAILABLE (")


def test_human_work_request_obligation_filed_under_three_roles() -> None:
    (entry,) = [o for o in _OBLIGATIONS.obligations if o.id == "OBL-HUMAN-WORK-REQUEST"]
    assert entry.roles == (Role.PROPOSER, Role.IMPLEMENTER, Role.NAYSAYER)
    assert entry.origin is None and entry.body_sha256 is not None
    assert "HUMAN WORK REQUEST block" in entry.body
    # Scope is the body, not the final control line (msg-15464 item 2).
    assert "whatever its addressee or final control line" in entry.body
    assert "`HUMAN-TASK:` is one case, not the definition" in entry.body
    assert "could not read `platform:human-work-request`" in entry.body
    named = set(re.findall(r"\bOBL-[A-Z0-9-]+", entry.body)) - {entry.id}
    assert named == set()


@pytest.mark.anyio
async def test_implementer_prompt_carries_both_blocks_and_obligations(
    both_docs: Docs, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _capturing(monkeypatch, implementer_module)
    source = _source(both_docs)
    adapter = ImplementerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url="http://lx",
        etiquette=CanonicalBlocks([QuestionEtiquette(source), _hwr(source)]),
    )
    await _spawn_until_captured(adapter, Role.IMPLEMENTER)
    (prompt,) = seen
    region = _obligation_region(prompt, Role.IMPLEMENTER)
    assert "[OBL-HUMAN-WORK-REQUEST]" in region
    qe_at = prompt.index("\n\nQUESTION ETIQUETTE (canonical: platform:question-etiquette @ ")
    hwr_at = prompt.index("\n\nHUMAN WORK REQUEST (canonical: platform:human-work-request @ ")
    assert qe_at < hwr_at and "本文 H。" in prompt[hwr_at:]


@pytest.mark.anyio
async def test_proposer_prompt_carries_both_blocks_and_obligations(
    both_docs: Docs, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _capturing(monkeypatch, proposer_module)
    source = _source(both_docs)
    adapter = ClaudeCodeSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        etiquette=CanonicalBlocks([QuestionEtiquette(source), _hwr(source)]),
    )
    await _spawn_until_captured(adapter, Role.PROPOSER)
    (prompt,) = seen
    assert "[OBL-HUMAN-WORK-REQUEST]" in _obligation_region(prompt, Role.PROPOSER)
    assert "HUMAN WORK REQUEST (canonical: platform:human-work-request @ " in prompt
    assert "QUESTION ETIQUETTE (canonical: platform:question-etiquette @ " in prompt


@pytest.mark.anyio
async def test_naysayer_turn_prompt_carries_both_blocks_and_obligations(
    both_docs: Docs, tmp_path: Path
) -> None:
    options: list[Any] = []
    source = _source(both_docs)
    adapter = NaysayerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url=_BASE_URL,
        client_factory=_fresh_clients(options),
        preflight=_preflight_ok(),
        turn_rows=_turn_rows_ok(),
        etiquette=CanonicalBlocks([QuestionEtiquette(source), _hwr(source)]),
    )
    handle = await adapter.spawn(_thread_ref(), Role.NAYSAYER, _naysayer_ctx([]))
    await adapter.deliver_event(handle, _event(msg_id="m1"))
    prompt = Path(options[-1].system_prompt["path"]).read_text(encoding="utf-8")
    assert "[OBL-HUMAN-WORK-REQUEST]" in _obligation_region(prompt, Role.NAYSAYER)
    assert "HUMAN WORK REQUEST (canonical: platform:human-work-request @ " in prompt


def test_pr_gate_messages_carry_neither_obligation_nor_block() -> None:
    """The PR gate asks no person for work (Bohr msg-15525 DECIDED 3): the messages the gate
    actually sends (pass 1 and pass 2) carry neither etiquette obligation nor either block, even
    though the design-time naysayer receives them (PR #794 round 1 advisory 1)."""
    rendered = "\n".join(
        m.content
        for m in (
            *_build_messages("dummy-diff", "owner/repo#0"),
            *_build_pass2_messages("dummy-diff", "owner/repo#0"),
        )
    )
    for oid in ("OBL-QUESTION-ETIQUETTE", "OBL-HUMAN-WORK-REQUEST"):
        (entry,) = [o for o in _OBLIGATIONS.obligations if o.id == oid]
        assert entry.body not in rendered and f"[{oid}]" not in rendered
    # Both headings in both forms: loaded and UNAVAILABLE (PR #794 round 2 advisory).
    for heading in ("HUMAN WORK REQUEST", "QUESTION ETIQUETTE"):
        assert f"{heading} (canonical:" not in rendered
        assert f"{heading} — UNAVAILABLE (" not in rendered
