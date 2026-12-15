"""M-9e: tool-output redaction before it reaches the model's context.

Thread ``T-agent-context-redaction-and-post-chokepoint``. Three parts:

- :mod:`.body` — the PostToolUse hook *body*, run as a child process. It replaces every string
  leaf of ``tool_response`` and checks the shape it built against the original (msg-10309 §2
  (alpha)/(beta), msg-10429 §1).
- :mod:`.shim` — the in-process callback registered with ``HookMatcher``. It runs the body as a
  child process and turns every failure into a fixed stop (msg-11017 §2, msg-11019 §1,
  msg-11021 §1).
- :mod:`.tool_gate` — the PreToolUse allow table (gamma) and the ``run_in_background`` deny (delta)
  (msg-10309 §2, msg-10311 §2, msg-10319 §1).

Not wired into any role builder in this change: the body replaces *every* string leaf, which is
the measurement form, and the production detector / builder wiring is the implementation spec
that follows the M-9e measurement (msg-10309 §3 step 4).
"""
