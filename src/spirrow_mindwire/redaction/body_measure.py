"""M-9e measurement body: every string leaf replaced (msg-10309 §2 (alpha)).

Kept for the sandbox only (msg-11905 §1): run as ``python -I -m
spirrow_mindwire.redaction.body_measure`` through :func:`.shim.measurement_body_argv`. No role
builder uses it; production uses :mod:`.body`.
"""

from __future__ import annotations

import sys

from spirrow_mindwire.redaction.body import run
from spirrow_mindwire.redaction.shape import replace_string_leaves

if __name__ == "__main__":  # pragma: no cover - exercised through the shim's child process
    sys.exit(run(sys.stdin.buffer, sys.stdout.buffer, replace_string_leaves))
