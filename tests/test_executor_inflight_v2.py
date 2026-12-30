"""Inflight store v2 (design v5 §5, T-adr23-unit5-parallel-dispatch-configurable-n)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.executor_pool.remote import (
    INFLIGHT_FILENAME,
    InflightEntry,
    InflightRemote,
    InflightStore,
)


def _rec(request_id: str = "r1", project: str = "p1", role: str = "implementer") -> InflightRemote:
    return InflightRemote(
        request_id=request_id,
        project=project,
        thread_id="T-x",
        executor="host-a",
        tag="executor/v1",
        handoff_msg_id="msg-1",
        author="Heisenberg",
        role=role,
        state="sent",
    )


def _write(tmp_path: Path, body: object) -> None:
    (tmp_path / INFLIGHT_FILENAME).write_text(json.dumps(body), encoding="utf-8")


def test_missing_file_and_v1_null_read_as_empty(tmp_path: Path) -> None:
    store = InflightStore(tmp_path)
    assert store.load_all() == []
    _write(tmp_path, {"version": 1, "inflight": None})
    assert store.load_all() == []


def test_v1_single_record_reads_as_role_1(tmp_path: Path) -> None:
    store = InflightStore(tmp_path)
    store.save(_rec())  # the v1 form, no instance_id (Obj-4-1)
    assert store.load_all() == [InflightEntry("implementer-1", _rec())]


def test_n1_v1_form_is_byte_identical(tmp_path: Path) -> None:
    old, new = tmp_path / "old", tmp_path / "new"
    InflightStore(old).save(_rec())
    InflightStore(new).save_all([InflightEntry("implementer-1", _rec())], max_inflight_turns=1)
    assert (old / INFLIGHT_FILENAME).read_bytes() == (new / INFLIGHT_FILENAME).read_bytes()
    InflightStore(old).save(None)
    InflightStore(new).save_all([], max_inflight_turns=1)
    assert (old / INFLIGHT_FILENAME).read_bytes() == (new / INFLIGHT_FILENAME).read_bytes()


def test_v2_round_trip(tmp_path: Path) -> None:
    store = InflightStore(tmp_path)
    entries = [
        InflightEntry("implementer-1", _rec("r1", "p1")),
        InflightEntry("implementer-2", _rec("r2", "p2")),
    ]
    store.save_all(entries, max_inflight_turns=2)
    assert json.loads((tmp_path / INFLIGHT_FILENAME).read_text())["version"] == 2
    assert store.load_all() == entries


def test_shrink_keeps_instance_id_across_reload(tmp_path: Path) -> None:
    # Obj-3-2: N=2 -> 1, implementer-1 finishes, implementer-2 remains.
    store = InflightStore(tmp_path)
    store.save_all(
        [
            InflightEntry("implementer-1", _rec("r1", "p1")),
            InflightEntry("implementer-2", _rec("r2", "p2")),
        ],
        max_inflight_turns=2,
    )
    remaining = [e for e in store.load_all() if e.record.request_id != "r1"]
    store.save_all(remaining, max_inflight_turns=1)
    assert json.loads((tmp_path / INFLIGHT_FILENAME).read_text())["version"] == 2
    assert store.load_all() == [InflightEntry("implementer-2", _rec("r2", "p2"))]


def _v2(*items: dict[str, Any]) -> dict[str, Any]:
    return {"version": 2, "inflight": list(items)}


def _item(
    request_id: str = "r1", project: str = "p1", iid: object = "implementer-1"
) -> dict[str, Any]:
    from dataclasses import asdict

    body = asdict(_rec(request_id, project))
    if iid is not None:
        body["instance_id"] = iid
    return body


@pytest.mark.parametrize(
    "body",
    [
        {"version": 3, "inflight": []},
        {"version": 2, "inflight": None},
        {"version": 2},
        _v2(_item("r1", "p1", "implementer-1"), _item("r1", "p2", "implementer-2")),
        _v2(_item("r1", "p1", "implementer-1"), _item("r2", "p2", "implementer-1")),
        _v2(_item("r1", "p1", "implementer-1"), _item("r2", "p1", "implementer-2")),
        _v2(_item(iid=None)),
        _v2(_item(iid="reviewer-1")),
        _v2(_item(iid="implementer-0")),
        _v2(_item(iid="implementer-01")),
        _v2(_item(iid="implementer-x")),
        _v2({**_item(), "state": "bogus"}),
        _v2({**_item(), "acked": "false"}),
    ],
)
def test_v2_duplicates_and_bad_records_raise(tmp_path: Path, body: dict[str, Any]) -> None:
    _write(tmp_path, body)
    with pytest.raises(ValueError):
        InflightStore(tmp_path).load_all()


def test_number_above_current_n_is_valid(tmp_path: Path) -> None:
    # Obj-2-2: a record numbered before N was lowered stays valid.
    _write(tmp_path, _v2(_item(iid="implementer-3")))
    assert [e.instance_id for e in InflightStore(tmp_path).load_all()] == ["implementer-3"]


def test_v1_malformed_record_still_raises(tmp_path: Path) -> None:
    _write(tmp_path, {"version": 1, "inflight": {**_item(iid=None), "delivered": "no"}})
    with pytest.raises(ValueError):
        InflightStore(tmp_path).load_all()
