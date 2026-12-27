"""Build :class:`EtiquetteDeps` for the Conductor's ``etiquette_deps`` factory (step 2).

Spec: thread T-question-etiquette-obligations-and-jev — msg-14360 (factory) and Einstein's
advisories 1-2 on it. Lifetimes differ on purpose (pinned by tests/test_etiquette_factory.py::
test_failed_fetch_shared_within_tick and ::test_runner_and_halt_survive_calls):

* the canonical text is fetched at most once per tick key through :class:`CanonicalPerTick`,
  and a failed fetch is shared by the whole tick too (no re-fetch per hook call);
* the runner and its :class:`EtiquetteHalt` are built once per process and reused, so a latch
  set earlier is not reset by a later call; the halt's flag file carries a stop across ticks.

Any missing input (no canonical text, no inference function, an unreadable pass record raises)
gives ``None`` or a deps whose canonical is ``None`` — D-3b row 3, existing delivery kept
(tests/test_etiquette_factory.py::test_no_infer_gives_none_without_fetch).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Hashable
from pathlib import Path

from ..question_etiquette import CanonicalDocSource, LoadedDoc
from .etiquette_calibration import CALIBRATION_RECORD_FILENAME
from .etiquette_canonical import CanonicalPerTick, CanonicalText
from .etiquette_guard import PassRecord
from .etiquette_runner import EtiquetteRunner
from .etiquette_stage import EtiquetteDeps, Infer

logger = logging.getLogger(__name__)


def canonical_fetch(source: CanonicalDocSource) -> Callable[[], CanonicalText | None]:
    """Adapt ``load_text`` to :class:`CanonicalPerTick`: anything but a loaded doc is ``None``."""

    def fetch() -> CanonicalText | None:
        loaded = source.load_text()
        if not isinstance(loaded, LoadedDoc):
            logger.warning("etiquette canonical unavailable: %s", getattr(loaded, "reason", ""))
            return None
        return CanonicalText(commit=loaded.commit, sha256=loaded.sha256, text=loaded.text)

    return fetch


def load_pass_record(data_dir: Path) -> PassRecord | None:
    """The published calibration record's ``{tier, backend}``; absent or malformed is ``None``."""
    path = data_dir / CALIBRATION_RECORD_FILENAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        logger.warning("etiquette pass record unreadable: %s", path, exc_info=True)
        return None
    if not isinstance(data, dict):
        return None
    tier, backend = data.get("tier"), data.get("backend")
    if not isinstance(tier, str) or not isinstance(backend, str) or not tier or not backend:
        return None
    return PassRecord(tier=tier, backend=backend)


class EtiquetteDepsFactory:
    """The zero-argument callable the Conductor calls once per hook call."""

    def __init__(
        self,
        *,
        tierc_mode: str,
        tier: str,
        runner: EtiquetteRunner,
        canonical: CanonicalPerTick,
        infer: Infer | None,
        pass_record: Callable[[], PassRecord | None],
        tick_key: Callable[[], Hashable],
    ) -> None:
        self._tierc_mode = tierc_mode
        self._tier = tier
        self._runner = runner
        self._canonical = canonical
        self._infer = infer
        self._pass_record = pass_record
        self._tick_key = tick_key

    def __call__(self) -> EtiquetteDeps | None:
        if self._infer is None:
            # No inference function wired: row 3 without touching the canonical source.
            return None
        return EtiquetteDeps(
            tierc_mode=self._tierc_mode,
            tier=self._tier,
            runner=self._runner,
            infer=self._infer,
            canonical=self._canonical.get(self._tick_key()),
            pass_record=self._pass_record(),
        )
