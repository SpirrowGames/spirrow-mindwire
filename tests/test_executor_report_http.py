"""The dynamic report over Magickit's HTTP surface (ADR-2026-10-09-23 unit 4c-2; thread
T-adr23-unit4-remote-executors-voxel-dev-and-proof-dev, msg-12450 / 12452 / 12454)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from spirrow_mindwire.config import ExecutorConfig
from spirrow_mindwire.executor_pool import (
    Candidate,
    Dispatch,
    ThreadExecState,
    Wait,
    advance_timers,
    build_ledger,
    select_executor,
)
from spirrow_mindwire.executor_pool.executor_report import ExecutorReport, ProjectReport, SlotReport
from spirrow_mindwire.executor_pool.report_http import (
    SYNC_FAILED_NO_DETAIL,
    WITHHELD_DIAGNOSTIC,
    HttpReportPort,
    HttpReportReader,
    ReportNotPublishedError,
    ReportRefusedError,
    observation_from_row,
    observations_from_reports,
    parse_reported_at,
    report_body,
    response_diagnostic,
)

_HOST = "sg-tomtebo-01"
_REMOTE = "sg-proof-dev-01"
_PROJECT = "spirrow-playproof"
_TAG = "executor/v1.2.0"
_T0 = datetime(2026, 12, 16, 10, 0, 0, tzinfo=UTC)


def _ts(seconds_after: float = 0.0) -> str:
    return datetime.fromtimestamp(_T0.timestamp() + seconds_after, UTC).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )


def _ledger() -> Any:
    return build_ledger(
        {
            _HOST: ExecutorConfig(projects=("spirrow-mindwire",)),
            _REMOTE: ExecutorConfig(transport="remote", capabilities=("ue",), projects=(_PROJECT,)),
        },
        hostname=_HOST,
        sweep_projects=["spirrow-mindwire", _PROJECT],
    )


def _row(**over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "executor": _REMOTE,
        "reported_at": _ts(),
        "awake": True,
        "version": _TAG,
        "free_slots": 1,
        "clones": {_PROJECT: {"clone_dirty": False}},
        "sync_failure": None,
    }
    row.update(over)
    return row


def _report(*projects: ProjectReport, **over: Any) -> ExecutorReport:
    fields: dict[str, Any] = {
        "name": _REMOTE,
        "observed_at": 0.0,
        "version": _TAG,
        "free_slots": 1,
        "projects": projects,
    }
    fields.update(over)
    return ExecutorReport(**fields)


def _project(name: str = _PROJECT, *states: str) -> ProjectReport:
    states = states or ("clean",)
    return ProjectReport(
        project=name,
        repo=name,
        slots=tuple(SlotReport(f"slot-{i:02d}", s) for i, s in enumerate(states, 1)),  # type: ignore[arg-type]
    )


# --- executor side -----------------------------------------------------------------------------


def test_report_body_maps_one_project() -> None:
    body = report_body(_report(_project(_PROJECT, "clean", "dirty")))
    assert body == {
        "awake": True,
        "version": _TAG,
        "free_slots": 1,
        "clones": {_PROJECT: {"clone_dirty": False}},
        "sync_failure": None,
    }


def test_report_body_caps_free_slots_by_free_clean_clones() -> None:
    body = report_body(_report(_project(_PROJECT, "dirty")))
    assert body["free_slots"] == 0
    assert body["clones"] == {_PROJECT: {"clone_dirty": True}}
    body = report_body(_report(_project(_PROJECT, "leased"), free_slots=0))
    assert body["free_slots"] == 0
    assert body["clones"] == {_PROJECT: {"clone_dirty": False}}


@pytest.mark.parametrize("detail", [None, ""])
def test_sync_failure_is_always_sent_when_the_sync_failed(detail: str | None) -> None:
    body = report_body(_report(_project(), sync_failed=True, sync_detail=detail))
    assert body["sync_failure"] == SYNC_FAILED_NO_DETAIL
    body = report_body(_report(_project(), sync_failed=True, sync_detail="tag fetch failed"))
    assert body["sync_failure"] == "tag fetch failed"


def _port(handler: Any) -> tuple[HttpReportPort, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def _record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)  # type: ignore[no-any-return]

    client = httpx.Client(transport=httpx.MockTransport(_record))
    return HttpReportPort("http://mk:8000/", client=client), seen


def test_http_port_puts_the_mapped_report() -> None:
    port, seen = _port(lambda r: httpx.Response(200, json={}))
    port.publish_report(_report(_project()))
    (req,) = seen
    assert req.method == "PUT"
    assert req.url.path == f"/v1/executor-pool/executors/{_REMOTE}/report"
    assert json.loads(req.content)["clones"] == {_PROJECT: {"clone_dirty": False}}


def test_http_port_refuses_a_report_of_two_projects() -> None:
    port, seen = _port(lambda r: httpx.Response(200, json={}))
    with pytest.raises(ReportRefusedError, match="exactly one project"):
        port.publish_report(_report(_project("a"), _project("b")))
    assert seen == []


def test_http_port_failure_raises_for_the_tick_to_alert() -> None:
    port, _ = _port(lambda r: httpx.Response(422, json={"detail": "x"}))
    with pytest.raises(ReportNotPublishedError, match="422"):
        port.publish_report(_report(_project()))

    def _down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    port, _ = _port(_down)
    with pytest.raises(ReportNotPublishedError, match="ConnectError"):
        port.publish_report(_report(_project()))


@pytest.mark.parametrize("name", ["a/../b", "..", ".", "a?b", "a#b", "a b", "a%2Fb"])
def test_http_port_refuses_a_name_that_changes_the_url(name: str) -> None:
    port, seen = _port(lambda r: httpx.Response(200, json={}))
    with pytest.raises(ReportRefusedError, match="one path segment"):
        port.publish_report(_report(_project(), name=name))
    assert seen == []


def test_http_port_failure_text_carries_no_url_credentials() -> None:
    """A root built directly with userinfo (config refuses one) never puts it in the alert."""

    def _down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"refused {request.url}", request=request)

    answers: list[Any] = [lambda r: httpx.Response(500, text=f"echo {r.url}"), _down]
    for handler in answers:
        client = httpx.Client(transport=httpx.MockTransport(handler))
        port = HttpReportPort("https://operator:secret@mk.example", client=client)
        with pytest.raises(ReportNotPublishedError) as info:
            port.publish_report(_report(_project()))
        assert "secret" not in str(info.value)
        assert "operator" not in str(info.value)
        assert info.value.__cause__ is None


def test_reader_failure_log_carries_no_url_credentials(caplog: pytest.LogCaptureFixture) -> None:
    def _down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"refused {request.url}", request=request)

    reader = HttpReportReader(
        "https://operator:secret@mk.example",
        client=httpx.Client(transport=httpx.MockTransport(_down)),
    )
    with caplog.at_level("ERROR"):
        assert reader.list_reports(60) == []
    assert "refused" in caplog.text
    assert "secret" not in caplog.text


# A credential URL whose terminating ``@`` falls past the 300-character diagnostic cutoff.
_SPANNING_BODY = "x" * 282 + " https://u:secret@mk.example"


def test_response_diagnostic_redacts_before_cutting() -> None:
    out = response_diagnostic(_SPANNING_BODY)
    assert "secret" not in out
    assert len(out) <= 300


def test_http_port_non_200_body_spanning_the_cutoff_carries_no_credentials() -> None:
    port, _ = _port(lambda r: httpx.Response(500, text=_SPANNING_BODY))
    with pytest.raises(ReportNotPublishedError) as info:
        port.publish_report(_report(_project()))
    assert "500" in str(info.value)
    assert "secret" not in str(info.value)


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(500, text=_SPANNING_BODY),
        httpx.Response(500, text="echo https://operator:secret@mk.example"),
        httpx.Response(200, json={"detail": "https://operator:secret@mk.example"}),
        httpx.Response(200, json={"detail": "y" * 290 + " https://operator:secret@mk.example"}),
    ],
    ids=["non-200-spanning", "non-200-echo", "envelope", "envelope-spanning"],
)
def test_reader_response_failure_log_carries_no_credentials(
    answer: httpx.Response, caplog: pytest.LogCaptureFixture
) -> None:
    reader = HttpReportReader(
        "http://mk:8000", client=httpx.Client(transport=httpx.MockTransport(lambda r: answer))
    )
    with caplog.at_level("ERROR"):
        assert reader.list_reports(60) == []
    assert "executor reports not read" in caplog.text
    assert "secret" not in caplog.text


# A credential URL with JSON-escaped slashes, which the redaction pattern cannot recognise.
_ESCAPED_BODY = '{"detail":"https:\\/\\/operator:secret@mk.example"}'


@pytest.mark.parametrize(
    "text",
    [
        _ESCAPED_BODY,
        "https://operator:secret@mk.example",
        "https:\\/\\/operator:secret\\u0040mk.example",
        "https:\\/\\/operator:secret\\U0040mk.example",
        "https%3A%2F%2Foperator:secret%40mk.example",
    ],
    ids=["json-escaped-slashes", "literal", "json-escaped-at", "json-escaped-at-upper", "percent"],
)
def test_response_diagnostic_withholds_any_at_spelling(text: str) -> None:
    assert response_diagnostic(text) == WITHHELD_DIAGNOSTIC


def test_response_diagnostic_keeps_a_plain_body() -> None:
    assert response_diagnostic("upstream unavailable") == "upstream unavailable"
    assert response_diagnostic("z" * 400) == "z" * 300


def test_http_port_non_200_json_escaped_url_carries_no_credentials() -> None:
    port, _ = _port(lambda r: httpx.Response(500, text=_ESCAPED_BODY))
    with pytest.raises(ReportNotPublishedError) as info:
        port.publish_report(_report(_project()))
    assert "500" in str(info.value)
    assert "secret" not in str(info.value)


def test_reader_non_200_json_escaped_url_log_carries_no_credentials(
    caplog: pytest.LogCaptureFixture,
) -> None:
    reader = HttpReportReader(
        "http://mk:8000",
        client=httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(500, text=_ESCAPED_BODY))
        ),
    )
    with caplog.at_level("ERROR"):
        assert reader.list_reports(60) == []
    assert "executor reports not read" in caplog.text
    assert "secret" not in caplog.text


@pytest.mark.parametrize(
    "row",
    [
        {"detail": "https://operator:secret@mk.example"},
        {"detail": "https:\\/\\/operator:secret@mk.example"},
        "https://operator:secret@mk.example",
    ],
    ids=["row-without-name", "row-escaped", "row-not-an-object"],
)
def test_rejected_row_warning_carries_no_credentials(
    row: Any, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("WARNING"):
        assert observations_from_reports([row], _ledger()) == {}
    assert "executor report not used" in caplog.text
    assert "secret" not in caplog.text


def test_http_port_with_an_unparsable_root_raises_not_published() -> None:
    port = HttpReportPort("http://mk:invalid")
    with pytest.raises(ReportNotPublishedError, match="InvalidURL"):
        port.publish_report(_report(_project()))


# --- Conductor side ----------------------------------------------------------------------------


def test_row_becomes_an_observation_stamped_with_magickit_time() -> None:
    v = observation_from_row(_row(free_slots=1), _ledger())
    obs = v.observation
    assert obs is not None and v.problem is None
    assert obs.observed_at == _T0.timestamp()
    assert obs.version == _TAG and not obs.sync_failed
    pc = obs.clones[_PROJECT]
    assert (pc.free_clean, pc.clone_dirty) == (1, False)


def test_dirty_row_is_dirty_and_zero_free_is_busy() -> None:
    dirty = observation_from_row(_row(clones={_PROJECT: {"clone_dirty": True}}), _ledger())
    assert dirty.observation is not None and dirty.observation.clones[_PROJECT].clone_dirty
    busy = observation_from_row(_row(free_slots=0), _ledger())
    assert busy.observation is not None
    pc = busy.observation.clones[_PROJECT]
    assert not pc.clone_dirty and pc.free_clean == 0


@pytest.mark.parametrize(
    "over",
    [
        {"clones": {"spirrow-voxelworld": {"clone_dirty": False}}},
        {"clones": {}},
        {
            "clones": {
                _PROJECT: {"clone_dirty": False},
                "spirrow-voxelworld": {"clone_dirty": False},
            }
        },
        {"clones": None},
        {"clones": {_PROJECT: {"clone_dirty": "no"}}},
    ],
    ids=["mismatch", "empty", "several", "missing", "dirty-not-bool"],
)
def test_clones_must_be_exactly_the_ledger_project(over: dict[str, Any]) -> None:
    v = observation_from_row(_row(**over), _ledger())
    assert v.observation is None and v.problem is not None


@pytest.mark.parametrize(
    "over",
    [
        {"reported_at": None},
        {"reported_at": "2026-12-16 10:00:00"},
        {"awake": False},
        {"free_slots": -1},
        {"free_slots": True},
        {"executor": "sg-unknown"},
        {"executor": _HOST},
    ],
    ids=["no-time", "bad-time", "asleep", "negative", "bool", "unknown", "local"],
)
def test_unusable_rows_give_no_observation(over: dict[str, Any]) -> None:
    assert observation_from_row(_row(**over), _ledger()).observation is None


@pytest.mark.parametrize("value", [True, False, 0, 1, ["x"], {"detail": "x"}])
def test_unreadable_sync_failure_gives_no_observation(value: Any) -> None:
    v = observation_from_row(_row(sync_failure=value), _ledger())
    assert v.observation is None
    assert v.problem is not None and "sync_failure" in v.problem


def test_parse_reported_at_reads_only_magickit_format() -> None:
    assert parse_reported_at(_ts(1.5)) == _T0.timestamp() + 1.5
    assert parse_reported_at("2026-12-16T10:00:00Z") is None
    assert parse_reported_at(17) is None


def _select(observations: dict[str, Any], now: float) -> Any:
    return select_executor(
        _ledger(),
        Candidate(thread_id="T-x", project=_PROJECT, role="implementer"),
        observations,
        now=now,
        liveness_ttl_s=120,
        want_version=_TAG,
        remote_enabled=True,
    )


def test_silent_executor_ages_out_and_offline_since_starts() -> None:
    """A last report of ``awake, free_slots=1`` stays in Magickit; it stops counting after
    ``liveness_ttl_s`` measured from Magickit's ``reported_at`` (Obj-3-1)."""
    obs = observations_from_reports([_row()], _ledger())
    t0 = _T0.timestamp()
    fresh = _select(obs, now=t0 + 60)
    assert isinstance(fresh, Dispatch) and fresh.executor.name == _REMOTE
    stale = _select(obs, now=t0 + 121)
    assert isinstance(stale, Wait) and stale.reason == "offline"
    st, park = advance_timers(
        ThreadExecState(),
        stale,
        now=t0 + 121,
        offline_park_after_s=600,
        version_match_park_after_s=600,
    )
    assert st.offline_since == t0 + 121 and park is None
    _, park = advance_timers(
        st, stale, now=t0 + 800, offline_park_after_s=600, version_match_park_after_s=600
    )
    assert park is not None and park.code == "executor.offline"


def test_sync_failure_excludes_until_a_normal_report() -> None:
    failed = observations_from_reports([_row(sync_failure="tag fetch failed")], _ledger())
    assert failed[_REMOTE].sync_failed
    out = _select(failed, now=_T0.timestamp() + 1)
    assert isinstance(out, Wait) and out.reason == "no_version_match"
    healed = observations_from_reports([_row(reported_at=_ts(30))], _ledger())
    out = _select(healed, now=_T0.timestamp() + 31)
    assert isinstance(out, Dispatch) and out.executor.name == _REMOTE


def test_reader_sends_max_age_and_returns_rows() -> None:
    seen: list[httpx.Request] = []

    def _h(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"reports": [_row()]})

    reader = HttpReportReader(
        "http://mk:8000", client=httpx.Client(transport=httpx.MockTransport(_h))
    )
    assert reader.list_reports(119.2) == [_row()]
    (req,) = seen
    assert req.url.path == "/v1/executor-pool/executors/reports"
    assert req.url.params["max_age_seconds"] == "120"


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(500),
        httpx.Response(404, json={"detail": "Not Found"}),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"rows": []}),
        None,
    ],
    ids=["5xx", "404-pool-off", "not-json", "no-reports", "unreachable"],
)
def test_reader_failure_gives_no_rows(answer: httpx.Response | None) -> None:
    def _h(request: httpx.Request) -> httpx.Response:
        if answer is None:
            raise httpx.ConnectError("down", request=request)
        return answer

    reader = HttpReportReader(
        "http://mk:8000", client=httpx.Client(transport=httpx.MockTransport(_h))
    )
    assert reader.list_reports(60) == []


def test_reader_with_an_unparsable_root_gives_no_rows() -> None:
    assert HttpReportReader("http://mk:invalid").list_reports(60) == []
