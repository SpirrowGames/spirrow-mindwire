"""T-retire-operator-identity-and-scope-next-fermi PR-2b-2: the operator lane package is gone and
nothing in the repository still calls it.

PR-2b-1 (#620) removed the scheduled wrapper's operator pass from
``deploy/run-conductor-scheduled.ps1`` (the ``lib/OperatorLane.ps1`` dot-source and the
``Invoke-OperatorLanePass`` block). PR-2b-2 deletes ``src/spirrow_mindwire/operator_lane/`` and
``deploy/operator-lane/``. These tests pin the end state, so that a caller that comes back, or a
package that is restored, fails here instead of at a scheduled tick.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
_CALLER_RE = re.compile(r"operator_lane|OperatorLane", re.IGNORECASE)


def _source_files(path: Path) -> list[Path]:
    # An old clone can keep an ignored ``__pycache__`` behind after the deletion; that is not
    # source, so only files outside ``__pycache__`` count.
    if not path.exists():
        return []
    return [p for p in path.rglob("*") if p.is_file() and "__pycache__" not in p.parts]


def test_operator_lane_package_and_deploy_files_are_gone() -> None:
    assert _source_files(REPO / "src" / "spirrow_mindwire" / "operator_lane") == []
    assert _source_files(REPO / "deploy" / "operator-lane") == []
    assert not (REPO / "deploy" / "lib" / "OperatorLane.ps1").exists()


def test_operator_lane_cli_entry_point_is_gone() -> None:
    # ``python -m spirrow_mindwire.operator_lane pass`` was the scheduled caller's entry point.
    spec = importlib.util.find_spec("spirrow_mindwire.operator_lane.__main__")
    assert spec is None or spec.origin is None or not Path(spec.origin).exists()


def test_scheduled_wrapper_does_not_invoke_operator_lane() -> None:
    wrapper = (REPO / "deploy" / "run-conductor-scheduled.ps1").read_text(encoding="utf-8")
    assert _CALLER_RE.search(wrapper) is None


def test_no_deploy_script_or_source_module_calls_operator_lane() -> None:
    roots = [REPO / "deploy", REPO / "src"]
    hits = [
        str(path.relative_to(REPO))
        for root in roots
        for path in root.rglob("*")
        if path.is_file()
        and path.suffix in {".ps1", ".psm1", ".py", ".toml", ".json", ".example", ".cmd", ".bat"}
        and "__pycache__" not in path.parts
        and _CALLER_RE.search(path.read_text(encoding="utf-8", errors="replace"))
    ]
    assert hits == []
