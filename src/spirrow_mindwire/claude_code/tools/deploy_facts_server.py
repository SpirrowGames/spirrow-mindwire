"""In-process MCP server ``mindwire-deploy-facts``: fixed deploy facts for the proposer only.

Thread ``T-guard-i-blocks-post-merge-readonly-checks``: design Bohr msg-11536 (B'-1), reviewed by
Einstein msg-11535, approved by the human (Tier-C security) in the message that followed it. The
point: after a PR is merged, the proposer confirms the deploy itself in its own turn, so no
proposer → implementer hand-off is needed and guard (i) is left exactly as it is.

What this server is, and is not:

* In-process (``type: "sdk"``), the same shape as ``mindwire-readonly``
  (:mod:`.readonly_server`, ADR-2026-12-06-26 D-1). No external server, no credential, no URL.
* Three tools, all read-only, and **no tool takes a path**. The log directory and the daemon
  checkout come from :class:`DeployFactsSources`, which the composition root builds from the
  daemon's own settings; nothing the model writes can point them elsewhere.
* **No raw log line ever reaches the session.** Each tool parses the lines it knows with strict
  patterns and returns only fixed fields whose values are re-checked against a narrow shape
  (commit ids as hex, ``msg-<n>``, enums, integers, timestamps rebuilt from the parsed value). A
  line that looks like one of ours but does not match is dropped and only counted. Free text in a
  line (an error message, an HTTP body snippet, a URL) is never returned, whatever it contains.
  Pinned by ``tests/test_deploy_facts_server.py::test_no_free_text_reaches_the_result``.
  The result then also passes :func:`~spirrow_mindwire.magickit.readonly_redact.redact_result`
  (a second layer, not the guarantee: the guarantee is the field allowlist).
* ``deployed_contains`` runs exactly two git commands with a fixed argv and no shell
  (``rev-parse --verify HEAD`` and ``merge-base --is-ancestor <target> <that sha>`` — the
  ancestry is checked against the full sha just read, not ``HEAD`` again, so a deploy that moves
  HEAD between the two commands cannot pair one sha with the other's answer; pinned by
  ``tests/test_deploy_facts_server.py::test_ancestry_is_checked_against_the_sha_it_returns``), with
  ``--no-optional-locks`` and a reduced environment that carries no token. It never fetches.
* Proposer only: :func:`build_deploy_facts_mcp_server` refuses every other role (pinned by
  ``tests/test_deploy_facts_server.py::test_only_the_proposer_may_build_the_server``). Nothing here
  requests, approves or rolls back a deploy; reading the log does not widen deploy authority.

Each call emits one observational ``deploy_facts_tool.call`` event (role, tool, outcome; never the
arguments or the result) through the session's ``on_event_log``, as ``mindwire-readonly`` does.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from claude_agent_sdk import McpSdkServerConfig, SdkMcpTool, create_sdk_mcp_server, tool

from ...dispatcher.event_log import EVENT_FIELD_AUTHOR
from ...magickit.readonly_redact import RedactionError, redact_result
from ...ulid_util import new_ulid
from ...value_objects import Event, Role

logger = logging.getLogger(__name__)

DEPLOY_FACTS_SERVER_NAME = "mindwire-deploy-facts"

EVENT_KIND_DEPLOY_FACTS_TOOL_CALL = "deploy_facts_tool.call"

DEPLOY_FACTS_TOOL_NAMES: frozenset[str] = frozenset(
    {"deploy_records", "material_push_records", "deployed_contains"}
)
"""Every tool the server exposes. ``tests/test_deploy_facts_server.py`` pins equality."""

DEPLOY_FACTS_ALLOWED_TOOLS: tuple[str, ...] = tuple(
    f"mcp__{DEPLOY_FACTS_SERVER_NAME}__{name}" for name in sorted(DEPLOY_FACTS_TOOL_NAMES)
)
"""The SDK-qualified names, for ``allowed_tools`` and the proposer's ``can_use_tool`` guard."""

#: At most this many records per call (the newest ones). ``truncated`` says when more existed.
MAX_RECORDS = 100

#: Seconds each git command may take.
GIT_TIMEOUT_SECONDS = 15.0

# Fixed strings only: the session never sees exception text, which can carry a path.
LOGS_UNREADABLE_TEXT = (
    "deploy facts error: the conductor log could not be read. Details are kept out of this "
    "session; retry once, then report the tool name in the thread."
)
BAD_ARGUMENT_TEXT = (
    "deploy facts error: an argument has the wrong shape. `since` is an ISO-8601 time with a "
    "UTC offset (e.g. 2026-12-08T09:00:00+09:00); `key` is <project>/<thread_id>; "
    "`target_sha` is 7 to 40 lowercase hex characters."
)
WITHHELD_TEXT = (
    "deploy facts error: the result could not be checked for infrastructure values, so it was "
    "withheld (fail-closed). Report the tool name in the thread."
)

OUTCOME_OK = "ok"
OUTCOME_BAD_ARGUMENT = "bad_argument"
OUTCOME_UNREADABLE = "unreadable"
OUTCOME_WITHHELD = "withheld"

# --- value shapes --------------------------------------------------------------------------------

_SHA = r"[0-9a-f]{7,40}"
_SHA_RE = re.compile(rf"\A{_SHA}\Z")
_FULL_SHA_RE = re.compile(r"\A[0-9a-f]{40}\Z")
_KEY_RE = re.compile(r"\A[A-Za-z0-9._-]+/[A-Za-z0-9._-]+\Z")

# The wrapper's line prefix: ``Format-LogLine`` in deploy/run-conductor-scheduled.ps1
# (``[yyyy-MM-dd HH:mm:ssK] [wrapper] ``; ``K`` is ``Z`` or ``+hh:mm`` / ``-hh:mm``).
_PREFIX = r"\[(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:Z|[+-]\d{2}:\d{2}))\] \[wrapper\] "

# ``Write-Log "deployed $from -> $to ($n commit(s)$depsNote)"`` and the two
# ``repo up to date ($head)`` forms (deploy/run-conductor-scheduled.ps1, the repo-sync step).
_DEPLOYED_RE = re.compile(
    rf"\A{_PREFIX}deployed (?P<from>{_SHA}) -> (?P<to>{_SHA}) "
    r"\(\d{1,6} commit\(s\)(?:, deps synced)?\)\Z"
)
_UP_TO_DATE_RE = re.compile(
    rf"\A{_PREFIX}repo up to date \((?P<head>{_SHA})\)"
    r"(?:; venv synced \(deps_hash differed from the last successful sync\))?\Z"
)
_DEPLOY_MARKERS = ("] [wrapper] deployed ", "] [wrapper] repo up to date (")

# ``Push-DecisionMaterial``'s lines. Only the prefix is matched whole; after it, the three fields
# are read at their structural positions (see the anchors below), each re-checked against its own
# shape. Nothing else of the line is kept.
_PUSH_RE = re.compile(
    rf"\A{_PREFIX}material push"
    r"(?P<kind>: | FAILED \(non-fatal\): | FAILED \(rules rejected: [^)]*\): | skipped: )"
    r"(?P<key>[A-Za-z0-9._-]+/[A-Za-z0-9._-]+)(?P<rest>(?: .*)?)\Z"
)
_PUSH_MARKER = "] [wrapper] material push"
_PUSH_OUTCOME = {
    ": ": "pushed",
    " FAILED (non-fatal): ": "failed",
    " skipped: ": "skipped",
}
# Where each field sits in ``rest`` (everything after the key). The wrapper writes
# `` head=$head`` first, so ``head`` is read at that one position only. ``rules_hash=`` and
# ``rules=`` come after ``jev=absent (lookup failed: <text>)`` and
# ``rules_hash=<x> (rules_hash_error: <text>)``, whose text can be anything — including a
# ``rules=absent``. The real `` rules_hash=`` / `` rules=`` token is on every non-skipped line
# (Get-RulesHashField always sets both notes), so when its anchor occurs exactly once in ``rest``
# that occurrence is the wrapper's own; when it occurs more than once the field is withheld
# (``None``), never guessed. Pinned by ``tests/test_deploy_facts_server.py::
# test_a_field_token_inside_a_diagnostic_is_never_taken_for_the_field``.
# One spelling of the message id for both prefix readers below, so ``head`` and ``rules_commit``
# accept the same ids (#694 PR-gate round 4 advisory, Bohr msg-12211). Pinned by
# ``tests/test_deploy_facts_server.py::test_head_and_rules_commit_accept_the_same_message_ids``.
_MSG_ID = r"msg-\d{1,12}"
# ``stop_reason=<r> detail=<d>`` directly after the key (T-naysayer-go-to-implementer-stalls-
# without-stop-record PR-A2 item 5); ``-`` is "the stop line carried none". A line written before
# the wrapper added the run has no such prefix and reads both as ``None``. pin:
# ``tests/test_deploy_facts_server.py::test_push_records_read_stop_reason_and_detail``.
_STOP_NOTE_RE = re.compile(r"\A stop_reason=([a-z_]{1,40}|-) detail=([a-z_]{1,40}|-)(?= |\Z)")
_HEAD_AT_START_RE = re.compile(rf"\A head=({_MSG_ID})(?= )")
_RULES_HASH_ANCHOR = " rules_hash="
_RULES_HASH_VALUE_RE = re.compile(
    r"([0-9a-f]{8,128}|absent)(?= \(rules_hash_error: | rules_snapshot=| rules_commit=| rules=)"
)
# `` rules_commit=<40 hex>`` (T-tierc-rules-source-in-spirrow-docs, Bohr msg-11809 §2): the
# spirrow-docs commit of the version on the PUT. Get-RulesHashField writes it inside one
# contiguous token run that starts at the `` rules_hash=`` anchor:
# ``rules_hash=<v>[ rules_snapshot=<w>][ rules_commit=<sha>][ rules_origin=<o>] rules=``.
# The commit is read only when that run sits at the one position the wrapper gives it: right
# after a prefix of closed-vocabulary tokens (_RULES_COMMIT_PREFIX_RE). Invariant: in
# deploy/run-conductor-scheduled.ps1 (Push-DecisionMaterial, the ``rules rejected`` /
# pushed / two ``FAILED (non-fatal)`` Write-Log lines, ~5991 / 6018 / 6025 / 6028) only
# ``head=$head[ replaced=$replaced] $jevNote`` comes before ``$($rulesHash.note)``, and
# ``$jevNote`` is ``jev=present`` / ``jev=absent`` / ``jev=absent (lookup failed: <text>)``.
# Requiring the prefix to be exactly ``head=msg-N[ replaced=<x>] jev=present|absent`` means no
# free text can precede the run, so nothing on the line — HTTP diagnostics, a Jev lookup error,
# or a legacy line written before the wrapper wrote `` rules_hash=`` (2e0feda4) — can supply it
# (#694 PR-gate rounds 1-3). Everything after the run is irrelevant: the run is closed vocabulary
# and ends at `` rules=``. Cost, accepted (Bohr msg-12188): a line with a real Jev lookup failure
# also has its commit withheld; it stays on the judgement log and annotation (#695).
_RULES_COMMIT_PREFIX_RE = re.compile(
    rf"\A head={_MSG_ID}(?: replaced=\S+)? jev=(?:present|absent)(?= rules_hash=)"
)
_RULES_COMMIT_RUN_RE = re.compile(
    r"(?:[0-9a-f]{8,128}|absent)"
    r"(?: rules_snapshot=[a-z]{1,16})?"
    r"(?: rules_commit=(?P<commit>[0-9a-f]{40}))?"
    r"(?: rules_origin=[a-z]{1,16})?"
    r" rules="
)
_RULES_ANCHOR = " rules="
_RULES_VALUE_RE = re.compile(r"(?:(sent)\(n=(\d{1,4})\)(?= |$)|(absent)(?= |$)|(dropped) \()")


# --- sources and parsing -------------------------------------------------------------------------


@dataclass(frozen=True)
class DeployFactsSources:
    """Where the facts come from. Built by the composition root; never from model input.

    ``logs_dir`` is the wrapper's log directory (``<data_dir>/logs``, ``settings.paths.logs_dir``:
    the same ``MINDWIRE_PATHS__DATA_DIR`` both sides read). ``checkout_dir`` is the daemon's own
    checkout — the one the running package was loaded from — or ``None`` when it is not a git
    checkout, in which case ``deployed_contains`` answers ``unknown``.
    """

    logs_dir: Path
    checkout_dir: Path | None
    today: Callable[[], date] = field(default=lambda: datetime.now().astimezone().date())
    git: str = "git"


def daemon_checkout_dir() -> Path | None:
    """The git checkout the running ``spirrow_mindwire`` package was loaded from, or ``None``.

    The daemon runs from its checkout (``uv run`` in the repo the sync step pulls), so HEAD of that
    checkout is the code that is actually deployed.
    """
    import spirrow_mindwire

    root = Path(spirrow_mindwire.__file__).resolve().parents[2]
    return root if (root / ".git").exists() else None


def _log_files(sources: DeployFactsSources) -> list[Path]:
    """Yesterday's and today's ``conductor-<date>.log``, by name built here (never a glob).

    Each file must resolve inside ``logs_dir`` (both sides resolved): a symlink out of the
    directory raises :class:`PermissionError`. Pinned by
    ``tests/test_deploy_facts_server.py::test_a_log_symlinked_out_of_the_directory_is_refused``.
    """
    root = sources.logs_dir.resolve()
    today = sources.today()
    out: list[Path] = []
    for day in (today - timedelta(days=1), today):
        candidate = sources.logs_dir / f"conductor-{day.isoformat()}.log"
        if not candidate.exists() and not candidate.is_symlink():
            continue
        resolved = candidate.resolve()
        if not resolved.is_relative_to(root) or not resolved.is_file():
            raise PermissionError("log file resolves outside the log directory")
        out.append(resolved)
    return out


def _read_lines(paths: Sequence[Path]) -> Iterable[str]:
    for path in paths:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                yield raw.rstrip("\r\n").lstrip("﻿")


def _time(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def parse_deploy_records(lines: Iterable[str], since: datetime | None) -> dict[str, Any]:
    """Deploy-sync records, ``{time, kind, from_sha, to_sha}`` only.

    ``kind`` is ``deployed`` or ``up_to_date`` (then ``from_sha`` is ``None``).
    """
    records: list[dict[str, Any]] = []
    dropped = 0
    for line in lines:
        if not any(marker in line for marker in _DEPLOY_MARKERS):
            continue
        m = _DEPLOYED_RE.match(line)
        if m:
            record = {
                "kind": "deployed",
                "from_sha": m.group("from"),
                "to_sha": m.group("to"),
            }
        else:
            m = _UP_TO_DATE_RE.match(line)
            if not m:
                dropped += 1
                continue
            record = {"kind": "up_to_date", "from_sha": None, "to_sha": m.group("head")}
        try:
            when = _time(m.group("ts"))
        except ValueError:
            dropped += 1
            continue
        if since is not None and when < since:
            continue
        records.append({"time": when.isoformat(), **record})
    return _bounded(records, dropped)


def parse_material_push_records(
    lines: Iterable[str], since: datetime | None, key: str | None
) -> dict[str, Any]:
    """Material-push records with fixed fields only.

    ``{time, outcome, key, stop_reason, detail, head, rules_hash, rules_commit, rules_state,
    rules_n}`` (``stop_reason`` / ``detail``: ``None`` on a line that predates them).
    (``rules_commit``: T-tierc-rules-source-in-spirrow-docs). ``outcome`` is ``pushed`` /
    ``failed`` / ``rules_rejected`` / ``skipped``; ``rules_state`` is ``sent`` / ``absent`` /
    ``dropped`` or ``None`` when the line carries no ``rules=`` token or it cannot be told apart
    from diagnostic text on the line (:func:`_push_fields`). The reason text of
    ``dropped (…)`` and every other free text are never returned.
    """
    records: list[dict[str, Any]] = []
    dropped = 0
    for line in lines:
        if _PUSH_MARKER not in line:
            continue
        m = _PUSH_RE.match(line)
        if not m:
            dropped += 1
            continue
        try:
            when = _time(m.group("ts"))
        except ValueError:
            dropped += 1
            continue
        line_key = m.group("key")
        if not _KEY_RE.match(line_key):
            dropped += 1
            continue
        if since is not None and when < since:
            continue
        if key is not None and line_key != key:
            continue
        kind = m.group("kind")
        outcome = _PUSH_OUTCOME.get(kind, "rules_rejected")
        head = rules_hash = rules_state = rules_commit = None
        stop_reason: str | None = None
        detail: str | None = None
        rules_n: int | None = None
        rest = m.group("rest")
        sm = _STOP_NOTE_RE.match(rest)
        if sm:
            stop_reason = None if sm.group(1) == "-" else sm.group(1)
            detail = None if sm.group(2) == "-" else sm.group(2)
            rest = rest[sm.end() :]
        if outcome != "skipped":
            head, rules_hash, rules_state, rules_n = _push_fields(rest)
            rules_commit = _rules_commit_field(rest)
        records.append(
            {
                "time": when.isoformat(),
                "outcome": outcome,
                "key": line_key,
                "stop_reason": stop_reason,
                "detail": detail,
                "head": head,
                "rules_hash": rules_hash,
                "rules_commit": rules_commit,
                "rules_state": rules_state,
                "rules_n": rules_n,
            }
        )
    return _bounded(records, dropped)


def _push_fields(rest: str) -> tuple[str | None, str | None, str | None, int | None]:
    """``(head, rules_hash, rules_state, rules_n)`` read at their structural positions in ``rest``.

    A field whose position cannot be told apart from diagnostic text on the line is ``None``.
    """
    hm = _HEAD_AT_START_RE.match(rest)
    head = hm.group(1) if hm else None
    rules_hash: str | None = None
    if rest.count(_RULES_HASH_ANCHOR) == 1:
        at = rest.index(_RULES_HASH_ANCHOR) + len(_RULES_HASH_ANCHOR)
        rh = _RULES_HASH_VALUE_RE.match(rest, at)
        rules_hash = rh.group(1) if rh else None
    rules_state: str | None = None
    rules_n: int | None = None
    if rest.count(_RULES_ANCHOR) == 1:
        rm = _RULES_VALUE_RE.match(rest, rest.index(_RULES_ANCHOR) + len(_RULES_ANCHOR))
        if rm and rm.group(1):
            rules_state, rules_n = "sent", int(rm.group(2))
        elif rm:
            rules_state = rm.group(3) or rm.group(4)
    return head, rules_hash, rules_state, rules_n


def _rules_commit_field(rest: str) -> str | None:
    """``rules_commit`` inside the structured token run, or ``None``.

    The run is read only when ``rest`` starts with the closed-vocabulary prefix
    ``head=msg-N[ replaced=<x>] jev=present|absent`` and the `` rules_hash=`` anchor follows it
    directly (see ``_RULES_COMMIT_PREFIX_RE`` for the ps1 invariant this relies on). Any other
    line — a Jev lookup failure, a non-``msg-N`` head, a legacy line whose only run is inside
    diagnostic text — is withheld, never guessed. The once-only anchor count is kept; it only
    ever withholds. pin:
    ``tests/test_deploy_facts_server.py::test_rules_commit_is_read_after_the_snapshot_token``,
    ``::test_a_sole_rules_commit_in_diagnostic_text_is_not_the_field``,
    ``::test_a_complete_run_only_in_the_diagnostic_is_not_the_field`` and
    ``::test_rules_commit_is_read_only_after_the_closed_vocabulary_prefix``."""
    if rest.count(_RULES_HASH_ANCHOR) != 1:
        return None
    pm = _RULES_COMMIT_PREFIX_RE.match(rest)
    if pm is None:
        return None
    m = _RULES_COMMIT_RUN_RE.match(rest, pm.end() + len(_RULES_HASH_ANCHOR))
    return m.group("commit") if m else None


def _bounded(records: list[dict[str, Any]], dropped: int) -> dict[str, Any]:
    return {
        "records": records[-MAX_RECORDS:],
        "truncated": len(records) > MAX_RECORDS,
        "dropped_lines": dropped,
    }


# --- git -----------------------------------------------------------------------------------------

#: The only environment variables the git child sees (no token, no askpass, no ``GIT_*`` from
#: the daemon). ``HOME`` / ``USERPROFILE`` stay so git can read ``safe.directory``.
_GIT_ENV_KEEP = ("PATH", "SYSTEMROOT", "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH")

GitRunner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


def _default_git_runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
    env = {k: os.environ[k] for k in _GIT_ENV_KEEP if k in os.environ}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return subprocess.run(  # fixed argv, no shell; the only variable is a hex sha
        argv,
        capture_output=True,
        text=True,
        env=env,
        timeout=GIT_TIMEOUT_SECONDS,
        check=False,
        stdin=subprocess.DEVNULL,
    )


def git_argv(git: str, checkout: Path, *args: str) -> list[str]:
    """The fixed prefix of every git call this server makes."""
    return [git, "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(checkout), *args]


def deployed_contains(
    sources: DeployFactsSources, target_sha: str, runner: GitRunner = _default_git_runner
) -> dict[str, Any]:
    """``{deployed_sha, contains}``; ``contains`` is ``true`` / ``false`` / ``unknown``.

    ``target_sha`` must already be validated (:data:`_SHA_RE`): it is the only variable in argv,
    and a leading ``-`` can therefore never reach git as an option.
    """
    unknown: dict[str, Any] = {"deployed_sha": None, "contains": "unknown"}
    checkout = sources.checkout_dir
    if checkout is None or not (checkout / ".git").exists():
        return unknown
    try:
        head = runner(git_argv(sources.git, checkout, "rev-parse", "--verify", "HEAD"))
    except (OSError, subprocess.SubprocessError):
        return unknown
    deployed = head.stdout.strip() if head.returncode == 0 else ""
    if not _FULL_SHA_RE.match(deployed):
        return unknown
    try:
        anc = runner(
            git_argv(sources.git, checkout, "merge-base", "--is-ancestor", target_sha, deployed)
        )
    except (OSError, subprocess.SubprocessError):
        return {"deployed_sha": deployed, "contains": "unknown"}
    # 0 = ancestor, 1 = not; anything else (128: unknown or ambiguous object) = cannot say.
    contains: bool | str = {0: True, 1: False}.get(anc.returncode, "unknown")
    return {"deployed_sha": deployed, "contains": contains}


# --- the server ----------------------------------------------------------------------------------


class _BadArgumentError(ValueError):
    pass


def _since(args: dict[str, Any]) -> datetime | None:
    raw = args.get("since")
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        raise _BadArgumentError
    try:
        when = _time(raw.strip())
    except ValueError:
        raise _BadArgumentError from None
    if when.tzinfo is None:
        raise _BadArgumentError
    return when.astimezone(UTC)


def _key(args: dict[str, Any]) -> str | None:
    raw = args.get("key")
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str) or not _KEY_RE.match(raw):
        raise _BadArgumentError
    return raw


def _target(args: dict[str, Any]) -> str:
    raw = args.get("target_sha")
    if not isinstance(raw, str) or not _SHA_RE.match(raw):
        raise _BadArgumentError
    return raw


_STR: dict[str, Any] = {"type": "string"}


@dataclass(frozen=True)
class DeployFactsTools:
    """The three tools, bound to one session's sources, role and event sink."""

    sources: DeployFactsSources
    role: Role
    on_event: Callable[[Event], Awaitable[None]]
    git_runner: GitRunner = _default_git_runner

    async def deploy_records(self, args: dict[str, Any]) -> dict[str, Any]:
        try:
            since = _since(args)
        except _BadArgumentError:
            return await self._fail("deploy_records", OUTCOME_BAD_ARGUMENT, BAD_ARGUMENT_TEXT)
        try:
            result = await asyncio.to_thread(
                lambda: parse_deploy_records(_read_lines(_log_files(self.sources)), since)
            )
        except (OSError, UnicodeError) as exc:
            logger.warning("deploy_records: log unreadable: %s", type(exc).__name__)
            return await self._fail("deploy_records", OUTCOME_UNREADABLE, LOGS_UNREADABLE_TEXT)
        return await self._ok("deploy_records", result)

    async def material_push_records(self, args: dict[str, Any]) -> dict[str, Any]:
        try:
            since = _since(args)
            key = _key(args)
        except _BadArgumentError:
            return await self._fail(
                "material_push_records", OUTCOME_BAD_ARGUMENT, BAD_ARGUMENT_TEXT
            )
        try:
            result = await asyncio.to_thread(
                lambda: parse_material_push_records(
                    _read_lines(_log_files(self.sources)), since, key
                )
            )
        except (OSError, UnicodeError) as exc:
            logger.warning("material_push_records: log unreadable: %s", type(exc).__name__)
            return await self._fail(
                "material_push_records", OUTCOME_UNREADABLE, LOGS_UNREADABLE_TEXT
            )
        return await self._ok("material_push_records", result)

    async def deployed_contains(self, args: dict[str, Any]) -> dict[str, Any]:
        try:
            target = _target(args)
        except _BadArgumentError:
            return await self._fail("deployed_contains", OUTCOME_BAD_ARGUMENT, BAD_ARGUMENT_TEXT)
        result = await asyncio.to_thread(deployed_contains, self.sources, target, self.git_runner)
        return await self._ok("deployed_contains", result)

    async def _ok(self, name: str, result: dict[str, Any]) -> dict[str, Any]:
        try:
            text = json.dumps(redact_result(result), ensure_ascii=False)
        except (RedactionError, TypeError, ValueError) as exc:
            logger.warning("%s result withheld: %s", name, type(exc).__name__)
            return await self._fail(name, OUTCOME_WITHHELD, WITHHELD_TEXT)
        await self._emit(name, OUTCOME_OK)
        return {"content": [{"type": "text", "text": text}]}

    async def _fail(self, name: str, outcome: str, text: str) -> dict[str, Any]:
        await self._emit(name, outcome)
        # ``is_error``: the spelling the SDK's in-process server reads (see readonly_server).
        return {"content": [{"type": "text", "text": text}], "is_error": True}

    async def _emit(self, tool_name: str, outcome: str) -> None:
        event = Event(
            event_id=new_ulid(),
            occurred_at=datetime.now(UTC),
            kind=EVENT_KIND_DEPLOY_FACTS_TOOL_CALL,
            fields={
                EVENT_FIELD_AUTHOR: self.role.value,
                "role": self.role.value,
                "tool": tool_name,
                "outcome": outcome,
            },
        )
        try:
            await self.on_event(event)
        except Exception:
            logger.warning("on_event_log raised for %s; isolated per I7", event.kind)

    def sdk_tools(self) -> list[SdkMcpTool[Any]]:
        schema_since = {"type": "object", "properties": {"since": _STR}, "required": []}
        return [
            tool(
                "deploy_records",
                "Deploy-sync records from the conductor log (yesterday and today): time, kind "
                "(deployed / up_to_date), from_sha, to_sha. Optional `since` (ISO-8601 with "
                "offset). Read-only; raw log lines are never returned.",
                schema_since,
            )(self.deploy_records),
            tool(
                "material_push_records",
                "Decision-material push records from the conductor log (yesterday and today): "
                "time, outcome, key, head, rules_hash, rules_commit, rules_state, rules_n. "
                "A field is null when the line does not carry it or it cannot be told apart "
                "from error text on it. "
                "Optional `since` and `key` (<project>/<thread_id>). Read-only; raw log lines are "
                "never returned.",
                {
                    "type": "object",
                    "properties": {"since": _STR, "key": _STR},
                    "required": [],
                },
            )(self.material_push_records),
            tool(
                "deployed_contains",
                "Whether the deployed daemon checkout's HEAD contains `target_sha` (7-40 hex): "
                "returns deployed_sha and contains (true / false / unknown). Read-only; never "
                "fetches.",
                {
                    "type": "object",
                    "properties": {"target_sha": _STR},
                    "required": ["target_sha"],
                },
            )(self.deployed_contains),
        ]


def build_deploy_facts_mcp_server(
    sources: DeployFactsSources,
    *,
    role: Role,
    on_event: Callable[[Event], Awaitable[None]],
    git_runner: GitRunner = _default_git_runner,
) -> McpSdkServerConfig:
    """The in-process server config, for ``mcp_servers={DEPLOY_FACTS_SERVER_NAME: ...}``.

    Proposer only (human ruling on msg-11536, condition 2): any other role raises.
    """
    if role is not Role.PROPOSER:
        raise ValueError(f"{DEPLOY_FACTS_SERVER_NAME} is for the proposer only")
    tools = DeployFactsTools(sources=sources, role=role, on_event=on_event, git_runner=git_runner)
    return create_sdk_mcp_server(
        name=DEPLOY_FACTS_SERVER_NAME, version="0.1.0", tools=tools.sdk_tools()
    )


__all__ = [
    "BAD_ARGUMENT_TEXT",
    "DEPLOY_FACTS_ALLOWED_TOOLS",
    "DEPLOY_FACTS_SERVER_NAME",
    "DEPLOY_FACTS_TOOL_NAMES",
    "EVENT_KIND_DEPLOY_FACTS_TOOL_CALL",
    "LOGS_UNREADABLE_TEXT",
    "MAX_RECORDS",
    "OUTCOME_BAD_ARGUMENT",
    "OUTCOME_OK",
    "OUTCOME_UNREADABLE",
    "OUTCOME_WITHHELD",
    "WITHHELD_TEXT",
    "DeployFactsSources",
    "DeployFactsTools",
    "build_deploy_facts_mcp_server",
    "daemon_checkout_dir",
    "deployed_contains",
    "git_argv",
    "parse_deploy_records",
    "parse_material_push_records",
]
