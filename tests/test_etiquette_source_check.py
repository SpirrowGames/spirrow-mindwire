import re

from spirrow_mindwire.decision_request.etiquette_source_check import (
    PINNED_SOURCE_SHA256,
    check_source,
)
from spirrow_mindwire.question_etiquette import DocUnavailable, LoadedDoc

SHA = "a" * 64


def _doc(sha: str) -> LoadedDoc:
    return LoadedDoc(commit="0123456789abcdef", sha256=sha, via="clone", text="x")


def test_only_match_passes() -> None:
    assert check_source(_doc(SHA), SHA).verdict == "match"
    assert check_source(_doc(SHA), SHA).ok
    drift = check_source(_doc("b" * 64), SHA)
    assert drift.verdict == "drift" and not drift.ok
    gone = check_source(DocUnavailable("clone missing"), SHA)
    assert gone.verdict == "unreadable" and not gone.ok
    assert "clone missing" in gone.detail


def test_stale_clone_read_is_still_compared_by_content() -> None:
    stale = LoadedDoc(commit="0" * 40, sha256=SHA, via="clone-stale", text="x", note="fetch failed")
    assert check_source(stale, SHA).verdict == "match"


def test_unpinned_is_unreadable_not_match() -> None:
    for loaded in (_doc(SHA), DocUnavailable("x")):
        result = check_source(loaded, None)
        assert result.verdict == "unreadable" and not result.ok


def test_pin_is_a_digest_and_a_different_digest_is_drift() -> None:
    # msg-13947 Obj-2-2: a valid digest other than the pin never passes. The pin's value
    # itself is not restated here (it moves with the source, together with the rule map).
    assert PINNED_SOURCE_SHA256 is not None
    assert re.fullmatch(r"[0-9a-f]{64}", PINNED_SOURCE_SHA256)
    other = ("0" if PINNED_SOURCE_SHA256[0] != "0" else "1") + PINNED_SOURCE_SHA256[1:]
    result = check_source(_doc(other), PINNED_SOURCE_SHA256)
    assert result.verdict == "drift" and not result.ok
    assert check_source(_doc(PINNED_SOURCE_SHA256), PINNED_SOURCE_SHA256).ok
