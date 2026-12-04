"""MindWire watcher (Phase 0) — what is left of it while it is being removed.

T-unified-stop-watchdog PR-3 removes the Phase 0 watcher, which no deploy runs (the loop runs on
Stage 3). Part 1 removed its entry point (the ``mindwire-watcher`` console script), the
dispatcher and the runner. Part 2 removes the rest and moves :mod:`loader`, which the MCP write
server still reads threads with, under :mod:`spirrow_mindwire.filesystem`.

Sub-modules left:

- :mod:`events` — internal ``ThreadEvent`` dataclass
- :mod:`dedup` — TTL-bounded ``(thread_id, seq)`` dedup
- :mod:`observer` — watchdog → asyncio bridge
- :mod:`loader` — read meta.yaml + messages from disk
- :mod:`orphan_cleanup` — startup orphan ``.tmp`` cleanup
- :mod:`startup_scan` — startup full scan
"""

from __future__ import annotations

from .dedup import DedupCache
from .events import ThreadEvent
from .loader import load_messages, load_thread_meta
from .observer import WatcherObserver
from .orphan_cleanup import cleanup_orphan_tmp
from .startup_scan import startup_full_scan

__all__ = [
    "DedupCache",
    "ThreadEvent",
    "WatcherObserver",
    "cleanup_orphan_tmp",
    "load_messages",
    "load_thread_meta",
    "startup_full_scan",
]
