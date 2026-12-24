"""D-3l — the calibration lock (A26, A28), revoking the previous record, and publishing."""

from __future__ import annotations

import errno
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.decider import etiquette_calibration as cal
from spirrow_mindwire.decider.etiquette_guard import EtiquetteHalt

needs_flock = pytest.mark.skipif(sys.platform == "win32", reason="flock exists only off Windows")

_CHILD = """
import sys
from pathlib import Path
from spirrow_mindwire.decider import etiquette_calibration as cal
try:
    with cal.calibration_lock(Path(sys.argv[1])):
        print("ACQUIRED")
except cal.CalibrationNotStartedError as exc:
    print(exc.refusal.value)
"""


@needs_flock
def test_second_process_is_refused_as_busy(tmp_path: Path) -> None:
    with cal.calibration_lock(tmp_path):
        out = subprocess.run(
            [sys.executable, "-c", _CHILD, str(tmp_path)],
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
    assert out.stdout.strip() == cal.CalibrationRefusal.BUSY.value


@needs_flock
def test_lock_is_free_again_after_release(tmp_path: Path) -> None:
    with cal.calibration_lock(tmp_path):
        pass
    out = subprocess.run(
        [sys.executable, "-c", _CHILD, str(tmp_path)],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    assert out.stdout.strip() == "ACQUIRED"


@needs_flock
def test_lock_file_is_kept_after_release(tmp_path: Path) -> None:
    with cal.calibration_lock(tmp_path):
        pass
    assert (tmp_path / cal.CALIBRATION_LOCK_FILENAME).is_file()


@needs_flock
def test_lock_error_other_than_contention_is_its_own_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib

    fcntl: Any = importlib.import_module("fcntl")

    def no_locks(*_: object) -> None:
        raise OSError(errno.ENOLCK, "no locks available")

    monkeypatch.setattr(fcntl, "flock", no_locks)
    with pytest.raises(cal.CalibrationNotStartedError) as info, cal.calibration_lock(tmp_path):
        pytest.fail("the body must not run")
    assert info.value.refusal is cal.CalibrationRefusal.LOCK_ERROR


def test_without_flock_calibration_does_not_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "fcntl", None)
    with pytest.raises(cal.CalibrationNotStartedError) as info, cal.calibration_lock(tmp_path):
        pytest.fail("the body must not run")
    assert info.value.refusal is cal.CalibrationRefusal.FLOCK_UNAVAILABLE


def test_revoke_absent_record_is_a_normal_start(tmp_path: Path) -> None:
    assert cal.revoke_previous_record(tmp_path) is None
    assert list(tmp_path.iterdir()) == []


def test_revoke_renames_an_existing_record(tmp_path: Path) -> None:
    record = tmp_path / cal.CALIBRATION_RECORD_FILENAME
    record.write_text("{}", encoding="utf-8")
    now = datetime(2026, 12, 24, 16, 0, 0, tzinfo=UTC)
    moved = cal.revoke_previous_record(tmp_path, now=now)
    assert moved is not None
    assert moved.name == "etiquette_calibration.json.revoked-20261224T160000Z"
    assert moved.read_text(encoding="utf-8") == "{}"
    assert not record.exists()


def test_revoke_permission_error_refuses_to_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / cal.CALIBRATION_RECORD_FILENAME).write_text("{}", encoding="utf-8")

    def denied(*_: object) -> None:
        raise PermissionError(errno.EACCES, "denied")

    monkeypatch.setattr(os, "rename", denied)
    with pytest.raises(cal.CalibrationNotStartedError) as info:
        cal.revoke_previous_record(tmp_path)
    assert info.value.refusal is cal.CalibrationRefusal.REVOKE_FAILED


def _halt(tmp_path: Path) -> EtiquetteHalt:
    return EtiquetteHalt(tmp_path / "state" / "etiquette_halt.json")


def test_publish_writes_the_record_when_not_halted(tmp_path: Path) -> None:
    assert cal.publish_record(tmp_path, _halt(tmp_path), {"tier": "light", "backend": "light"})
    text = (tmp_path / cal.CALIBRATION_RECORD_FILENAME).read_text(encoding="utf-8")
    assert '"backend": "light"' in text
    assert not (tmp_path / "etiquette_calibration.json.tmp").exists()


def test_publish_refused_when_the_latch_is_set(tmp_path: Path) -> None:
    halt = _halt(tmp_path)
    halt.trip("mismatch during calibration")
    assert not cal.publish_record(tmp_path, halt, {"tier": "light"})
    assert not (tmp_path / cal.CALIBRATION_RECORD_FILENAME).exists()


def test_publish_refused_when_another_process_wrote_the_flag(tmp_path: Path) -> None:
    halt = _halt(tmp_path)
    halt.flag_path.parent.mkdir(parents=True)
    halt.flag_path.write_text('{"reason": "other process"}', encoding="utf-8")
    assert not cal.publish_record(tmp_path, halt, {"tier": "light"})
    assert not (tmp_path / cal.CALIBRATION_RECORD_FILENAME).exists()
