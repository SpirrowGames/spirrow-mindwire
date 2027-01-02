"""Contract: every flag the wrapper passes to a bounded probe is one the target script accepts.

``tests/Test-BoundedProbe.ps1`` stubs ``Invoke-BoundedUvProbe`` for most call sites, so it
cannot see an argv the target script's argparse would reject (exit 2, "unrecognized
arguments"). The PR #404 gate raised exactly that concern for ``--input`` / ``--candidates`` /
``--payload-file``. This test closes the blind spot mechanically: it reads every
``Invoke-BoundedUvProbe ... -Arguments @(...)`` call in ``deploy/run-conductor-scheduled.ps1``,
resolves the script the call runs (the nearest preceding
``Join-Path $repoRoot "scripts<sep>X.py"`` assignment, ``<sep>`` being a backslash, to the variable
in the first argv slot), and checks each ``'--flag'`` literal against
the script's real ``--help`` output. A new call site, or a renamed flag on either side, reds here.

A call whose argv starts with ``'-m', '<module>'`` (``Get-FailureClass`` -> ``python -m
spirrow_mindwire.stall_ledger``, Bohr msg-5611 §4) is resolved to that module instead and checked
against ``python -m <module> --help``. When the module argv names a subcommand right after the
module (``'-m', 'spirrow_mindwire.cli', 'clone-check', ...``, T-clone-guard-pin-ignored-only-in-
mindwire D-3c), the check runs ``python -m <module> <subcommand> --help``, where the subcommand's
own flags are listed.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_WRAPPER = _REPO_ROOT / "deploy" / "run-conductor-scheduled.ps1"

_CALL = re.compile(
    r"Invoke-BoundedUvProbe\s+-Label\s+(?P<label>\S+).*?-Arguments\s+@\((?P<args>[^)]*)\)",
    re.DOTALL,
)
_ASSIGN = re.compile(
    r"\$(?P<var>\w+)\s*=\s*Join-Path\s+\$repoRoot\s+"
    r"\"scripts[\\/](?P<script>[\w.]+\.py)\""
)
_FLAG = re.compile(r"'(--[a-z][a-z0-9-]*)'")
_MODULE = re.compile(r"^'-m'\s*,\s*'(?P<module>[\w.]+)'(?:\s*,\s*'(?P<sub>[a-z][a-z0-9-]*)')?")

# A target is either ``scripts/<name>.py`` or ``-m <module>``; this prefix marks the latter.
_MODULE_PREFIX = "-m "


def _call_sites() -> list[tuple[str, str, list[str]]]:
    text = _WRAPPER.read_text(encoding="utf-8")
    sites: list[tuple[str, str, list[str]]] = []
    for m in _CALL.finditer(text):
        args = m.group("args")
        mod = _MODULE.match(args.strip())
        if mod is not None:
            target = _MODULE_PREFIX + mod.group("module")
            if mod.group("sub"):
                target += " " + mod.group("sub")
            sites.append((m.group("label"), target, _FLAG.findall(args)))
            continue
        first = args.split(",")[0].strip()
        assert first.startswith("$"), f"{m.group('label')}: first argv slot is not a script var"
        var = first[1:]
        script = None
        for a in _ASSIGN.finditer(text, 0, m.start()):
            if a.group("var") == var:
                script = a.group("script")
        assert script is not None, f"{m.group('label')}: no scripts/*.py assignment to ${var}"
        sites.append((m.group("label"), script, _FLAG.findall(args)))
    return sites


_SITES = _call_sites()


def test_every_call_site_was_found() -> None:
    # msg-5414 §3 names eight call sites and msg-5611 §3 adds Get-FailureClass as the ninth; a
    # parser miss must not silently shrink coverage. T-pr-event-advances-thread (1b) adds the
    # tenth: Invoke-PrEventAdvanceTick -> -m spirrow_mindwire.pr_event_advance.
    # T-clone-guard-pin-ignored-only-in-mindwire adds two: Invoke-HeadSkipRevertLaunch (D-3a) and
    # Invoke-CloneCheck -> -m spirrow_mindwire.cli clone-check (D-3c).
    # T-sweep-intake-and-quarantine-stalls (msg-5889 D-2) adds Invoke-UnregisteredThreadsProbe.
    # T-next-line-carries-who-not-why Slice 3 adds Invoke-ParkWakeTick ->
    # -m spirrow_mindwire.park_wake (D-7): fourteen.
    # T-gate-fires-on-pr-open adds Invoke-AutoGateTick: fifteen.
    # T-dirty-clone-wip-retreat-and-silent-stall-alerts PR-0 adds Invoke-CloneRecover: sixteen.
    # PR-1a of the same thread adds Invoke-CloneRetreat: seventeen.
    # T-decider-conductor-hook 2e-2b-2 adds Get-JevMaterial -> jev_material.py: eighteen.
    # T-role-exit-leaves-clone-off-default-branch PR-A adds Invoke-CloneRecover -Preserve: nineteen.
    # PR-B of the same thread adds the hold acknowledgement via park -> loop_control.py: twenty.
    # T-digest-lacks-project-liveness-view adds Invoke-OpenPrsByProjectProbe: twenty-one, and
    # (PR #544 gate advisory 3) a second literal Invoke-UnregisteredThreadsProbe call that passes
    # --liveness only on the digest tick: twenty-two.
    # T-thread-relations-unused-so-parallel-rule-cannot-be-checked adds
    # Invoke-ThreadReferencesProbe: twenty-three.
    # T-ephemeral-impl-clone-slot-per-thread A3 adds Invoke-SlotPrep, Invoke-SlotFinish and
    # Invoke-SlotLease -> -m spirrow_mindwire.cli slot-prep / slot-finish / slot-lease: twenty-six.
    # A5 (D-5) adds the exit-8 slot-finish call with --guard-reason: twenty-seven.
    # A5 (D-6) adds Invoke-QuarantineGc -> -m spirrow_mindwire.cli quarantine-gc: twenty-eight.
    # T-unified-stop-watchdog (msg-10652) adds the daily wip_gc -> scripts/wip_gc.py: twenty-nine.
    # T-discretion-precedents-inject-into-role-turns (PR #679 ruling) adds
    # Invoke-PrecedentsHealth -> -m spirrow_mindwire.cli precedents-health: thirty.
    # PR-3 of the same thread adds Get-OperatorWorkMaterial ->
    # -m spirrow_mindwire.decision_request.operator_material: thirty-one.
    # T-conductor-pushes-ownership-evidence B4 adds the per-interval ownership-push ->
    # -m spirrow_mindwire.cli ownership-push: thirty-two.
    # T-decision-composer-prompt-v4-question-etiquette PR-C (PR #770 gate round 1, objection 3)
    # adds Invoke-ReferBackTickCli -> -m spirrow_mindwire.decision_request.refer_back_tick:
    # thirty-three.
    # T-naysayer-reads-the-repo-read-only PR 1c adds Invoke-AttachTickCli and
    # Invoke-AttachMarkNotifiedCli -> -m spirrow_mindwire.naysayer.attach_tick: thirty-five.
    assert len(_SITES) == 35, _SITES


def test_attach_tick_call_sites_resolve_to_its_module() -> None:
    sites = {label: (target, flags) for label, target, flags in _SITES}
    assert sites.get("'attach-tick'") == ("-m spirrow_mindwire.naysayer.attach_tick tick", [])
    assert sites.get("'attach-mark-notified'") == (
        "-m spirrow_mindwire.naysayer.attach_tick mark-notified",
        ["--activation"],
    )


def test_refer_back_tick_call_site_resolves_to_its_module() -> None:
    sites = {label: (target, flags) for label, target, flags in _SITES}
    assert sites.get("'refer-back-tick'") == (
        "-m spirrow_mindwire.decision_request.refer_back_tick",
        ["--state-dir", "--prompt-version"],
    )


def test_operator_material_call_site_resolves_to_its_module() -> None:
    sites = {label: (target, flags) for label, target, flags in _SITES}
    assert sites['"operator-material-$Project"'] == (
        "-m spirrow_mindwire.decision_request.operator_material",
        ["--project", "--thread-id"],
    )


def test_wip_gc_call_site_resolves_to_its_script() -> None:
    sites = {label: (target, flags) for label, target, flags in _SITES}
    assert sites.get("'wip-gc'") == ("wip_gc.py", ["--sweep-config", "--state-dir"])


def test_slot_pool_call_sites_pass_cli_flags() -> None:
    sites = {label: (target, flags) for label, target, flags in _SITES}
    assert sites["'slot-prep'"][0] == "-m spirrow_mindwire.cli slot-prep"
    assert "--wrapper-pid" in sites["'slot-prep'"][1]
    assert "--branch" not in sites["'slot-prep'"][1]  # slot-prep derives loop/<stem> itself
    assert sites["'slot-finish'"][0] == "-m spirrow_mindwire.cli slot-finish"
    assert sites["'slot-lease'"][0] == "-m spirrow_mindwire.cli slot-lease"
    assert "--guard-reason" not in sites["'slot-finish'"][1]
    assert sites["'slot-finish-guard'"][0] == "-m spirrow_mindwire.cli slot-finish"
    assert "--guard-reason" in sites["'slot-finish-guard'"][1]
    assert sites["'quarantine-gc'"] == (
        "-m spirrow_mindwire.cli quarantine-gc",
        ["--slots-root", "--state-dir"],
    )


def test_slot_prep_passes_the_hooks_path_as_one_token() -> None:
    """A8 (Bohr msg-10088 fix 1): ``--hooks-path=<value>`` is one token built in a variable, so
    the ``'--flag'`` scan above cannot see it. Check it here: the variable is in the slot-prep
    argv, it is built with the flag ``slot-prep --help`` lists, and the caller reads the value."""
    text = _WRAPPER.read_text(encoding="utf-8")
    call = next(m for m in _CALL.finditer(text) if m.group("label") == "'slot-prep'")
    assert "$hooksArg" in call.group("args")
    assert '$hooksArg = "--hooks-path=$HooksPath"' in text
    assert "$hooksPath = Get-SlotHooksPath -RepoDir $cand.repo_dir" in text
    assert "-HooksPath $hooksPath" in text
    assert "git -C $RepoDir config --get --path core.hooksPath" in text
    out = subprocess.run(
        _help_command("-m spirrow_mindwire.cli slot-prep"),
        capture_output=True,
        text=True,
        check=True,
        cwd=_REPO_ROOT,
    ).stdout
    assert "--hooks-path" in out


def test_hold_ack_call_site_uses_the_hold_only_flag() -> None:
    sites = {label: (target, flags) for label, target, flags in _SITES}
    # T-hold-observed-freshness-and-unlaunched-tick-ack F1: the caller always names the reason.
    assert sites.get('"hold-ack-$proj"') == (
        "loop_control.py",
        ["--report-observed-hold", "--project", "--why"],
    )


def test_jev_material_call_site_resolves_to_the_2e_2b_2_script() -> None:
    sites = {label: (target, flags) for label, target, flags in _SITES}
    assert sites.get('"jev-material-$Project"') == (
        "jev_material.py",
        ["--annotations", "--project", "--thread-id", "--head-msg-id"],
    )


def test_unregistered_threads_call_site_resolves_to_the_d2_script() -> None:
    sites = {label: (target, flags) for label, target, flags in _SITES}
    assert sites.get("'unregistered-threads'") == ("unregistered_threads.py", ["--sweep-config"])
    # T-digest-lacks-project-liveness-view: on the digest tick the same walk also emits the
    # liveness listing.
    assert sites.get("'unregistered-threads-liveness'") == (
        "unregistered_threads.py",
        ["--sweep-config", "--liveness"],
    )


def test_open_prs_call_site_resolves_to_the_liveness_script() -> None:
    sites = {label: (target, flags) for label, target, flags in _SITES}
    assert sites.get("'open-prs-by-project'") == ("open_prs_by_project.py", ["--sweep-config"])


def test_thread_references_call_site_resolves_to_its_script() -> None:
    sites = {label: (target, flags) for label, target, flags in _SITES}
    assert sites.get("'thread-references'") == (
        "thread_references.py",
        ["--sweep-config", "--state-dir"],
    )


def test_clone_check_call_site_resolves_to_the_cli_subcommand() -> None:
    sites = {label: (target, flags) for label, target, flags in _SITES}
    assert sites.get("'clone-check'") == ("-m spirrow_mindwire.cli clone-check", ["--repo-dir"])
    assert sites.get("'clone-recover'") == (
        "-m spirrow_mindwire.cli clone-recover",
        ["--repo-dir"],
    )
    assert sites.get("'clone-recover-preserve'") == (
        "-m spirrow_mindwire.cli clone-recover",
        ["--repo-dir", "--preserve", "--thread-id", "--state-dir"],
    )
    assert sites.get("'clone-retreat'") == (
        "-m spirrow_mindwire.cli clone-retreat",
        ["--repo-dir", "--thread-id", "--head-msg", "--stop-reason", "--state-dir"],
    )
    assert sites.get("'head-skip-revert-launch'") == (
        "head_skip_decide.py",
        ["--state-file", "--mode", "--payload-file"],
    )


def test_pr_event_advance_call_site_resolves_to_the_1b_module() -> None:
    sites = {label: (target, flags) for label, target, flags in _SITES}
    assert sites.get('"pr-event-advance-$Project"') == (
        "-m spirrow_mindwire.pr_event_advance",
        ["--project", "--sweep-config", "--heads-json", "--tail-cache"],
    )


def test_park_wake_call_site_resolves_to_the_d7_module() -> None:
    sites = {label: (target, flags) for label, target, flags in _SITES}
    assert sites.get('"park-wake-$Project"') == (
        "-m spirrow_mindwire.park_wake",
        ["--project", "--sweep-config", "--heads-json", "--tail-cache"],
    )


def test_failure_class_call_site_resolves_to_the_classifier_module() -> None:
    sites = {label: (target, flags) for label, target, flags in _SITES}
    assert sites.get("'failure-class'") == ("-m spirrow_mindwire.stall_ledger", ["--input"])


def _help_command(target: str) -> list[str]:
    if target.startswith(_MODULE_PREFIX):
        return [sys.executable, "-m", *target[len(_MODULE_PREFIX) :].split(), "--help"]
    return [sys.executable, str(_REPO_ROOT / "scripts" / target), "--help"]


@pytest.mark.parametrize(("label", "script", "flags"), _SITES, ids=[s[0] for s in _SITES])
def test_target_script_accepts_every_flag(label: str, script: str, flags: list[str]) -> None:
    proc = subprocess.run(
        _help_command(script),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        cwd=_REPO_ROOT,
    )
    assert proc.returncode == 0, proc.stderr
    accepted = set(re.findall(r"(?<![\w-])(--[a-z][a-z0-9-]*)", proc.stdout))
    missing = [f for f in flags if f not in accepted]
    assert not missing, f"{label} passes {missing} but {script} does not accept them"
