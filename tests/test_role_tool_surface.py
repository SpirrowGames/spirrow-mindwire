"""T46: every loop role's whole callable surface, pinned — no agent-to-agent side channel.

Thread ``T-agmsg-transport-lessons-readiness-session-claim-board`` (Fermi msg-3099 §3, redesigned
by Bohr msg-4884 §3 / msg-4886 §1, approved by Einstein msg-4887; build instructions msg-4957).

The invariant: agents talk to each other through the chatroom and nowhere else. A side channel
(Claude Code's native ``SendMessage`` / ``ListAgents`` family, a ``Task`` sub-agent, or an MCP tool
that reaches another session) would leave no trace in the thread the humans and the naysayer read.

Why this is a test and not a runtime name denylist (msg-4886 §1, endorsed msg-4887): a denylist can
only name tools someone already thought of, and an attached MCP server can expose a side channel
under any name. What actually decides the surface is the composition root — which built-ins go into
``tools=`` and which servers go into ``mcp_servers`` — together with the two isolation options that
stop a session from inheriting anything else from the host. So those three things are pinned here,
per role, from the production builders:

(a) the ``tools=`` built-in set holds nothing from the out-of-band communication family;
(b) ``mcp_servers`` holds only in-process SDK servers (``type: "sdk"``) — today the implementer's
    ``mindwire-ledger`` server (exactly ``ledger_get_task`` and ``ledger_append_note``) and, for the
    proposer and the implementer, the ``mindwire-readonly`` server of ADR-2026-12-06-26 (exactly
    the read allowlist), and for the proposer alone the ``mindwire-deploy-facts`` server
    (T-guard-i-blocks-post-merge-readonly-checks B'-1: three fixed-field deploy-fact tools); the
    naysayer has none. Pinned below by equality, not by a list of excluded names;
(c) the session carries :func:`session_isolation_kwargs` (``setting_sources=[]`` and
    ``strict_mcp_config=True``), so no host connector, plugin or ``.mcp.json`` can widen (a)/(b).

**If you are here because (b) went red:** adding a stdio / http MCP server to a role is allowed, but
the PR that does it must say why the new server opens no agent-to-agent path outside the chatroom,
and it must also redesign T43's readiness rule. ``spawn.ready`` is emitted when ``connect()``
returns, which only means "the session is listening" while every tool is in-process; an
out-of-process server can still be booting at that point (Einstein msg-4885 §3, msg-4887).
"""

from __future__ import annotations

import asyncio
import typing
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from claude_agent_sdk import create_sdk_mcp_server
from claude_agent_sdk.types import McpSdkServerConfig
from mcp.types import ListToolsRequest

from spirrow_mindwire.adapters._session_isolation import session_isolation_kwargs
from spirrow_mindwire.adapters.claude_code_sdk import _PathScopeGuard
from spirrow_mindwire.claude_code.tools.mindwire_server import build_mindwire_mcp_server
from spirrow_mindwire.config import MindwireSettings, Stage3LoopConfig
from spirrow_mindwire.loop_runner import _build_dispatcher, build_naysayer, build_proposer
from spirrow_mindwire.obligations import load_manifest
from spirrow_mindwire.ports import SpawnContext
from spirrow_mindwire.source_marker import render_source_marker
from spirrow_mindwire.value_objects import ReplyDraft, Role, ThreadRef

#: Built-in tools that move a message, or a unit of work, to another agent without the chatroom.
#: ``Task`` / ``Agent`` start a sub-agent; ``SendMessage`` / ``ListAgents`` are the agent-team
#: messaging family agmsg's SKILL.md warns disappears from the shared history.
_OUT_OF_BAND_BUILTINS: frozenset[str] = frozenset({"Task", "Agent", "SendMessage", "ListAgents"})

_OBLIGATIONS = load_manifest()


async def _noop_reply(_draft: ReplyDraft) -> None:
    return None


async def _noop_log(_event: Any) -> None:
    return None


def _production_registry(tmp_path: Path) -> Any:
    """The adapters exactly as the composition root builds them, with a Magickit client handed in.

    Built through :func:`_build_dispatcher` (not the per-role builders directly) so the Magickit
    client the root hands each role is part of what is pinned — that hand-off is what attaches the
    ledger and read-only servers.
    """
    settings = MindwireSettings(loop=Stage3LoopConfig(repo_dir=tmp_path))
    _, registry, _ = _build_dispatcher(
        settings, mcp=_InertMcp(), proposer=None, implementer=None, naysayer=None
    )
    return registry


def _proposer_options(tmp_path: Path) -> Any:
    """The options the production proposer actually hands the SDK (it builds them in ``spawn``)."""
    adapter = _production_registry(tmp_path).get("stage3-proposer")
    captured: list[Any] = []

    class _Client:
        async def connect(self) -> None:
            return None

        async def query(self, prompt: str) -> None:
            return None

        async def receive_response(self) -> AsyncIterator[Any]:
            messages: list[Any] = []
            for message in messages:
                yield message

        async def interrupt(self) -> None:
            return None

        async def disconnect(self) -> None:
            return None

    def factory(options: Any) -> _Client:
        captured.append(options)
        return _Client()

    adapter._client_factory = factory
    ctx = SpawnContext(
        on_reply=_noop_reply,
        on_event_log=_noop_log,
        own_role=Role.PROPOSER,
        own_instance_id="proposer-1",
    )
    asyncio.run(
        adapter.spawn(
            ThreadRef(project_id="p", thread_id="t", chatroom_uri="chatroom://p/t"),
            Role.PROPOSER,
            ctx,
        )
    )
    assert len(captured) == 1
    return captured[0]


class _InertMcp:
    """The Magickit client handed to the composition root; never called by these tests."""

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:  # pragma: no cover
        raise AssertionError(f"tool-surface tests must not call magickit ({name})")


def _implementer_options(tmp_path: Path) -> Any:
    """The implementer's options as production builds them: composition root, then spawn's path."""
    adapter: Any = _production_registry(tmp_path).qualified_for(Role.IMPLEMENTER)[0]
    ctx = SpawnContext(
        on_reply=_noop_reply,
        on_event_log=_noop_log,
        own_role=Role.IMPLEMENTER,
        own_instance_id="implementer-1",
    )
    ref = ThreadRef(project_id="p", thread_id="t", chatroom_uri="chatroom://p/t")
    ledger = adapter._ledger_for(ref, ctx)
    return adapter._make_options(
        ledger_server=None if ledger is None else ledger[1],
        readonly_server=adapter._readonly_for(Role.IMPLEMENTER, ctx),
    )


def _naysayer_options(tmp_path: Path) -> Any:
    """The naysayer's options from the composition root — which was handed a Magickit client."""
    return _production_registry(tmp_path).qualified_for(Role.NAYSAYER)[0]._make_options()


def _role_options(role: str, tmp_path: Path) -> Any:
    if role == "proposer":
        return _proposer_options(tmp_path)
    if role == "implementer":
        return _implementer_options(tmp_path)
    if role == "naysayer":
        return _naysayer_options(tmp_path)
    raise AssertionError(role)


_ROLES = ("proposer", "implementer", "naysayer")


@pytest.mark.parametrize("role", _ROLES)
def test_a_builtin_tools_hold_no_out_of_band_channel(role: str, tmp_path: Path) -> None:
    declared = _role_options(role, tmp_path).tools
    # ``tools=None`` means "not declared", which the SDK may widen to its default built-in set —
    # so an undeclared surface cannot pass this check by looking empty (PR #376 review).
    assert declared is not None, (
        f"{role} does not declare tools= explicitly; the built-in surface is then the SDK "
        f"default and cannot be checked for out-of-band channels (T46 (a))"
    )
    tools = set(declared)
    leaked = tools & _OUT_OF_BAND_BUILTINS
    assert not leaked, (
        f"{role}'s built-in tools include {sorted(leaked)} — a path from one agent to another "
        f"that bypasses the chatroom (T46)"
    )


def _server_type(cfg: Any) -> Any:
    """The transport ``type`` a server config declares, whatever shape the config has.

    In the pinned SDK every server config is a ``TypedDict`` (a plain ``dict`` at runtime), so the
    mapping branch is the live one. The attribute branch is there so that a config object is judged
    by the type it declares rather than rejected for not being a ``dict`` (PR #376 review). A
    config with no ``type`` at all reads as ``None`` — the SDK treats that as stdio, so it is not
    in-process.
    """
    if isinstance(cfg, Mapping):
        return cfg.get("type")
    return getattr(cfg, "type", None)


def _non_sdk_servers(servers: Mapping[str, Any]) -> dict[str, Any]:
    """Name → declared type of every attached server that is not in-process (``type: "sdk"``)."""
    return {
        name: declared for name, cfg in servers.items() if (declared := _server_type(cfg)) != "sdk"
    }


@pytest.mark.parametrize("role", _ROLES)
def test_b_mcp_servers_are_in_process_sdk_only(role: str, tmp_path: Path) -> None:
    # stdio / http servers: see the module docstring — this also re-opens T43's ready rule.
    not_sdk = _non_sdk_servers(dict(_role_options(role, tmp_path).mcp_servers or {}))
    assert not not_sdk, (
        f"{role} attaches non-in-process MCP servers {not_sdk}. Say in the PR why they open no "
        f"agent-to-agent path outside the chatroom (T46), and redesign T43's spawn.ready rule, "
        f"which assumes connect() done == every tool available."
    )


def _listed_tool_names(server_cfg: Any) -> set[str]:
    """The tool names an in-process server answers ``tools/list`` with — what the session sees."""
    handler = server_cfg["instance"].request_handlers[ListToolsRequest]
    result = asyncio.run(handler(ListToolsRequest(method="tools/list")))
    return {t.name for t in result.root.tools}


#: The ``mindwire-readonly`` allowlist (ADR-2026-12-06-26), written out so that any change to it
#: is a visible diff here.
_READONLY_TOOLS: frozenset[str] = frozenset(
    {
        "chatroom_get_thread",
        "chatroom_list_threads",
        "chatroom_list_events",
        "get_identity",
        "get_task",
        "list_tasks",
        "deploy_targets",
        "deploy_status",
        "deploy_history",
        "service_health",
        "host_task_targets",
    }
)
_READONLY_ALLOWED: list[str] = sorted(f"mcp__mindwire-readonly__{t}" for t in _READONLY_TOOLS)

#: The proposer-only deploy-facts server (T-guard-i-blocks-post-merge-readonly-checks B'-1, human
#: approval condition 2: Bohr only). Written out so a change is a visible diff here.
_DEPLOY_FACTS_TOOLS: frozenset[str] = frozenset(
    {"deploy_records", "material_push_records", "deployed_contains"}
)
_DEPLOY_FACTS_ALLOWED: list[str] = sorted(
    f"mcp__mindwire-deploy-facts__{t}" for t in _DEPLOY_FACTS_TOOLS
)


def test_b_production_mcp_servers_are_exactly_these_today(tmp_path: Path) -> None:
    """Today's measured fact behind (b): which in-process servers each role attaches.

    Pinned separately so that adding any further server, even in-process, is a visible diff to
    this test, not a silent pass of the ``type: "sdk"`` check above. Each server is pinned by the
    exact set of tools it lists (Bohr msg-5296 §5: enumerate what is allowed and compare, rather
    than check that ``loop_control_*`` / ``delete_*`` are absent).
    """
    assert dict(_role_options("naysayer", tmp_path).mcp_servers or {}) == {}
    proposer = dict(_role_options("proposer", tmp_path).mcp_servers or {})
    assert set(proposer) == {"mindwire-readonly", "mindwire-deploy-facts"}
    assert _listed_tool_names(proposer["mindwire-readonly"]) == _READONLY_TOOLS
    assert _listed_tool_names(proposer["mindwire-deploy-facts"]) == _DEPLOY_FACTS_TOOLS
    servers = dict(_role_options("implementer", tmp_path).mcp_servers or {})
    assert set(servers) == {"mindwire-ledger", "mindwire-readonly"}
    assert _listed_tool_names(servers["mindwire-ledger"]) == {
        "ledger_get_task",
        "ledger_append_note",
    }
    assert _listed_tool_names(servers["mindwire-readonly"]) == _READONLY_TOOLS


def test_b_implementer_allowed_tools_name_only_the_ledger_and_read_tools(tmp_path: Path) -> None:
    allowed = _role_options("implementer", tmp_path).allowed_tools
    assert [t for t in allowed if t.startswith("mcp__")] == [
        "mcp__mindwire-ledger__ledger_append_note",
        "mcp__mindwire-ledger__ledger_get_task",
        *_READONLY_ALLOWED,
    ]


def test_b_proposer_allowed_tools_name_only_the_read_tools(tmp_path: Path) -> None:
    allowed = _role_options("proposer", tmp_path).allowed_tools
    assert [t for t in allowed if t.startswith("mcp__")] == [
        *_READONLY_ALLOWED,
        *_DEPLOY_FACTS_ALLOWED,
    ]
    assert [t for t in allowed if not t.startswith("mcp__")] == ["Read", "Glob", "Grep"]


def _guard_verdict(guard: Any, tool_name: str, tool_input: dict[str, Any]) -> str:
    result = asyncio.run(guard(tool_name, tool_input, None))
    return type(result).__name__


@pytest.mark.parametrize("tool_name", [*_READONLY_ALLOWED, *_DEPLOY_FACTS_ALLOWED])
def test_b_proposer_guard_admits_each_read_tool(tool_name: str, tmp_path: Path) -> None:
    guard = _role_options("proposer", tmp_path).can_use_tool
    assert isinstance(guard, _PathScopeGuard)
    assert _guard_verdict(guard, tool_name, {"project": "p"}) == "PermissionResultAllow"


@pytest.mark.parametrize(
    "tool_name",
    [
        "mcp__mindwire-readonly__chatroom_post_message",
        "mcp__mindwire-readonly__host_probe",
        "mcp__mindwire-ledger__ledger_append_note",
        "mcp__magickit__chatroom_get_thread",
        "mcp__mindwire-readonly__chatroom_get_thread_x",
        "mcp__mindwire-deploy-facts__deploy_request",
        "mcp__mindwire-deploy-facts__deployed_contains_x",
        "Bash",
        "Write",
    ],
)
def test_b_proposer_guard_refuses_everything_else(tool_name: str, tmp_path: Path) -> None:
    guard = _role_options("proposer", tmp_path).can_use_tool
    assert _guard_verdict(guard, tool_name, {}) == "PermissionResultDeny"


def test_b_proposer_guard_still_scopes_reads_to_the_repo(tmp_path: Path) -> None:
    guard = _role_options("proposer", tmp_path).can_use_tool
    outside = str(tmp_path.parent / "elsewhere.txt")
    assert _guard_verdict(guard, "Read", {"file_path": outside}) == "PermissionResultDeny"
    assert _guard_verdict(guard, "Read", {"file_path": "x.py"}) == "PermissionResultAllow"


def test_b_a_proposer_built_without_a_client_has_no_read_tools(tmp_path: Path) -> None:
    """``build_proposer`` without ``readonly_mcp`` is the proposer as it was before."""
    guard = build_proposer(tmp_path)._can_use_tool
    assert isinstance(guard, _PathScopeGuard)
    assert guard.mcp_tools == frozenset()
    assert build_proposer(tmp_path)._readonly_mcp is None
    assert build_proposer(tmp_path)._deploy_facts is None


def test_deploy_facts_reach_the_proposer_only(tmp_path: Path) -> None:
    """Human approval condition 2: the implementer's and the naysayer's surfaces carry none of it.

    Their exact surfaces are pinned above (servers, allowed tools, source marker) and did not change
    with this server; this checks the name directly as well, and that neither builder can be handed
    the server's sources at all.
    """
    import inspect

    from spirrow_mindwire.loop_runner import build_implementer

    for role in ("implementer", "naysayer"):
        options = _role_options(role, tmp_path)
        assert "mindwire-deploy-facts" not in dict(options.mcp_servers or {}), role
        assert not any("deploy-facts" in t for t in options.allowed_tools or []), role
    for builder in (build_implementer, build_naysayer):
        assert "deploy_facts" not in inspect.signature(builder).parameters
    assert "deploy_facts" in inspect.signature(build_proposer).parameters


def test_b_implementer_cannot_reach_a_write_tool(tmp_path: Path) -> None:
    """No permission guard on the implementer: the bound is that no server lists a write tool."""
    options = _role_options("implementer", tmp_path)
    listed = set().union(*(_listed_tool_names(cfg) for cfg in options.mcp_servers.values()))
    assert "chatroom_post_message" not in listed
    assert not any(t.endswith("chatroom_post_message") for t in options.allowed_tools)


def test_naysayer_options_are_unchanged_by_the_read_tools(tmp_path: Path) -> None:
    """ADR-2026-12-06-26: Einstein's surface is identical whether or not the root holds a client.

    ``build_naysayer`` takes no Magickit client at all; the composition root, which does hold one,
    must still hand the naysayer the same surface.
    """
    from_root = _naysayer_options(tmp_path)
    direct = build_naysayer(tmp_path, obligations=_OBLIGATIONS)._make_options()
    assert from_root.tools == [] == direct.tools
    assert from_root.mcp_servers == {} == direct.mcp_servers
    for key in ("allowed_tools", "can_use_tool", "permission_mode", "setting_sources"):
        assert getattr(from_root, key) == getattr(direct, key), key
    assert from_root.strict_mcp_config is True is direct.strict_mcp_config


@pytest.mark.parametrize(
    "role, marker",
    [
        ("proposer", "tools=3 · mcp=2"),
        ("implementer", "tools=11 · mcp=2"),
        ("naysayer", "tools=0 · mcp=0"),
    ],
)
def test_source_marker_counts(role: str, marker: str, tmp_path: Path) -> None:
    """``mcp=`` counts attached servers, not tools (``source_marker``)."""
    assert f"<!-- source: {marker} · " in render_source_marker(_role_options(role, tmp_path))


def test_b_watcher_mcp_server_is_an_sdk_server() -> None:
    """The one MCP server the codebase builds (watcher, ``{"mindwire": ...}``) is in-process."""
    hints = typing.get_type_hints(build_mindwire_mcp_server)
    assert hints["return"] is McpSdkServerConfig


def test_b_check_accepts_a_real_in_process_server() -> None:
    """The (b) check is not vacuous: a real in-process server passes it.

    No role attaches a server today, so the per-role check above never sees one. This feeds it
    what ``create_sdk_mcp_server`` actually returns — the same call the watcher's builder makes —
    so the day a role attaches that server, the check is already known to accept it.
    """
    real = create_sdk_mcp_server(name="probe", version="0.0.0", tools=[])
    assert _non_sdk_servers({"probe": real}) == {}
    # Same verdict when the config is an object rather than a mapping.
    assert _non_sdk_servers({"probe": SimpleNamespace(type="sdk")}) == {}


@pytest.mark.parametrize(
    "cfg, declared",
    [
        ({"type": "stdio", "command": "x"}, "stdio"),
        ({"command": "x"}, None),  # stdio's ``type`` is optional in the SDK
        ({"type": "http", "url": "http://h"}, "http"),
        ({"type": "sse", "url": "http://h"}, "sse"),
        (SimpleNamespace(type="http", url="http://h"), "http"),
        (SimpleNamespace(command="x"), None),
    ],
)
def test_b_check_rejects_out_of_process_servers(cfg: Any, declared: Any) -> None:
    """The (b) check goes red for every out-of-process transport, in either config shape."""
    assert _non_sdk_servers({"probe": cfg}) == {"probe": declared}


@pytest.mark.parametrize("role", _ROLES)
def test_c_session_isolation_applied(role: str, tmp_path: Path) -> None:
    options = _role_options(role, tmp_path)
    for key, value in session_isolation_kwargs().items():
        assert getattr(options, key) == value, (
            f"{role} session is missing isolation option {key}={value!r}: without it the host's "
            f"connectors / plugins / .mcp.json can add tools this test never sees (T46 (c))"
        )
