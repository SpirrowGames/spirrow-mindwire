"""Secretary shadow — stage S of T-secretary-guard-carveout (observation only).

Design v5-v11 (Bohr msg-12849 … msg-12861; Einstein's go on msg-12861). Stage S is the
observation-only stage: a secretary's would-be action is recorded, not taken. This package holds:

* :mod:`.turn_ledger` — R-turn, the conductor-written record of launches and posts, with the
  per-process ``epoch`` / ``seq`` numbering that lets an evaluator prove a window has no hole.
* :mod:`.window` — the offline verdict "was the implementer launched after the original post?"
  that D-1 and D-2 rest on, fail-closed to ``undeterminable``.

This PR adds the two modules only; the conductor does not call them yet.
"""
