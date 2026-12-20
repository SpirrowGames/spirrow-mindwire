"""Exception catalog for decision-request composers.

The wrapper catches :class:`DecisionComposerError` broadly and records the
subclass in the envelope's ``composer_status`` (see
:class:`~spirrow_mindwire.decision_request.value_objects.ComposerStatus`).
A backend that surfaces its own subclasses (a timeout inside a Claude Code
adapter, for example) inherits from these bases so a single ``except``
covers every failure mode of the port.

I-2 is enforced at the wrapper layer, not here. What these exceptions
guarantee is that a composer failure is a specific, catchable event —
never a raise that reaches the sweep's ``try/except`` and looks
indistinguishable from a bug in the sweep itself.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .v4_answer import ReferBack


class DecisionComposerError(Exception):
    """Root of the composer exception hierarchy.

    The wrapper catches this broadly; specific subclasses let a caller
    that wants per-outcome handling do so (e.g. a timeout returns a
    dedicated envelope status).
    """


class DecisionComposerTimeoutError(DecisionComposerError):
    """The composer exceeded its deadline.

    Maps to :attr:`~spirrow_mindwire.decision_request.value_objects.ComposerStatus.TIMEOUT`.
    """


class DecisionComposerEmptyError(DecisionComposerError):
    """The composer returned no usable output (e.g. blank question).

    Distinct from a generic error because the sweep can decide to move
    on without a retry — the composer ran, it just had nothing to say —
    whereas an error might warrant a follow-up.

    Maps to :attr:`~spirrow_mindwire.decision_request.value_objects.ComposerStatus.EMPTY`.
    """


class DecisionComposerReferredBackError(DecisionComposerError):
    """A prompt-v4 composer answered with a valid refer-back instead of a card.

    Not a failure of the model: the question as asked is not one for the human
    (design rev.2 §1, thread T-decision-composer-prompt-v4-question-etiquette). It is
    raised rather than returned so the port's return type (a card) stays unchanged.
    It subclasses :class:`DecisionComposerError` deliberately: a caller that does not
    know this class files it as an error, which shows no card — the safe side.
    :func:`.cli.compose_once` catches it first and maps it to
    :attr:`~spirrow_mindwire.decision_request.value_objects.ComposerStatus.REFERRED`
    (pinned by ``tests/test_v4_composer.py::test_refer_back_answer_becomes_referred_envelope``).
    """

    def __init__(self, refer_back: ReferBack) -> None:
        from .v4_answer import refer_back_diagnostic

        super().__init__(refer_back_diagnostic(refer_back.kind))
        self.refer_back = refer_back


__all__ = [
    "DecisionComposerEmptyError",
    "DecisionComposerError",
    "DecisionComposerReferredBackError",
    "DecisionComposerTimeoutError",
]
