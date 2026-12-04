"""Widened gate input through the review driver (design v3.6 R-1..R-3, v3.7 AC-7/AC-8).

The fake Lexora parse API answers through ``httpx.MockTransport``; the review calls go to the
driver tests' ``_FakeLexora``. ``k`` and the budget are injected, so nothing depends on real data.
"""

from __future__ import annotations

import logging

import httpx
import pytest
from test_pr_review_driver import _capture, _FakeGitHub, _FakeLexora, _pr

from spirrow_mindwire.github.client import CiState, CiStatus, ReviewEvent
from spirrow_mindwire.lexora.client import LexoraHTTPError
from spirrow_mindwire.naysayer.gate_input.capacity import (
    Confirmation,
    WidenedInputCapacityError,
    WidenedInputSettings,
)
from spirrow_mindwire.naysayer.gate_input.hunks import git_blob_sha
from spirrow_mindwire.naysayer.gate_input.syntax_client import SyntaxUnitsClient
from spirrow_mindwire.naysayer.pr_review import _MAX_DIFF_CHARS, NaysayerPrReviewDriver

pytestmark = pytest.mark.anyio

PATH = "big.py"
WIDTH = 99  # each line is WIDTH chars + "\n"


def _line(tag: str, i: int) -> str:
    return f"{tag}{i:06d} = '" + "a" * (WIDTH - 12) + "'"


def _fixture(changed: int, total: int) -> tuple[str, bytes]:
    """Raw U=3 diff changing lines 1..changed of a ``total``-line file, and the head content."""
    old = [_line("o", i) for i in range(1, total + 1)]
    new = [_line("n", i) for i in range(1, changed + 1)] + old[changed:]
    ctx = old[changed : changed + 3]
    body = [f"-{x}" for x in old[:changed]] + [f"+{x}" for x in new[:changed]]
    body += [f" {x}" for x in ctx]
    n = changed + len(ctx)
    raw = "\n".join(
        [
            f"diff --git a/{PATH} b/{PATH}",
            "index 1111111..2222222 100644",
            f"--- a/{PATH}",
            f"+++ b/{PATH}",
            f"@@ -1,{n} +1,{n} @@",
            *body,
        ]
    )
    return raw + "\n", ("\n".join(new) + "\n").encode()


class _WideGitHub(_FakeGitHub):
    def __init__(self, raw: str, head: bytes) -> None:
        super().__init__(diff=raw, ci=CiStatus(CiState.SUCCESS, "sha-wide", []))
        self._head = head

    async def fetch_compare_blob_shas(
        self, owner: str, repo: str, base_ref: str, head_sha: str
    ) -> dict[str, str]:
        return {PATH: git_blob_sha(self._head)}

    async def fetch_blob_bytes(self, owner: str, repo: str, sha: str) -> bytes:
        assert sha == git_blob_sha(self._head)
        return self._head


def _syntax_unparsed() -> SyntaxUnitsClient:
    # The parse service answers 503 (queue full): every file whole, then E-2.
    return SyntaxUnitsClient(
        "http://lexora.test", transport=httpx.MockTransport(lambda r: httpx.Response(503))
    )


def _settings(k: float) -> WidenedInputSettings:
    ev = Confirmation(True, "test evidence")
    return WidenedInputSettings(
        enabled=True, backstop=ev, calibration=ev, byte_bound=Confirmation(), k_calibrated=k
    )


def _user_text(lexora: _FakeLexora, i: int) -> str:
    return "\n".join(m.content or "" for m in lexora.calls[i][1] if m.role == "user")


async def test_ac7_widened_input_reaches_both_passes_in_full_at_k3() -> None:
    raw, head = _fixture(changed=600, total=2000)
    assert 100_000 < len(raw) < _MAX_DIFF_CHARS  # ~120k: under the review cap
    lexora = _FakeLexora(content="looks fine\n\nVERDICT: APPROVE")
    github = _WideGitHub(raw, head)
    _posted, post = _capture()
    driver = NaysayerPrReviewDriver(
        lexora=lexora, github=github, widened_input=_settings(3), syntax_client=_syntax_unparsed()
    )
    outcome = await driver.review(_pr(), post_critique=post)
    assert len(lexora.calls) == 2  # pass 1 and pass 2
    for i in range(2):
        text = _user_text(lexora, i)
        assert "[diff truncated]" not in text
        # The whole head file is in the input (whole-file fallback after the 503).
        assert _line("o", 2000) in text
        assert _line("n", 1) in text and "-" + _line("o", 1) in text
    assert len(_user_text(lexora, 0)) > _MAX_DIFF_CHARS  # not cut at 150k
    assert outcome.truncated is False
    assert github.submitted[0][1] is ReviewEvent.APPROVE


async def test_ac7_over_capacity_fails_before_any_call() -> None:
    raw, head = _fixture(changed=600, total=2000)
    lexora = _FakeLexora(content="looks fine\n\nVERDICT: APPROVE")
    github = _WideGitHub(raw, head)
    _posted, post = _capture()
    driver = NaysayerPrReviewDriver(
        lexora=lexora, github=github, widened_input=_settings(1), syntax_client=_syntax_unparsed()
    )
    with pytest.raises(WidenedInputCapacityError) as exc:
        await driver.review(_pr(), post_critique=post)
    assert exc.value.verdict.pass_name == "pass-1"
    assert lexora.calls == []  # never sent, never cut, never retried at U=3
    assert github.submitted == []


async def test_ac7_raw_diff_over_150k_keeps_the_truncation_path() -> None:
    raw, head = _fixture(changed=760, total=1000)
    assert len(raw) > _MAX_DIFF_CHARS
    lexora = _FakeLexora(content="looks fine\n\nVERDICT: APPROVE")
    github = _WideGitHub(raw, head)
    _posted, post = _capture()
    driver = NaysayerPrReviewDriver(
        lexora=lexora, github=github, widened_input=_settings(3), syntax_client=_syntax_unparsed()
    )
    outcome = await driver.review(_pr(), post_critique=post)
    assert outcome.truncated is True
    assert github.submitted[0][1] is ReviewEvent.REQUEST_CHANGES  # the existing force-RC


async def test_ac8_pass1_refusal_is_a_comment_hold() -> None:
    raw, head = _fixture(changed=10, total=50)
    lexora = _FakeLexora(raise_exc=LexoraHTTPError("context length exceeded", status_code=502))
    github = _WideGitHub(raw, head)
    posted, post = _capture()
    driver = NaysayerPrReviewDriver(
        lexora=lexora, github=github, widened_input=_settings(3), syntax_client=_syntax_unparsed()
    )
    outcome = await driver.review(_pr(), post_critique=post)
    assert len(lexora.calls) == 2  # pass 1 + pass 2 once each: no retry, no second review call
    assert [e for _, e, _ in github.submitted] == [ReviewEvent.COMMENT]
    assert outcome.verdict is ReviewEvent.COMMENT
    assert outcome.timed_out is True
    assert "VERDICT: COMMENT" in posted[0]
    assert "LexoraHTTPError" in posted[0]
    assert "not a fix request" in posted[0].lower()


async def test_switch_off_keeps_u3_and_still_logs_prompt_bytes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    raw, head = _fixture(changed=10, total=50)
    lexora = _FakeLexora(raise_exc=LexoraHTTPError("bad gateway", status_code=502))
    github = _WideGitHub(raw, head)
    _posted, post = _capture()
    driver = NaysayerPrReviewDriver(lexora=lexora, github=github)
    with caplog.at_level(logging.INFO), pytest.raises(LexoraHTTPError):
        # Switch off: R-3 does not apply; a non-timeout error stays fail-loud as before.
        await driver.review(_pr(), post_critique=post)
    assert _user_text(lexora, 0).count(_line("o", 50)) == 0  # U=3 only: no whole file
    lines = [r.getMessage() for r in caplog.records if "gate prompt size" in r.getMessage()]
    assert len(lines) == 1
    assert "input=u3" in lines[0] and "pass1_bytes=" in lines[0] and "trace_id=" in lines[0]
