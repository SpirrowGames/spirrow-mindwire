"""D1 of T-enforce-develop-branch-flow-all-repos: ``gh pr create`` targets develop, fail-closed.

Bohr msg-11656 §D1 (unchanged through v0.8, Einstein go msg-11673): a PR goes to ``--base
develop``; ``--base main`` is admitted only for a release PR (head ``develop`` or
``release/<name>``); a missing develop is its own class and never a fallback to main.
"""

from __future__ import annotations

import pytest

from spirrow_mindwire import gh_write_guard as g

R = "-R github.com/o/r"
H = "<<'EOF'\nbody\nEOF"
FULL = g.GitSnapshot(
    origin=("o", "r"), refs=frozenset({"main", "develop", "feature/x", "release/1.2"})
)
NO_DEVELOP = g.GitSnapshot(origin=("o", "r"), refs=frozenset({"main", "feature/x"}))


def _create(head: str, base: str) -> str:
    return f"gh pr create {R} --head {head} --base {base} -t t --body-file - {H}"


def _key(cmd: str, snap: g.GitSnapshot) -> str | None:
    allowed, reason = g.decide(cmd, snap)
    if allowed:
        return None
    assert reason is not None
    found = [k for k in g.B_CLASSES if f"[{k}]" in reason]
    return found[0] if found else "other"


def test_feature_pr_to_develop_is_allowed() -> None:
    assert _key(_create("feature/x", "develop"), FULL) is None


@pytest.mark.parametrize("head", ["develop", "release/1.2"])
def test_release_pr_to_main_is_allowed(head: str) -> None:
    assert _key(_create(head, "main"), FULL) is None


@pytest.mark.parametrize("head", ["feature/x", "main"])
def test_non_release_pr_to_main_is_denied(head: str) -> None:
    assert _key(_create(head, "main"), FULL) == "gh_base_not_develop"


def test_any_other_base_is_denied() -> None:
    assert _key(_create("feature/x", "release/1.2"), FULL) == "gh_base_not_develop"
    assert _key(_create("develop", "feature/x"), FULL) == "gh_base_not_develop"


def test_develop_missing_is_its_own_class_and_never_falls_back() -> None:
    assert _key(_create("feature/x", "develop"), NO_DEVELOP) == "gh_develop_missing"
    # main is still refused for a feature head, so the fallback the thread found is closed
    assert _key(_create("feature/x", "main"), NO_DEVELOP) == "gh_base_not_develop"


def test_a_second_base_cannot_smuggle_main_in() -> None:
    cmd = f"gh pr create {R} --head feature/x --base develop --base main -t t --body-file - {H}"
    # a repeated option is already refused by the shape check; D1 would refuse it too
    assert _key(cmd, FULL) is not None
    assert g._pr_create_base_key(["feature/x"], ["develop", "main"], FULL) == "gh_base_not_develop"


def test_d1_texts_tell_what_to_do_and_never_say_fall_back() -> None:
    missing = g.deny_text("gh_develop_missing", g.FAMILY_PR_ISSUE)
    assert missing.startswith("L-p denied this gh call [gh_develop_missing]: ")
    assert "Do not fall back to main" in missing
    assert "HUMAN-TASK: <owner/repo> に main の先端から develop を作る" in missing
    assert "`TIER-C-CHECK: none`" in missing and "`NEXT: human`" in missing
    base = g.deny_text("gh_base_not_develop", g.FAMILY_PR_ISSUE)
    assert base.startswith("L-p denied this gh call [gh_base_not_develop]: ")
    assert "`--base develop`" in base
    for text in (missing, base):
        assert text == g.deny_text(text[text.index("[") + 1 : text.index("]")], g.FAMILY_API)


def test_prompt_states_the_base_rule() -> None:
    assert "The base is `develop`" in g.P1_PROMPT_BLOCK
    assert "never" in g.P1_PROMPT_BLOCK and "fall back to main" in g.P1_PROMPT_BLOCK
