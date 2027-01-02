"""The PR-gate gatherer: bare repository -> verified head -> selection -> spans (PR 1b wiring).

T-naysayer-reads-the-repo-read-only, Bohr msg-15916 / msg-15918, Einstein go msg-15919. The
driver hands over the FULL PR diff against the base (the ``diff`` that goes into
``_make_diff_view``, before any shortening — never ``view.text`` nor a later-round interdiff)
together with the ``.naysayer-ignore`` test, as :class:`GatherInput`. Everything else is read
from the verified PR head in the bare repository. Any failure returns ``None``, which the attach
stage records as ``reason=gather_failed`` and the review goes on with today's prompt
(``tests/test_naysayer_gather_pr.py::test_head_mismatch_is_gather_failed``).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from spirrow_mindwire.naysayer import attach as at
from spirrow_mindwire.naysayer.bare_repository import BareRepositoryError, Git, prepare_pr_head
from spirrow_mindwire.naysayer.gather_select import GatherError, select_spans
from spirrow_mindwire.naysayer.repo_read import (
    RepoReadConfigError,
    RepoReader,
    RepoReadGitError,
    RepoSource,
    git_runner,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class GatherInput:
    """What the driver passes: the full PR diff and whether a path survives the ignore rules."""

    diff: str
    eligible: Callable[[str], bool]


def make_pr_gatherer(
    data_dir: Path, *, git: Git | None = None
) -> Callable[[str, str, GatherInput], at.Gathered | None]:
    """The gatherer ``attach_settings_from`` builds for both driver entry points."""

    def gather(pr: str, head: str, inp: GatherInput) -> at.Gathered | None:
        try:
            git_dir = prepare_pr_head(data_dir, pr, head, git)
            reader = RepoReader([RepoSource("head", git_dir, head)])
            notes: list[at.NotAttached] = []
            reqs = select_spans(
                inp.diff,
                sha=head,
                read_lines=lambda p: reader.pinned_lines("head", p),
                run=git_runner(git_dir),
                eligible=inp.eligible,
                not_attached=notes,
            )
            got = at.gather_spans(reader, reqs)
            got.not_attached[:0] = notes
            return got
        except BareRepositoryError as exc:
            logger.warning("naysayer-attach gather failed: pr=%s reason=%s", pr, exc.reason)
        except (GatherError, RepoReadConfigError, RepoReadGitError, ValueError) as exc:
            logger.warning("naysayer-attach gather failed: pr=%s error=%s", pr, type(exc).__name__)
        return None

    return gather
