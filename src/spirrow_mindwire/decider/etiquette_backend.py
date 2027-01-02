"""Which Lexora backend really answered an etiquette check (D-3a', D-3a'').

Spec: thread T-question-etiquette-obligations-and-jev — Bohr msg-12903 (D-3a': match only the
field that names the backend that ran, never one that echoes the request), msg-12907 (D-3a'':
the expected backend name comes from the tier table, not from free configuration), msg-13594
(D-3a'': the evidence is Lexora's top-level ``lexora: {backend, backend_type}``, added by
spirrow-lexora PR #149, merge commit ``6a9af5d``). Einstein msg-13595 advisory 1: the
parametrised test covers a non-dict ``lexora`` and the accepting case alongside the refusals.

The result is used only when both the name and the type match. A name alone or a type alone
cannot tell a fallback or an unrouted re-assignment from the intended backend (msg-13594
``DECIDED:``). vLLM's own ``model`` field is never read: it echoes the requested value
(msg-12903). Every refusal is fail-closed — the caller discards the etiquette verdict and the
question still reaches a person (msg-12789 constraint).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

EXPECTED_BACKEND_TYPE = "vllm"
"""The only backend type the etiquette check accepts (msg-12903 table)."""

TIER_BACKENDS: Mapping[str, str] = {"light": "light", "heavy": "deep"}
"""Tier → the backend name the check must have been served by (msg-12903 table, D-3a'')."""


class BackendRefusal(StrEnum):
    """Why a response's serving backend could not be accepted."""

    UNKNOWN_TIER = "unknown_tier"
    FIELD_MISSING = "lexora_missing"
    FIELD_NOT_OBJECT = "lexora_not_object"
    TYPE_UNKNOWN = "backend_type_unknown"
    TYPE_MISMATCH = "backend_type_mismatch"
    NAME_MISMATCH = "backend_name_mismatch"


@dataclass(frozen=True)
class BackendCheck:
    """The outcome of :func:`check_serving_backend`.

    ``refusal is None`` means the response was served by the expected backend; any refusal means
    the etiquette verdict in that response must be discarded.
    """

    refusal: BackendRefusal | None
    backend: str | None = None
    backend_type: str | None = None

    @property
    def accepted(self) -> bool:
        return self.refusal is None


def check_serving_backend(response: Mapping[str, Any], tier: str) -> BackendCheck:
    """Accept *response* only if Lexora reports that ``TIER_BACKENDS[tier]`` (a vLLM) served it.

    Every refusal path is pinned by
    ``tests/test_etiquette_backend.py::test_check_serving_backend``.
    """
    expected_name = TIER_BACKENDS.get(tier)
    if expected_name is None:
        return BackendCheck(BackendRefusal.UNKNOWN_TIER)
    if "lexora" not in response:
        return BackendCheck(BackendRefusal.FIELD_MISSING)
    field = response["lexora"]
    if not isinstance(field, Mapping):
        return BackendCheck(BackendRefusal.FIELD_NOT_OBJECT)
    raw_name = field.get("backend")
    raw_type = field.get("backend_type")
    name = raw_name if isinstance(raw_name, str) else None
    backend_type = raw_type if isinstance(raw_type, str) else None
    if backend_type is None:
        return BackendCheck(BackendRefusal.TYPE_UNKNOWN, name, None)
    if backend_type != EXPECTED_BACKEND_TYPE:
        return BackendCheck(BackendRefusal.TYPE_MISMATCH, name, backend_type)
    if name != expected_name:
        return BackendCheck(BackendRefusal.NAME_MISMATCH, name, backend_type)
    return BackendCheck(None, name, backend_type)
