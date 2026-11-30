"""T-retire-operator-identity-and-scope-next-fermi PR-2b-2: the operator lane package is gone and
no deploy script or Python source under ``deploy/`` or ``src/`` still calls it.

PR-2b-1 (#620, merged as ``11f6e6b``) removed the lane's caller from
``deploy/run-conductor-scheduled.ps1`` (the ``lib/OperatorLane.ps1`` dot-source, the
``Test-OperatorLaneEnabled`` / ``Invoke-OperatorLanePass`` / ``Publish-OperatorLaneResult`` block
and the ``operator`` pre-loop phase) and the PowerShell helper itself. PR-2b-2 deletes the
``spirrow_mindwire.operator_lane`` package and ``deploy/operator-lane/``. These tests pin that the
two halves agree: the package cannot be imported, and no ``.ps1`` / ``.psm1`` / ``.py`` /
``.toml`` / ``.json`` file under ``deploy/`` or ``src/`` still names it, so the scheduled
wrapper cannot reach ``python -m spirrow_mindwire.operator_lane``. Other directories
(``docs/``, ``eval/``, ``tests/``) and other file types are not scanned.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
_LANE_REF = re.compile(r"operator_lane|OperatorLane|operator-lane", re.IGNORECASE)


def test_operator_lane_entry_point_is_not_importable() -> None:
    # A clone that once had the package may keep an ignored ``__pycache__`` directory, which
    # Python resolves as an empty namespace package; so pin the modules ``python -m
    # spirrow_mindwire.operator_lane pass`` needs, not the bare package name.
    pkg = REPO / "src" / "spirrow_mindwire" / "operator_lane"
    assert not (pkg / "__init__.py").exists()
    assert not (pkg / "__main__.py").exists()
    for name in ("__main__", "cli"):
        try:
            spec = importlib.util.find_spec(f"spirrow_mindwire.operator_lane.{name}")
        except ModuleNotFoundError:
            spec = None
        assert spec is None


def test_operator_lane_deploy_files_are_gone() -> None:
    assert not (REPO / "deploy" / "lib" / "OperatorLane.ps1").exists()
    assert not (REPO / "deploy" / "operator-lane").exists()


def test_scheduled_wrapper_does_not_call_the_operator_lane() -> None:
    wrapper = REPO / "deploy" / "run-conductor-scheduled.ps1"
    text = wrapper.read_text(encoding="utf-8-sig")
    assert _LANE_REF.search(text) is None


def test_no_deploy_script_or_python_source_names_the_operator_lane() -> None:
    hits: list[str] = []
    roots = [REPO / "deploy", REPO / "src"]
    for root in roots:
        for path in root.rglob("*"):
            if not path.is_file() or path.suffix not in {".ps1", ".psm1", ".py", ".toml", ".json"}:
                continue
            text = path.read_text(encoding="utf-8-sig", errors="replace")
            if _LANE_REF.search(text):
                hits.append(str(path.relative_to(REPO)))
    assert hits == []
