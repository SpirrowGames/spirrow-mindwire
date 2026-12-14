"""The host's boot identity, for the claim log line (T-session-board-recover-without-claim-store).

Design v3 msg-11741 Obj-2-1, go msg-11742, scope confirmed msg-11998 / go of 2026-12-11. A run
is shown to have ended when the claim line that started it carries a known boot id that differs
from this host's current one: both values come from the same host and change on every boot, so
no clock enters the comparison.

* Linux: ``/proc/sys/kernel/random/boot_id`` (a random uuid the kernel draws at boot).
* Windows: the REG_DWORD ``BootId`` under
  ``HKLM\\SYSTEM\\CurrentControlSet\\Control\\Session Manager\\Memory Management\\
  PrefetchParameters``.
* Anything else, or a read that fails or yields nothing: :data:`BOOT_ID_UNKNOWN`.

Fail-closed (Einstein's condition, msg-11742): only two values that both parse as Linux boot
uuids (:func:`parse_linux_boot_id`) and differ as uuids are evidence of a reboot; the comparison
lives in ``session_board_without_record.run_ended_verdict``. An unknown, malformed or truncated
value on either side — the logged one or the current one — is never evidence (gate round 1
Obj-1 / ruling msg-12153 item 1). Pinned by ``tests/test_boot_id.py::test_parse_linux_boot_id``.

Whether the Windows value really tells two boots apart is not yet shown in this repository; the
dry-run that compares it (PR-B) must treat a Windows comparison as ``unproven`` until it is
(msg-11998 item 2). Recording it now costs nothing and makes rows claimed from here on
comparable later.
"""

from __future__ import annotations

import re
import sys
import uuid
from collections.abc import Callable
from pathlib import Path

#: Written on the claim line when the boot id could not be read.
BOOT_ID_UNKNOWN = "unknown"

LINUX_BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")
WINDOWS_BOOT_ID_KEY = (
    r"SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management\PrefetchParameters"
)
WINDOWS_BOOT_ID_VALUE = "BootId"


def _read_linux() -> str | None:
    return LINUX_BOOT_ID_PATH.read_text(encoding="ascii").strip() or None


def _read_windows() -> str | None:
    import winreg  # type: ignore[import-not-found,unused-ignore]

    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, WINDOWS_BOOT_ID_KEY) as key:  # type: ignore[attr-defined,unused-ignore]
        value, kind = winreg.QueryValueEx(key, WINDOWS_BOOT_ID_VALUE)  # type: ignore[attr-defined,unused-ignore]
    if kind != winreg.REG_DWORD or not isinstance(value, int):  # type: ignore[attr-defined,unused-ignore]
        return None
    return f"win:{value}"


def read_boot_id(
    *,
    platform: str | None = None,
    linux_reader: Callable[[], str | None] = _read_linux,
    windows_reader: Callable[[], str | None] = _read_windows,
) -> str:
    """This host's boot id, or :data:`BOOT_ID_UNKNOWN`. Never raises.

    The Windows value is prefixed ``win:`` so it can never equal a Linux uuid. A value holding
    whitespace is rejected (it would break the ``key=value`` log line). Pinned by
    ``tests/test_boot_id.py::test_read_boot_id_never_raises`` and
    ``::test_read_boot_id_by_platform``.
    """
    plat = sys.platform if platform is None else platform
    if plat.startswith("linux"):
        reader = linux_reader
    elif plat == "win32":
        reader = windows_reader
    else:
        return BOOT_ID_UNKNOWN
    try:
        value = reader()
    except Exception:
        return BOOT_ID_UNKNOWN
    if not isinstance(value, str):
        return BOOT_ID_UNKNOWN
    value = value.strip()
    if not value or value == BOOT_ID_UNKNOWN or any(c.isspace() for c in value):
        return BOOT_ID_UNKNOWN
    return value


_LINUX_BOOT_ID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


def parse_linux_boot_id(value: str | None) -> uuid.UUID | None:
    """``value`` as a Linux boot uuid, or ``None``.

    Only the full hyphenated 8-4-4-4-12 form is accepted (no braces, no ``urn:uuid:``, no bare
    hex, no surrounding whitespace, nothing truncated); ``unknown`` and ``win:`` values are
    ``None``. Hex case is not significant, so two spellings of one uuid parse equal and never
    look like a reboot. Pinned by ``tests/test_boot_id.py::test_parse_linux_boot_id``.
    """
    if not isinstance(value, str) or _LINUX_BOOT_ID_RE.fullmatch(value) is None:
        return None
    return uuid.UUID(value)


__all__ = [
    "BOOT_ID_UNKNOWN",
    "LINUX_BOOT_ID_PATH",
    "WINDOWS_BOOT_ID_KEY",
    "WINDOWS_BOOT_ID_VALUE",
    "parse_linux_boot_id",
    "read_boot_id",
]
