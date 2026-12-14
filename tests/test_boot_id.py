"""The host boot id on the claim line (T-session-board-recover-without-claim-store v3 Obj-2-1)."""

from __future__ import annotations

import sys
import uuid

import pytest

from spirrow_mindwire.conductor.boot_id import (
    BOOT_ID_UNKNOWN,
    parse_linux_boot_id,
    read_boot_id,
)

LINUX_ID = "6f1c2a1e-6b55-4c7e-9a43-0c3c6d3d9f10"


def _never() -> str | None:
    raise AssertionError("wrong reader")


def test_read_boot_id_by_platform() -> None:
    assert (
        read_boot_id(platform="linux", linux_reader=lambda: LINUX_ID + "\n", windows_reader=_never)
        == LINUX_ID
    )
    assert (
        read_boot_id(platform="win32", linux_reader=_never, windows_reader=lambda: "win:44")
        == "win:44"
    )
    assert read_boot_id(platform="darwin", linux_reader=_never, windows_reader=_never) == (
        BOOT_ID_UNKNOWN
    )


def _raise() -> str | None:
    raise OSError("no such file")


@pytest.mark.parametrize(
    "reader",
    [
        _raise,
        lambda: None,
        lambda: "",
        lambda: "   ",
        lambda: "two words",
        lambda: BOOT_ID_UNKNOWN,
        lambda: 44,
    ],
)
def test_read_boot_id_never_raises(reader: object) -> None:
    """Every failed or unusable read is ``unknown`` — on both platforms."""
    assert read_boot_id(platform="linux", linux_reader=reader) == BOOT_ID_UNKNOWN  # type: ignore[arg-type]
    assert read_boot_id(platform="win32", windows_reader=reader) == BOOT_ID_UNKNOWN  # type: ignore[arg-type]


def test_read_boot_id_real_host_reads_something_or_unknown() -> None:
    value = read_boot_id()
    assert value and not any(c.isspace() for c in value)
    if sys.platform == "win32":
        assert value == BOOT_ID_UNKNOWN or value.startswith("win:")


@pytest.mark.parametrize(
    ("value", "parsed"),
    [
        (LINUX_ID, uuid.UUID(LINUX_ID)),
        (LINUX_ID.upper(), uuid.UUID(LINUX_ID)),  # one uuid, two spellings: equal
        (LINUX_ID[:8], None),  # truncated
        (LINUX_ID[:-1], None),
        ("garbage", None),
        (BOOT_ID_UNKNOWN, None),
        ("win:44", None),
        ("", None),
        (None, None),
        (LINUX_ID.replace("-", ""), None),  # bare hex
        ("{" + LINUX_ID + "}", None),
        ("urn:uuid:" + LINUX_ID, None),
        (LINUX_ID + "\n", None),
        (" " + LINUX_ID, None),
        (LINUX_ID[:-1] + "g", None),
    ],
)
def test_parse_linux_boot_id(value: str | None, parsed: uuid.UUID | None) -> None:
    """Only the full 8-4-4-4-12 form is a Linux boot id (gate round 1 Obj-1, msg-12153 item 1)."""
    assert parse_linux_boot_id(value) == parsed
