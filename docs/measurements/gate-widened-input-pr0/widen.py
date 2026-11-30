# ruff: noqa
# Frozen PR-0 measurement prototype (reference only; see ../gate-widened-input-pr0.md §6).
# Kept as run, apart from ruff formatting; not part of the package and not imported anywhere.
"""Scratch prototype: widened gate input (v3.8 units) for PR-0 measurement.

Units (new side; deletions use the new-side position where they sit):
- .py  : innermost function (incl. decorators); outside any function, the
         innermost direct member of a class body (D-A); else the top-level
         statement; unparseable file -> whole file.
- .md  : smallest paragraph / list (whole list) / fenced code block containing
         the change; heading/table/blockquote/HTML -> its top-level block.
- other: whole file.
Plus U=3 around every change. Hunk text = ' '/'-'/'+' lines + @@ headers.
"""

import ast
import json
import re
import subprocess
import sys


def git(*a):
    return subprocess.run(["git", *a], capture_output=True, check=True).stdout.decode(
        "utf-8", "replace"
    )


def py_units(src):
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return None
    spans = []  # (start, end, kind)

    def start_of(n):
        s = n.lineno
        for d in getattr(n, "decorator_list", []) or []:
            s = min(s, d.lineno)
        return s

    def walk(node, in_class):
        for ch in ast.iter_child_nodes(node):
            if not hasattr(ch, "lineno") or not isinstance(ch, ast.stmt):
                walk(ch, False)
                continue
            if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)):
                spans.append((start_of(ch), ch.end_lineno, "func"))
            elif in_class:
                spans.append((start_of(ch), ch.end_lineno, "member"))
            elif isinstance(node, ast.Module) and not isinstance(ch, ast.ClassDef):
                # D-A: a class is never a unit; lines between its members
                # (blank lines, comments) keep only their U=3 context.
                spans.append((start_of(ch), ch.end_lineno, "top"))
            walk(ch, isinstance(ch, ast.ClassDef))

    walk(tree, False)
    return spans


def unit_for_py(spans, line):
    # innermost function wins; else innermost class member; else top stmt
    best = None
    for kind in ("func", "member", "top"):
        cands = [s for s in spans if s[2] == kind and s[0] <= line <= s[1]]
        if cands:
            best = min(cands, key=lambda s: s[1] - s[0])
            break
    return (best[0], best[1]) if best else (line, line)


FENCE = re.compile(r"^\s{0,3}(```|~~~)")
LIST = re.compile(r"^\s*([-*+]|\d+[.)])\s")


def md_blocks(lines):
    blocks, i, n = [], 0, len(lines)
    while i < n:
        l = lines[i]
        if not l.strip():
            i += 1
            continue
        s = i
        m = FENCE.match(l)
        if m:
            i += 1
            while i < n and not lines[i].lstrip().startswith(m.group(1)):
                i += 1
            i = min(i + 1, n)
        elif LIST.match(l):
            i += 1
            while i < n and (
                LIST.match(lines[i])
                or (lines[i].strip() and (lines[i].startswith((" ", "\t"))))
                or (
                    not lines[i].strip()
                    and i + 1 < n
                    and (LIST.match(lines[i + 1]) or lines[i + 1].startswith((" ", "\t")))
                )
            ):
                i += 1
        elif l.lstrip().startswith("#"):
            i += 1
        else:  # paragraph / table / quote / html: until blank line
            i += 1
            while (
                i < n
                and lines[i].strip()
                and not FENCE.match(lines[i])
                and not lines[i].lstrip().startswith("#")
            ):
                i += 1
        blocks.append((s + 1, i))
    return blocks


def full_alignment(base, head, path):
    out = git("diff", "-U100000000", "--no-color", f"{base}...{head}", "--", path)
    rows, old, new = [], 0, 0
    in_hunk = False
    for l in out.split("\n"):
        # File metadata exists only before the first @@ of a file section. Inside
        # a hunk every row is classified by its diff prefix alone, so content such
        # as a deleted "-- option" (row "--- option") is not taken for a header.
        if l.startswith("diff "):
            in_hunk = False
            continue
        if not in_hunk and l.startswith(
            (
                "index ",
                "--- ",
                "+++ ",
                "new file",
                "deleted file",
                "similarity",
                "rename",
                "old mode",
                "new mode",
                "Binary",
            )
        ):
            continue
        if l.startswith("@@"):
            m = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)", l)
            old, new = int(m.group(1)) - 1, int(m.group(2)) - 1
            in_hunk = True
            continue
        if not in_hunk:
            continue
        if l.startswith("\\") or l == "":
            continue
        t = l[0]
        if t == " ":
            old += 1
            new += 1
            rows.append((" ", old, new, l))
        elif t == "-":
            old += 1
            rows.append(("-", old, new, l))  # new = line before
        elif t == "+":
            new += 1
            rows.append(("+", old, new, l))
    return rows


def widen_file(base, head, path):
    rows = full_alignment(base, head, path)
    if not rows:
        return "", "binary/empty"
    try:
        newsrc = git("show", f"{head}:{path}")
    except subprocess.CalledProcessError:
        newsrc = None  # deleted file
    newlines = newsrc.split("\n") if newsrc is not None else []
    ranges, kind = [], "whole"
    if newsrc is None:
        kind = "deleted"
    elif path.endswith(".py"):
        spans = py_units(newsrc)
        if spans is not None:
            kind = "py"
            for t, o, nw, _ in rows:
                if t != " ":
                    ranges.append(unit_for_py(spans, max(nw, 1)))
    elif path.endswith(".md"):
        kind = "md"
        blocks = md_blocks(newlines)
        for t, o, nw, _ in rows:
            if t != " ":
                ln = max(nw, 1)
                c = [b for b in blocks if b[0] <= ln <= b[1]]
                ranges.append(min(c, key=lambda b: b[1] - b[0]) if c else (ln, ln))
    keep = [False] * len(rows)
    if kind in ("whole", "deleted"):
        keep = [True] * len(rows)
    else:
        for i, (t, o, nw, _) in enumerate(rows):
            if t != " ":
                for j in range(max(0, i - 3), min(len(rows), i + 4)):
                    keep[j] = True
        for i, (t, o, nw, _) in enumerate(rows):
            if t == " " or t == "+":
                if any(a <= nw <= b for a, b in ranges):
                    keep[i] = True
    out, i = [f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"], 0
    while i < len(rows):
        if not keep[i]:
            i += 1
            continue
        j = i
        while j < len(rows) and keep[j]:
            j += 1
        seg = rows[i:j]
        o0 = next((r[1] for r in seg if r[0] != "+"), seg[0][1])
        n0 = next((r[2] for r in seg if r[0] != "-"), seg[0][2])
        oc = sum(1 for r in seg if r[0] != "+")
        nc = sum(1 for r in seg if r[0] != "-")
        out.append(f"@@ -{o0},{oc} +{n0},{nc} @@\n")
        out.extend(r[3] + "\n" for r in seg)
        i = j
    return "".join(out), kind


def main(base, head):
    files = [f for f in git("diff", "--name-only", f"{base}...{head}").split("\n") if f]
    total, per = [], []
    for f in files:
        txt, kind = widen_file(base, head, f)
        raw = git("diff", "--no-color", f"{base}...{head}", "--", f)
        per.append(
            {
                "path": f,
                "kind": kind,
                "raw_chars": len(raw),
                "wide_chars": len(txt),
                "wide_bytes": len(txt.encode("utf-8")),
            }
        )
        total.append(txt)
    t = "".join(total)
    print(
        json.dumps(
            {
                "raw_chars": sum(p["raw_chars"] for p in per),
                "wide_chars": len(t),
                "wide_bytes": len(t.encode("utf-8")),
                "files": per,
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
