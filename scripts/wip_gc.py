"""Daily clean-up of WIP leftovers in the impl clones (T-unified-stop-watchdog, msg-10652).

::

    uv run python scripts/wip_gc.py --sweep-config <sweep.json> --state-dir <data_dir>/state

The mode comes from ``MINDWIRE_WIP_GC`` (``off`` / ``shadow`` / ``on``, default ``shadow``).
Prints one JSON summary line. The logic and the criteria are in :mod:`spirrow_mindwire.wip_gc`.
"""

from __future__ import annotations

from spirrow_mindwire.wip_gc import main

if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
