"""PR-gate #708 obj 7 / 12: the fd-2 counter of the M-9h harness.

Thread T-agent-context-redaction-and-post-chokepoint. A reader failure or an unfinished reader is
unobserved (``captured`` 0), never an observed absence; the count streams with a bounded suffix.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "m9e_session_harness", ROOT / "scripts" / "m9e_session_harness.py"
)
assert _spec and _spec.loader
hm: Any = importlib.util.module_from_spec(_spec)
sys.modules["m9e_session_harness"] = hm
_spec.loader.exec_module(hm)

NEEDLE = b"background tasks were running and are now stopped"


@pytest.mark.parametrize("split", [1, 7, len(NEEDLE) - 1, len(NEEDLE), 65536])
def test_stream_count_counts_matches_split_across_chunks(split: int) -> None:
    data = b"x" * 5 + NEEDLE + b"\n" + NEEDLE + NEEDLE + b"tail"
    st = hm._StreamCount(NEEDLE)
    for i in range(0, len(data), split):
        st.feed(data[i : i + split])
    assert st.count == 3
    assert st.nbytes == len(data)
    assert len(st.tail) < len(NEEDLE)


def test_stream_count_never_counts_a_match_twice() -> None:
    st = hm._StreamCount(b"aa")
    for ch in b"aaa":
        st.feed(bytes([ch]))
    assert st.count == 1  # non-overlapping, as bytes.count on the whole stream


def test_clean_eof_is_captured() -> None:
    seen: dict[str, int] = {}
    with hm.fd2_text_count(NEEDLE.decode(), seen):
        os.write(2, NEEDLE + b"\n")
    assert seen["captured"] == 1 and seen["count"] == 1


def test_reader_failure_is_not_an_observed_absence(monkeypatch: pytest.MonkeyPatch) -> None:
    real_read = os.read

    def failing_read(fd: int, n: int) -> bytes:
        if fd != 0 and n == 65536:
            raise OSError("injected read failure")
        return real_read(fd, n)

    monkeypatch.setattr(hm.os, "read", failing_read)
    seen: dict[str, int] = {}
    with hm.fd2_text_count(NEEDLE.decode(), seen):
        pass
    assert seen["captured"] == 0
