"""M-9i N1: a normal end through the production adapter, launcher on and off (msg-12507 N1).

Thread T-agent-context-redaction-and-post-chokepoint, msg-14157 C4b/C4c. One run = one session
spawned through the chosen adapter's ``spawn`` (:func:`m9i_adapter_p5.adapter_session`) whose
stub script starts one background child that would sleep 120 s and then ends with text. The
session is driven to its normal end: the whole response is received, then the wrapper's own
end processing (``client.disconnect()``) runs. Steps (msg-12507 N1, msg-12508 Obj-38-1):

1. after the response and before the end processing: the child is alive (``WAIT_TIMEOUT``) and,
   launcher on, in the target job, checked through the job handle the wrapper-side capture
   duplicated (never ``NULL``);
2. the observer then closes that job duplicate, so it holds only process handles (child,
   launcher) and cannot keep the job alive;
3. the end processing runs; launcher on, the wrapper's copy of the job closes when the launcher
   process ends, recorded as ``launcher_ended`` (1 / 0);
4. :func:`m9i_n1_observe.observe` waits on the child handle for at most 5 s; only
   ``WAIT_OBJECT_0`` is "reaped". The same child whose life and job membership step 1 checked
   is waited on through the process handle held since then; a process cannot leave its job while
   it lives, so step 4 uses the step-1 membership value instead of asking again (the job handle
   is already closed by then, step 2; msg-14543, Obj-45-1). The schedule check is the child's
   remaining sleep;
5. clean-up (terminating a surviving child) runs only after all of the above is recorded;
6. a run whose observation failed or timed out is counted apart, never as reaped.

Launcher off records only the response, the end, and whether the child was alive afterwards.
Counts only (C-42). Windows only.
"""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import m9e_session_harness as h
import m9i_n1_observe as n1

OUTCOMES = (
    n1.OUTCOME_ENDED,
    n1.OUTCOME_TIMEOUT,
    n1.OUTCOME_FAILED,
    n1.OUTCOME_OTHER,
    n1.OUTCOME_NOT_IN_JOB,
    n1.OUTCOME_BAD_SCHEDULE,
)
CHILD_SLEEP_S = 120.0  # h._BG_CHILD's "sleep" mode
DEADLINE_S = 5.0


class StepOneCalls:
    """``observe``'s calls with membership fixed to the step-1 measurement (see step 4)."""

    def __init__(self, ops: Any, in_job_before_end: bool) -> None:
        self._ops = ops
        self._in_job = in_job_before_end
        self._win = n1.WinCalls()

    def in_job(self, proc: int, job: int) -> bool:
        return self._in_job

    def wait_raw(self, hnd: int, timeout_ms: int) -> int:
        return self._win.wait_raw(hnd, timeout_ms)

    def last_error(self) -> int:
        return self._win.last_error()


def reaped(rec: dict[str, Any]) -> bool:
    """A run counts as reaped only when every N1 condition holds (msg-12507 DECIDED)."""
    return bool(
        rec.get("response_complete") == 1
        and rec.get("child_alive_before_end") == 1
        and rec.get("child_in_job_before_end") == 1
        and rec.get("observer_job_closed") == 1
        and rec.get("launcher_ended") == 1
        and rec.get("outcome") == n1.OUTCOME_ENDED
    )


def n1_case(worktree: Path, adapter: str, launcher: bool, exe: Path, target: str) -> dict[str, Any]:
    from m9h_job_session import JobKiller, LauncherTrial, WinJobOps

    m9e = worktree / ".m9e"
    run_dir = Path(tempfile.mkdtemp(dir=m9e, prefix="n1-"))
    pidfile = run_dir / "child.pid"
    ledger = h.Ledger()
    st = h.StubState(
        ledger=ledger,
        marker="ghp_" + secrets.token_hex(16),
        script=[h.bg_child_step(pidfile, "sleep"), h.Step("text")],
    )
    srv = h.make_stub(st)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    trial = LauncherTrial(m9e)
    killer = JobKiller(trial) if launcher else None
    ops = WinJobOps()  # the observer's own binding; killer.ops is set only on capture
    rec: dict[str, Any] = {"launcher": int(launcher)}
    child_h: int | None = None

    async def run() -> None:
        nonlocal child_h
        import m9i_adapter_p5 as ap
        from claude_agent_sdk import ResultMessage

        port = srv.server_address[1]
        with tempfile.TemporaryDirectory(dir=m9e) as cfg_dir:
            stub_env = {
                "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}",
                "ANTHROPIC_API_KEY": "sk-ant-synthetic-m9e-" + "0" * 16,
                "ANTHROPIC_AUTH_TOKEN": "",
                "CLAUDE_CODE_OAUTH_TOKEN": "",
                "CLAUDE_CONFIG_DIR": cfg_dir,
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                "DISABLE_AUTOUPDATER": "1",
                "ANTHROPIC_SMALL_FAST_MODEL": h.SMALL_MODEL,
                "ANTHROPIC_DEFAULT_HAIKU_MODEL": h.SMALL_MODEL,
            }
            trial_env = {k: v for k, v in trial.env(target).items() if k != "M9H_TARGET"}
            sess = await ap.adapter_session(
                adapter,
                worktree,
                h.hooks_with(ledger, st.marker),
                lambda o: h._recording(o, killer),
                process_env={**stub_env, **(trial_env if launcher else {})},
                base_url=stub_env["ANTHROPIC_BASE_URL"],
                model=h.MAIN_MODEL,
                cli_path=target,
                launcher_path=str(exe),
                launcher="on" if launcher else "off",
            )
            got_result = 0
            await sess.client.query("go")
            async for m in sess.client.receive_response():
                got_result |= int(isinstance(m, ResultMessage))
            rec["response_complete"] = got_result
            rec["stream_eof"] = 1  # receive_response ran to its end, not cancelled or raised
            # step 1: alive and (launcher on) in the job, before the end processing
            end = time.monotonic() + 10
            while not pidfile.exists() and time.monotonic() < end:
                await asyncio.sleep(0.01)
            rec["child_ready"] = int(pidfile.exists())
            if rec["child_ready"]:
                pid_s, start_ns = pidfile.read_text().split()[:2]
                rec["_child_start_ns"] = int(start_ns)
                with contextlib.suppress(Exception):
                    child_h = ops.open_process(int(pid_s))
            rec["child_alive_before_end"] = int(child_h is not None and not ops.signaled(child_h))
            if killer is not None:
                try:
                    kj = killer.job
                    in_job = child_h is not None and kj is not None and ops.in_job(child_h, kj)
                except Exception:
                    in_job = False
                rec["child_in_job_before_end"] = int(in_job)
                # step 2: drop the job duplicate; only process handles remain
                job, killer.job = killer.job, None
                if job is not None:
                    ops.close(job)
                rec["observer_job_closed"] = int(job is not None)
            # step 3: the wrapper's own end processing
            proc = getattr(sess.transport, "_process", None)  # the disconnect drops the ref
            t_end = time.perf_counter_ns()
            await sess.client.disconnect()
            rec["end_ms"] = (time.perf_counter_ns() - t_end) // 1_000_000
            # the SDK's own child: the launcher when on, the CLI when off
            rc = getattr(proc, "returncode", None)
            rec["spawned_exit_code_known"] = int(rc is not None)
            rec["spawned_exit_code_zero"] = int(rc == 0)
            if killer is not None and killer.launcher is not None:
                rec["launcher_ended"] = int(ops.wait(killer.launcher, DEADLINE_S))

    try:
        asyncio.run(run())
        rec["session_error"] = 0
    except Exception as exc:
        rec["session_error"] = 1
        # the exception type only, never its text (C-42)
        print(f"n1 session error: {type(exc).__name__}", file=sys.stderr)
    finally:
        srv.shutdown()
        srv.server_close()
    try:
        if child_h is not None and launcher:
            # step 4: the child's remaining scheduled sleep must outlast the deadline
            elapsed_s = (time.perf_counter_ns() - rec.pop("_child_start_ns", 0)) / 1e9
            obs = n1.observe(
                StepOneCalls(ops, bool(rec.get("child_in_job_before_end"))),
                cli=child_h,
                job=0,
                deadline_s=DEADLINE_S,
                natural_exit_s=CHILD_SLEEP_S - elapsed_s,
            )
            rec.update({k: v for k, v in obs.as_record().items() if k != "success"})
        elif child_h is not None:
            rec.pop("_child_start_ns", None)
            rec["child_alive_after_end"] = int(not ops.wait(child_h, DEADLINE_S))
    finally:
        # step 5: clean-up only after everything above is recorded
        if child_h is not None:
            with contextlib.suppress(Exception):
                if not ops.signaled(child_h):
                    ops.terminate_process(child_h, 1)
            with contextlib.suppress(Exception):
                ops.close(child_h)
        if killer is not None:
            killer.release()
    return rec


def main(worktree: Path, adapter: str, runs: int = 3) -> None:
    import claude_agent_sdk
    import m9h_launcher_harness as lh

    m9e = worktree / ".m9e"
    m9e.mkdir(exist_ok=True)
    build = m9e / "m9h-build"
    build.mkdir(exist_ok=True)
    exe = lh.build_launcher(build)
    target = str(Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude.exe")
    pre = f"m9i_n1_{adapter}"
    for on in (True, False):
        side = "on" if on else "off"
        counted = 0
        tally = dict.fromkeys(OUTCOMES, 0)
        no_outcome = 0
        for i in range(1, runs + 1):
            rec = n1_case(worktree, adapter, on, exe, target)
            for k, v in rec.items():
                if k.startswith("_"):
                    continue
                if isinstance(v, bool | int):
                    h.emit(f"{pre}_{side}_r{i}_{k}", int(v))
                elif k == "outcome":
                    h.emit(f"{pre}_{side}_r{i}_outcome_ended", int(v == n1.OUTCOME_ENDED))
                    h.emit(f"{pre}_{side}_r{i}_outcome_timeout", int(v == n1.OUTCOME_TIMEOUT))
            if on:
                ok = reaped(rec)
                counted += ok
                h.emit(f"{pre}_{side}_r{i}_reaped", ok)
                out = rec.get("outcome")
                if out in tally:
                    tally[out] += 1
                else:
                    no_outcome += 1
        h.emit(f"{pre}_{side}_runs", runs)
        if on:  # kept per class even when the adapter's N1 is not judged (Obj-45-2)
            h.emit(f"{pre}_{side}_reaped_runs", counted)
            for name, n_runs in tally.items():
                h.emit(f"{pre}_{side}_outcome_{name}_runs", n_runs)
            h.emit(f"{pre}_{side}_outcome_none_runs", no_outcome)
    h.emit("status_ok", 1)


if __name__ == "__main__":  # pragma: no cover
    n = [int(x) for x in sys.argv[3:4]] or [3]
    try:
        main(Path(sys.argv[1]).resolve(), sys.argv[2], *n)
    finally:
        sys.stdout.write("".join(line + "\n" for line in h.OUT))
        sys.stdout.flush()
