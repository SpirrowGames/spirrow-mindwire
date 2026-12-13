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

Fail-closed (Einstein's condition, msg-11742): :func:`boot_changed` is ``True`` only when BOTH
values are known and differ; an unknown value on either side — the logged one or the current
one — is never evidence. Pinned by ``tests/test_boot_id.py::test_boot_changed_is_fail_closed``.

Whether the Windows value really tells two boots apart is not yet shown in this repository; the
dry-run that compares it (PR-B) must treat a Windows comparison as ``unproven`` until it is
(msg-11998 item 2). Recording it now costs nothing and makes rows claimed from here on
comparable later.
"""

from __future__ import annotations

import sys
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


def boot_changed(logged: str | None, current: str | None) -> bool:
    """``True`` only when both boot ids are known and differ (fail-closed, msg-11742).

    Pinned by ``tests/test_boot_id.py::test_boot_changed_is_fail_closed``.
    """
    known = [v for v in (logged, current) if v and v.strip() and v.strip() != BOOT_ID_UNKNOWN]
    if len(known) != 2:
        return False
    return known[0].strip() != known[1].strip()


__all__ = [
    "BOOT_ID_UNKNOWN",
    "LINUX_BOOT_ID_PATH",
    "WINDOWS_BOOT_ID_KEY",
    "WINDOWS_BOOT_ID_VALUE",
    "boot_changed",
    "read_boot_id",
]
