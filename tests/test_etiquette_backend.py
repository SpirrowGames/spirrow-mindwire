"""D-3a'' — the etiquette check uses a verdict only when Lexora names the expected vLLM backend."""

from __future__ import annotations

from typing import Any

import pytest

from spirrow_mindwire.decider.etiquette_backend import (
    TIER_BACKENDS,
    BackendRefusal,
    check_serving_backend,
)

_BODY: dict[str, Any] = {"choices": [{"message": {"content": "{}"}}], "model": "light"}


def _with(lexora: Any) -> dict[str, Any]:
    return {**_BODY, "lexora": lexora}


@pytest.mark.parametrize(
    ("response", "tier", "refusal"),
    [
        pytest.param(
            _with({"backend": "light", "backend_type": "vllm"}), "light", None, id="ok-light"
        ),
        pytest.param(
            _with({"backend": "deep", "backend_type": "vllm"}), "heavy", None, id="ok-heavy"
        ),
        pytest.param(_BODY, "light", BackendRefusal.FIELD_MISSING, id="field-missing"),
        pytest.param(_with(None), "light", BackendRefusal.FIELD_NOT_OBJECT, id="lexora-null"),
        pytest.param(
            _with(["light", "vllm"]), "light", BackendRefusal.FIELD_NOT_OBJECT, id="lexora-list"
        ),
        pytest.param(_with("light"), "light", BackendRefusal.FIELD_NOT_OBJECT, id="lexora-str"),
        pytest.param(_with({}), "light", BackendRefusal.TYPE_UNKNOWN, id="lexora-empty"),
        pytest.param(
            _with({"backend": "light", "backend_type": None}),
            "light",
            BackendRefusal.TYPE_UNKNOWN,
            id="type-null",
        ),
        pytest.param(
            _with({"backend": "light", "backend_type": 1}),
            "light",
            BackendRefusal.TYPE_UNKNOWN,
            id="type-not-str",
        ),
        pytest.param(
            _with({"backend": "light", "backend_type": "openai"}),
            "light",
            BackendRefusal.TYPE_MISMATCH,
            id="type-mismatch",
        ),
        pytest.param(
            _with({"backend": "deep", "backend_type": "vllm"}),
            "light",
            BackendRefusal.NAME_MISMATCH,
            id="name-mismatch",
        ),
        pytest.param(
            _with({"backend_type": "vllm"}),
            "light",
            BackendRefusal.NAME_MISMATCH,
            id="name-missing",
        ),
        pytest.param(
            _with({"backend": "light", "backend_type": "vllm"}),
            "",
            BackendRefusal.UNKNOWN_TIER,
            id="tier-empty",
        ),
    ],
)
def test_check_serving_backend(
    response: dict[str, Any], tier: str, refusal: BackendRefusal | None
) -> None:
    result = check_serving_backend(response, tier)
    assert result.refusal is refusal
    assert result.accepted is (refusal is None)


def test_model_field_is_never_evidence() -> None:
    # vLLM's ``model`` echoes the requested tier, so it must not stand in for the missing field.
    assert not check_serving_backend({"model": TIER_BACKENDS["light"]}, "light").accepted
