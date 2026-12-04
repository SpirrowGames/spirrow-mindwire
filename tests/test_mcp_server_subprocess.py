"""Manual smoke of a real ``mindwire-mcp-server`` subprocess (true process separation).

Carried over from ``tests/test_cross_process_integration.py`` when the Phase 0 watcher, the other
half of that file, was removed (T-unified-stop-watchdog PR-3; gate advisory on
SpirrowGames/spirrow-mindwire#643). The server is kept, so its manual check is kept too.
Marked ``@pytest.mark.manual``: CI skips it (addopts ``-m "not manual"``); run it with
``uv run pytest -m manual``.
"""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import time
from pathlib import Path

import httpx
import pytest

from spirrow_mindwire.mcp_write_server.http import MCP_PATH


@pytest.mark.manual
@pytest.mark.anyio
async def test_real_subprocess_server_health_and_auth(tmp_path: Path) -> None:
    """Launch a real ``mindwire-mcp-server`` subprocess and smoke it.

    True process separation: the server runs in its own OS process with
    its own data dir. This doubles as the C2 server-vs-connector triage
    smoke (msg-131 §4) — exactly the ``curl -H 'Authorization: Bearer
    ...'`` health check the recipe doc prescribes, expressed as code.

    Skipped in CI (``@pytest.mark.manual``); run via the Phase 1
    dogfooding-resume gate.
    """
    # Pick a free port at runtime (bind to :0) so the manual gate can't
    # collide with an already-running local server; env override wins
    # if set (PR #47 Copilot review).
    if "MINDWIRE_TEST_MCP_PORT" in os.environ:
        port = int(os.environ["MINDWIRE_TEST_MCP_PORT"])
    else:
        with socket.socket() as _s:
            _s.bind(("127.0.0.1", 0))
            port = _s.getsockname()[1]
    api_key = "manual-e2e-secret"
    env = {
        **os.environ,
        "MINDWIRE_MCP_API_KEY": api_key,
        "MINDWIRE_PATHS__DATA_DIR": str(tmp_path),
        "MINDWIRE_MCP_SERVER__PORT": str(port),
        "MINDWIRE_MCP_SERVER__HOST": "127.0.0.1",
    }
    # ``uv`` is a standalone binary, not a Python module — invoke it
    # directly rather than via ``python -m uv`` (PR #47 Copilot review).
    proc = subprocess.Popen(
        ["uv", "run", "mindwire-mcp-server"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    base = f"http://127.0.0.1:{port}{MCP_PATH}"
    try:
        # Wait for the port to bind (true separate process startup).
        deadline = time.monotonic() + 30.0
        last_exc: Exception | None = None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise AssertionError("mindwire-mcp-server subprocess exited early")
            try:
                async with httpx.AsyncClient() as client:
                    # No auth header → middleware must reject with 401
                    # (proves the server is up *and* auth is active).
                    resp = await client.post(base, json={}, timeout=2.0)
                if resp.status_code == 401:
                    break
            except httpx.HTTPError as e:  # not bound yet
                last_exc = e
            await asyncio.sleep(0.5)
        else:
            raise AssertionError(f"server never reached 401-without-auth state: {last_exc!r}")

        # With a bogus token → still 401 (auth actually validates).
        async with httpx.AsyncClient() as client:
            bad = await client.post(
                base,
                json={},
                headers={"Authorization": "Bearer wrong"},
                timeout=2.0,
            )
        assert bad.status_code == 401
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover
            proc.kill()
            proc.wait(timeout=5)
