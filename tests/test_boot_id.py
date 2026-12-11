"""The host boot id on the claim line (T-session-board-recover-without-claim-store v3 Obj-2-1)."""

from __future__ import annotations

import sys

import pytest

from spirrow_mindwire.conductor.boot_id import BOOT_ID_UNKNOWN, boot_changed, read_boot_id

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
    ("logged", "current", "changed"),
    [
        (LINUX_ID, "0b6a4f9c-0000-4000-8000-000000000001", True),
        ("win:43", "win:44", True),
        (LINUX_ID, LINUX_ID, False),
        ("win:44", "win:44", False),
        (BOOT_ID_UNKNOWN, LINUX_ID, False),
        (LINUX_ID, BOOT_ID_UNKNOWN, False),
        (BOOT_ID_UNKNOWN, BOOT_ID_UNKNOWN, False),
        (None, LINUX_ID, False),
        (LINUX_ID, None, False),
        ("", LINUX_ID, False),
        (LINUX_ID, "  ", False),
    ],
)
def test_boot_changed_is_fail_closed(
    logged: str | None, current: str | None, changed: bool
) -> None:
    """Only two known, different ids prove a reboot; an unknown on either side never does."""
    assert boot_changed(logged, current) is changed
