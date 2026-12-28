"""M-9h E0: a fake CLI started by ``m9h_launcher.exe`` (no SDK; experiment only).

Modes (argv[1]):
  echo <code>              echo stdin lines back; on stdin EOF exit with <code>
  crash <code>             exit with <code> at once
  spawnchild <pidfile>     start a long-sleeping child (stdio on DEVNULL, so it holds no pipe
                           end), write its pid to <pidfile> by rename, then echo stdin lines back;
                           on stdin EOF exit 0
Writes nothing but pids (C-42).
"""

from __future__ import annotations

import os
import subprocess
import sys


def _echo() -> None:
    for line in sys.stdin:
        sys.stdout.write(line)
        sys.stdout.flush()


def main(argv: list[str]) -> int:
    mode = argv[1]
    if mode == "echo":
        _echo()
        return int(argv[2])
    if mode == "crash":
        return int(argv[2])
    if mode == "spawnchild":
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(120)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        tmp = argv[2] + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(str(child.pid))
        os.replace(tmp, argv[2])
        _echo()
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
