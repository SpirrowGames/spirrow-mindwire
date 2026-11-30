# ruff: noqa
# Frozen PR-0 measurement prototype (reference only; see ../gate-widened-input-pr0.md §6).
# Kept as run, apart from ruff formatting; not part of the package and not imported anywhere.
import json
import sys

import os

# Originally ".git/mindwire-scratch" (where widen.py lived); now its own directory.
# Run from the repository root: uv run python docs/measurements/gate-widened-input-pr0/prompt_size.py
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import subprocess

import widen

from spirrow_mindwire.naysayer.pr_review import _build_messages, _build_pass2_messages


def size(msgs):
    # Lexora request_to_prompt: "[role]\n<text>" joined by "\n\n"
    s = "\n\n".join(
        f"[{m['role'] if isinstance(m, dict) else m.role}]\n{m['content'] if isinstance(m, dict) else m.content}"
        for m in msgs
    )
    return len(s), len(s.encode("utf-8"))


rows = []
for n, b, h in [
    (216, "97ffd89", "59cd405"),
    (525, "717d9ba", "db07efb"),
    (562, "8f711d8", "fe4f6de"),
    (557, "36e735b", "bd8da23"),
]:
    fs = [
        f
        for f in subprocess.run(
            ["git", "diff", "--name-only", f"{b}...{h}"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split("\n")
        if f
    ]
    wide = "".join(widen.widen_file(b, h, f)[0] for f in fs)
    raw = subprocess.run(
        ["git", "diff", "--no-color", f"{b}...{h}"], capture_output=True, check=True
    ).stdout.decode("utf-8", "replace")
    slug = f"SpirrowGames/spirrow-mindwire#{n}"
    p1 = size(_build_messages(wide, slug))
    p2 = size(_build_pass2_messages(wide, slug))
    ascii_ = sum(1 for c in wide if ord(c) < 128)
    rows.append(
        dict(
            pr=n,
            raw_chars=len(raw),
            wide_chars=len(wide),
            wide_bytes=len(wide.encode()),
            wide_nonascii=len(wide) - ascii_,
            p1_chars=p1[0],
            p1_bytes=p1[1],
            p2_chars=p2[0],
            p2_bytes=p2[1],
        )
    )
print(json.dumps(rows, indent=1))
