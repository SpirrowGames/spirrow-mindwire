"""D-3j — the checks before every etiquette send, and the stop latch."""

from __future__ import annotations

import errno
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.config import DeciderTierCConfig
from spirrow_mindwire.decider.etiquette_guard import (
    EtiquetteHalt,
    PassRecord,
    SendRefusal,
    check_before_send,
)

_OK = PassRecord(tier="light", backend="light")


def _check(halt: EtiquetteHalt, **over: Any) -> SendRefusal | None:
    kw: dict[str, Any] = {
        "halt": halt,
        "tier": "light",
        "calibrating": False,
        "pass_record": _OK,
        "canonical_available": True,
        "inference_in_flight": False,
    }
    kw.update(over)
    return check_before_send(**kw)


@pytest.fixture
def halt(tmp_path: Path) -> EtiquetteHalt:
    return EtiquetteHalt(tmp_path / "state" / "etiquette_halt.json")


def test_production_sends_when_every_condition_holds(halt: EtiquetteHalt) -> None:
    assert _check(halt) is None


@pytest.mark.parametrize(
    ("over", "refusal"),
    [
        ({"tier": ""}, SendRefusal.UNKNOWN_TIER),
        ({"tier": "medium"}, SendRefusal.UNKNOWN_TIER),
        ({"pass_record": None}, SendRefusal.NOT_ENABLED),
        ({"pass_record": PassRecord("light", "deep")}, SendRefusal.NOT_ENABLED),
        ({"pass_record": PassRecord("heavy", "deep")}, SendRefusal.NOT_ENABLED),
        ({"calibrating": True}, SendRefusal.NOT_ENABLED),
        ({"canonical_available": False}, SendRefusal.CANONICAL_UNAVAILABLE),
        ({"inference_in_flight": True}, SendRefusal.INFERENCE_IN_FLIGHT),
    ],
)
def test_each_condition_refuses(
    halt: EtiquetteHalt, over: dict[str, Any], refusal: SendRefusal
) -> None:
    assert _check(halt, **over) is refusal


def test_calibration_sends_only_after_the_record_is_withdrawn(halt: EtiquetteHalt) -> None:
    assert _check(halt, calibrating=True, pass_record=None) is None


def test_unknown_tier_refuses_in_calibration_too(halt: EtiquetteHalt) -> None:
    assert _check(halt, tier="", calibrating=True, pass_record=None) is SendRefusal.UNKNOWN_TIER


def test_mismatch_on_a_stops_b_in_the_same_tick(halt: EtiquetteHalt) -> None:
    assert _check(halt) is None  # request A goes out
    assert halt.trip("backend_name_mismatch") is True
    assert halt.flag_path.exists()
    assert _check(halt) is SendRefusal.HALTED_IN_PROCESS  # request B does not


def test_unwritable_flag_still_latches(tmp_path: Path) -> None:
    blocker = tmp_path / "state"
    blocker.write_text("not a directory", encoding="utf-8")
    halt = EtiquetteHalt(blocker / "etiquette_halt.json")
    assert halt.trip("backend_type_mismatch") is False
    assert halt.latched
    assert _check(halt) is SendRefusal.HALTED_IN_PROCESS


def test_flag_written_by_another_process_stops_the_next_send(halt: EtiquetteHalt) -> None:
    assert _check(halt) is None
    other = EtiquetteHalt(halt.flag_path)
    other.trip("late_mismatch")
    assert _check(halt) is SendRefusal.HALT_FLAG_PRESENT


def test_etiquette_tier_defaults_to_off_and_is_closed() -> None:
    assert DeciderTierCConfig().etiquette_tier == ""
    assert DeciderTierCConfig(etiquette_tier="heavy").etiquette_tier == "heavy"
    with pytest.raises(ValueError):
        DeciderTierCConfig(etiquette_tier="deep")  # type: ignore[arg-type]


def test_fresh_instance_with_regular_file_blocker_is_halted(tmp_path: Path) -> None:
    """A regular file where ``state`` should be: a fresh, unlatched instance must still refuse."""
    blocker = tmp_path / "state"
    blocker.write_text("not a directory", encoding="utf-8")
    fresh = EtiquetteHalt(blocker / "etiquette_halt.json")
    assert not fresh.latched
    assert fresh.flag_present()
    assert _check(fresh) is SendRefusal.HALT_FLAG_PRESENT


def test_flag_stat_error_is_halted(halt: EtiquetteHalt, monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(self: Path, *a: object, **k: object) -> object:
        raise PermissionError(13, "denied")

    monkeypatch.setattr(Path, "stat", denied)
    assert halt.flag_present()


def test_missing_state_dir_is_genuine_absence(halt: EtiquetteHalt) -> None:
    assert not halt.flag_path.parent.exists()
    assert not halt.flag_present()


def test_tier_vocabulary_matches_the_backend_table() -> None:
    import typing

    from spirrow_mindwire.decider.etiquette_backend import TIER_BACKENDS

    annotation = DeciderTierCConfig.model_fields["etiquette_tier"].annotation
    assert set(typing.get_args(annotation)) - {""} == set(TIER_BACKENDS)


# Errors treated as a symlink capability or permission limitation of the test
# environment, so the test is skipped. EACCES/EPERM can also come from a
# directory-specific permission on a symlink-capable host; that is accepted as a
# restricted environment too. Any other setup failure (EIO, ENOSPC, ...)
# propagates so it fails the test instead of skipping it
# (tests/test_etiquette_guard.py::test_symlink_helper_propagates_unexpected_setup_errors).
_SYMLINK_UNSUPPORTED_ERRNOS = frozenset({errno.EPERM, errno.EACCES, errno.ENOSYS, errno.EOPNOTSUPP})
# ERROR_PRIVILEGE_NOT_HELD: Windows without the symlink privilege.
_SYMLINK_UNSUPPORTED_WINERRORS = frozenset({1314})


def _symlink_or_skip(link: Path, target: Path, *, is_dir: bool) -> None:
    try:
        link.symlink_to(target, target_is_directory=is_dir)
    except NotImplementedError as exc:
        pytest.skip(f"symlinks unavailable here: {exc}")
    except OSError as exc:
        if (
            getattr(exc, "winerror", None) in _SYMLINK_UNSUPPORTED_WINERRORS
            or exc.errno in _SYMLINK_UNSUPPORTED_ERRNOS
        ):
            pytest.skip(f"symlinks unavailable here: {exc}")
        raise


def test_dangling_state_symlink_is_halted(tmp_path: Path) -> None:
    _symlink_or_skip(tmp_path / "state", tmp_path / "missing-dir", is_dir=True)
    fresh = EtiquetteHalt(tmp_path / "state" / "etiquette_halt.json")
    assert fresh.flag_present()
    assert _check(fresh) is SendRefusal.HALT_FLAG_PRESENT


def test_dangling_flag_symlink_is_halted(tmp_path: Path) -> None:
    (tmp_path / "state").mkdir()
    flag = tmp_path / "state" / "etiquette_halt.json"
    _symlink_or_skip(flag, tmp_path / "missing-file", is_dir=False)
    assert EtiquetteHalt(flag).flag_present()


def test_resolvable_state_symlink_is_supported(tmp_path: Path) -> None:
    (tmp_path / "real-state").mkdir()
    _symlink_or_skip(tmp_path / "state", tmp_path / "real-state", is_dir=True)
    fresh = EtiquetteHalt(tmp_path / "state" / "etiquette_halt.json")
    assert not fresh.flag_present()
    assert fresh.trip("mismatch") is True
    assert EtiquetteHalt(fresh.flag_path).flag_present()


def test_symlink_helper_propagates_unexpected_setup_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _eio(self: Path, target: Path, target_is_directory: bool = False) -> None:
        raise OSError(errno.EIO, "injected I/O error")

    monkeypatch.setattr(Path, "symlink_to", _eio)
    with pytest.raises(OSError) as info:
        _symlink_or_skip(tmp_path / "state", tmp_path / "missing-dir", is_dir=True)
    assert info.value.errno == errno.EIO
