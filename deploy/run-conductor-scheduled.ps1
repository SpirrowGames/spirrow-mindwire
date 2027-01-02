#!/usr/bin/env pwsh
# deploy/run-conductor-scheduled.ps1 — scheduled-run wrapper around deploy/run-conductor.ps1 (I-1c).
#
# Why: the Task Scheduler entry launched the conductor against whatever thread happened to be left in
# mindwire.toml, and wrote no log anywhere. This wrapper
#   1. asks loop control whether each project is HELD (scripts/loop_control.py) and drops every
#      candidate of a held project — but only once the loop has acknowledged that hold, so the first
#      tick of a HOLD still launches and lands the acknowledgement (see Test-HoldObserved),
#   2. asks the chatroom which threads have actually moved (scripts/thread_heads.py),
#   3. walks an explicit priority list, head first, SKIPPING every thread whose head message AND
#      project control state are both unchanged since the last time the conductor ran on it,
#   4. writes each remaining candidate into <data_dir>/config/mindwire.toml [conductor].task_thread_id,
#   5. runs the real launcher, stopping at the first thread that actually ran rounds, and
#   6. pushes a Discord notification whenever the loop parks on a human OR a candidate is quarantined.
#
# (1) is an operator stop switch, set from the conclair dashboard or `loop_control_set` and stored
# per project. It is a cost optimisation here, NOT the enforcement — the conductor reads the same
# state every round and fails closed on it — which is why this probe fails open. See
# Invoke-ControlProbe.
#
# Why (1)+(2) exist — this is what makes a short sweep interval affordable. A thread whose last message
# is `NEXT: none` / `NEXT: human` is finished or waiting on Takahito, so the conductor exits at once
# with `rounds=0`; that costs an MCP read and no inference, which is cheap but pointless. The
# expensive case is a thread whose `NEXT:` names a role: the conductor DISPATCHES that role, the role
# posts nothing, and the tick has burned an inference for no progress (measured 2026-08-02 on
# T-track-b-seam-octree-retirement). Polling that on every tick would be one wasted dispatch per tick —
# (24h / tick interval) a day. The head probe answers "did anything change?" from data — one `chatroom_list_threads` call, no
# message bodies, no inference, ~1 s for every thread at once — so unchanged threads are never
# launched at all. This replaces an earlier cooldown-timer design: a timer guesses, the head id knows.
#
# Fail-open everywhere: if the probe fails, or a thread is missing from its result, that thread is
# launched anyway. A probe gap then costs one cheap run instead of silently parking a live thread.
#
# Overlapping runs need no handling here — the task is registered MultipleInstancesPolicy=IgnoreNew,
# so a tick that fires while the previous sweep is still working is dropped by the scheduler.
#
# Signal / scheduling split (2026-08-11, T-sweep-failure-isolation).
# The prior fail-safe on the sweep itself was "any non-zero exit stops the sweep." Its INTENT was
# right — a real breakage must not be laundered into `everything is idle` — but the mechanism was
# itself silent: the loop just stopped, no downstream candidate ever ran, and the only signal was a
# quiet exit code in Task Scheduler. Measured 2026-08-11: five hours of unattended starvation on
# every candidate behind the broken one, invisible from every dashboard.
#
# Fix: SIGNAL and SCHEDULING are separated. A non-zero exit now
#   (a) is DECLARED — the candidate is quarantined (record written + Discord notification), and
#   (b) does NOT stop the sweep — the next candidate is tried, so downstream work still progresses.
# (2026-10-01, T-retry-once-before-quarantine, decided msg-5424: a FIRST failure is retried once
# on a later tick before (a) applies — see the retry-pending block below the quarantine block.)
# The old sweep-break fail-safe is retained but re-aimed: only a FAILURE TO WRITE THE DECLARATION
# breaks the sweep. That reason still holds — if we cannot even record what went wrong, we must not
# quietly move on. See the quarantine block below (Test-QuarantineDerivedState / New-DailyDigest
# / the K-budget short-circuit) for the full mechanism, and docs/deploy.md → "Quarantine and daily
# digest" for the operational contract.
#
# Not a re-fix of the specific 2026-08-11 5h starvation. Its DIRECT cause (a merge misclassified as
# a Tier-C denial) is already closed by PR #136 (OBL-MERGE-MECHANISM). This wrapper's job is to make
# sure the NEXT unknown failure does not die in the same silent way — i.e., that "the sweep died"
# announces itself, whatever the reason.

# Launch budgets (T-sweep-starves-deep-candidates, Bohr msg-5588 / msg-5590). Precedence: this
# argument > environment variable (MINDWIRE_SWEEP_LAUNCH_BUDGET_SEC / MINDWIRE_SWEEP_GATE_BUDGET_SEC)
# > the default in deploy/lib/SweepFairness.ps1. 0 means "not passed". The scheduled task passes
# neither, so the env var or the default applies; see docs/deploy.md "Launch fairness" for how
# these relate to the task's trigger interval.
#
# $StaleHumanThresholdHours (T-sweep-intake-and-quarantine-stalls msg-5889 D-1; Operator Board §F.1
# row 3 / RES-A-GAP): the N in the digest's "末尾 NEXT: human のまま N h 以上" section. Default 24,
# the same 24h as 飢餓 and escalated, so "a day without motion" means one thing across the digest.
param(
    [int]$LaunchBudgetSeconds = 0,
    [int]$GateBudgetSeconds = 0,
    [ValidateRange(1, 8760)]
    [int]$StaleHumanThresholdHours = 24
)

$ErrorActionPreference = "Stop"

# --- tunables ------------------------------------------------------------------------------------
# NONE OF THESE FOUR ARE DERIVED VALUES. They are policy calls, and are collected in one place so
# nobody has to hunt for a magic number scattered across the file. Change any one of them ONLY when a
# concrete observation says the current value is wrong, and record what that observation was.
#
#   $QuarantineFailureBudget (K)  = 2
#     One failure is local, two in a sweep suggest a systemic cause. K=1 kills the whole tick on any
#     flake; K>=3 spends inferences on non-local failures before stopping. Revisit if 3+ concurrent
#     quarantines are observed — that is a candidate-order problem, not a K problem.
#
#   $QuarantineEscalatedAfter      = 24h
#     24h = (24h / tick interval) unattended ticks, whatever the sweep interval is. Matches "the human reads the digest once a
#     day" — below that "escalated overnight" becomes routine and the tier loses meaning.
#
#   $QuarantineStaleAfter          = 7d
#     Practical cutoff for "not being fixed." At 7d the digest wording changes from "look at this"
#     to "fix it or fold the thread"; that wording change IS the point of the threshold.
#
#   $StarvedThreshold              = 24h
#     Deliberately EQUAL to $QuarantineEscalatedAfter. A different value would create the
#     inexplicable state "quarantined 24h but not starved." Same value = "not evaluated in 24h" is
#     the only meaning both need to carry.
$QuarantineFailureBudget  = 2
$QuarantineEscalatedAfter = [TimeSpan]::FromHours(24)
$QuarantineStaleAfter     = [TimeSpan]::FromDays(7)
$StarvedThreshold         = [TimeSpan]::FromHours(24)
# Launch-wait starvation (T-sweep-starves-deep-candidates, msg-5586 §5): a live candidate whose
# decide verdict has been LAUNCH for this long without being launched. Separate from
# $StarvedThreshold, because "not evaluated" and "evaluated but never launched" are different
# failures. W-2c's last_evaluated_at refresh hid the second one (#392 / #361 / #359, 2026-10-02).
$LaunchWaitStarvedThreshold = [TimeSpan]::FromHours(6)
# Stale NEXT: human (msg-5889 D-1). From the script parameter above; see its comment.
$StaleHumanThreshold = [TimeSpan]::FromHours($StaleHumanThresholdHours)

# Session-log tail length kept with a quarantine record. Kept here to keep the whole tuning
# surface in one section.
# (Historical note: $DailyDigestInterval = 24h used to live here alongside SessionLogTailLines.
# T-digest-exceeds-discord-limit-and-is-dropped D-6/§4 replaced interval-gating with period-gating
# (see $DailyDigestDeliveryTime below), retiring the constant. PR-gate round 3 caught it as dead
# code and it was removed here.)
$SessionLogTailLines  = 50

# T-digest-exceeds-discord-limit-and-is-dropped D-1: the digest renderer owns a fixed payload budget,
# so the delivered message length is DECOUPLED from the queue length. The invariant this constant
# defends is "the renderer emits ≤ this many characters, and any excess collapses to `+N 件` rather
# than to a 400". (Bohr msg-2099 §0 / D-1 — msg-2013 sent 63 sequential 400s because the ONLY
# defense was "hope the queue stays short.")
#
# The number must be ≤ the limit of the transport the digest ACTUALLY ships on. Send-Notification
# posts `content` (see the `@{ content = $Message }` payload), whose hard limit is 2,000 — the same
# limit $DecisionMessageDiscordBudget already names, and 1950 is the margin that constant already
# chose. Keep the two in step.
#
# Regression (Einstein msg-2396 E-2, Bohr msg-2401 §3, both measured on live state): this was 3,500,
# chosen on the assumption the digest would move to `embed.description` (4,096). The transport move
# never happened, so every full digest from #203 (b8b6a64) onward rendered 3,2xx chars and was
# rejected 400 — measured 3257 on 2026-09-01 and 3272 on 2026-09-02, with only the 78-char degraded
# fallback reaching the operator. The comment that stood here asserted "3,500 is well under the
# `content` 2,000 hard limit", which is false as arithmetic; it is deleted rather than renumbered.
#
# Not fixed by raising the budget to a bigger transport: "the queue does not fit, so enlarge the
# budget" is the manufacturing process for this whole defect class (Bohr msg-2401 §3-2). The budget
# is what the transport accepts, never what we wish to list; not fitting is the truncation ladder's
# job, and it has one.
#
# T-daily-digest-over-discord-limit-drops-body (Bohr msg-10539 D-1, msg-10541 §1): this constant is
# the SEND layer's budget — the length of ONE Discord message — and nothing else. Until that thread
# it was also the RENDER budget, and the two-in-one is what dropped the 2026-12-01 digest: the
# ladder bounds section ROWS only, the always-emitted lines (Summon, ⚠, header, the liveness block,
# the stop-reason / N-3 / ledger-drift lines, ~10 section headers with their `+N 件` lines, footer)
# are not on it, so once they alone passed 1950 the renderer emitted 2067 chars and Discord answered
# 400 (conductor-2026-12-01.log 09:03:39). The digest is now rendered against the WHOLE-BODY budget
# Get-DigestRenderBudget derives from this constant and $DigestMaxParts, then cut by
# Split-DigestMessage into at most $DigestMaxParts messages of at most this many characters each.
$DigestBudget = 1950
# The cap on the number of messages one digest may take. Bohr msg-10555 set it to 8: the 12-01 load
# (隔離 4 / 飢餓 12 / human 駐機 39, production row widths) renders 12,768 chars, measured by
# tests/Test-SweepDigest.ps1 "12-01 reproduction" on 2026-12-02; 6 messages carry 11,483 and 7
# carry 13,397 (about 2 parked threads of headroom), 8 leaves about 9. A constant, so the delivered
# length is still bounded by a constant (MaxParts × $DigestBudget) and not by the queue (msg-2401
# §3-2, as transcribed in the comment above). The cap applies to the splitter's FINAL output,
# overhead included; what does not fit is dropped with a counted `+K 行省略` line, never sent.
# Raising it to make a queue fit is the manufacturing process named above — do not.
$DigestMaxParts = 8

# T-digest-exceeds-discord-limit-and-is-dropped D-6 / §4 (msg-2106): the daily digest is period-gated,
# not interval-gated. Runs once per LOCAL day at or after this wall-clock time — that is the promise
# the phone-side reader has ("my 09:00 digest"). Time drift (24h clock walking off) is impossible
# because the gate is "period ≠ last_sent_period AND local ≥ this time", not "elapsed ≥ 24h".
$DailyDigestDeliveryTime = [TimeSpan]::FromHours(9)

# Exit code of run-conductor.ps1 when the hard wall-clock budget killed the run but could not
# confirm the tree is gone. Mirrors $ConductorKillUnconfirmedExitCode in deploy/lib/ConductorBudget.ps1
# and RUN_KILL_UNCONFIRMED_EXIT_CODE in conductor/run_budget.py (a pytest pins all three).
$ConductorKillUnconfirmedExitCode = 7

# Exit code of mindwire-loop when the pre-dispatch clone guard refused to start a role because
# [loop].repo_dir is dirty, mid-operation, or off its default branch
# (T-timed-out-implementer-turn-leaves-dirty-shared-clone, design v4 D-2). Mirrors
# DIRTY_CLONE_EXIT_CODE in src/spirrow_mindwire/clone_guard.py (a pytest pins the two). Not 5: 5/6/7
# are the wall-clock budget's codes above.
$DirtyCloneExitCode = 8
# Exit code of mindwire-loop when the git-sync hook (ADR-2026-10-09-23 unit 1, [turn.git] sync =
# true) could not name the thread's branch because the GitHub API stayed transiently unavailable
# through its retries (design v1.2 B-2, Bohr msg-6766). Mirrors GIT_SYNC_DEFERRED_EXIT_CODE in
# src/spirrow_mindwire/git_sync/errors.py (a pytest pins the two). No park, no quarantine, no repo
# parking: the launch is reverted and the next tick re-derives the name.
$GitSyncDeferredExitCode = 9
# Exit code of mindwire-loop when preflight P1 could not confirm the repo's protection because
# GitHub stayed transiently unreachable or P1's shared deadline ran out, with no terminal problem
# established (T-preflight-transient-gh-failure-quarantines-threads, design v3.2 D-4). Mirrors
# PREFLIGHT_DEFERRED_EXIT_CODE in src/spirrow_mindwire/preflight.py (a pytest pins the two). Not
# 10: SECRETS_STOP_EXIT_CODE. No quarantine, retry-pending untouched, launch reverted.
$PreflightDeferredExitCode = 11
# Exit code of mindwire-loop when the implementer launch's ref snapshot could not be read, recovered
# or written (T-ref-snapshot-unreadable-file-blocks-thread-forever, design v2 D-2). Mirrors
# REF_SNAPSHOT_UNRECORDED_EXIT_CODE in src/spirrow_mindwire/turn_ref_snapshot.py (a pytest pins the
# two). A fault of one thread's state file, not of the clone: the launch is reverted, nobody is
# quarantined, the repo is NOT parked, and the candidate is retried next tick.
$RefSnapshotUnrecordedExitCode = 12
# Exit code of mindwire-loop when the turn-isolation layer refused the launch (ADR-2026-10-09-23
# unit 2a wiring, Bohr msg-9439 W1-W3 / msg-9441): [turn.isolation] user is set and this launch's
# check did not pass (failure, timeout, any exception), the user is a UPN, or the launcher route
# refused. Mirrors SECRETS_STOP_EXIT_CODE in src/spirrow_mindwire/turn_isolation/errors.py (a
# pytest pins the two). A fact about the HOST, not the thread: no quarantine, retry-pending
# untouched, launch reverted, and the rest of the tick is not launched (every candidate on this
# host would hit the same stop). Never reached while [turn.isolation] user is unset (INV-0).
$TurnIsolationStopExitCode = 10
# Exit code of mindwire-loop when the preflight REFUSED the run — a terminal P0/P1/P2/P3 failure or
# an unexpected exception it wrapped (T-preflight-failure-counts-toward-stall, design v3: Bohr
# msg-9812, go Einstein). Mirrors PREFLIGHT_REFUSED_EXIT_CODE in src/spirrow_mindwire/preflight.py
# (a pytest pins the two). The role was never spawned: the launch is reverted (no backoff, no
# launches_same_head, so no STALLED "the role went silent"), retry-pending is untouched, nobody is
# quarantined, the repo is not skipped, and the notice is per candidate.
$PreflightRefusedExitCode = 13
# T-ephemeral-impl-clone-slot-per-thread A4 (msg-9400 §3): slot mode refused a CONTINUE whose turn
# end did not record the work as saved (slot_continuation.SLOT_CONTINUE_REFUSED_EXIT_CODE). This
# thread only is parked, on the MINDWIRE_SLOT_CONTINUE_REFUSED row; never the repo, never a retry.
$SlotContinueRefusedExitCode = 14
# T-naysayer-attestation-preflight-counts-toward-stall (Bohr msg-10333 v2.1 D-3'; Takahito ruling
# 2026-12-02): the run's first spawn was refused before anything of the role started (the naysayer's
# pre-start checks, or the dispatcher's own refusals) and no role was spawned before it. Mirrors
# SPAWN_REFUSED_BEFORE_START_EXIT_CODE in src/spirrow_mindwire/conductor/spawn_refused.py (a pytest
# pins the two). A launch deferral, like exits 11 / 13: the LAUNCH is reverted (not counted toward
# backoff / launches_same_head), retry-pending is untouched, NO quarantine and no per-thread notice.
# The candidate is retried with a growing delay ($SpawnRefusedRetryBase, doubling, capped at
# $SpawnRefusedRetryCap) recorded in state\spawn-refused.json; the stall-ledger reads that file and
# notifies ONCE per cause after an hour (msg-970 §2's "loud" now comes from the watchdog, not from
# quarantine). If the LAUNCH cannot be reverted, "not counted" is not established and the run keeps
# the generic exit-1 path (retry, then quarantine) as before.
$SpawnRefusedBeforeStartExitCode = 15
# The pre-start check calls the naysayer backend once, so a refused candidate is not retried every
# tick: 5 min, 10 min, then every 15 min (Takahito 2026-12-02: "上限は 15 分程度").
$SpawnRefusedRetryBase = [TimeSpan]::FromMinutes(5)
$SpawnRefusedRetryCap = [TimeSpan]::FromMinutes(15)
# 16: NAYSAYER_BACKEND_HELD_EXIT_CODE (src/spirrow_mindwire/lexora/hold.py; pytest
# tests/test_naysayer_hold_pins.py pins the two). T-transient-naysayer-502-should-not-quarantine
# design v2.1: the run was ended by the naysayer's Lexora backend answering 502 with a transient hold
# (quota_hold / failure_hold), raised before the held naysayer call posted anything. A launch deferral: the LAUNCH is
# reverted, retry-pending is untouched, NO quarantine; the thread waits in one episode
# (state\naysayer-hold.json, deploy/lib/NaysayerHold.ps1) until 6 h from its first hold or 30 holds,
# then it is quarantined with failure_class=lexora_<reason>. If the LAUNCH cannot be reverted the
# run keeps the generic exit-1 path (retry, then quarantine).
$NaysayerBackendHeldExitCode = 16
# A preflight-deferral episode alerts again, once, when it has lasted this long (design v2 D-5b):
# a permanent failure misclassified as transient must not stay silent.
$PreflightDeferredEscalateAfter = [TimeSpan]::FromHours(2)
# Bound on one `mindwire clone-check` (ensure + read-only guard: a handful of git calls plus the
# guard's up-to-5 s index.lock wait). A timeout is a probe failure: the repo stays parked.
$CloneCheckTimeoutSeconds = 60
# PR-1a (T-dirty-clone-wip-retreat-and-silent-stall-alerts): the launch-end clone-retreat. Worst
# case is five bounded aborts plus reset/clean/switch (20 s each) and one push (40 s).
$CloneRetreatTimeoutSeconds = 240
# T-ephemeral-impl-clone-slot-per-thread A3: `mindwire slot-prep` may clone the bare mirror and a
# slot (clone_slot_prep.CLONE_TIMEOUT_S = 600 per git call), so it gets the longest bound;
# `slot-finish` fetches, may push rescue refs and confirms them (clone_slot_save network calls are
# bounded at 40 s each); `slot-lease` only edits state/slot-leases.json under its lock.
$SlotPrepTimeoutSeconds = 900
$SlotFinishTimeoutSeconds = 300
# A5 D-6: the GC pass stops starting work after 20 s (clone_slot_gc.TICK_BUDGET_S); this outer bound
# also covers the uv start-up and the one file or 1 MiB a step can overrun by.
$QuarantineGcTimeoutSeconds = 90
# T-discretion-precedents-inject-into-role-turns (PR #679 ruling, condition 1): the health reader
# scans the precedents fetch log backward to the newest `ok` row or the start of the file
# (tests/test_precedents.py::test_health_streak_behind_many_non_resetting_rows_is_seen). With no
# `ok` row — e.g. while production runs NoPrecedentSource — that is the whole accumulated log, so
# this bound covers the reader's scan as well as a stuck uv start-up, and keeps either from
# holding the sweep.
$PrecedentsHealthTimeoutSeconds = 60
# wip_gc (T-unified-stop-watchdog, msg-10652): scripts/wip_gc.py ends by itself 45 s after it starts
# (wip_gc.RUN_DEADLINE_S; every git / gh call is bounded by the time left); this outer bound also
# covers the uv start-up. Once per day, post-loop.
$WipGcTimeoutSeconds = 60
# session-board-audit (T-session-board-rows-leak-without-host-crash D-3): one session_list read per
# configured project, at most once an hour.
$SessionBoardAuditTimeoutSeconds = 120
# ownership-push (T-conductor-pushes-ownership-evidence B4): the full PR-ownership pass, at most one
# attempt per $OwnershipPushInterval, post-loop. The interval and the bound are starting values; the
# pre-deployment measurements M1-M4 posted in that thread decide whether they stand.
$OwnershipPushTimeoutSeconds = 300
$OwnershipPushInterval = [TimeSpan]::FromMinutes(15)
$SlotLeaseTimeoutSeconds = 60

# --- paths -------------------------------------------------------------------------------------
# mindwire-loop reads <data_dir>/config/mindwire.toml; honour the same env var run-conductor.ps1 does.
$dataDir = if ($env:MINDWIRE_PATHS__DATA_DIR) { $env:MINDWIRE_PATHS__DATA_DIR } else { Join-Path $HOME "spirrow-mindwire-data" }
$configPath = Join-Path $dataDir "config\mindwire.toml"
$logDir = Join-Path $dataDir "logs"
$logPath = Join-Path $logDir ("conductor-" + (Get-Date -Format "yyyy-MM-dd") + ".log")
$notifyStatePath = Join-Path $dataDir "state\notified.json"
# State file for the head-skip nomination predicate (scripts/head_skip_decide.py, PR #140).
# See T-sweep-intake-and-quarantine-stalls Bohr msg-1430 §W-2 for the wiring contract: the CLI
# owns the file's shape (thread_id-keyed JSON object of Record dicts), the atomic write, and
# the corrupt/missing → empty semantics. The wrapper is a caller, never a co-writer. This
# supersedes the old $headsStatePath (state\heads.json) — that file is deleted, its readers/
# writers/merge-on-write have been removed as one atomic change (Bohr msg-1432 §W-2 update).
$headSkipStatePath = Join-Path $dataDir "state\head_skip.json"
# Repos parked after a dirty-clone exit (T-clone-guard-pin-ignored-only-in-mindwire, design v2.1
# D-3b, Bohr msg-6162 / msg-6164). Keyed by ConvertTo-DirtyCloneRepoKey; written only by this sweep.
$dirtyClonesStatePath = Join-Path $dataDir "state\dirty-clones.json"
# wip_gc's once-per-day gate (`last_run_at`). Single writer: Invoke-WipGcDaily (deploy/lib/WipGc.ps1).
$wipGcStatePath = Join-Path $dataDir "state\wip-gc.json"
# session-board-audit's once-per-hour gate (`last_run_at`). Single writer: Invoke-SessionBoardAuditHourly
# (deploy/lib/SessionBoardAudit.ps1). The notices themselves keep no state of their own.
$sessionBoardAuditStatePath = Join-Path $dataDir "state\session-board-audit.json"
# ownership-push's per-interval gate (`last_attempt_started_at`, the START of the last attempt).
# Single writer: Invoke-OwnershipPushTick (deploy/lib/OwnershipPush.ps1).
$ownershipPushStatePath = Join-Path $dataDir "state\ownership-push.json"
# Preflight-deferral episodes per GitHub repo (T-preflight-transient-gh-failure-quarantines-threads
# design v2 D-5b): { repo_key: { first_at, last_at, count, escalated, repo_dir } }. Sweep-only writer.
$preflightDeferredStatePath = Join-Path $dataDir "state\preflight-deferred.json"
# Candidates whose spawn was refused before start (exit $SpawnRefusedBeforeStartExitCode), each with
# its backoff. Written by this sweep only; read by the stall-ledger tick (stall_ledger/standing.py),
# which notifies once per cause after an hour.
$spawnRefusedStatePath = Join-Path $dataDir "state\spawn-refused.json"
# Threads waiting out a naysayer backend hold (exit $NaysayerBackendHeldExitCode), one episode each
# (deploy/lib/NaysayerHold.ps1). Written by this sweep only.
$naysayerHoldStatePath = Join-Path $dataDir "state\naysayer-hold.json"
# Launches the sweep holds back, by thread and for the whole sweep (Update-LaunchDeferredThreads).
# Written by this sweep only; read by the stall-ledger tick (stall_ledger/standing.py).
$launchDeferredStatePath = Join-Path $dataDir "state\launch-deferred.json"
# PR-B (T-role-exit-leaves-clone-off-default-branch): one row per launch whose exit is not yet
# confirmed. Written before each launch, its own row dropped after a confirmed exit; the sweep's
# hold acknowledgement for a parked clone requires the project to have no row and no `*` sentinel.
# See deploy/lib/InflightLedger.ps1.
$inflightStatePath = Join-Path $dataDir "state\conductor-inflight.json"
# PR-1b's retreat records (written by `mindwire clone-retreat`, CLONE_RETREAT_LOG_FILENAME). The
# sweep only reads it, for the PR-2 dirty-clone alert's "latest retreat record" line.
$cloneRetreatRecordsPath = Join-Path $dataDir "state\clone-retreats.jsonl"
# PR-3: the discard-alert cursor (Update-CloneDiscardAlerts). Separate from notified.json and never
# handled by Send-NotificationIfChanged: a discard is an event the digest cannot bring back.
$cloneDiscardNotifyStatePath = Join-Path $dataDir "state\clone-discard-notify.json"
$sweepConfigPath = Join-Path $dataDir "config\sweep.json"
$quarantineStatePath = Join-Path $dataDir "state\quarantine.json"
$quarantineHistoryPath = Join-Path $dataDir "state\quarantine-history.json"
# T-retry-once-before-quarantine D-3: threads whose first failure is waiting for its one automatic
# retry. Written only by this sweep (single writer), so it needs no merge-on-write. Deliberately
# NOT folded into quarantine.json — see the retry-pending block below the quarantine block.
$retryPendingStatePath = Join-Path $dataDir "state\retry-pending.json"
$evaluatedStatePath = Join-Path $dataDir "state\evaluated.json"
# T-role-lane-starves-under-one-launch-per-tick (design v4): `last_served_role_class`, the one value
# the role-lane alternation keeps (deploy/lib/SweepFairness.ps1). Single writer: this sweep.
$roleClassStatePath = Join-Path $dataDir "state\role-class.json"
$digestStatePath = Join-Path $dataDir "state\digest.json"
# T-D8-codex-backend-adr14-15-amendment (Bohr msg-6582 gap 1, endorsed Einstein msg-6587): per-repo
# count of `n3-routing-unresolved` tokens seen in conductor output since the last FULL digest. The
# Python side only logs the token (the N-3 trusted side was unreadable, so the request went to
# Gemini); this file is how "always Gemini" reaches a human instead of going unnoticed (msg-6477).
# Written only by this sweep.
$n3UnresolvedStatePath = Join-Path $dataDir "state\n3-unresolved.json"

# T-decider-conductor-hook DECIDED 2e-2: the Conductor's Jev annotations (written under
# [decider.tierc] mode = "annotate" | "bounce"; spirrow_mindwire.config.resolve_tierc_annotations_path).
# Read by scripts/parked_humans.py (digest) and scripts/jev_material.py (the material PUT's `jev`,
# 2e-2b-2); a missing file means "nothing annotated".
$tiercAnnotationsPath = Join-Path $dataDir "state\tierc_annotations.jsonl"
# T-digest-exceeds-discord-limit-and-is-dropped D-6 (msg-2106): notify-health carries just enough to
# derive the ⚠ line ("full digest is X periods overdue") from period-typed fields —
# last_full_success_period and first_attempt_period. Two, not one: a success record alone cannot
# express "has never succeeded", which is the state the ⚠ most needs to report (E-4, see
# Get-DigestPeriodsMissed). Deliberately does NOT carry a `consecutive_failures` counter (Einstein
# msg-2102 §1 → Bohr msg-2103): an unstored value cannot be miscleared by a degraded delivery, so the
# state minimisation IS the fix. Remaining fields (last_attempt_at / last_error / last_error_class)
# are DIAGNOSTIC ONLY — the ⚠ predicate consults ONLY period ids (D-6 predicate-discipline).
$notifyHealthPath = Join-Path $dataDir "state\notify-health.json"
# Composer cache (T-decision-request-composer S2). One row per parked thread key,
# keyed by the same "project/thread_id" the notified.json / evaluated.json use so a
# reader can cross-reference by eye. The row carries the last composer envelope
# (question + options) and its signature; the wrapper reuses it when the
# signature has not changed (I-3: ≤1 composer call per reason:last_msg stop).
$pendingDecisionsPath = Join-Path $dataDir "state\pending-decisions.json"
# T-composer-entrypoint-missing-drops-decision-cards D-2': deps_hash of the last SUCCESSFUL venv
# sync. Written only by deploy/sync-repo.ps1; the wrapper just tells it where the file is.
$venvSyncStatePath = Join-Path $dataDir "state\venv-sync.json"
# T-composer-entrypoint-missing-drops-decision-cards D-3: parked decisions whose material did not
# reach magickit (key -> { signature, reason, first_seen, last_attempt, attempts, ... }).
$materialMissingPath = Join-Path $dataDir "state\material-missing.json"
# T-human-parked-threads-do-not-reach-the-todo-board (msg-10170 r2): per-project consecutive failures of
# the board parked index PUT (project -> { failures; reason; last_attempt_at; last_success_at }).
$boardParkedSyncPath = Join-Path $dataDir "state\board-parked-sync.json"
# T-sweep-preloop-overhead-exceeds-launch-budget D-4: the over-budget alert state machine and the
# per-tick pre-loop samples the digest line reads (deploy/lib/PreLoopBudget.ps1). Single writer.
$preLoopBudgetStatePath = Join-Path $dataDir "state\preloop-budget.json"
# D-1: one tail cache per project (src/spirrow_mindwire/tail_cache.py), shared by 1b and park-wake.
$tailCacheDir = Join-Path $dataDir "state\tail-cache"
$repoRoot = Split-Path -Parent $PSScriptRoot

# --- library dot-sources -------------------------------------------------------------------------
# Small, PURE helpers that both this runner and its tests need. Kept out of this file because this
# file cannot be dot-sourced by a test — reading it launches the sweep (see the try/catch/finally
# at the bottom). Extracted per Bohr msg-1466 D-3 / Einstein msg-1467 §3-A4: the extracted file is
# the testability seam, not a refactor.
. (Join-Path $PSScriptRoot 'lib/StopReason.ps1')
# Launch fairness (T-sweep-starves-deep-candidates): dispatch order, launch_wait_since, gate lane,
# and the two-clock admission rule. Pure helpers; the dispatch loop below is a skeleton around them.
. (Join-Path $PSScriptRoot 'lib/SweepFairness.ps1')
# Summon (T-human-call-priority-interrupt PR-2, Bohr msg-6755 v1.6): the active_summon contract, the
# yield decision, lane 0 and the summon_yield record of evaluated.json. Pure helpers; the probe reads
# and the git reads live in the run section below. Uses ConvertTo-EvaluatedRow from SweepFairness.ps1.
. (Join-Path $PSScriptRoot 'lib/Summon.ps1')
# Pre-loop overhead (T-sweep-preloop-overhead-exceeds-launch-budget D-3 / D-4): the per-phase timing
# line and the over-budget alert state machine. Pure helpers; the clock, the state file and the send
# live in the run section below.
. (Join-Path $PSScriptRoot 'lib/PreLoopBudget.ps1')
# Auto-registration of unregistered live threads into this tick's candidates (T-sweep-intake-and-
# quarantine-stalls msg-5889 D-2 / msg-5893 D-2.1-D-2.4). Pure helpers; the probe call and the
# append live in the run section below.
. (Join-Path $PSScriptRoot 'lib/UnregisteredIntake.ps1')
# Project liveness view (T-digest-lacks-project-liveness-view): the per-project join, 判定表 v3, the
# L0/L1 digest lines, the numbered follow-ups and the snapshot. Pure helpers; the probes, the send
# and the snapshot write live in the run section below.
. (Join-Path $PSScriptRoot 'lib/ProjectLiveness.ps1')
# settled_close (T-done-disposition-auto-close boundary 6): Test-SettledCloseEnabled /
# Invoke-SettledCloseTick. Off unless sweep.json sets settled_close.enabled; off, nothing is spawned.
. (Join-Path $PSScriptRoot 'lib/SettledClose.ps1')
# wip_gc (T-unified-stop-watchdog, msg-10652): Test-WipGcDue / Invoke-WipGcDaily, the once-per-day
# gate around scripts/wip_gc.py. Calls Write-Log, Get-JsonState, Save-JsonState and
# Get-ProbeJsonLine at call time.
. (Join-Path $PSScriptRoot 'lib/WipGc.ps1')
# ownership-push (T-conductor-pushes-ownership-evidence B4): Test-OwnershipPushDue / Invoke-
# OwnershipPushTick, the per-interval gate around `mindwire ownership-push`. Calls Write-Log,
# Get-JsonState, Save-JsonState and Get-ProbeJsonLine at call time.
. (Join-Path $PSScriptRoot 'lib/OwnershipPush.ps1')
# Board parked index (T-human-parked-threads-do-not-reach-the-todo-board, msg-10170 r2): Invoke-
# ParkedIndexSync / Get-BoardParkedSyncDigestLines. Calls Write-Log and Invoke-MaterialPut at call time.
. (Join-Path $PSScriptRoot 'lib/BoardParkedSync.ps1')
# ledger_drift (T-ledger-writeback-on-merge-and-thread-close-on-task-done): read-only ledger drift
# report per project. Off unless sweep.json sets ledger_drift.enabled; off, nothing is spawned.
. (Join-Path $PSScriptRoot 'lib/LedgerDrift.ps1')
# Scheduled PR-review sweep (T-pr-review-threads-outlive-their-prs): off unless sweep.json sets
# pr_review_sweep_scheduled.enabled; runs once just before the digest and adds its section.
. (Join-Path $PSScriptRoot 'lib/PrReviewSweep.ps1')
# Session board duplicate holders (T-session-board-row-orphaned-by-host-crash-blocks-thread-forever
# D-4): the conductor's MINDWIRE_SESSION_BOARD_HOLDER lines become one operator notice per holder.
. (Join-Path $PSScriptRoot 'lib/SessionBoardHolder.ps1')
. (Join-Path $PSScriptRoot 'lib/SessionBoardAudit.ps1')
# In-flight launch ledger + the sweep's own hold acknowledgement when nothing launches (T-role-exit-
# leaves-clone-off-default-branch PR-B, generalised by T-hold-observed-freshness-and-unlaunched-tick-
# ack F1): Read-/Update-InflightLedger, Add-/Remove-InflightMark, Invoke-HoldAckViaPark. Calls
# Write-Log at call time.
. (Join-Path $PSScriptRoot 'lib/InflightLedger.ps1')
# Lease.ps1 owns the canonical Get-JsonState (msg-2172 reader collapse). The wrapper's inline
# reader that used to live at line ~172 is gone; dot-sourcing here brings Get-JsonState into the
# wrapper's script scope. Order matters: Write-Log is defined further down and Get-JsonState's
# opportunistic log-through calls Write-Log if resolvable — but since Write-Log is a function
# (not a variable), PowerShell resolves it at CALL time via Get-Command, so the dot-source order
# above the Write-Log definition is safe. The wrapper's LEASE state-machine is still inert (the
# candidate-loop gate lands in PR 4); what activates in PR 2 is the READER half of Lease.ps1.
. (Join-Path $PSScriptRoot 'lib/Lease.ps1')
# T-ephemeral-impl-clone-slot-per-thread A3/A4: the slot pool's decisions and notices (pure). Inert
# unless [loop].slots_root is set (accepted since A4; off by default).
# A7: TOML basic-string escaping for Set-TomlValue (and Get-SlotModeConfig, via CloneSlot.ps1).
. (Join-Path $PSScriptRoot 'lib/TomlString.ps1')
. (Join-Path $PSScriptRoot 'lib/CloneSlot.ps1')
# ADR-23 4c-3b: the executor-recover gate (off by default; see the library header).
. (Join-Path $PSScriptRoot 'lib/ExecutorRecoverGate.ps1')
# T-transient-naysayer-502-should-not-quarantine D-3/D-4: the naysayer hold episodes (pure).
. (Join-Path $PSScriptRoot 'lib/NaysayerHold.ps1')

if (-not (Test-Path -LiteralPath $logDir)) { New-Item -ItemType Directory -Path $logDir -Force | Out-Null }

# --- fatal init trap ----------------------------------------------------------------------------
# T-deploy-required-env-outage-is-silent (msg-3578 / Bohr msg-3586 D-1 v4). BEFORE this trap
# existed, any uncaught throw during wrapper init (top-level code above the outer `try` at the
# `--- run ---` section below) was written to Task Scheduler's stderr and NOWHERE else: no line
# in `conductor-*.log`, no Discord notification, and the only external symptom was
# `LastTaskResult=0x1` on the Get-ScheduledTaskInfo output. Measured 2026-09-19: two consecutive
# 5-min ticks (09:10:04-09:25:02 JST) silently failed after PR #296 introduced a required env var
# whose absence made the wrapper `throw` at line ~1989 (`MINDWIRE_DECISION_DASHBOARD_URL is not
# set …`). ADR-2026-09-18-22 D-1's intent ("loud fail at init > silent misroute") was correct,
# but the loud side had no human-facing destination.
#
# This trap gives every uncaught init throw ONE guaranteed human-facing surface set:
#   (1) a line in `conductor-*.log` (direct Add-Content, bypasses the buffered Write-Log —
#       Confirm-LogWorthKeeping is defined further down and cannot be relied on here),
#   (2) a Discord POST via the notify webhook, and
#   (3) `exit 1` so the task scheduler's `LastTaskResult=0x1` contract is preserved.
#
# EACH of the three steps is wrapped in its own try/catch. `Add-Content` may fail (disk full,
# permission), and `Invoke-WebRequest` will fail on DNS/timeout/proxy/TLS — a secondary throw
# inside a trap would break the handler before step (3) runs (Einstein msg-3583 Obj-1). The
# `exit 1` is the LAST statement, unconditional, always reached.
#
# Self-contained: the trap references only `$logPath` (defined above), `$env:*` (process env),
# and .NET/PS builtins. It does not call `Write-Log` / `Format-LogLine` / `Send-Notification`
# (all defined below), and it does not touch state files (`$dataDir\state\*.json`). No dedup or
# marker file: a rebooting-daemon-that-cannot-start deserves a ping every tick (Einstein
# msg-3581 Obj-2), not a debounce that could suppress a live outage.
#
# Webhook lookup uses `$env:MINDWIRE_NOTIFY_DISCORD_WEBHOOK` (process env, which Windows merges
# from Machine ∪ User at process start), not `[Environment]::GetEnvironmentVariable(..., 'User')`
# — the User-scope explicit read would silently skip Discord on hosts that legitimately place
# the webhook in Machine scope (Einstein msg-3585 Obj-1). Line 1770 (`Send-Notification`) uses
# the same `$env:` form for the same reason (single access pattern for the same variable).
trap {
    # (1) log direct write — bypass the buffered Write-Log so a fatal init has a durable line
    # in `conductor-*.log` even though $script:logCommitted is false. Failure to write here is
    # swallowed: throwing inside a trap would prevent step (3) `exit 1` from running.
    try {
        $__initTrapLine = "[" + (Get-Date -Format "yyyy-MM-dd HH:mm:ssK") + "] [wrapper] FATAL init: $($_.Exception.Message)"
        Add-Content -LiteralPath $logPath -Value $__initTrapLine -Encoding utf8
        Write-Host $__initTrapLine
    } catch { }

    # (2) Discord POST — same proxy default and same redaction shape as Send-Notification, but
    # inlined so this handler does not depend on any function defined below. Network failures
    # (DNS, timeout, proxy refused, TLS) throw from Invoke-WebRequest with -ErrorAction Stop;
    # the try/catch here holds those failures so step (3) always runs.
    try {
        $__initTrapWebhook = $env:MINDWIRE_NOTIFY_DISCORD_WEBHOOK
        if ($__initTrapWebhook) {
            $__initTrapProxy = if ($env:MINDWIRE_NOTIFY_PROXY) { $env:MINDWIRE_NOTIFY_PROXY } else { 'http://127.0.0.1:3128' }
            $__initTrapMsg = "$($_.Exception.Message)".Replace($__initTrapWebhook, '<webhook-redacted>')
            $__initTrapPayload = @{ content = "MindWire wrapper FATAL init (host $env:COMPUTERNAME): $__initTrapMsg" } | ConvertTo-Json -Compress
            $null = Invoke-WebRequest -Uri $__initTrapWebhook -Method Post `
                -ContentType 'application/json; charset=utf-8' `
                -Body ([System.Text.Encoding]::UTF8.GetBytes($__initTrapPayload)) `
                -Proxy $__initTrapProxy -TimeoutSec 30 -ErrorAction Stop
        }
    } catch { }

    # (3) exit 1 — unconditional. Preserves the `LastTaskResult=0x1` contract that the existing
    # scheduled-task monitoring relies on. MUST be the last statement of the trap; a throw in
    # step (1) or (2) would abort the handler and skip this line.
    exit 1
}

# --- logging ------------------------------------------------------------------------------------
# At a short sweep interval the common tick is "nothing moved", and writing a dozen lines for that
# would bury the entries that matter under thousands of lines of noise a day. So detail is buffered
# and only committed once the tick proves it did something; an idle tick collapses to a single line.
$script:pendingLines = New-Object System.Collections.Generic.List[string]
$script:logCommitted = $false

function Format-LogLine {
    param([string]$Message)
    return "[" + (Get-Date -Format "yyyy-MM-dd HH:mm:ssK") + "] [wrapper] $Message"
}

function Write-Log {
    param([string]$Message)
    $line = Format-LogLine $Message
    Write-Host $line
    if ($script:logCommitted) { Add-Content -LiteralPath $logPath -Value $line -Encoding utf8 }
    else { $script:pendingLines.Add($line) | Out-Null }
}

# Call the moment the tick becomes worth a permanent record; flushes the buffer and switches to
# write-through so nothing after it is held back.
function Confirm-LogWorthKeeping {
    if ($script:logCommitted) { return }
    $script:logCommitted = $true
    if ($script:pendingLines.Count -gt 0) {
        Add-Content -LiteralPath $logPath -Value $script:pendingLines -Encoding utf8
        $script:pendingLines.Clear()
    }
}

# Discard the buffered detail of an uneventful tick and keep exactly one line.
function Write-QuietSummary {
    param([string]$Message)
    if ($script:logCommitted) { Write-Log $Message; return }
    $script:pendingLines.Clear()
    $line = Format-LogLine $Message
    Write-Host $line
    Add-Content -LiteralPath $logPath -Value $line -Encoding utf8
    $script:logCommitted = $true
}

# --- small JSON state files ---------------------------------------------------------------------
# Get-JsonState was collapsed into deploy/lib/Lease.ps1 (msg-2172 Tier-C, 2026-08-28). The
# canonical reader lives there — it added a JSON-root shape guard (root arrays / scalars now
# return empty rather than leaking Count/Length/... metadata as fake resource keys, which the
# 2026-08-28 measurement confirmed was a permanent one-way corruption vector) and an
# opportunistic log-through that fires the "state file unreadable — treating as empty" line
# through Write-Log when it resolves in the caller's scope. Save-CorruptedStateBackup, the
# `.bad-<utc>` rename side effect, is a Lease.ps1 helper the flush caller invokes; PR 4 wires
# it into the leases.json flush path.

function Save-JsonState {
    param([string]$Path, [hashtable]$State)
    $dir = Split-Path -Parent $Path
    if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    [System.IO.File]::WriteAllText($Path, ($State | ConvertTo-Json -Depth 5), (New-Object System.Text.UTF8Encoding($false)))
}

# Coerce a JSON-round-tripped timestamp into a UTC [DateTime]. Necessary because ConvertFrom-Json
# auto-parses ISO 8601 strings into [DateTime] LOCAL objects, so a naive `[datetime]::Parse($v)`
# on such a value implicitly stringifies via the current culture, parses back, and only "happens
# to survive" because ToUniversalTime() cancels out Parse's Local-assumption offset. That coupling
# is brittle: a culture change, a DateTimeKind change, or a future refactor that drops the trailing
# ToUniversalTime() would silently produce off-by-hours ages in the starvation metric. Centralise
# the coercion here and stop scattering `[datetime]::Parse` calls across timestamp readers.
# (Tier B naysayer, PR #138 round 5, weakest remaining point.)
function ConvertTo-UtcInstant {
    param($Value)
    if ($null -eq $Value) { return $null }
    if ($Value -is [datetime]) { return $Value.ToUniversalTime() }
    return [datetime]::Parse("$Value").ToUniversalTime()
}

# Parse a magickit-supplied ISO-8601 UTC timestamp (e.g. "2026-09-08T20:32:19.106309Z") into a UTC
# [datetimeoffset], returning $null when the input is $null, empty, or unparseable.
#
# Called only through Test-HoldAckStale, which is both the HOLD NOT ACKNOWLEDGED warning (F4b) and
# — through Test-HoldObserved — the freshness gate on the launch decision (F2; reuse per Bohr
# msg-2789 §3 F2-d, landed in T-hold-observed-freshness-and-unlaunched-tick-ack).
#
# WHY A DEDICATED PARSER, when ConvertTo-UtcInstant already exists just above:
#
# 1. **String comparison is unsafe here (F2-a).** ISO-8601 lexical ordering only agrees with
#    time ordering when precision matches. `desired_at` may be microsecond-precise
#    (e.g. "2026-09-08T20:32:19.106309Z") while `observed_at` is second-precise
#    ("2026-09-08T20:32:19Z"), and '.' (0x2E) sorts before 'Z' (0x5A), so string order is not
#    time order. That is the ONLY reason the caller type-parses both operands. The typed
#    comparison is strict (Bohr msg-9146, Obj-1-1): observed_at=…:19Z against
#    desired_at=…:19.106309Z IS stale — the ack is older than the request — and is read as such.
#    The cost of a second-truncated ack read as stale is one extra launch or one extra sweep
#    re-ack; the sweep's own ack lands in a later second and is fresh on the next tick. Loosening
#    the freshness condition to save that one tick is not worth it.
# 1a. **A [datetime] input is used as-is, never round-tripped through a string.** The control
#    probe's ConvertFrom-Json turns an ISO string into a [datetime], and PowerShell's "$dt"
#    formats it to whole seconds — which would make a sub-second request read as acknowledged by
#    a same-second ack, the opposite of 1. A Utc or Unspecified kind is taken as UTC (the
#    AssumeUniversal rule of 3); a Local kind is converted.
# 2. **Parse failure MUST NOT throw here (F2-c).** The enclosing bug this helper serves is
#    "hold is silently unacknowledged". An unparseable timestamp on that path must be treated as
#    "no acknowledgement", not as an unhandled exception that aborts the tick — otherwise the
#    fail direction of the sweep flips from launch-anyway to abort, which parks every project
#    the moment magickit returns a novel timestamp shape. ConvertTo-UtcInstant intentionally
#    throws (its callers want that); this one intentionally returns $null.
# 3. **AssumeUniversal + AdjustToUniversal + InvariantCulture** together pin the parse: a bare
#    timestamp with no `Z` still lands in UTC (rather than the local machine's TZ, which would
#    produce off-by-hours "stale minutes" values), and the parse never depends on the current
#    culture's date format.
function ConvertFrom-ControlTimestamp {
    param($Value)
    if ($null -eq $Value) { return $null }
    if ($Value -is [datetimeoffset]) { return $Value.ToUniversalTime() }
    if ($Value -is [datetime]) {
        if ($Value.Kind -eq [System.DateTimeKind]::Local) { return ([datetimeoffset]$Value).ToUniversalTime() }
        return [datetimeoffset]::new([datetime]::SpecifyKind($Value, [System.DateTimeKind]::Utc))
    }
    $s = "$Value"
    if ([string]::IsNullOrWhiteSpace($s)) { return $null }
    try {
        return [datetimeoffset]::Parse(
            $s,
            [System.Globalization.CultureInfo]::InvariantCulture,
            [System.Globalization.DateTimeStyles]::AssumeUniversal -bor [System.Globalization.DateTimeStyles]::AdjustToUniversal)
    }
    catch { return $null }
}

# Merge-on-write: re-read the file just before writing and preserve any keys the operator removed
# during the tick. Used for the quarantine.json state file, where BOTH the sweep and an external
# tool (Clear-Quarantine) may write during a sweep run. (The head-skip state file
# state\head_skip.json is written exclusively by the CLI, so it does not need this treatment; the
# old state\heads.json that shared this discipline is gone — see msg-1432 §W-2.)
#
# WHY IT EXISTS. A tick reads its state files once at start and holds them in memory for the whole
# sweep (measured minutes on a real AI-driven candidate). If an operator runs Clear-Quarantine
# midway through, their script perfectly removes the entry from disk — but a few minutes later, the
# sweep flushes its stale in-memory map back to disk and RESURRECTS the entry. The operator's
# action is silently destroyed, the thread stays skipped, and the whole point of "clearing is a
# human act" collapses. (Tier B naysayer, PR #138 round 3.)
#
# The fix narrows the race from "the entire tick duration" (minutes) to "the gap between the
# re-read and the write" (sub-millisecond). Closing that residual window fully would require a
# real file lock, which is not a good trade because a multi-minute sweep holding a lock blocks
# every operator action for that entire time — and the whole reason the operator has this button
# is that a human's turnaround is measured in seconds. Narrowing to sub-ms IS the operational fix.
#
# MERGE POLICY:
#   - Every key currently on disk that the sweep did not touch is kept from disk. This is why the
#     merge starts by copying the current disk state in full.
#   - For every key the sweep TOUCHED IN MEMORY:
#       * if it was present at sweep START (in $OriginalKeys) AND is still present on disk after
#         re-read → the sweep's in-memory version wins (age-driven state transitions, updates);
#       * if it was present at sweep START but NOT on disk after re-read → the operator removed it
#         during the sweep — DO NOT resurrect. This IS the operator-clear-survives contract;
#       * if it was NOT present at sweep start → it is a new add this tick, write through.
#         Only the sweep adds keys to these two files, so this branch is not contested.
function Merge-StateForWrite {
    param(
        [hashtable]$Memory,
        [string[]]$OriginalKeys,
        [string]$DiskPath
    )
    $current = Get-JsonState -Path $DiskPath
    $out = @{}
    foreach ($k in @($current.Keys)) { $out[$k] = $current[$k] }
    foreach ($k in @($Memory.Keys)) {
        $wasOriginal = ($OriginalKeys -contains $k)
        if ($wasOriginal) {
            # Present at sweep start. Respect an operator removal; otherwise apply our updates.
            if ($current.ContainsKey($k)) { $out[$k] = $Memory[$k] }
        }
        else {
            # New this tick — the sweep added it. Nothing external adds to these files.
            $out[$k] = $Memory[$k]
        }
    }
    return $out
}

# Refresh an evaluated.json entry's last_evaluated_at while preserving its first_seen_at. Called
# from every disposition that ACTUALLY REACHED the candidate — i.e. every candidate that received
# a decide() verdict this tick (LAUNCH, DEFER, or SKIP) — plus the launched thread's own
# post-verdict tick where the head_skip predicate's decision was consulted.
#
# W-2c (Bohr msg-1432): every decide verdict is an evaluation. That includes LAUNCHes the sweep
# actually spawned, LAUNCH verdicts the sweep did NOT act on (because the K-budget capped or an
# earlier candidate did work), DEFERs (backoff timing check happened), and SKIPs (Stage-1
# stop-token judgment happened). All of them mean "the sweep asked its question about this
# candidate this tick" — which is what this metric measures. This supersedes the old
# head-cache-match branch (Test-CanSkip) — that branch is gone, and the new predicate's
# SKIP/DEFER verdicts stand in for it (msg-1432 §W-2c; forbidden not to update: a chain-cutoff
# thread stuck on NEXT: NotAPersona SKIPs every tick under the new predicate and would otherwise
# be structurally invisible to starvation).
#
# WHY OTHER DISPOSITIONS DO NOT. `held` / `quarantined-skipped` / `not-reached` all mean the sweep
# never actually asked the question this tick — a HELD candidate is deliberately withheld by the
# operator (and never even reaches the decide batch), a quarantined-skipped candidate is deferred
# until human clear (excluded from decide by the wrapper), and a not-reached candidate is one the
# sweep never got to (K-budget hit, earlier candidate did work). None of them advance the "how
# long since I actually reached this?" clock. That is the design's Q4 honesty rule and it is
# load-bearing — the metric only means anything because these DO age past 24h.
#
# The value in $State[$Key] may be a hashtable (freshly written this tick) or a PSCustomObject
# (round-tripped from disk). Dot access to .first_seen_at works on both — same duck-typing pattern
# as Get-FingerprintHint.
function Update-EvaluatedTimestamp {
    param([hashtable]$State, [string]$Key, [datetime]$Now)

    # ConvertFrom-Json auto-parses ISO 8601 strings into DateTime objects. So a first_seen_at read
    # from disk is a [DateTime], not a [string]. Normalise back to a canonical ISO string on the
    # way out so downstream readers always receive the same shape regardless of whether the value
    # came from disk or from an in-memory write earlier this tick.
    $firstSeen = $null
    $launchWait = $null
    if ($State.ContainsKey($Key) -and $null -ne $State[$Key]) {
        $priorInstant = ConvertTo-UtcInstant $State[$Key].first_seen_at
        if ($priorInstant) { $firstSeen = $priorInstant.ToString("o") }
        # launch_wait_since (T-sweep-starves-deep-candidates) is carried through unchanged. An
        # evaluation is NOT a launch, and resetting the wait clock here is the exact masking that
        # hid #392 / #361 / #359 from the old starvation metric.
        $priorWait = ConvertTo-UtcInstant $State[$Key].launch_wait_since
        if ($priorWait) { $launchWait = $priorWait.ToString("o") }
    }
    $row = @{ last_evaluated_at = $Now.ToUniversalTime().ToString("o") }
    if ($firstSeen) { $row.first_seen_at = $firstSeen }
    if ($launchWait) { $row.launch_wait_since = $launchWait }
    $State[$Key] = $row
}

# May a held project's launch be optimised away this tick?
#
# ONLY once the loop has acknowledged THIS hold. `desired_state` is the operator's request;
# `observed_state = 'hold'` is the acknowledgement, written by a launched conductor
# (``LoopControlReader.report_observed``) or, when nothing launches, by the sweep itself
# (Invoke-HoldAckViaPark). Dropping the launch on `desired` alone starves that write-back, which the
# dashboard uses to tell "stopping" from "stopped" — the hold shows as pending forever, which reads
# as the loop ignoring the stop switch.
#
# Confirmed in production, and the way it was confirmed is the point: on 2026-08-06 both projects sat
# at `hold`, and `spirrow-voxelworld` had `observed_state: null` — never acknowledged, because it was
# never launched. `spirrow-mindwire` had `observed: hold` only because its control probe happened to
# FAIL that tick, so the sweep failed open, launched, and the conductor landed the write-back. A
# transient outage was the only reason the feedback loop ever closed. (Tier B naysayer on PR #126.)
#
# FRESHNESS (F2, T-hold-observed-freshness-and-unlaunched-tick-ack). The predicate is exactly
# "desired = hold AND Test-HoldAckStale returns $null": observed_state = 'hold' AND, when both
# timestamps parse, observed_at >= desired_at, compared strictly as instants; when either timestamp
# is missing or unparseable (older magickit), observed_state alone decides, and nothing throws. The
# warning line, this gate and the sweep's own acknowledgement all use that one verdict, so the log
# cannot say "not acknowledged" while the sweep withholds the launch, or the reverse. An
# `observed: hold` left over from an EARLIER hold is stale and does not count: the project launches
# (fail-open; the cost is one launch) or, when nothing launches this tick, the sweep acknowledges
# it after the candidate loop (F1, `--why no-launch`). F1 and F2 go together: without the sweep's
# write, a stale hold of a project with nothing to launch would pay the head probe, 1b and park-wake
# every tick and never be acknowledged.
#
# So a hold pays for at most one process start or one sweep report; every tick after the
# acknowledgement costs one MCP read.
function Test-HoldObserved {
    param($Control)

    if ($null -eq $Control) { return $false }          # unreadable probe — fail open, launch
    if ($Control.desired_state -ne 'hold') { return $false }
    return ($null -eq (Test-HoldAckStale -Control $Control))
}

# HOLD-acknowledgement freshness verdict — pure predicate, extracted for testability.
#
# Called ONLY when the operator has asked for HOLD ($Control.desired_state -eq 'hold'). Returns
# $null when the acknowledgement is fresh (nothing to warn about); returns
# @{ Reason = <string> } when the acknowledgement has not landed and the sweep should log the
# HOLD NOT ACKNOWLEDGED line. This shape lets the caller stay a single `if ($null -ne $verdict)`
# branch and keeps the two ack-not-landed messages distinguished only in `.Reason` (the outer
# log line is the same greppable prefix for both, per Bohr msg-2789 §3).
#
# Three edges caught by PR #279 naysayer review (rounds 1 & 2) that the naive freshness check
# misses. The invariant they compose to is:
#
#   observed_state = 'hold' is the acknowledgement itself; observed_at is only a freshness metric.
#
# Every silent-verdict path below must therefore confirm observed_state = 'hold'. Every
# ack-not-landed path is either "no hold observation was ever reported" or "the observation is
# stale relative to the request".
#
# (1) OLDER MAGICKIT SERVERS (no timestamp fields). Servers on the old schema return $null for
#     BOTH desired_at and observed_at while still setting observed_state = 'hold'. In that case
#     the ack HAS landed — we simply cannot measure its freshness — and the correct verdict is
#     "fresh" (silent). Treating a null observed_at as "never acknowledged" would fire a false
#     warning on every tick against those hosts (PR #279 review round 1, blocking objection #1).
#     Only when observed_state itself is NOT 'hold' does a null observed_at mean "never
#     acknowledged".
#
# (2) LAG IS MEASURED FROM desired_at, NOT observed_at. The operator's question is "how long
#     has my HOLD request been sitting unacknowledged?", which is UtcNow - desired_at.
#     Subtracting observed_at instead measures how long it has been since the daemon last
#     observed ANYTHING for this project — after a maintenance gap that number can be days
#     even though the pending HOLD is 10 seconds old (PR #279 review round 1, blocking
#     objection #2). Both raw timestamps still appear in the outer log line's `desired_at=…` /
#     `observed_at=…` display; the summary metric quoted in `.Reason` is the request-pending
#     duration.
#
# (3) A FRESH observed_at DOES NOT IMPLY AN ACK. The daemon can refresh observed_at during a
#     routine status update while still reporting observed_state = 'run' — the timestamp is a
#     heartbeat, not a state transition. If we treated observed_at >= desired_at as a
#     sufficient condition on its own, that heartbeat would silence the warning against a
#     hold the daemon has not entered (PR #279 review round 2, blocking objection). The fresh
#     branch must also require observed_state = 'hold'; when the timestamp is fresh but the
#     state is something else, the correct verdict is "not acknowledged" (with the observed
#     state quoted for triage — the operator asked for hold and got run/supervised/other).
function Test-HoldAckStale {
    param($Control, $Now)

    if ($null -eq $Control)                          { return $null }
    if ($Control.desired_state -ne 'hold')           { return $null }

    $desiredAt = ConvertFrom-ControlTimestamp $Control.desired_at
    $observedAt = ConvertFrom-ControlTimestamp $Control.observed_at

    if ($null -eq $observedAt) {
        # Edge (1). observed_state is the acknowledgement itself; the timestamp is only for
        # freshness. An old magickit that acknowledges without a timestamp is still acknowledged.
        if ($Control.observed_state -eq 'hold') { return $null }
        return @{ Reason = 'never acknowledged' }
    }

    if ($null -eq $desiredAt) {
        # desired_at is unmeasurable, so freshness is unmeasurable — but observed_state still
        # tells us whether the daemon is in hold. Same asymmetry as edge (1): silent only when
        # the state IS hold; warn otherwise (edge (3) applied to the missing-desired_at branch).
        if ($Control.observed_state -eq 'hold') { return $null }
        return @{ Reason = "not acknowledged (observed_state=$($Control.observed_state))" }
    }

    if ($observedAt -ge $desiredAt) {
        # Edge (3). A fresh timestamp only counts as an acknowledgement when observed_state
        # is actually 'hold'. Otherwise the timestamp is a heartbeat over a non-hold state.
        if ($Control.observed_state -eq 'hold') { return $null }
        return @{ Reason = "not acknowledged (observed_state=$($Control.observed_state))" }
    }

    # Edge (2). Lag is UtcNow - desired_at (how long the operator's request has been pending),
    # NOT UtcNow - observed_at (how long since the last observation of any kind). The observed
    # state is stale here regardless of value, so we do not gate this branch on observed_state.
    $nowUtc = if ($null -eq $Now) { [datetimeoffset]::UtcNow } else { $Now }
    $lagMinutes = [math]::Round(($nowUtc - $desiredAt).TotalMinutes, 1)
    return @{ Reason = "$lagMinutes minutes stale" }
}

# --- resource-axis HOLD gate (T-loop-control-keyed-by-project-resource-is-the-repo §5a v2) ------
#
# May a candidate's launch be optimised away because SOME OTHER project's HOLD covers the SAME
# repository this candidate writes to?
#
# `loop_control_*` is keyed by chatroom project. Repositories are the actual contended resource,
# and the two axes do not agree: `spirrow-magickit` has 8 candidates whose `repo_dir` is
# `mindwire-impl` (measured 2026-09-09), so a HOLD on `spirrow-mindwire` does not stop those
# even though they push to the same GitHub repo every `spirrow-mindwire` candidate does. See the
# specifying thread for the full mapping (§2).
#
# This predicate is the ADDITIVE part of the gate: it can hold more, never fewer. Correctness
# is easy to argue for that shape — a false-positive shows up as a stall the derivation-chain
# log line explains (D-KEY-4c(4) requires it be logged); a false-negative degrades gracefully
# to today's behaviour (project-only judgment).
#
# It is a PURE function (no I/O, no subprocess, no git) so `tests/Test-SweepHoldGate.ps1` can
# AST-extract it and exercise it in isolation. The resolution that produces
# `$PredictedResourceByRepoDir` happens in the tick preparation stage via
# `Invoke-PredictedResourceProbe`, not here — the naming discipline is D-KEY-4c(1) in the
# specifying thread (the identifier `Predicted` marks a value that MUST NOT reach the
# fail-closed enforcer layer; the wrapper is the OPTIMISATION layer, and A — a resource axis
# on `loop_control_*` itself — is the eventual enforcer, not yet implemented).
#
# Fail-open on every arm (D-KEY-4c(2)): unresolved candidate, missing owner map, unknown
# owning project — all return $false, and the candidate falls through to project-only
# judgment (= today's behaviour). The only condition that returns $true is: predicted resource
# is known AND owner map names an owning project for it AND that owning project's control is
# `Test-HoldObserved`.
function Test-HoldForCandidate {
    param(
        $Candidate,
        $PredictedResourceByRepoDir,
        $OwnerMap,
        $ControlByProject
    )

    # Any missing input is fail-open. The wrapper never HOLDS a candidate because it lost a
    # hashtable — that would be the "silent stall" mode D-KEY-4c(4) exists to prevent.
    if ($null -eq $Candidate) { return $false }
    if ($null -eq $PredictedResourceByRepoDir) { return $false }
    if ($null -eq $OwnerMap) { return $false }
    if ($null -eq $ControlByProject) { return $false }

    $entry = $PredictedResourceByRepoDir[$Candidate.repo_dir]
    if ($null -eq $entry) { return $false }
    $predicted = [string]$entry.predicted_resource
    if ([string]::IsNullOrWhiteSpace($predicted)) { return $false }

    $ownerProject = [string]$OwnerMap[$predicted]
    if ([string]::IsNullOrWhiteSpace($ownerProject)) { return $false }

    $ownerControl = $ControlByProject[$ownerProject]
    return (Test-HoldObserved -Control $ownerControl)
}

# --- bounded probe launcher (T-parked-humans-probe-has-no-timeout, Bohr msg-5414 §1–§2) ----------
#
# WHY: every post-processing probe used to be `& uv run python <script>` (some fed via `$payload |`)
# with NO upper bound on the wait. On 2026-10-01 the parked-humans probe sat at 0 CPU / 0 TCP for
# 20+ minutes, the wrapper never returned, the scheduled task refused every later start
# (0x800710E0), and every project's conductor stopped for ~77 minutes — silently. One probe that
# can wait forever is a silent stop of the whole loop.
#
# THE CONTRACT (helper side — process control only):
#   * The helper knows nothing about the target script's CLI. It takes argv, launches
#     `uv run [<UvOptions...>] python <argv...>` from the repo root (UvOptions is empty unless the
#     caller passes uv's own flags, e.g. `--directory <root> --quiet` — Bohr msg-5611 §2), and
#     never writes to the child's stdin: stdin is
#     redirected and CLOSED immediately after start, so the child and every grandchild inherit an
#     already-closed pipe instead of the console or this process's stdin.
#   * Payloads never go through stdin or argv. The CALLER writes structured data to a temp file
#     (New-ProbeInputFile), passes the path with the target script's own file flag, and removes the
#     file in `finally` (Remove-ProbeInputFile). argv only ever carries short scalars.
#   * stdout / stderr are read with ReadToEndAsync so a full pipe cannot deadlock the child.
#   * On timeout: Kill($true) — the whole tree (uv -> venv trampoline -> python) — then
#     WaitForExit($KillGraceMs). NEVER the parameterless WaitForExit(): it also waits for the
#     redirected streams to close, and a surviving grandchild holding the pipe would hang us again.
#     The stream tasks are abandoned on this path for the same reason.
#   * Every wait in here is bounded. On the normal path the stream tasks are awaited for at most
#     $KillGraceMs after the root exited; a grandchild that outlived its parent and keeps the pipe
#     open is killed and reported, not waited on.
#
# Returns @{ ok; timedOut; killConfirmed; code; stdout; stderr; elapsedSec; pid; error }.
#   ok        $true when the process ran to completion within the bound (any exit code)
#   timedOut  $true when the bound fired and the tree was killed
#   error     $null, or a diagnostic for a failed start / unclosed streams / timeout
# Each caller keeps its own fail-open / fail-closed policy for a non-ok result.
#
# Reusable as is by T-silent-stops-need-a-generic-watchdog-and-a-loud-stand-down (msg-5323 §3):
# this is the inner net (bounded per probe); that thread's watchdog is the outer net.
$HeadSkipProbeTimeoutSeconds = 120
$HeadProbeTimeoutSeconds = 120
$ParkedHumansProbeTimeoutSeconds = 120
# scripts/jev_material.py (2e-2b-2): a local file read, no network. Same bound as its siblings; on a
# timeout the PUT goes out without `jev` (display only, fail-open).
$JevMaterialProbeTimeoutSeconds = 120
# spirrow_mindwire.decision_request.operator_material (T-discretion-precedents-inject-into-role-turns
# PR-3): one chatroom_get_thread read of the parked head. Same bound as its siblings; on a timeout
# the operator-work PUT is skipped (logged as local) and the raw ping still fires.
$OperatorMaterialProbeTimeoutSeconds = 120
# scripts/unregistered_threads.py: one paged chatroom_list_threads walk per project (msg-5889 D-2).
$UnregisteredThreadsProbeTimeoutSeconds = 120
# scripts/open_prs_by_project.py (T-digest-lacks-project-liveness-view): one GitHub listing per
# clones repo, on the digest tick only.
$OpenPrsByProjectProbeTimeoutSeconds = 120
# scripts/thread_references.py (T-thread-relations-unused-so-parallel-rule-cannot-be-checked): one
# listing per project plus a bounded number of thread reads (--max-fetch), every tick.
$ThreadReferencesProbeTimeoutSeconds = 120
# At most this many D-3 merge lines in the digest; the rest are counted as `+N 件`.
$ThreadReferencesDigestMaxLines = 5
# The liveness view's same-tick snapshot (R-10): the future L2's content. Never linked from Discord.
$projectLivenessSnapshotPath = Join-Path $dataDir "state\project-liveness.json"
$ControlProbeTimeoutSeconds = 120
$PredictedResourceProbeTimeoutSeconds = 120
$GateBootstrapProbeTimeoutSeconds = 120
# 1b (T-pr-event-advances-thread): one chatroom read per open thread of the project, plus a GitHub
# read only for threads whose tail is a PR-gate relay. Longer than the single-call probes for that.
$PrEventAdvanceProbeTimeoutSeconds = 300
# Park wake (T-next-line-carries-who-not-why Slice 3, D-7): the same per-open-thread read as 1b,
# plus one fact read per distinct trigger. Same bound as 1b for the same reason.
$ParkWakeProbeTimeoutSeconds = 300
# Get-FailureClass -> spirrow_mindwire.stall_ledger (Bohr msg-5611 §3). The classifier itself runs in
# milliseconds; the bound is the same as the other probes because uv -> python start-up alone took
# ~75 s in msg-5322.
$FailureClassProbeTimeoutSeconds = 120
$ProbeKillGraceMs = 5000
$ProbeInputFilePrefix = 'mindwire-probe-'
$ProbeInputFileMaxAgeMinutes = 60
# Where probe input files live. %TEMP% in production; tests point it at a private directory so a
# leaked file is countable.
$ProbeInputDirectory = [System.IO.Path]::GetTempPath()

# The full command line Invoke-BoundedUvProbe starts, element 0 being the executable. Pure, so the
# argv composition is testable without launching anything. UvOptions (uv's own flags) go right after
# the first two Launcher elements — which must be `uv run` — and before the interpreter, which is the only place
# uv reads them; with UvOptions empty the result is exactly Launcher + Arguments, as before.
function Get-BoundedProbeCommandLine {
    param(
        [Parameter(Mandatory)][string[]]$Launcher,
        [string[]]$UvOptions = @(),
        [string[]]$Arguments = @()
    )
    $line = [System.Collections.Generic.List[string]]::new()
    $opts = @($UvOptions | Where-Object { $null -ne $_ })
    # Checked by shape, not only by length: the insertion point is index 2 because that is where
    # `uv run` ends, so a launcher that is not literally `uv run <interpreter>` (e.g. a 3-element
    # `pwsh -NoProfile -File`) is refused rather than given uv flags it would misread.
    # The basename is taken by splitting on BOTH separators: System.IO.Path on Linux does not treat
    # `\` as a separator, so GetFileNameWithoutExtension('C:\bin\uv.exe') is not 'uv' there.
    $exeLeaf = ([string]$Launcher[0] -split '[\\/]')[-1] -replace '\.[^.]*$', ''
    $isUvRun = $Launcher.Count -ge 3 -and
        $exeLeaf -ieq 'uv' -and
        [string]$Launcher[1] -ceq 'run'
    if ($opts.Count -gt 0 -and -not $isUvRun) {
        throw "Get-BoundedProbeCommandLine: -UvOptions needs a launcher of the form 'uv run <interpreter>' (got: $($Launcher -join ' '))"
    }
    for ($i = 0; $i -lt $Launcher.Count; $i++) {
        if ($i -eq 2) { foreach ($o in $opts) { $line.Add([string]$o) } }
        $line.Add([string]$Launcher[$i])
    }
    foreach ($a in $Arguments) { $line.Add([string]$a) }
    return , $line.ToArray()
}

function Invoke-BoundedUvProbe {
    param(
        [Parameter(Mandatory)][string[]]$Arguments,
        [Parameter(Mandatory)][int]$TimeoutSeconds,
        [Parameter(Mandatory)][string]$Label,
        [int]$KillGraceMs = $ProbeKillGraceMs,
        [string]$WorkingDirectory = $repoRoot,
        # The command prefix. Production always uses the default; tests substitute a fake probe
        # launcher (e.g. pwsh -File) so the bound and the tree kill run without uv.
        [string[]]$Launcher = @('uv', 'run', 'python'),
        # uv's own options, inserted between `uv run` and `python` (see Get-BoundedProbeCommandLine).
        # Empty by default: a caller that does not pass it gets exactly the argv it got before.
        [string[]]$UvOptions = @(),
        # Extra environment variables for the child (name -> value). Empty by default, so every
        # existing caller's environment is unchanged.
        [hashtable]$Environment = @{}
    )

    $result = @{
        ok = $false; timedOut = $false; killConfirmed = $false; code = $null
        stdout = ''; stderr = ''; elapsedSec = 0.0; pid = $null; error = $null
    }
    # A malformed launcher/option combination is an error RESULT like a failed start, never an
    # exception: every caller's fail-open / fail-closed policy keys on the result, not on a throw.
    try { $commandLine = Get-BoundedProbeCommandLine -Launcher $Launcher -UvOptions $UvOptions -Arguments $Arguments }
    catch {
        $result.error = "invalid command line: $($_.Exception.Message)"
        return $result
    }
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $commandLine[0]
    foreach ($a in @($commandLine | Select-Object -Skip 1)) { $psi.ArgumentList.Add([string]$a) }
    if ($WorkingDirectory) { $psi.WorkingDirectory = $WorkingDirectory }
    $psi.UseShellExecute = $false
    $psi.RedirectStandardInput = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
    $psi.StandardErrorEncoding = [System.Text.Encoding]::UTF8
    # The streams are decoded as UTF-8 above; have python encode them that way too instead of the
    # console code page (machine-read JSON is ASCII either way — this keeps log tails legible).
    $psi.Environment['PYTHONIOENCODING'] = 'utf-8'
    foreach ($k in $Environment.Keys) { $psi.Environment[[string]$k] = [string]$Environment[$k] }

    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $proc = $null
    try {
        $proc = [System.Diagnostics.Process]::Start($psi)
    }
    catch {
        $result.error = "cannot start $($Launcher[0]): $($_.Exception.Message)"
        return $result
    }
    try {
        $result.pid = $proc.Id
        # Closed before anything else runs: nothing in the tree can block on reading stdin.
        try { $proc.StandardInput.Close() } catch { }
        $stdoutTask = $proc.StandardOutput.ReadToEndAsync()
        $stderrTask = $proc.StandardError.ReadToEndAsync()

        if (-not $proc.WaitForExit([int]([TimeSpan]::FromSeconds($TimeoutSeconds).TotalMilliseconds))) {
            $result.timedOut = $true
            try { $proc.Kill($true) } catch { }
            # Bounded on purpose — see the header. The streams are NOT awaited on this path.
            $result.killConfirmed = [bool]$proc.WaitForExit($KillGraceMs)
            $sw.Stop()
            $result.elapsedSec = [Math]::Round($sw.Elapsed.TotalSeconds, 1)
            if (-not $result.killConfirmed) {
                Write-Log "KILL-UNCONFIRMED pid=$($result.pid) label=$Label (root still alive ${KillGraceMs}ms after Kill(entireProcessTree))"
            }
            Write-Log "TIMEOUT label=$Label elapsed=$($result.elapsedSec)s pid=$($result.pid) (bound ${TimeoutSeconds}s, process tree killed)"
            $result.error = "timed out after ${TimeoutSeconds}s (process tree killed)"
            return $result
        }

        $result.code = $proc.ExitCode
        $streamsDone = $false
        try { $streamsDone = [System.Threading.Tasks.Task]::WaitAll([System.Threading.Tasks.Task[]]@($stdoutTask, $stderrTask), $KillGraceMs) }
        catch { $streamsDone = $false }
        $sw.Stop()
        $result.elapsedSec = [Math]::Round($sw.Elapsed.TotalSeconds, 1)
        if (-not $streamsDone) {
            # The root exited but something it spawned still holds the pipe. Kill what is left of
            # the tree and report — never wait on it.
            try { $proc.Kill($true) } catch { }
            Write-Log "STREAMS-UNCLOSED label=$Label pid=$($result.pid) exit=$($result.code) (output pipe still open ${KillGraceMs}ms after exit)"
            $result.error = "process exited $($result.code) but its output streams did not close within ${KillGraceMs}ms"
            return $result
        }
        $result.stdout = $stdoutTask.Result
        $result.stderr = $stderrTask.Result
        $result.ok = $true
        return $result
    }
    finally {
        if ($proc) {
            try { if (-not $proc.HasExited) { $proc.Kill($true) } } catch { }
            $proc.Dispose()
        }
    }
}

# Output lines of a bounded probe, stdout first then stderr — the same material the old `2>&1`
# capture held, used for log / diagnostic tails. JSON is parsed from stdout only.
function Get-ProbeOutputLines {
    param([hashtable]$Result)
    $lines = @()
    foreach ($s in @($Result.stdout, $Result.stderr)) {
        if ($s) { $lines += @($s -split "`r?`n" | Where-Object { $_ -ne '' }) }
    }
    return , $lines
}

function Get-ProbeJsonLine {
    param([hashtable]$Result)
    if (-not $Result.stdout) { return $null }
    return ($Result.stdout -split "`r?`n" | Where-Object { $_.TrimStart().StartsWith('{') } | Select-Object -Last 1)
}

# Write a probe payload to %TEMP%\mindwire-probe-<label>-<guid>.json (UTF-8, no BOM) and return
# the path. The caller owns the file and MUST hand it to Remove-ProbeInputFile in `finally`.
# The content is written verbatim: most probes hand JSON (`-Json`), while Get-FailureClass hands a
# raw session-log tail and says so with the `-Text` alias (Einstein msg-5612 advisory 1). The name
# keeps the .json extension either way, because Remove-StaleProbeInputFiles sweeps
# `mindwire-probe-*.json` — a different extension would escape the startup backstop.
function New-ProbeInputFile {
    param(
        [Parameter(Mandatory)][Alias('Text')][AllowEmptyString()][string]$Json,
        [Parameter(Mandatory)][string]$Label,
        [string]$Directory = $ProbeInputDirectory
    )
    $safe = ($Label -replace '[^A-Za-z0-9-]', '-')
    $name = '{0}{1}-{2}.json' -f $ProbeInputFilePrefix, $safe, [guid]::NewGuid().ToString('N')
    $path = Join-Path $Directory $name
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($path, $Json, $utf8NoBom)
    return $path
}

# Remove a probe input file: up to $Attempts tries $DelayMs apart (a just-killed child may still
# hold the handle for a moment). A final failure is LOGGED — never thrown, never silenced. The
# stale-file sweep at the next wrapper start is the backstop.
function Remove-ProbeInputFile {
    param([string]$Path, [int]$Attempts = 3, [int]$DelayMs = 200)
    if ([string]::IsNullOrEmpty($Path)) { return }
    $lastError = $null
    for ($i = 1; $i -le $Attempts; $i++) {
        if (-not (Test-Path -LiteralPath $Path)) { return }
        try {
            Remove-Item -LiteralPath $Path -Force -ErrorAction Stop
            return
        }
        catch {
            $lastError = $_.Exception.Message
            if ($i -lt $Attempts) { Start-Sleep -Milliseconds $DelayMs }
        }
    }
    Write-Log "WARN probe temp file not removed: $Path ($lastError)"
}

# Startup backstop: delete probe input files older than $MaxAgeMinutes. Every such file finishes
# its job in seconds, so an hour-old one is certainly debris. One that cannot be deleted (still
# locked) is left for the next run; the failure is logged, not thrown.
function Remove-StaleProbeInputFiles {
    param(
        [string]$Directory = $ProbeInputDirectory,
        [int]$MaxAgeMinutes = $ProbeInputFileMaxAgeMinutes
    )
    $cutoff = (Get-Date).ToUniversalTime().AddMinutes(-$MaxAgeMinutes)
    $stale = @(Get-ChildItem -LiteralPath $Directory -Filter "$ProbeInputFilePrefix*.json" -File -ErrorAction SilentlyContinue |
        Where-Object { $_.LastWriteTimeUtc -lt $cutoff })
    foreach ($f in $stale) {
        try { Remove-Item -LiteralPath $f.FullName -Force -ErrorAction Stop }
        catch { Write-Log "WARN stale probe temp file not removed: $($f.FullName) ($($_.Exception.Message)) — next run retries" }
    }
}

# --- head-skip nomination predicate wiring (T-sweep-intake-and-quarantine-stalls) ---------------
#
# The skip rule now lives inside scripts/head_skip_decide.py (module: head_skip.py). The wrapper's
# only job is to feed the CLI a candidate batch (thread_id / head_msg_id / control_state), read
# back the verdicts, and act on them. See Bohr msg-1430 §W-2 for the frozen contract; the key
# points restated here (source-of-truth = the CLI):
#
#   - The CLI owns the state file at $headSkipStatePath. The wrapper does NOT read or write it.
#   - The atomicity of the write, the "corrupt or missing → empty" recovery, and the head-body
#     re-fetch on cache miss are all inside the CLI.
#   - The wrapper calls in TWO PHASES: `--mode decide` once at the start of the tick over ALL
#     the eligible candidates of one project (batch), then `--mode commit-launch` per candidate
#     it actually chooses to spawn, BEFORE the spawn. LAUNCH verdicts the wrapper does not act
#     on are left uncommitted — that is what prevents the "phantom-launched" starvation loop
#     the CLI's docstring calls out.
#   - Failure classification is two-layered (msg-1430 §W-3):
#       * candidate-data errors (a body fetch that fails for a single thread) are handled INSIDE
#         the CLI and returned as an UNRESOLVED-token LAUNCH — the wrapper does nothing.
#       * SYSTEMIC failures (interpreter missing, decide.py itself crashes, output not parseable,
#         non-zero exit) FAIL CLOSED: the wrapper `throw`s, the catch above sets $exitCode=1,
#         and the tick aborts without persisting anything. Rationale: if `decide` is broken then
#         `commit-launch` is broken too (same interpreter, same module), so a fail-open LAUNCH
#         would spawn conductors without ever recording their launches — bypassing the backoff
#         CAP entirely and reproducing the exponential-launch spiral #140 was written to fix.
#         The cost of the fail-closed direction is that a persistently-broken decide silences
#         every candidate at once — the digest's flooding starvation section is the signal.

# Invoke `head_skip_decide.py --mode decide` for one project. Returns:
#   @{
#       ok       = $true / $false
#       verdicts = @{ thread_id -> verdict-hashtable } on success, @{} on failure
#       error    = $null on success, or a diagnostic string on failure
#   }
# A returned `ok=$false` is a SYSTEMIC failure — the caller must fail-closed on it (W-3 layer 2).
function Invoke-HeadSkipDecide {
    param(
        [string]$Project,
        [array]$Candidates,
        [string]$StateFilePath,
        [string]$Mode = 'decide'
    )

    $decideScript = Join-Path $repoRoot "scripts\head_skip_decide.py"
    if (-not (Test-Path -LiteralPath $decideScript)) {
        return @{ ok = $false; verdicts = @{}; error = "head_skip_decide.py not found at $decideScript" }
    }

    # Build the JSON array of candidates. Empty / null head_msg_id and control_state are legal —
    # the CLI treats them as "unknown" and fails open in the fetch / progression checks.
    $items = @()
    foreach ($c in $Candidates) {
        $hid = if ($null -ne $c.head_msg_id) { "$($c.head_msg_id)" } else { "" }
        $ctl = if ($null -ne $c.control_state) { "$($c.control_state)" } else { "" }
        $items += @{
            thread_id     = "$($c.thread_id)"
            head_msg_id   = $hid
            control_state = $ctl
        }
    }
    $payload = ConvertTo-Json -InputObject @($items) -Depth 4 -Compress

    # Same invocation path as every other probe (Invoke-BoundedUvProbe): `uv run python` from the
    # repo root so the module import resolves against this checkout. Reusing the same interpreter
    # path is deliberate (msg-1430 §W-3 tail): there is never a version where `decide` and
    # `commit-launch` disagree on runtime. The batch goes through a temp file (`--candidates`),
    # never stdin (T-parked-humans-probe-has-no-timeout). A timeout is a SYSTEMIC failure here
    # like any other: ok=$false, and the caller fails closed (W-3 layer 2).
    $tmp = $null
    try {
        $tmp = New-ProbeInputFile -Json $payload -Label 'head-skip-decide'
        $r = Invoke-BoundedUvProbe -Label 'head-skip-decide' -TimeoutSeconds $HeadSkipProbeTimeoutSeconds `
            -Arguments @($decideScript, '--project', $Project, '--state-file', $StateFilePath, '--mode', $Mode, '--candidates', $tmp)
    }
    catch {
        return @{ ok = $false; verdicts = @{}; error = "head_skip decide invocation failed: $($_.Exception.Message)" }
    }
    finally { Remove-ProbeInputFile -Path $tmp }

    if (-not $r.ok) {
        return @{ ok = $false; verdicts = @{}; error = "head_skip decide invocation failed: $($r.error)" }
    }
    $code = $r.code
    $raw = Get-ProbeOutputLines -Result $r
    if ($code -ne 0) {
        $tail = ($raw | ForEach-Object { "$_" }) -join ' / '
        return @{ ok = $false; verdicts = @{}; error = "head_skip decide exited ${code}: $tail" }
    }

    $json = Get-ProbeJsonLine -Result $r
    if (-not $json) {
        return @{ ok = $false; verdicts = @{}; error = "head_skip decide produced no JSON on stdout" }
    }

    try {
        $obj = $json | ConvertFrom-Json
    }
    catch {
        return @{ ok = $false; verdicts = @{}; error = "head_skip decide output not JSON: $($_.Exception.Message)" }
    }

    $verdictMap = @{}
    if ($obj -and $obj.PSObject.Properties.Name -contains 'verdicts') {
        foreach ($v in @($obj.verdicts)) {
            $tid = "$($v.thread_id)"
            if ($tid) { $verdictMap[$tid] = $v }
        }
    }
    return @{ ok = $true; verdicts = $verdictMap; error = $null }
}

# Invoke `head_skip_decide.py --mode commit-launch --payload-file <tmp>` for one thread. Returns:
#   @{ ok = $true / $false; error = $null / diagnostic; launches_same_head = <int>; head_msg_id = <string> }
# `launches_same_head` / `head_msg_id` are read back from the record the CLI just committed and are
# the T42 stall watchdog's input to the conductor (src/spirrow_mindwire/conductor/stall.py). An
# unreadable record gives 0 / '' — which never stalls — rather than failing the commit: the commit
# itself succeeded, and the watchdog is a fallback, not a reason to abort the tick.
# Called BEFORE spawning the conductor session for the chosen candidate — that is the
# "session-start-before write" contract that survives a forced kill (head_skip.py docstring).
function Invoke-HeadSkipCommitLaunch {
    param(
        $Payload,
        [string]$StateFilePath
    )

    $decideScript = Join-Path $repoRoot "scripts\head_skip_decide.py"
    if (-not (Test-Path -LiteralPath $decideScript)) {
        return @{ ok = $false; error = "head_skip_decide.py not found at $decideScript" }
    }
    if ($null -eq $Payload) {
        return @{ ok = $false; error = "commit-launch payload is null" }
    }
    $payloadJson = ConvertTo-Json -InputObject $Payload -Depth 6 -Compress

    # `--payload-file`, never inline `--payload`: a JSON string in argv passes through three
    # quoting layers (pwsh -> uv -> venv trampoline -> python) that are not guaranteed to agree
    # (T-parked-humans-probe-has-no-timeout, Bohr msg-5410). Fail-closed on timeout, as on any
    # other systemic failure.
    $tmp = $null
    try {
        $tmp = New-ProbeInputFile -Json $payloadJson -Label 'head-skip-commit-launch'
        $r = Invoke-BoundedUvProbe -Label 'head-skip-commit-launch' -TimeoutSeconds $HeadSkipProbeTimeoutSeconds `
            -Arguments @($decideScript, '--state-file', $StateFilePath, '--mode', 'commit-launch', '--payload-file', $tmp)
    }
    catch {
        return @{ ok = $false; error = "head_skip commit-launch invocation failed: $($_.Exception.Message)" }
    }
    finally { Remove-ProbeInputFile -Path $tmp }
    if (-not $r.ok) {
        return @{ ok = $false; error = "head_skip commit-launch invocation failed: $($r.error)" }
    }
    $code = $r.code
    $raw = Get-ProbeOutputLines -Result $r
    if ($code -ne 0) {
        $tail = ($raw | ForEach-Object { "$_" }) -join ' / '
        return @{ ok = $false; error = "head_skip commit-launch exited ${code}: $tail" }
    }
    $launchesSameHead = 0
    $launchHeadMsgId = ''
    $readWarning = $null
    $jsonLine = @($raw | ForEach-Object { "$_" } | Where-Object { $_ -match '^\s*\{' }) | Select-Object -Last 1
    if ($jsonLine) {
        try {
            $rec = ($jsonLine | ConvertFrom-Json).record
            if ($null -ne $rec) {
                if ($null -ne $rec.launches_same_head) { $launchesSameHead = [int]$rec.launches_same_head }
                if ($null -ne $rec.head_msg_id_at_launch) { $launchHeadMsgId = [string]$rec.head_msg_id_at_launch }
            }
        }
        catch { $launchesSameHead = 0; $launchHeadMsgId = ''; $readWarning = "record JSON unparseable: $($_.Exception.Message)" }
    }
    # A committed LAUNCH always carries launches_same_head >= 1 (head_skip.commit_launch). Reading 0
    # back therefore means the record keys drifted from this reader (renamed in record_to_json) or
    # the JSON line is missing — which would disable the T42 watchdog without an error. Fail OPEN
    # (the launch still proceeds, count 0 = no watchdog) but LOUD: the caller logs this warning.
    # The key names are pinned against record_to_json by tests/test_conductor_stall.py.
    if ($null -eq $readWarning -and $launchesSameHead -lt 1) {
        $readWarning = 'launches_same_head missing or < 1 in the committed record (key drift?)'
    }
    # `commit_output` is the CLI's JSON line VERBATIM ({thread_id, record, prior_record}): it is the
    # payload Invoke-HeadSkipRevertLaunch feeds back, never round-tripped through ConvertFrom-Json
    # (which would re-shape its timestamps).
    return @{ ok = $true; error = $null; launches_same_head = $launchesSameHead; head_msg_id = $launchHeadMsgId; warning = $readWarning
              commit_output = $jsonLine }
}

# Invoke `head_skip_decide.py --mode revert-launch --payload-file <tmp>` to undo ONE commit-launch
# whose session never started — the daemon exited $DirtyCloneExitCode because the clone guard
# refused the clone (T-clone-guard-pin-ignored-only-in-mindwire, design v2.1 D-3a). $CommitOutput
# is Invoke-HeadSkipCommitLaunch's `commit_output`. Returns @{ ok; error }. The CLI refuses when
# the record moved since the commit, so a failure here never overwrites somebody else's write.
function Invoke-HeadSkipRevertLaunch {
    param([string]$CommitOutput, [string]$StateFilePath)
    $decideScript = Join-Path $repoRoot "scripts\head_skip_decide.py"
    if (-not (Test-Path -LiteralPath $decideScript)) {
        return @{ ok = $false; error = "head_skip_decide.py not found at $decideScript" }
    }
    if (-not $CommitOutput) { return @{ ok = $false; error = "no commit-launch output to revert" } }
    $tmp = $null
    try {
        $tmp = New-ProbeInputFile -Json $CommitOutput -Label 'head-skip-revert-launch'
        $r = Invoke-BoundedUvProbe -Label 'head-skip-revert-launch' -TimeoutSeconds $HeadSkipProbeTimeoutSeconds `
            -Arguments @($decideScript, '--state-file', $StateFilePath, '--mode', 'revert-launch', '--payload-file', $tmp)
    }
    catch {
        return @{ ok = $false; error = "head_skip revert-launch invocation failed: $($_.Exception.Message)" }
    }
    finally { Remove-ProbeInputFile -Path $tmp }
    if (-not $r.ok) { return @{ ok = $false; error = "head_skip revert-launch invocation failed: $($r.error)" } }
    if ($r.code -ne 0) {
        $tail = (Get-ProbeOutputLines -Result $r | ForEach-Object { "$_" }) -join ' / '
        return @{ ok = $false; error = "head_skip revert-launch exited $($r.code): $tail" }
    }
    return @{ ok = $true; error = $null }
}

# Invoke `head_skip_decide.py --mode commit-terminal --payload-file <tmp>` for one thread.
# Returns: @{ ok = $true / $false; error = $null / diagnostic }
#
# Called AFTER the conductor session returns — the mirror of commit-launch, and deliberately the
# other way round in time: a launch has to be recorded even if the session is killed mid-flight,
# whereas a terminal outcome only exists once there is an outcome to read (design §6.2).
#
# Called UNCONDITIONALLY on every parseable verdict, not only on the terminal reasons. The CLI
# clears the terminal state for any non-terminal reason, so the wrapper does not carry a second
# copy of the reason table — the one in head_skip.py's TERMINAL_STOP_REASONS stays the only one.
#
# FAIL-OPEN, unlike commit-launch. A failure here leaves the thread on the ordinary backoff, which
# is the behaviour that shipped before this existed; aborting the tick (commit-launch's rule)
# would trade a retry loop for a stopped sweep, and the retry loop is the lesser fault. The
# failure is logged.
function Invoke-HeadSkipCommitTerminal {
    param(
        [string]$ThreadId,
        [string]$StopReason,
        [string]$HeadMsgId,
        [string]$StateFilePath,
        # T-stall-ledger-shows-symptoms-not-roots: a `claim_refused` run's verdict and holders
        # (stop line `claim_verdict=` / `claim_holders=`). The CLI keeps them only on that reason.
        [string]$ClaimVerdict = '',
        [string]$ClaimHolders = ''
    )

    $decideScript = Join-Path $repoRoot "scripts\head_skip_decide.py"
    if (-not (Test-Path -LiteralPath $decideScript)) {
        return @{ ok = $false; error = "head_skip_decide.py not found at $decideScript" }
    }
    if ([string]::IsNullOrEmpty($ThreadId)) {
        return @{ ok = $false; error = "commit-terminal thread_id is empty" }
    }
    $payload = @{
        thread_id   = $ThreadId
        reason      = $StopReason
        head_msg_id = $HeadMsgId
    }
    if ($ClaimVerdict) { $payload.claim_verdict = $ClaimVerdict }
    if ($ClaimHolders) { $payload.claim_holders = $ClaimHolders }
    $payloadJson = ConvertTo-Json -InputObject $payload -Depth 4 -Compress

    # `--payload-file`, never inline `--payload` (see Invoke-HeadSkipCommitLaunch). Fail-open on
    # timeout like any other failure here: ok=$false, the caller logs it.
    $tmp = $null
    try {
        $tmp = New-ProbeInputFile -Json $payloadJson -Label 'head-skip-commit-terminal'
        $r = Invoke-BoundedUvProbe -Label 'head-skip-commit-terminal' -TimeoutSeconds $HeadSkipProbeTimeoutSeconds `
            -Arguments @($decideScript, '--state-file', $StateFilePath, '--mode', 'commit-terminal', '--payload-file', $tmp)
    }
    catch {
        return @{ ok = $false; error = "head_skip commit-terminal invocation failed: $($_.Exception.Message)" }
    }
    finally { Remove-ProbeInputFile -Path $tmp }
    if (-not $r.ok) {
        return @{ ok = $false; error = "head_skip commit-terminal invocation failed: $($r.error)" }
    }
    $code = $r.code
    $raw = Get-ProbeOutputLines -Result $r
    if ($code -ne 0) {
        $tail = ($raw | ForEach-Object { "$_" }) -join ' / '
        return @{ ok = $false; error = "head_skip commit-terminal exited ${code}: $tail" }
    }
    return @{ ok = $true; error = $null }
}

# Read the head-skip mode from the environment. Named after the CLI's REPORT_MODE_ENV constant
# so a `git grep MINDWIRE_HEADSKIP_MODE` finds both sides. Values: "decide" (default) or
# "report" (dry-run: the CLI computes verdicts but writes nothing on disk, and the wrapper does
# not commit-launch or spawn — the operator's pre-wire measurement tool per msg-1430 §W-5).
function Get-HeadSkipMode {
    $m = $env:MINDWIRE_HEADSKIP_MODE
    if (-not $m) { return 'decide' }
    if ($m -eq 'report' -or $m -eq 'decide') { return $m }
    Write-Log "MINDWIRE_HEADSKIP_MODE=$m is not a recognised mode; falling back to 'decide'"
    return 'decide'
}

# --- quarantine ---------------------------------------------------------------------------------
# A quarantined thread has failed TWICE IN A ROW (its first failure was retried once — see the
# retry-pending block below) and will not be launched again by this wrapper until
# a human clears it (deploy/Clear-Quarantine.ps1). Records live in <data_dir>/state/quarantine.json,
# one entry per `project/thread_id`. The head-skip state file $headSkipStatePath is separate —
# different owner (the CLI), different concern (nomination-predicate observation), different life
# cycle. The candidate filter reads both and excludes a candidate that lands on either one.
#
# WHY THIS EXISTS AT ALL — the old wrapper broke the sweep on any non-zero exit. That fail-safe
# stopped a real failure from being laundered into "everything idle" (right) but did it silently
# (wrong): the loop simply stopped, every downstream candidate was starved, and nothing announced
# the state anywhere. The rule now: DECLARE the failure (record + notify), then keep the sweep
# moving so downstream work still gets to run. Only a failure to write the declaration itself
# breaks the sweep.
#
# WHAT THIS FILE STORES — the minimum needed to (a) explain what broke last time and (b) let a
# human decide whether to clear. It does NOT store anything used to AUTO-CLEAR: there is no auto
# clear path (Q3, spec/msg-814). Q3 was narrowed on 2026-10-01 (T-retry-once-before-quarantine,
# msg-5424 rule 2) to exempt only "a first failure is retried once automatically"; once a thread
# is quarantined, release is still a human's explicit Clear-Quarantine and nothing else. Fields:
#   state                  quarantined | escalated | stale (derived from first_failure_at)
#   first_failure_at       ISO 8601, UTC — the FIRST of the failures that led here (carried over
#                          from the retry-pending record, so the 24h escalation counts from it)
#   last_failure_at        ISO 8601, UTC — the failure that triggered the quarantine
#   consecutive_failures   how many non-zero exits in a row led to this quarantine: 2 on the
#                          retry path (first failure + failed retry). Records written before
#                          2026-10-01 carry 1 (they were quarantined on the first failure)
#   first_attempt          { exit_code; error_code; stop_reason; failure_fingerprint } of the first
#                          failure; absent on a record written before the retry path existed
#   exit_code              the conductor's exit code at the failure
#   stop_reason            the parsed `reason=...`, or $null if the run died before that line
#   failure_fingerprint    { head; control } observed at the LATEST failure — see the fingerprint
#                          rule (the first failure's is in first_attempt)
#   session_log_path       path to today's sweep log, so the tail can be found in context
#   session_log_tail       last $SessionLogTailLines of the conductor's stdout+stderr for this run
#
# FINGERPRINT — deliberately narrow. Its two components are (head, control), which the runner
# already computes every tick for the head-skip cache. NOTHING that requires reaching outside the
# runner's own observation surface goes in here — no `git rev`, no `config hash`. That rule is
# general: fingerprint components are limited to values the runner ALREADY HAS in-hand for its own
# purposes. Widening the surface always brings one of (a) coupling by overreach, (b) silent
# coverage-loss on the metric, (c) false positives. This whole record adds exactly zero new probes.
#
# HINT USE ONLY — the fingerprint changing has NO scheduling effect. It is displayed in the digest
# as a hint so the human's eye lands on threads whose input has moved since the failure, but auto
# clear is NEVER a consequence. The design's Q3 ("解除は人手のみ") is load-bearing; automating it
# here would collapse two questions ("did the input change" and "is the failure resolved") that the
# runner cannot distinguish.

function New-QuarantineRecord {
    param(
        [string]$FirstFailureAt,
        [int]$ExitCode,
        [string]$StopReason,
        [string]$FailureHead,
        [string]$FailureControl,
        [string]$SessionLogPath,
        [string[]]$SessionLogTail,
        # T-stalled-pr-has-no-detector Deliverable 6 (msg-2470 §4 / msg-2354 §1 M-2):
        # ``failure_fingerprint`` is ``{head, control}`` and every entry is unique per
        # occurrence, so a digest group-by on it produces "every entry in its own bin"
        # (Einstein E-6, and Bohr confirms in msg-2470 §4). The error class buried in
        # ``session_log_tail`` is the field the operator actually needs to group on,
        # so we extract it at quarantine time and persist it as a first-class field.
        #
        # The classifier's SOT is ``src/spirrow_mindwire/stall_ledger/failure_class.py``
        # (single place to add a new signature). ``Get-FailureClass`` below invokes it.
        # Optional so all existing callers (the tests lift this function's AST directly
        # and call it with the old signature) keep working with an ``unknown`` default;
        # the sweep passes the resolved value explicitly.
        [string]$FailureClass = 'unknown',
        # T-retry-once-before-quarantine D-3. All three optional, so the old call shape still
        # produces the old record. The sweep's retry path passes them: last_failure_at = this
        # (second) failure, consecutive_failures = 2, first_attempt = the retry-pending record's
        # summary of the first failure. An empty -LastFailureAt means "same as first".
        [string]$LastFailureAt = '',
        [int]$ConsecutiveFailures = 1,
        $FirstAttempt = $null
    )

    $rec = @{
        state                = 'quarantined'
        first_failure_at     = $FirstFailureAt
        last_failure_at      = if ($LastFailureAt) { $LastFailureAt } else { $FirstFailureAt }
        consecutive_failures = $ConsecutiveFailures
        exit_code            = $ExitCode
        stop_reason          = $StopReason
        failure_fingerprint  = @{ head = $FailureHead; control = $FailureControl }
        failure_class        = $FailureClass
        session_log_path     = $SessionLogPath
        session_log_tail     = $SessionLogTail
    }
    if ($null -ne $FirstAttempt) { $rec['first_attempt'] = $FirstAttempt }
    return $rec
}

# --- retry-pending (T-retry-once-before-quarantine) ---------------------------------------------
# DECIDED by Takahito, msg-5424: a failed launch is retried ONCE automatically; only a failed retry
# is quarantined. Design: Bohr msg-5434 (v1) + msg-5441 (v2) + msg-5449 (D-4 addendum), approved by
# Einstein msg-5452. Why: on 2026-10-01, 8 of 9 quarantined threads had consecutive_failures=1
# (adapter.turn_timeout / adapter.shutdown_failed / ClaudeCodeSdkDeliveryError / bare exit 1), and
# each sat until an operator cleared it — up to a day for one transient SDK failure.
#
# D-1 WHEN: on a LATER TICK, through the ordinary decide -> commit-launch -> spawn path, never inside
#   the same sweep. A transient cause tends to repeat if hit again at once; a turn_timeout retry
#   would double the wait for every later candidate; and the ordinary path is what makes the retry
#   count in head_skip's backoff and in T42's launches_same_head. So a pending thread is NOT
#   excluded from decide (a quarantined one is). It is retried only when decide says LAUNCH; a
#   DEFER / SKIP carries the pending record over unchanged.
# D-2 WHAT COUNTS: every exit other than 0 and 2, exactly the set that used to quarantine. "Unknown
#   failure -> quarantine" becomes "unknown failure -> one retry -> quarantine". No error_code is
#   exempt. Exit 2 (environment, not the thread's fault) neither consumes nor clears a pending
#   retry; a pending record held up by a long exit-2 outage is not timed out into quarantine
#   (msg-5441: that would charge the environment's fault to the thread) — the digest marks it 24h+.
# D-3 STATE: this file, not quarantine.json. Every quarantine.json reader (the ContainsKey skip,
#   the digest, derived states, Clear-Quarantine, merge-on-write) treats every key as quarantined,
#   so a pending record there would be mis-read by all of them. The failure count resets ONLY on
#   an exit 0, never on a head change: a thread that posts and then fails in SDK teardown every
#   time moves its head on every run, and would never be quarantined if a head change reset it.
# D-4 SAME-HEAD SAFETY: the retry launch carries --retry-of; the conductor turns it into a notice
#   for roles in RETRY_NOTICE_ROLES only (src/spirrow_mindwire/conductor/retry_notice.py). The
#   upper bound is the existing machinery: T42 (threshold 3) and head_skip's backoff.
# D-5 K=2: a first failure and a failed retry both count as "a failure this sweep". At K the sweep
#   stops as before, but pending records are NOT promoted to quarantine — once a systemic outage
#   clears, the next tick's retries recover them.
# D-6 RECORD: the log prefixes `retry-scheduled` / `retry-recovered` / `retry-failed→quarantined`
#   (fixed, grep-stable), and events[] for the digest's summary counts, pruned when a digest is
#   delivered.
#
# File shape: { "pending": { "<project/thread>": <New-RetryPendingRecord> },
#               "events":  [ { at; key; kind } ] }   kind: one of $RetryEventKinds

$RetryEventKinds = @('retry-scheduled', 'retry-recovered', 'retry-failed-quarantined')

# events[] is pruned when a FULL digest lands (the counts have then been seen). A host with no
# webhook never prunes, so the list is also capped, newest kept. The cap only bounds the file; it
# is far above any day's real count (one event per failure / recovery).
$RetryEventsCap = 500

function Add-RetryEvent {
    param([hashtable]$RetryState, [string]$At, [string]$Key, [string]$Kind)
    $all = @($RetryState.events) + @(@{ at = $At; key = $Key; kind = $Kind })
    if ($all.Count -gt $script:RetryEventsCap) {
        $all = @($all[($all.Count - $script:RetryEventsCap)..($all.Count - 1)])
    }
    $RetryState.events = $all
}

# Normalise whatever Get-JsonState returned into @{ pending = [hashtable]; events = [array] }.
# Nested JSON objects come back as PSCustomObject; the pending map is converted to a hashtable so
# ContainsKey / Remove work. The records themselves stay as they are (dot access works on both).
function ConvertTo-RetryPendingState {
    param([hashtable]$Raw)
    $pending = @{}
    $events = @()
    if ($null -ne $Raw) {
        $p = $Raw['pending']
        if ($p -is [hashtable]) {
            foreach ($k in @($p.Keys)) { $pending[$k] = $p[$k] }
        }
        elseif ($null -ne $p) {
            foreach ($prop in $p.PSObject.Properties) { $pending[$prop.Name] = $prop.Value }
        }
        if ($null -ne $Raw['events']) { $events = @($Raw['events']) }
    }
    return @{ pending = $pending; events = $events }
}

function New-RetryPendingRecord {
    param(
        [string]$FirstFailureAt,
        [int]$ExitCode,
        [string]$StopReason,
        [string]$ErrorCode,
        [string]$FailureClass = 'unknown',
        [string]$FailureHead,
        [string]$FailureControl,
        [string]$SessionLogPath
    )
    return @{
        first_failure_at    = $FirstFailureAt
        exit_code           = $ExitCode
        stop_reason         = $StopReason
        error_code          = $ErrorCode
        failure_class       = $FailureClass
        failure_fingerprint = @{ head = $FailureHead; control = $FailureControl }
        session_log_path    = $SessionLogPath
    }
}

# A first_failure_at that went through ConvertFrom-Json is a [DateTime]; one written this tick is a
# string. Both must render as the same ISO 8601 UTC text, so neither the --retry-of value nor the
# quarantine record's carried-over first_failure_at depends on which tick the record was born on.
function ConvertTo-RetryIso {
    param($Value)
    if ($null -eq $Value -or "$Value" -eq '') { return '' }
    if ($Value -is [datetime]) { return $Value.ToUniversalTime().ToString('o') }
    return "$Value"
}

# The `--retry-of` value the sweep hands the conductor: "<error_code>@<first_failure_at>". A first
# failure with no error_code (a bare exit 1) is named by its exit code, so the notice never says
# "failed with nothing". Parsed on the Python side by conductor.retry_notice.parse_retry_of.
function Get-RetryOfArgument {
    param($Record)
    $code = if ($Record.error_code) { "$($Record.error_code)" } else { "exit-$($Record.exit_code)" }
    $at = ConvertTo-RetryIso $Record.first_failure_at
    return "$code@$at"
}

# Apply one exit other than 0 / 2 to the retry state. Returns the action the caller must take:
#   @{ action = 'retry-scheduled'; first = $null }       first failure: pending written, NO
#                                                        quarantine, NO Discord alert (the log line
#                                                        and the digest are the record)
#   @{ action = 'quarantine'; first = <pending record> } the retry failed too: pending removed, and
#                                                        the caller quarantines with `first` carried
# The caller builds the quarantine record itself (it already holds every input
# New-QuarantineRecord needs). Keeping this function to the state transition is what lets the
# transition be tested in isolation.
function Register-CandidateFailure {
    param(
        [hashtable]$RetryState,
        [string]$Key,
        [hashtable]$Record,
        [datetime]$Now
    )
    $pending = $RetryState.pending
    $at = $Now.ToUniversalTime().ToString('o')
    if ($pending.ContainsKey($Key)) {
        $first = $pending[$Key]
        [void]$pending.Remove($Key)
        Add-RetryEvent -RetryState $RetryState -At $at -Key $Key -Kind 'retry-failed-quarantined'
        return @{ action = 'quarantine'; first = $first }
    }
    $pending[$Key] = $Record
    Add-RetryEvent -RetryState $RetryState -At $at -Key $Key -Kind 'retry-scheduled'
    return @{ action = 'retry-scheduled'; first = $null }
}

# Apply one exit 0. Returns $true when it cleared a pending retry (the caller logs retry-recovered).
# Exit 0 is the ONLY thing that resets the count (D-3); a head change does not.
function Register-CandidateSuccess {
    param(
        [hashtable]$RetryState,
        [string]$Key,
        [datetime]$Now,
        [string]$StopReason = ''
    )
    if (-not $RetryState.pending.ContainsKey($Key)) { return $false }
    # T-naysayer-go-to-implementer-stalls-without-stop-record (Bohr msg-13117 A3, go in msg-13120):
    # an exit-0 `reason=claim_refused` spawned no role, so it has not shown that the failure is
    # gone. Keep retry-pending and log no `retry-recovered` (pinned by tests/Test-SweepRetry.ps1,
    # "claim_refused exit 0 keeps pending").
    if ($StopReason -eq 'claim_refused') { return $false }
    [void]$RetryState.pending.Remove($Key)
    $at = $Now.ToUniversalTime().ToString('o')
    Add-RetryEvent -RetryState $RetryState -At $at -Key $Key -Kind 'retry-recovered'
    return $true
}

# The `first_attempt` block a retry-path quarantine record carries (D-3 / D-5).
function Get-RetryFirstAttempt {
    param($Pending)
    return @{
        exit_code           = $Pending.exit_code
        error_code          = $Pending.error_code
        stop_reason         = $Pending.stop_reason
        failure_fingerprint = $Pending.failure_fingerprint
    }
}

# Does the --retry-of notice tell the truth on THIS launch? The notice says "the previous launch on
# this same message failed" (conductor.retry_notice). That is only true when the head being launched
# now is the head the first failure was observed on. D-3 deliberately keeps a pending retry across a
# head move (a turn that posts and then fails in SDK teardown moves the head every run), so a
# pending thread can be relaunched on a NEW head — and there the notice would claim a failed attempt
# at a message nobody has attempted yet (PR #403 gate, objection 2). Strict: both heads must be
# known and equal. An unknown head on either side cannot confirm "same message", so no notice.
# The launch is still the thread's one retry either way (the count is head-independent, D-3); only
# the notice is gated.
function Test-RetryNoticeHeadMatches {
    param($Record, [string]$ProbeHead)
    if ($null -eq $Record -or [string]::IsNullOrWhiteSpace($ProbeHead)) { return $false }
    $fp = $Record.failure_fingerprint
    $failedHead = if ($null -eq $fp) { $null } elseif ($fp -is [hashtable]) { $fp['head'] } else { $fp.head }
    if ([string]::IsNullOrWhiteSpace("$failedHead")) { return $false }
    return ("$failedHead" -eq $ProbeHead)
}

# Drop pending retries for threads that are no longer on the sweep list (PR #403 gate, objection 1).
# Only the candidate loop clears a pending record (exit 0) or promotes it (second failure); a thread
# taken off sweep.json never reaches that loop again, so without this its record would sit in
# retry-pending.json forever and render in every digest with no supported way to clear it
# (Clear-Quarantine deliberately does not touch retry-pending). Same rule, same reason, as the
# evaluated.json prune on $liveKeys. Losing the record is the safe direction: a thread put back on
# the list and failing again starts from a first failure (one more retry), it is never quarantined
# on a stale count. Returns the removed keys so the caller can log each one.
function Remove-RetryPendingNotLive {
    param([hashtable]$RetryState, [string[]]$LiveKeys = @())
    $removed = @()
    foreach ($k in @($RetryState.pending.Keys)) {
        if ($LiveKeys -notcontains $k) {
            [void]$RetryState.pending.Remove($k)
            $removed += $k
        }
    }
    return $removed
}

# T-stalled-pr-has-no-detector Deliverable 6 wire-up. Extracts the failure class from
# the session log tail by invoking the Python classifier through the bounded probe helper
# (``--input <tmp>``; T-parked-humans-probe-has-no-timeout msg-5611 §3). The classifier's
# rules (which regex catches which error label) are the single SOT so a new signature
# added there flows to both the persisted field and any digest side that groups on it.
#
# Failure-mode contract: this wrapper NEVER breaks the sweep. If ``uv``/``python`` is
# missing, the classifier crashes, or the child returns a nonzero exit, we return
# ``unknown`` — same value the ``New-QuarantineRecord`` default uses. The quarantine
# record is far too important to withhold because a subprocess broke; the ledger's
# noisiness invariant covers the ``unknown`` case with a distinct group in the digest.
function Get-FailureClass {
    param(
        [string[]]$SessionLogTail,
        # PR-gate msg-2486 flagged this as an unused parameter with an implicit CWD
        # dependency. Bohr msg-2601 §1-2 escalated the fix from "remove" to "wire it
        # up" for exactly the reason this sub-system exists: an unwired uv-run silently
        # falls through to ``unknown`` when the caller's CWD lacks a ``pyproject.toml``,
        # and a global ``failure_class = unknown`` on every quarantine is
        # indistinguishable from D-6 not being deployed at all (msg-2470 §8 W-4).
        # ``[AllowEmptyString()]`` + empty default keeps the parameter overridable
        # while allowing the body to compute the real default lazily — the eager
        # default (``Split-Path -Parent $PSScriptRoot``) throws in AST-lifted test
        # contexts where ``$PSScriptRoot`` is empty, and would then block the
        # short-circuit paths (empty tail) that never even reach the CWD.
        [AllowEmptyString()]
        [string]$RepoRoot = ''
    )

    if (-not $SessionLogTail -or $SessionLogTail.Count -eq 0) { return 'unknown' }

    # Lazy default: compute the repo root only when the caller did not supply one AND
    # the function actually needs it (past the short-circuits above). This script sits
    # in ``<repo>/deploy/`` so ``Split-Path -Parent $PSScriptRoot`` is the repo root —
    # the same expression the top-level ``$repoRoot`` on line ~159 uses. Kept in sync
    # deliberately so a repo move needs one edit, not two.
    if (-not $RepoRoot) {
        if ($PSScriptRoot) {
            $RepoRoot = Split-Path -Parent $PSScriptRoot
        } else {
            # Lifted-into-a-test caller with no $PSScriptRoot AND no explicit
            # -RepoRoot. Falling back to '.' would silently re-introduce the CWD
            # dependency this parameter exists to remove — msg-2601 §1-2 is
            # explicit: silent fall-through to ``unknown`` is the failure mode we
            # are structurally forbidding. The function contract from the docstring
            # above is "NEVER breaks the sweep" — so we cannot ``throw`` (the sweep
            # would fault and lose the whole tick). But we CAN and MUST make the
            # fall-back visible: PR-gate msg-(gate) round 2 objection #1 correctly
            # observed that a bare ``return 'unknown'`` here is indistinguishable
            # from the silent failure this branch exists to prevent.
            #
            # ``Write-Warning`` emits to the warning stream (visible in the sweep
            # log and in tests' console output; unlike ``2>$null`` on child
            # processes, it is NOT swallowed by the outer try/catch below since
            # that catch only fires on terminating errors).
            # ``Write-Log`` additionally records the event in the sweep's own log
            # file so the operator's ledger of the tick names it — the stub in
            # ``Test-SweepQuarantine.ps1`` is a no-op, so tests do not need to
            # assert on log lines, but production readers see it.
            Write-Warning "Get-FailureClass: no -RepoRoot and no `$PSScriptRoot in scope; classifier NOT invoked. Returning 'unknown' (loud fall-back per msg-2601 §1-2)."
            # ADV-1 (T-stalled-pr-has-no-detector msg-2618, resolved by msg-2692 §2 /
            # msg-2688): call ``Write-Log`` only when it is defined in the current
            # scope. The function contract of ``Get-FailureClass`` is "NEVER breaks
            # the sweep" — an unconditional call reaches out of this function's
            # closure and would raise ``CommandNotFoundException`` in any scope
            # (dot-source into a stripped harness, extraction into another module)
            # that lacks the logger. That exception is raised OUTSIDE the try/catch
            # below and would bubble up to the caller, violating the contract.
            # The msg-2688 rule this is the payment for: 弁済価格 < 強制機構価格
            # なら払う — the fix is one line, an AST guard would be several.
            if (Get-Command -Name Write-Log -ErrorAction SilentlyContinue) {
                Write-Log "WARN Get-FailureClass: RepoRoot unresolvable (no param, no `$PSScriptRoot); classifier skipped, failure_class='unknown'"
            }
            return 'unknown'
        }
    }

    $blob = ($SessionLogTail -join "`n")

    $tmp = $null
    try {
        # Bounded (T-parked-humans-probe-has-no-timeout, Bohr msg-5611 §3). This used to be
        # `$blob | uv run --directory $RepoRoot --quiet python -m spirrow_mindwire.stall_ledger` —
        # a stdin feed with no upper bound, the exact shape that hung the parked-humans probe for
        # 20+ minutes in msg-5322 and stopped every project's conductor. It sits on the sweep's
        # failure branch, so a hang here would do the same. Now: the tail goes to a probe temp file
        # (`--input`), the child's stdin is closed at start, and the whole tree is killed at
        # $FailureClassProbeTimeoutSeconds.
        #
        # ``--directory $RepoRoot`` (a uv option, hence -UvOptions) still pins where
        # ``pyproject.toml`` / ``uv.lock`` resolve regardless of the caller's CWD — uv's own flag
        # never leaks CWD state back into PowerShell (msg-2601 §1-2). -WorkingDirectory is pinned
        # to the same root so the child's CWD does not depend on the top-level $repoRoot either.
        $tmp = New-ProbeInputFile -Text $blob -Label 'failure-class'
        $r = Invoke-BoundedUvProbe -Label 'failure-class' -TimeoutSeconds $FailureClassProbeTimeoutSeconds `
            -WorkingDirectory $RepoRoot -UvOptions @('--directory', $RepoRoot, '--quiet') `
            -Arguments @('-m', 'spirrow_mindwire.stall_ledger', '--input', $tmp)
        # Timeout / start failure / unclosed streams / non-zero exit all collapse to 'unknown'.
        # Deliberately NO digest notification on timeout (msg-5611 §3, endorsed msg-5612): this
        # call is an attachment of a failure branch that is already reported loudly as a
        # quarantine, so 'unknown' is a metadata loss, not a silent stop. The fact that it hung is
        # still on record — the helper itself logs TIMEOUT / KILL-UNCONFIRMED / STREAMS-UNCLOSED.
        if (-not $r.ok -or $r.code -ne 0) { return 'unknown' }
        # stderr is not consulted (as with the old `2>$null`). The CLI prints ONE line — the label;
        # take the first non-empty stdout line, and if stdout has no non-empty line at all, the
        # answer is 'unknown' (msg-5612 advisory 2).
        $label = @("$($r.stdout)" -split "`r?`n" | ForEach-Object { $_.Trim() } | Where-Object { $_ -ne '' }) |
            Select-Object -First 1
        if (-not $label) { return 'unknown' }
        return $label
    } catch {
        # Absolutely fatal failures (temp dir unwritable, helper missing) still fall through to the
        # ledger-preserving ``unknown`` — this function is on the hot path of the sweep's failure
        # branch and must never itself become a new failure.
        return 'unknown'
    } finally {
        if ($tmp) { Remove-ProbeInputFile -Path $tmp }
    }
}

# Compute the age-derived state (quarantined -> escalated -> stale). The stored `state` field
# lags this until the sweep observes the transition and fires the notification for it.
function Get-DerivedQuarantineState {
    param(
        [datetime]$FirstFailureAt,
        [datetime]$Now,
        [TimeSpan]$EscalatedAfter = $script:QuarantineEscalatedAfter,
        [TimeSpan]$StaleAfter = $script:QuarantineStaleAfter
    )

    $age = $Now - $FirstFailureAt
    if ($age -ge $StaleAfter)      { return 'stale' }
    if ($age -ge $EscalatedAfter)  { return 'escalated' }
    return 'quarantined'
}

# Compare the fingerprint recorded at the failure against the current probe. Returns a short label
# describing what moved, or $null when nothing has moved. Deliberately names ONLY what the runner
# actually observes — "新規メッセージあり (head 変化)" / "control 変更あり" — never "input changed"
# in the abstract. The wider claim would silently over-promise coverage the fingerprint does not
# have (spec/msg-814 §1, §4). No claim is a legitimate outcome and it means: no head movement and
# no control change — not "not fixed."
#
# $Fingerprint is DELIBERATELY untyped. On the tick a failure occurs it is a native `hashtable`
# (from New-QuarantineRecord). On every subsequent tick the record is round-tripped through
# quarantine.json — ConvertFrom-Json parses nested objects into PSCustomObject, NOT hashtable, so a
# `[hashtable]$Fingerprint` parameter would throw a terminating "Cannot process argument
# transformation" the moment the daily digest touches an existing quarantine record. Untyped works
# for both because dot-notation duck-types on either shape. (Tier B naysayer, PR #138 round 2.)
function Get-FingerprintHint {
    param(
        $Fingerprint,
        [string]$CurrentHead,
        [string]$CurrentControl
    )

    if (-not $Fingerprint) { return $null }
    $storedHead    = $Fingerprint.head
    $storedControl = $Fingerprint.control
    $parts = @()
    if ($storedHead -and $CurrentHead -and $CurrentHead -ne $storedHead) {
        $parts += "新規メッセージあり (head 変化)"
    }
    if ($storedControl -and $CurrentControl -and $CurrentControl -ne $storedControl) {
        $parts += "control 変更あり"
    }
    if ($parts.Count -eq 0) { return $null }
    return ($parts -join " / ")
}

# Build a repro_hint string from a quarantine record's existing fields
# (T-sdk-is-error-loses-the-reason D-6 / S-8). NEVER accepts a new probe input:
# the whole regularity the design leans on is "runner uses only what it already
# has in hand for its own purposes" (see the FINGERPRINT rule in the record
# docblock). What was missing was DRAWING — the head / control / log path values
# were there, but nothing composed them into something a human could paste into
# a terminal.
#
# Deliberately named `repro_hint` not `repro`: the H2 (systematic) judgement
# means "same failure twice", NOT "deterministic under these conditions".
# Overclaiming determinism here is the exact overclaim the wider design refuses.
#
# $Fingerprint is untyped for the same reason Get-FingerprintHint's is untyped —
# it may be a native hashtable (fresh) or a PSCustomObject (JSON round-tripped).
function Get-QuarantineReproHint {
    param(
        $Fingerprint,
        [string]$SessionLogPath,
        [string]$Key
    )

    if (-not $Fingerprint) { return $null }
    $head    = $Fingerprint.head
    $control = $Fingerprint.control
    # Both components must be present for the line to be useful; a partial hint
    # would suggest the runner has a repro command it does not have.
    if (-not $head -or -not $control) { return $null }

    # Wall-clock ISO 8601 timestamp is deliberately absent — the record already
    # carries first_failure_at / last_failure_at, and duplicating them in the
    # hint invites drift when they refresh.
    $line = "repro-hint: $Key で head=$head control=$control のとき失敗"
    if ($SessionLogPath) {
        $line += " — ログ: $SessionLogPath"
    }
    return $line
}

# Human-readable duration for the digest. "3d 4h" / "18h" / "45m". Kept deliberately coarse — this
# is a wall-clock display, not a metric, so seconds are pointless.
function Format-DurationDigest {
    param([TimeSpan]$Span)
    if ($Span.TotalMinutes -lt 1) { return "<1m" }
    $days = [int][Math]::Floor($Span.TotalDays)
    $hours = $Span.Hours
    $minutes = $Span.Minutes
    if ($days -gt 0) {
        if ($hours -gt 0) { return "${days}d ${hours}h" }
        return "${days}d"
    }
    if ($Span.TotalHours -ge 1) {
        if ($minutes -gt 0) { return "${hours}h ${minutes}m" }
        return "${hours}h"
    }
    return "${minutes}m"
}

# Lane tag for a human-parked row, shared by the 判断待ち and 停止中 sections so a new lane or a
# wording change is made in one place (PR #423 gate advisory, class=structure). D7
# (T-next-role-name-stands-down-to-human): a park that is not a decision says so on its row. The
# lane comes from scripts/parked_humans.py. -Default is what a plain decision row shows (判断待ち
# passes its question snippet, 停止中 passes ''); a protocol-violation tag is PREFIXED to it, the
# operator-work and misroute tags replace it.
function Get-ParkedRowTag {
    param($Row, [string]$Default = '')
    $lane = if ($Row.PSObject.Properties.Name -contains 'lane' -and $Row.lane) { "$($Row.lane)" } else { 'decision' }
    if ($lane -eq 'operator_work') {
        $task = if ($Row.PSObject.Properties.Name -contains 'operator_task') { "$($Row.operator_task)" } else { '' }
        return "   — [operator 作業] $task"
    }
    if ($lane -eq 'misroute') {
        return "   — [宛先誤り・再ルーティング待ち]"
    }
    if ($lane -eq 'merge_wait') {
        # msg-4361: a merge wait is carried by the merge-wait PR list, not decided here.
        return "   — [merge 待ち・PR 一覧に掲載]"
    }
    if (($Row.PSObject.Properties.Name -contains 'protocol_violation') -and $Row.protocol_violation) {
        return "   — [protocol 違反: Tier-C を operator に渡そうとした]$Default"
    }
    return $Default
}

# Result classifier for a Send-Notification return. Two questions come out of one shape so the two
# never diverge:
#   - Test-DigestDelivered: should the cadence gate advance for this period? (i.e., "retrying THIS
#     period cannot help — either something landed or nothing WILL land")
#     If yes, `last_sent_period` advances → cadence gate closes for the period.
#   - Test-DigestFullSuccess: did the FULL digest land? (only 'sent' with class 'ok')
#     If yes, `last_full_success_period` advances → ⚠ predicate clears.
#
# Cadence-advancing outcomes:
#   * sent(ok)              — the full digest landed.
#   * degraded(ok)          — the fixed-length fallback landed after a full 400.
#   * skipped(no-webhook)   — the operator has deliberately no channel; retrying on every tick
#                             accomplishes nothing and would log-spam the daemon.
#   * failed(deterministic-permanent) — the webhook is gone (401/403/404). PR-gate review
#                             (2026-08-30): my Get-NotificationFailureClass docstring literally
#                             said "Do NOT send a second POST" for this class, but the earlier
#                             predicate ignored $class and refused to advance, spamming 404s on
#                             every tick for the rest of the day. Advance the period so the
#                             next-tick check sees "already sent" and stops.
#   * failed(deterministic-payload) — only reached when the FULL digest 400s AND the degraded
#                             fallback ALSO 400s. Retrying the same tick will fail the same way;
#                             advance to prevent spam. (This branch is defensive — the degraded
#                             message is fixed and small; if it 400s, something more fundamental
#                             is broken and per-tick spam does not help.)
#
# Held (returns $false):
#   * failed(transient)     — network / 5xx / 429 / unknown. The next tick has a real chance to
#                             succeed; this is the WHOLE reason the cadence gate exists.
#
# `skipped` and every non-transient failure count for cadence but NOT for full-success — the human
# was not informed, so ⚠ must keep ticking. This distinction is what surfaces "wired the webhook
# but Discord side keeps 400ing" without the operator having to guess.
#
# (T-digest-exceeds-discord-limit-and-is-dropped D-6; replaces the older Test-DigestClockAdvances.
# PR-gate naysayer 2026-08-30 caught that the earlier version of THIS function inspected $status
# only and mis-held cadence on non-retryable failures.)
function Test-DigestDelivered {
    param($Result)
    if ($Result -is [hashtable]) {
        $status = $Result['status']
        $class = $Result['class']
    } else {
        $status = $Result
        $class = $null
    }
    if ($status -eq 'sent' -or $status -eq 'skipped' -or $status -eq 'degraded') { return $true }
    # A non-retryable failure class still advances cadence — the whole point of "non-retryable" is
    # that a 2nd POST this tick, or a 3rd POST one tick later, is guaranteed to fail the same way.
    # Held would mean spam. Advanced means "we tried once, we know it won't work, don't try again
    # until tomorrow"; ⚠ still lights up because Test-DigestFullSuccess is separate.
    if ($status -eq 'failed' -and ($class -eq 'deterministic-permanent' -or $class -eq 'deterministic-payload')) {
        return $true
    }
    return $false
}
function Test-DigestFullSuccess {
    param($Result)
    if ($Result -is [hashtable]) {
        return ($Result['status'] -eq 'sent' -and $Result['class'] -eq 'ok')
    }
    return ($Result -eq 'sent')
}

# T-digest-exceeds-discord-limit-and-is-dropped D-2: combine the full-digest send result with
# the (optional) degraded-fallback send result into the single result that drives cadence and
# health decisions downstream.
#
# The rule is tight:
#   * No degraded attempt (fallback was not triggered) → pass-through the full result.
#   * Degraded landed (status='sent') → emit `{status='degraded'; class='ok'}` so
#     Test-DigestFullSuccess stays false (the operator got the fallback, not the queue) while
#     Test-DigestDelivered advances cadence.
#   * Degraded also failed → USE the degraded's actual result. This is the crux: its `class`
#     (transient vs deterministic-*) is what the cadence predicate needs. PR-gate round 3 caught
#     the earlier revision preserving the ORIGINAL `deterministic-payload` on degraded-transient-
#     failure, which Test-DigestDelivered treats as non-retryable, silently advancing cadence
#     and abandoning what was actually a retryable delivery.
#
# Extracted so the transformation is testable in isolation — tests/Test-SweepDigest.ps1's
# "PR-gate regression" block pins the four combinations. If a future edit ever collapses this
# back to inline code that discards the degraded class, the pinned tests fail loudly.
#
# -FollowUpResults (T-digest-lacks-project-liveness-view R-11 / R-12, msg-8384 / msg-8386): the send
# results of the liveness follow-ups `続報 @HH:mmZ (k/n)`, in k order. They are sent only after a
# FULL digest landed, so they can only ever downgrade a full success: when any of them did not land,
# the result becomes `{status='degraded'; class='ok'}` — cadence advances (the digest itself DID land,
# so resending it next tick would duplicate it) but Test-DigestFullSuccess is false, so
# last_full_success_period is not advanced and the ⚠ line reports the gap. The error names the
# missing parts. No resend: the next period redraws digest and follow-ups from fresh facts.
#
# T-daily-digest-over-discord-limit-drops-body (msg-10539 D-3): the body's own parts 2..m are
# follow-ups of the same kind and go through the same list, ahead of the liveness ones.
# -FollowUpLabels names each entry in the error ("本文 2/3", "liveness 1/1"); without it the entries
# are numbered k/n over the whole list.
function Resolve-DigestSendResult {
    param($FullResult, $DegradedResult = $null, [object[]]$FollowUpResults = @(), [string[]]$FollowUpLabels = @())
    $result = $FullResult
    if ($null -ne $DegradedResult) {
        if ($DegradedResult -is [hashtable] -and $DegradedResult['status'] -eq 'sent') {
            $httpStatus = if ($DegradedResult.ContainsKey('http_status')) { $DegradedResult['http_status'] } else { 200 }
            $result = @{ status = 'degraded'; class = 'ok'; http_status = $httpStatus; error = 'full-payload rejected, degraded landed' }
        }
        else { $result = $DegradedResult }
    }
    $fu = @($FollowUpResults)
    if ($fu.Count -eq 0) { return $result }
    if (-not ($result -is [hashtable] -and $result['status'] -eq 'sent' -and $result['class'] -eq 'ok')) { return $result }
    $missing = @()
    for ($i = 0; $i -lt $fu.Count; $i++) {
        $r = $fu[$i]
        if (-not ($r -is [hashtable] -and $r['status'] -eq 'sent')) {
            $why = if ($r -is [hashtable] -and $r['error']) { "$($r['error'])" } else { 'not sent' }
            $label = if ($i -lt $FollowUpLabels.Count -and $FollowUpLabels[$i]) { $FollowUpLabels[$i] } else { "$($i + 1)/$($fu.Count)" }
            $missing += "$label ($why)"
        }
    }
    if ($missing.Count -eq 0) { return $result }
    $httpStatus = if ($result.ContainsKey('http_status')) { $result['http_status'] } else { 200 }
    return @{ status = 'degraded'; class = 'ok'; http_status = $httpStatus; error = "digest landed, follow-up not delivered: $($missing -join ', ')" }
}

# ---- T-daily-digest-over-discord-limit-drops-body: render on the whole body, send per message ----
# (Bohr msg-10539 D-1..D-4, revised by msg-10541 §1-§4 after Einstein msg-10540.)
#
# Two layers, two budgets:
#   * render: New-DailyDigest is given Get-DigestRenderBudget's whole-body budget, so its ladder
#     shapes the rows against what $DigestMaxParts messages can carry, not against one message.
#   * send:   Split-DigestMessage cuts the rendered text into <= MaxParts messages of <= PartBudget
#     chars each, fixed overhead included: what does not fit the last message is dropped and
#     counted in one `+K 行省略（N 通の上限）` line. Both bounds are pinned for random and
#     pathological inputs by tests/Test-SweepDigest.ps1 "split invariants" and
#     "fixed overhead alone over the whole-body budget".

# The fixed geometry of a split: the widest continuation header, the widest line a part can carry
# after its body (the first part's `（続き N 通）` or the cap's `+K 行省略` line), and from them the
# body capacity every part shares. One capacity for every part (msg-10541 §2): a line that fits it
# fits wherever the packer puts it, so the long-line cut needs no per-part branch.
function Get-DigestContinuationHeader { param([int]$Index, [int]$Count) return "日次ダイジェスト 続き ($Index/$Count)" }
function Get-DigestFirstPartTail { param([int]$Remaining) return "（続き $Remaining 通）" }
function Get-DigestCapLine { param([int]$Dropped, [int]$MaxParts) return "+$Dropped 行省略（$MaxParts 通の上限）" }
function Get-DigestSplitGeometry {
    param([int]$PartBudget, [int]$MaxParts, [int]$LineCount)
    $headMax = (Get-DigestContinuationHeader -Index $MaxParts -Count $MaxParts).Length
    $tailFirst = (Get-DigestFirstPartTail -Remaining ([math]::Max(1, $MaxParts - 1))).Length
    $capLine = (Get-DigestCapLine -Dropped ([math]::Max(1, $LineCount)) -MaxParts $MaxParts).Length
    $tailMax = [math]::Max($tailFirst, $capLine)
    $bodyCap = $PartBudget - ($headMax + 1) - ($tailMax + 1)
    return @{ HeadMax = $headMax; TailMax = $tailMax; BodyCap = $bodyCap }
}

# The whole-body budget the renderer is given: MaxParts bodies joined by newlines. K (the cap
# line's count) is at most the line count, which is at most the character count, so sizing the
# cap line for MaxParts × PartBudget lines is an upper bound. This is what the splitter could carry
# with perfect packing; New-DailyDigestParts re-renders smaller when line-boundary packing loses
# some of it.
function Get-DigestRenderBudget {
    param([int]$PartBudget, [int]$MaxParts)
    $g = Get-DigestSplitGeometry -PartBudget $PartBudget -MaxParts $MaxParts -LineCount ($PartBudget * $MaxParts)
    return $MaxParts * ($g.BodyCap + 1) - 1
}

# Cut a rendered digest into Discord messages (msg-10539 D-2, msg-10541 §1-§2). Returns
# @{ Parts = string[]; Dropped = K lines; DroppedChars; Truncated = lines cut with …; LineMax }.
#   * Cuts only at line boundaries, packing greedily; a line indented 4 spaces (repro-hint, Jev,
#     取得失敗 rows) stays with the line above it unless that group alone exceeds one body.
#   * Part 1 starts with the digest's own first line (Summon / ⚠ stay in the preview) and, when more
#     parts follow, ends with `（続き m−1 通）`. Parts 2..m start with `日次ダイジェスト 続き (k/m)`.
#   * A line longer than LineMax (the shared body capacity) becomes LineMax−1 chars + `…`.
#   * More than MaxParts parts: the rest is dropped and the last part ends with
#     `+K 行省略（MaxParts 通の上限）`, K = the dropped line count.
# Afterwards every part is checked against PartBudget and the count against MaxParts; a breach
# throws (a splitter bug, never expected), and the caller routes it to the degraded fallback.
function Split-DigestMessage {
    param([string]$Text, [int]$PartBudget, [int]$MaxParts)
    if ($MaxParts -lt 1) { throw "Split-DigestMessage: MaxParts must be >= 1 (got $MaxParts)" }
    $lines = @(([string]$Text) -split "`n")
    $g = Get-DigestSplitGeometry -PartBudget $PartBudget -MaxParts $MaxParts -LineCount $lines.Count
    $lineMax = $g.BodyCap
    if ($lineMax -lt 2) { throw "Split-DigestMessage: PartBudget $PartBudget leaves no room for a body" }
    $truncated = 0
    for ($i = 0; $i -lt $lines.Count; $i++) {
        if ($lines[$i].Length -gt $lineMax) {
            # .NET offsets count UTF-16 code units: never keep a high surrogate without its low half
            # (an emoji straddling the cut). Pinned by tests/Test-SweepDigest.ps1 (surrogate-boundary case).
            $cut = $lineMax - 1
            if ([char]::IsHighSurrogate($lines[$i][$cut - 1])) { $cut-- }
            $lines[$i] = $lines[$i].Substring(0, $cut) + '…'; $truncated++
        }
    }
    # Group each line with the 4-space-indented lines that continue it.
    $blocks = New-Object System.Collections.Generic.List[object]
    foreach ($l in $lines) {
        if ($blocks.Count -gt 0 -and $l.StartsWith('    ')) { $blocks[$blocks.Count - 1].Add($l) }
        else { $b = New-Object System.Collections.Generic.List[string]; $b.Add($l); $blocks.Add($b) }
    }
    # Greedy packing. A block that fits one body moves whole; a block that does not is placed line
    # by line (each line already fits, after the cut above).
    $parts = New-Object System.Collections.Generic.List[object]
    $cur = New-Object System.Collections.Generic.List[string]
    $curLen = 0
    foreach ($b in $blocks) {
        $blockLen = $b.Count - 1
        foreach ($l in $b) { $blockLen += $l.Length }
        $units = New-Object System.Collections.Generic.List[object]
        if ($blockLen -le $lineMax) { $units.Add([string[]]$b.ToArray()) }
        else { foreach ($l in $b) { $units.Add([string[]]@($l)) } }
        foreach ($u in $units) {
            $uLen = @($u).Count - 1
            foreach ($l in $u) { $uLen += $l.Length }
            $need = if ($cur.Count -eq 0) { $uLen } else { $curLen + 1 + $uLen }
            if ($cur.Count -gt 0 -and $need -gt $lineMax) {
                $parts.Add($cur)
                $cur = New-Object System.Collections.Generic.List[string]
                $need = $uLen
            }
            foreach ($l in $u) { $cur.Add($l) }
            $curLen = $need
        }
    }
    if ($cur.Count -gt 0) { $parts.Add($cur) }
    $dropped = 0
    $droppedChars = 0
    $kept = $parts.Count
    if ($kept -gt $MaxParts) {
        for ($i = $MaxParts; $i -lt $parts.Count; $i++) {
            foreach ($l in $parts[$i]) { $dropped++; $droppedChars += $l.Length + 1 }
        }
        $kept = $MaxParts
    }
    $out = New-Object System.Collections.Generic.List[string]
    for ($k = 0; $k -lt $kept; $k++) {
        $body = (@($parts[$k]) -join "`n")
        $text = if ($k -eq 0) { $body } else { (Get-DigestContinuationHeader -Index ($k + 1) -Count $kept) + "`n" + $body }
        if ($k -eq 0 -and $kept -gt 1) { $text += "`n" + (Get-DigestFirstPartTail -Remaining ($kept - 1)) }
        if ($k -eq $kept - 1 -and $dropped -gt 0) { $text += "`n" + (Get-DigestCapLine -Dropped $dropped -MaxParts $MaxParts) }
        $out.Add($text)
    }
    if ($out.Count -gt $MaxParts) { throw "Split-DigestMessage: $($out.Count) parts exceed MaxParts $MaxParts" }
    for ($k = 0; $k -lt $out.Count; $k++) {
        if ($out[$k].Length -gt $PartBudget) { throw "Split-DigestMessage: part $($k + 1) is $($out[$k].Length) chars, over $PartBudget" }
    }
    return @{ Parts = [string[]]$out.ToArray(); Dropped = $dropped; DroppedChars = $droppedChars; Truncated = $truncated; LineMax = $lineMax }
}

# Render against the whole-body budget, split, and — when line-boundary packing left the split over
# MaxParts although the render fitted the budget — re-render smaller, so the renderer's own `+N 件`
# (true per-section counts) absorbs the excess instead of the splitter's blunter `+K 行省略`.
# At most $MaxRenders renders; the last split is returned as is (its bounds hold for any text).
# When the fixed overhead alone exceeds MaxParts messages, re-rendering cannot help and the cap
# line stays. $Render: { param([int]$Budget) <digest string> }, pure over arguments the caller fixed.
function New-DailyDigestParts {
    param([scriptblock]$Render, [int]$PartBudget, [int]$MaxParts, [int]$MaxRenders = 4)
    $renderBudget = Get-DigestRenderBudget -PartBudget $PartBudget -MaxParts $MaxParts
    $budget = $renderBudget
    $text = $null
    $split = $null
    $renders = 0
    while ($true) {
        $text = [string](& $Render $budget)
        $renders++
        $split = Split-DigestMessage -Text $text -PartBudget $PartBudget -MaxParts $MaxParts
        if ($split.Dropped -eq 0 -or $renders -ge $MaxRenders) { break }
        $next = [math]::Min($budget, $text.Length) - $split.DroppedChars - 1
        if ($next -lt 1 -or $next -ge $budget) { break }
        $budget = $next
    }
    return @{ Text = $text; Split = $split; RenderBudget = $renderBudget; FinalBudget = $budget; Renders = $renders }
}

# Send a split digest (msg-10539 D-3, msg-10541 §3). Returns
# @{ Result; FullResult; DegradedResult; FollowUpResults; FollowUpLabels }.
#   * Part 1 goes first. A deterministic-payload failure of it sends $DegradedMessage, exactly as
#     before; $PreSendFailure (a split that threw) stands in for part 1's result and takes the same
#     path without a POST.
#   * Body parts 2..m, then the liveness follow-ups, are sent only when the ORIGINAL part 1 landed
#     (Test-DigestFullSuccess on $FullResult; a landed degraded fallback does not count —
#     msg-10540 objection 3). $Pause runs before each of them (500 ms in production).
#   * The first follow-up that does not land stops the rest, which are recorded as not sent. Any
#     missing follow-up turns the result into degraded/ok via Resolve-DigestSendResult.
# Each of those three behaviours is pinned by tests/Test-SweepDigest.ps1 "digest delivery" block.
function Invoke-DigestDelivery {
    param(
        [string[]]$Parts,
        [string[]]$LivenessFollowUps = @(),
        [string]$DegradedMessage,
        [scriptblock]$Send,
        [scriptblock]$Pause = { Start-Sleep -Milliseconds 500 },
        $PreSendFailure = $null
    )
    $fullResult = if ($null -ne $PreSendFailure) { $PreSendFailure } else { & $Send $Parts[0] }
    $result = $fullResult
    $degradedResult = $null
    if ($fullResult -is [hashtable] -and $fullResult['status'] -eq 'failed' -and $fullResult['class'] -eq 'deterministic-payload') {
        Write-Log "digest full payload rejected (400/413) — attempting degraded fallback ($($DegradedMessage.Length) chars)"
        $degradedResult = & $Send $DegradedMessage
        $result = Resolve-DigestSendResult -FullResult $fullResult -DegradedResult $degradedResult
    }
    $queue = @()
    $labels = @()
    $bodyCount = @($Parts).Count
    for ($k = 1; $k -lt $bodyCount; $k++) { $queue += , $Parts[$k]; $labels += "本文 $($k + 1)/$bodyCount" }
    $liv = @($LivenessFollowUps)
    for ($k = 0; $k -lt $liv.Count; $k++) { $queue += , $liv[$k]; $labels += "liveness $($k + 1)/$($liv.Count)" }
    $followUpResults = @()
    if ($queue.Count -gt 0 -and (Test-DigestFullSuccess -Result $fullResult)) {
        $stopped = $false
        foreach ($msg in $queue) {
            if ($stopped) {
                $followUpResults += , @{ status = 'skipped'; class = 'ok'; error = 'not sent (an earlier follow-up did not land)' }
                continue
            }
            & $Pause
            $r = & $Send $msg
            $followUpResults += , $r
            if (-not ($r -is [hashtable] -and $r['status'] -eq 'sent')) { $stopped = $true }
        }
        $result = Resolve-DigestSendResult -FullResult $result -FollowUpResults $followUpResults -FollowUpLabels $labels
    }
    return @{ Result = $result; FullResult = $fullResult; DegradedResult = $degradedResult
              FollowUpResults = $followUpResults; FollowUpLabels = $labels }
}

# T-digest-exceeds-discord-limit-and-is-dropped D-6 (msg-2106 §3, msg-2104): the digest cadence
# is per-PERIOD, not per-interval. A period id is a wall-clock local date string; the predicate
# "period P ≠ period Q" is jitter-immune because a tick-sized offset (minutes) does not cross a date
# boundary. This is the whole point of the shift from `last_sent_at` (a timestamp) to
# `last_sent_period` (a discrete id) — the jitter tolerance that Einstein msg-2104 proposed as a
# fudge constant becomes structurally unnecessary.
#
# The period id is the LOCAL calendar day (yyyy-MM-dd). "Local" means the machine running the
# scheduler; that is the same clock Takahito reads on his phone at breakfast, which is the
# consumer this digest is FOR.
function Get-DigestPeriod {
    param([datetime]$Now)
    # Get-Date .ToLocalTime() gives us a DateTime with Kind=Local. Format as ISO date.
    return $Now.ToLocalTime().ToString('yyyy-MM-dd')
}

# Are we AT or PAST today's delivery time? Period-gated cadence has two parts (msg-2106 §4): the
# period must be new AND the local wall clock must be ≥ configured delivery time. Without the second
# check, a period boundary at midnight (23:58 send + 00:03 tick) would double-send.
function Test-DigestDeliveryDue {
    param([datetime]$Now, [TimeSpan]$DeliveryTime)
    $local = $Now.ToLocalTime()
    return $local.TimeOfDay -ge $DeliveryTime
}

# The whole "is the digest due this tick" predicate: a new period AND the delivery time reached.
# One definition, read by the digest branch and by the intake probe's liveness switch.
function Test-DailyDigestDue {
    param([hashtable]$DigestState, [datetime]$Now, [TimeSpan]$DeliveryTime)
    $last = $null
    if ($DigestState -and $DigestState.ContainsKey('last_sent_period') -and $DigestState['last_sent_period']) {
        $last = [string]$DigestState['last_sent_period']
    }
    return (($last -ne (Get-DigestPeriod -Now $Now)) -and (Test-DigestDeliveryDue -Now $Now -DeliveryTime $DeliveryTime))
}

# Compute the "periods missed since the operator was last told the queue" from health state.
#
# Uses date arithmetic on the parsed period ids so daylight-savings transitions do not skew the
# count. The predicate is "the number of local calendar days elapsed", which is the same thing an
# operator counts on a wall calendar; no time-difference math is involved. D-6 predicate discipline
# holds: every field this reads is period-typed. `last_attempt_at` / `last_error*` stay display-only.
#
# TWO histories, because "no success recorded" has two meanings and conflating them is fail-open
# (Einstein msg-2396 E-4, accepted whole by Bohr msg-2401 §5):
#
#   * `LastFullSuccessPeriod` present — a full digest HAS landed before. Missed = the periods
#     between then and now: delta ≤ 1 is healthy (today's send follows yesterday's success).
#   * absent, `FirstAttemptPeriod` present — the digest has been ATTEMPTED and has NEVER once
#     landed. Every period from the first attempt up to (not including) the current one is a period
#     the operator was not told: missed = delta. Note this is one more than the branch above for
#     the same delta, and correctly so — there the boundary period succeeded, here it failed.
#   * both absent — genuinely nothing has ever been attempted. 0, do not alarm on a first run.
#
# What this closes: `last_full_success_period` records a SUCCESS EDGE, so a system that has never
# succeeded has no record to read, and the old rule read that emptiness as "healthy first run". The
# ⚠ therefore went permanently dark in the exact state it exists to report — measured on live
# `state/notify-health.json`, which carried only last_error / last_error_class / last_attempt_at for
# the whole of the #203 regression. A level condition ("has not succeeded") cannot be derived from
# an edge record alone; `first_attempt_period` supplies the missing lower bound.
function Get-DigestPeriodsMissed {
    param([string]$CurrentPeriod, [string]$LastFullSuccessPeriod, [string]$FirstAttemptPeriod)
    $anchor = if ($LastFullSuccessPeriod) { $LastFullSuccessPeriod } else { $FirstAttemptPeriod }
    if (-not $anchor) { return 0 }
    try {
        $cur = [datetime]::ParseExact($CurrentPeriod, 'yyyy-MM-dd', [Globalization.CultureInfo]::InvariantCulture)
        $from = [datetime]::ParseExact($anchor, 'yyyy-MM-dd', [Globalization.CultureInfo]::InvariantCulture)
    } catch { return 0 }
    $delta = ($cur - $from).Days
    if ($LastFullSuccessPeriod) {
        if ($delta -le 1) { return 0 }  # 1 = healthy (today's send follows yesterday's success)
        return ($delta - 1)             # 2 = missed 1, 4 = missed 3, ...
    }
    # Never-succeeded branch: the anchor period itself is a period that failed, so it counts.
    if ($delta -lt 1) { return 0 }      # 0 = the first attempt is happening right now
    return $delta                       # 1 = missed 1, 3 = missed 3, ...
}

# T-digest-exceeds-discord-limit-and-is-dropped D-6 (msg-2106): the ⚠ line is DERIVED from
# `last_full_success_period`. No stored counter, no threshold constant — just "period arithmetic
# says N days without a full delivery, and N ≥ 2". The predicate discipline (D-6) forbids
# consulting `last_attempt_at` / `last_error*` here: those are display-only, and letting them
# influence the predicate would recreate the "cleared by a transient recovery" bug Einstein
# msg-2102 §2 found in the earlier draft.
function Get-DigestHealthWarning {
    param([hashtable]$Health, [string]$CurrentPeriod)
    $lastFull = $null
    if ($Health -and $Health.ContainsKey('last_full_success_period')) { $lastFull = $Health['last_full_success_period'] }
    $firstAttempt = $null
    if ($Health -and $Health.ContainsKey('first_attempt_period')) { $firstAttempt = $Health['first_attempt_period'] }
    $missed = Get-DigestPeriodsMissed -CurrentPeriod $CurrentPeriod `
                                      -LastFullSuccessPeriod $lastFull -FirstAttemptPeriod $firstAttempt
    if ($missed -lt 1) { return $null }
    $errClass = $null
    if ($Health -and $Health.ContainsKey('last_error_class')) { $errClass = $Health['last_error_class'] }
    $errSuffix = if ($errClass) { " / 直近: $errClass" } else { '' }
    # Two wordings, because the two states call for different operator action: "it stopped working"
    # sends you to what changed, "it has never worked" sends you to the wiring. The old single
    # wording could not even render the second — it interpolated an empty $lastFull into
    # "（最後の成功 ）", which is the shape of a bug report about the warning rather than a warning.
    if (-not $lastFull) {
        return "⚠ フル digest は一度も配送できていません（$missed 期間連続 / 初回試行 $firstAttempt$errSuffix）"
    }
    return "⚠ フル digest が $missed 期間配送できていません（最後の成功 $lastFull$errSuffix）"
}

# T-digest-exceeds-discord-limit-and-is-dropped D-2 (msg-2099): the fallback message the operator
# sees when the full digest hits a deterministic-payload rejection. Fixed length, self-describing,
# and honest about what happened: the point is that a DEGRADED delivery is still a delivery, and
# the operator reading it should be told "the mechanism is broken, not the queue".
function New-DegradedDigestMessage {
    param([int]$WaitingCount, [string]$CurrentPeriod)
    return "MindWire 日次ダイジェスト ($CurrentPeriod) — フル本文の組み立てに失敗しました（$WaitingCount 件待機中）。chatroom を確認してください。"
}

# The signature Send-NotificationIfChanged uses to dedup the K-budget "systemic cause suspected"
# alert. Bucketed on the UTC date, NOT on the tick timestamp, because the failure this de-noise
# addresses is not "same tick, twice" (impossible — the sweep breaks at K) but "adjacent ticks,
# same underlying wave": during a real systemic outage, tick T fills its K=2 budget and stops; tick
# T+1 skips the first 2 quarantined threads, fails the next 2, and hits the budget again — and
# every remaining tick of the day does the same. A per-tick timestamp defeats the dedup and turns
# the day into a Discord flood; a per-day bucket fires ONCE per day of an ongoing wave, then falls
# silent. If the wave clears and returns days later, the day bucket has moved and the alert re-arms.
# (Tier B naysayer, PR #138 round 2.)
function Get-SystemicAlertSignature {
    param([datetime]$Now, [int]$Count)
    return "$($Now.ToUniversalTime().ToString('yyyy-MM-dd')):$Count"
}

# Build the daily digest string. Sent even when both lists are empty — a silent day IS the point,
# because "no alert" then still means "the channel is alive," which is what the 5h failure
# specifically lacked (spec/msg-814 §5, §7).
#
# The starvation report is pivoted on `$LiveKeys` — the sweep list of the current tick — not on the
# keys accumulated in `$EvaluatedState`. Two failure modes that pivot fixes:
#   1. False negatives. A candidate that never launched (permanently `not-reached` behind a K-budget
#      hit, or held/quarantined on creation) never enters `EvaluatedState` and would silently be
#      invisible to the metric. That reproduces the exact "suppressed dark area" Q4 forbids.
#   2. False positives. `EvaluatedState` accumulates keys forever; a folded thread stays in the
#      file, inevitably ages past the threshold, and spams the digest every day.
# Iterating over the live sweep list closes both — and it is the *only* metric that meaningfully
# answers "how long since we actually reached this candidate?", because "this candidate" only exists
# for the sweep in the first place through the sweep list.
#
# Age fallback: when a live key has no `last_evaluated_at` yet (never launched), the wrapper writes
# `first_seen_at` the first tick the candidate appears, and the age is computed against that. So a
# newly-added candidate is not "immediately starved" — its 24h clock starts ticking from first
# sight, which is the earliest moment the metric can honestly say the thread was in scope.
function New-DailyDigest {
    param(
        [hashtable]$QuarantineState,
        [hashtable]$EvaluatedState,
        [hashtable]$HeadsByProject,
        [hashtable]$ControlByProject,
        [datetime]$Now,
        [string[]]$LiveKeys = @(),
        # T-decision-request-composer S4 (D-32).
        # $HumanParked is an array of PSCustomObjects: { key; project; thread_id; head_msg_id }.
        # Its judgment comes from ``scripts/parked_humans.py`` (D-32: re-uses
        # ``spirrow_mindwire.conductor.handoff.resolve_handoff`` — the single owner of the ``NEXT:``
        # grammar). NEVER computed inside this function; passed in so the log line above the digest
        # and the digest section itself see the exact same list.
        # $PendingDecisionsState is the composed-question cache (S2), consulted ONLY to enrich the
        # row with the composer's question when a matching signature is present. A missing cache
        # entry leaves the row's placeholder "(問い未生成)" — A-14 (the section survives a wiped
        # cache; only the enrichment degrades).
        [array]$HumanParked = @(),
        [hashtable]$PendingDecisionsState = @{},
        # $ParkedPollErrors is the errors[] list from scripts/parked_humans.py (per-candidate fetch
        # failures). Rendered as "取得失敗: N 件" under the 判断待ち section so an outage does not
        # silently under-report; the section itself never disappears (I-2 "黙って劣化しない").
        [array]$ParkedPollErrors = @(),
        # T-digest-exceeds-discord-limit-and-is-dropped D-1 (msg-2099): budget in characters.
        # 0 or omitted = unbounded (legacy callers). When > 0, per-section entry lists are truncated
        # (oldest-first is preserved) and a `+N 件` marker records the exact number dropped, so the
        # header count is always the true total. If the fixed overhead alone exceeds the budget,
        # the digest is emitted anyway, OVER the budget: the ladder bounds rows, not the always-
        # emitted lines. T-daily-digest-over-discord-limit-drops-body: that is how the 2026-12-01
        # digest rendered 2067 chars against 1950. The production caller therefore passes the
        # whole-body budget (Get-DigestRenderBudget) and lets Split-DigestMessage hold every
        # message to one Discord message's length and the count to $DigestMaxParts — this
        # renderer's output is no longer what goes into a single POST.
        [int]$Budget = 0,
        # T-digest-exceeds-discord-limit-and-is-dropped D-6: the ⚠ line derived from
        # notify-health.json. Prepended above the header when set — non-null iff the last full
        # success is ≥ 2 periods old. Never affects the dedup signature: msg-2101 D-7 forbids
        # letting rendering-side ephemera reach any suppression predicate.
        [string]$HealthWarning = $null,
        # T-retry-once-before-quarantine D-6: the sweep's retry state
        # (ConvertTo-RetryPendingState shape: @{ pending; events }). Default empty, so a caller
        # that predates the retry path renders the same sections it always did.
        [hashtable]$RetryState = @{ pending = @{}; events = @() },
        # T-sweep-starves-deep-candidates (msg-5586 §5): launch-wait starvation, the output of
        # Get-LaunchWaitStarved (deploy/lib/SweepFairness.ps1): objects { key; age }, oldest first.
        # Computed by the caller so the log line and this section read the same list. The default
        # is empty, so a caller that predates the metric gets an empty section.
        [array]$LaunchWaitStarved = @(),
        # The threshold the caller used to build $LaunchWaitStarved; only rendered in the header.
        [TimeSpan]$LaunchWaitThreshold = [TimeSpan]::FromHours(6),
        # T-sweep-intake-and-quarantine-stalls msg-5889 D-1 (Operator Board §F.1 row 3, RES-A-GAP):
        # the N of the 停止中 section, built from the $HumanParked rows that carry last_msg_at.
        [TimeSpan]$StaleHumanThreshold = [TimeSpan]::FromHours(24),
        # T-clone-guard-pin-ignored-only-in-mindwire D-3d: the 駐機中 repo section, built by the
        # caller with Get-DirtyCloneDigestLines (so this renderer stays liftable without it). Shape:
        # [0] = the header (count line), [1..n-2] = one row per parked repo, [n-1] = "". Emitted
        # right under the summary line; its ROWS go through the same budget ladder as every other
        # section (PR #435 gate round 3), so N parked repos cannot push the digest past $Budget.
        # Empty (the default) leaves the digest exactly as it was.
        [string[]]$ParkedCloneLines = @(),
        # T-next-line-carries-who-not-why Slice 3: the stop-reason lines, built by the caller with
        # Get-StopClassDigestLines. Fixed size (two lines, the second capped), emitted after the
        # 駐機中 section. Empty (the default) leaves the digest exactly as it was.
        [string[]]$StopClassLines = @(),
        # T-D8-codex-backend-adr14-15-amendment (msg-6582 gap 1): the N-3 fail-safe lines, built by
        # the caller with Get-N3UnresolvedDigestLines. Emitted after the stop-reason lines. Empty
        # (the default) leaves the digest exactly as it was.
        [string[]]$N3UnresolvedLines = @(),
        # T-ledger-writeback-on-merge-and-thread-close-on-task-done (PR #585 gate objection 1): the
        # 台帳のずれ section, built by the caller with Get-LedgerDriftDigestLines (deploy/lib/
        # LedgerDrift.ps1). Emitted after the N-3 lines. Empty (the default, and ledger_drift off)
        # leaves the digest exactly as it was.
        [string[]]$LedgerDriftLines = @(),

        # T-composer-entrypoint-missing-drops-decision-cards D-3: the 材料未送信の判断待ち section,
        # built by the caller with Get-MaterialMissingDigestLines (same shape as $ParkedCloneLines:
        # header, rows, trailing ""). Emitted first among the caller-built sections — a decision with
        # no card on the board is the one a human is otherwise least likely to find. Rows go through
        # the same budget ladder. Empty (the default) leaves the digest exactly as it was.
        [string[]]$MaterialMissingLines = @(),
        # T-sweep-intake-and-quarantine-stalls msg-5889 D-2: this tick's intake, the return value of
        # Resolve-UnregisteredIntake (lib/UnregisteredIntake.ps1). Renders the 未登録（登録不可）section
        # right after 停止中. $null (the default) omits the section, so a caller that predates the
        # intake renders exactly what it always did; the production caller always passes it.
        $UnregisteredIntake = $null,
        # T-human-call-priority-interrupt PR-3 (Bohr msg-6965 items 1-2): the Summon lines, built by
        # the caller with Get-SummonDigestLines (deploy/lib/Summon.ps1; at most
        # $SummonDigestMaxLines + 1 lines). Emitted as the FIRST lines of the digest, above the ⚠
        # line and the header: a person's thread holding the loop is what the reader must see in
        # the notification preview. Empty (the default) leaves the digest exactly as it was.
        [string[]]$SummonLines = @(),
        # T-digest-lacks-project-liveness-view (msg-8380 §3): the project liveness lines, built by
        # the caller from Get-ProjectLivenessDigestLines — L0 first, then the L1 section. Emitted
        # right under the summary line. NOT put on this function's budget ladder: L1 is already held
        # to its own 400-char budget by the lib, and every row the lib cut goes out as a numbered
        # follow-up (R-12). Cutting rows again here would drop them without a follow-up, which is
        # the INV-VIS failure the follow-ups exist to prevent. The block is a fixed cost, like the
        # header, so later sections' running length counts it — and, like every fixed cost, it is
        # outside the ladder: with the whole-body budget it fits with room to spare; what bounds
        # the delivered messages is Split-DigestMessage. Empty (the default) leaves the digest
        # exactly as it was.
        [string[]]$ProjectLivenessLines = @()
    )

    # Split by derived state (based on age, not stored — the digest is a snapshot of reality now).
    # Age (seconds since first_failure_at) is carried alongside each line so the renderer can sort
    # oldest-first — msg-2099 D-1: truncation must drop what is LEAST likely to have been forgotten.
    $escalatedList = @()
    $quarantinedList = @()
    $staleList = @()
    $oldestQuarantineAge = $null
    foreach ($key in $QuarantineState.Keys) {
        $rec = $QuarantineState[$key]
        $firstAt = ConvertTo-UtcInstant $rec.first_failure_at
        $derived = Get-DerivedQuarantineState -FirstFailureAt $firstAt -Now $Now
        $ageSpan = ($Now - $firstAt)
        if ($null -eq $oldestQuarantineAge -or $ageSpan -gt $oldestQuarantineAge) { $oldestQuarantineAge = $ageSpan }
        $age = Format-DurationDigest -Span $ageSpan

        # Extract project id from key ("project/thread_id") to reach the right probe map.
        $project = ($key -split '/', 2)[0]
        $thread  = ($key -split '/', 2)[1]
        $curHead = $null
        if ($HeadsByProject.ContainsKey($project) -and $null -ne $HeadsByProject[$project]) {
            $h = $HeadsByProject[$project]
            if ($h.ContainsKey($thread)) { $curHead = $h[$thread] }
        }
        $curControl = $null
        if ($ControlByProject.ContainsKey($project) -and $null -ne $ControlByProject[$project]) {
            $curControl = $ControlByProject[$project].desired_state
        }
        $hint = Get-FingerprintHint -Fingerprint $rec.failure_fingerprint `
                                    -CurrentHead $curHead -CurrentControl $curControl
        # T-sdk-is-error-loses-the-reason S-8: a repro_hint from record-fields
        # only (fingerprint + session_log_path). Rendered on its OWN
        # continuation line, indented, rather than suffixed to the entry line —
        # measured, the full hint string ("$key で head=$head control=$control
        # のとき失敗 — ログ: $path") is 100–150 chars including the path, and
        # jamming it after the age + movement-hint makes the entry line wrap
        # inside a Discord embed / terminal digest to the point of being
        # unreadable. The digest's structure remains "one entry per record"
        # (never two records interleaved), it just gains a second line per
        # entry when there is a repro-hint to show. Only appended when the
        # fields the hint needs are actually present — a partial line
        # ("head=None") would be worse than none. (PR #181 round 4 naysayer
        # review: earlier the comment CLAIMED one-line while the code emitted
        # a newline; reconciled here in favour of the newline, which is what
        # the content actually needs.)
        $reproHint = Get-QuarantineReproHint -Fingerprint $rec.failure_fingerprint `
                                             -SessionLogPath $rec.session_log_path `
                                             -Key $key

        $line = "  $key   $age"
        if ($hint) { $line += "   ⚠ $hint" }
        if ($reproHint) { $line += "`n    $reproHint" }

        # Carry the age-in-seconds beside the line so the sort step can order oldest-first without
        # re-parsing formatted durations. PSCustomObject with .Line and .AgeSeconds so the sort key
        # is unambiguous even if a formatted string happens to contain digits (unlikely, but the
        # explicit numeric key is honest about what "oldest first" means).
        $entry = [PSCustomObject]@{ Line = $line; AgeSeconds = [int64]$ageSpan.TotalSeconds }
        switch ($derived) {
            'stale'       { $staleList       += $entry }
            'escalated'   { $escalatedList   += $entry }
            default       { $quarantinedList += $entry }
        }
    }

    # Retry-pending rows (T-retry-once-before-quarantine D-6 + msg-5441's addition). One row per
    # thread whose first failure is waiting for its one retry, with its age since that failure.
    # An entry at or past $QuarantineEscalatedAfter is marked `24h+` and sorts first. The threshold
    # is deliberately the SAME value as the quarantine escalation (the same reason the header gives
    # for $StarvedThreshold): two different "24h" lines would be a distinction nobody can explain.
    # Display only — no state, no scheduling effect, no time-out into quarantine (msg-5441).
    $retryList = @()
    $retryPending = if ($RetryState -and $RetryState.pending) { $RetryState.pending } else { @{} }
    foreach ($key in $retryPending.Keys) {
        $prec = $retryPending[$key]
        $pAt = ConvertTo-UtcInstant $prec.first_failure_at
        $pSpan = if ($pAt) { $Now - $pAt } else { [TimeSpan]::Zero }
        $overdue = ($pSpan -ge $script:QuarantineEscalatedAfter)
        $pCode = if ($prec.error_code) { "$($prec.error_code)" } else { "exit=$($prec.exit_code)" }
        $mark = if ($overdue) { "24h+ " } else { "" }
        $retryList += [PSCustomObject]@{
            Line       = "  $mark$key   $(Format-DurationDigest -Span $pSpan)   ($pCode)"
            AgeSeconds = [int64]$pSpan.TotalSeconds
            Overdue    = [int]$overdue
        }
    }
    $retryList = @($retryList | Sort-Object -Property @{ Expression = 'Overdue'; Descending = $true },
                                                       @{ Expression = 'AgeSeconds'; Descending = $true })
    # Summary counts since the last full digest (events[] is pruned on a full delivery). Counted
    # inline rather than via a helper so this renderer stays liftable on its own by the tests.
    $retryCounts = @{ scheduled = 0; recovered = 0; quarantined = 0 }
    foreach ($ev in @($(if ($RetryState) { $RetryState.events } else { @() }))) {
        if ($null -eq $ev) { continue }
        $evKind = if ($ev -is [hashtable]) { $ev['kind'] } else { $ev.kind }
        switch ("$evKind") {
            'retry-scheduled'          { $retryCounts.scheduled++ }
            'retry-recovered'          { $retryCounts.recovered++ }
            'retry-failed-quarantined' { $retryCounts.quarantined++ }
        }
    }

    # Starvation. Pivoted on $LiveKeys, NOT $EvaluatedState.Keys — the same reason the header of
    # this function spells out. A live key that is absent from $EvaluatedState (never launched) is
    # a legitimate starvation candidate; a state key that is not live (folded from the sweep list)
    # is not, and must not appear here.
    $starvedList = @()
    foreach ($key in $LiveKeys) {
        $entry = if ($EvaluatedState.ContainsKey($key)) { $EvaluatedState[$key] } else { $null }
        $lastAtRaw = if ($entry) { $entry.last_evaluated_at } else { $null }
        $firstSeenRaw = if ($entry) { $entry.first_seen_at } else { $null }
        # Fallback ladder: last_evaluated_at (best), else first_seen_at (candidate has never launched
        # but was in scope from tick T), else THIS tick (a candidate the sweep just discovered — its
        # 24h clock starts now, so it is not yet starved). ConvertTo-UtcInstant absorbs both string
        # (freshly written) and [DateTime] (JSON round-tripped) shapes.
        $lastAt = ConvertTo-UtcInstant $lastAtRaw
        $firstSeen = ConvertTo-UtcInstant $firstSeenRaw
        $ageBase = if ($lastAt) { $lastAt } elseif ($firstSeen) { $firstSeen } else { $Now }
        $age = $Now - $ageBase
        if ($age -ge $script:StarvedThreshold) {
            # A "never evaluated" thread carries a slightly different label so the operator does not
            # spend cognitive effort deciding whether the entry means "stuck" or "never touched."
            $suffix = if (-not $lastAtRaw) { "   (未評価)" } else { "" }
            $starvedLine = "  $key   $(Format-DurationDigest -Span $age)$suffix"
            $starvedList += [PSCustomObject]@{ Line = $starvedLine; AgeSeconds = [int64]$age.TotalSeconds }
        }
    }

    # Sort each section oldest-first (largest AgeSeconds first) — msg-2099 D-1: what's most likely
    # to have been forgotten goes first, and truncation drops the newest.
    $staleList       = @($staleList       | Sort-Object -Property AgeSeconds -Descending)
    $escalatedList   = @($escalatedList   | Sort-Object -Property AgeSeconds -Descending)
    $quarantinedList = @($quarantinedList | Sort-Object -Property AgeSeconds -Descending)
    $starvedList     = @($starvedList     | Sort-Object -Property AgeSeconds -Descending)
    # 起動待ち飢餓 rows. Already oldest-first (Get-LaunchWaitStarved sorts them).
    $launchWaitList = @()
    foreach ($lw in $LaunchWaitStarved) {
        $launchWaitList += [PSCustomObject]@{ Line = "  $($lw.key)   $(Format-DurationDigest -Span $lw.age)"; AgeSeconds = [int64]$lw.age.TotalSeconds }
    }

    # Build the compact summary line first (msg-2099 D-1: "1 行目で行動が決まる — 件数と最古の
    # 待ち日数"). Emitted even when both sections are 0 so the format is stable across empty and
    # non-empty days.
    $totalQ = $escalatedList.Count + $quarantinedList.Count + $staleList.Count
    $oldestQuarantineDays = if ($oldestQuarantineAge) { [int]($oldestQuarantineAge.TotalDays) } else { 0 }
    $summary = "human-parked $($HumanParked.Count) / 隔離 $totalQ / 飢餓 $($starvedList.Count) / 起動待ち $($launchWaitList.Count) / 最古 ${oldestQuarantineDays}d" +
               " / 再試行 $($retryCounts.scheduled) / 回復 $($retryCounts.recovered) / 再試行後隔離 $($retryCounts.quarantined)"

    $lines = @()
    # PR-3 (T-human-call-priority-interrupt): the Summon lines come first of all. They are counted by
    # every later section's running length, exactly as the ⚠ line below is.
    if ($SummonLines.Count -gt 0) { $lines += $SummonLines }
    # T-digest-exceeds-discord-limit-and-is-dropped D-6: ⚠ line ABOVE the header when set. Prepending
    # rather than appending because the mobile reader sees the first ~2 lines in the notification
    # preview, and the whole point of the ⚠ is that the operator sees it without opening.
    if ($HealthWarning) { $lines += $HealthWarning }
    $lines += "MindWire 日次ダイジェスト ($(Get-Date -Date $Now.ToLocalTime() -Format 'yyyy-MM-dd HH:mm'))"
    $lines += $summary
    $lines += ""
    if ($ProjectLivenessLines.Count -gt 0) {
        $lines += $ProjectLivenessLines
        $lines += ""
    }

    # T-digest-exceeds-discord-limit-and-is-dropped D-1: emit-with-budget helper. When $Budget is 0
    # every list is emitted in full (legacy behaviour, preserves existing tests). When $Budget > 0,
    # each section is truncated so the ENTIRE output stays ≤ budget; the count in the header stays
    # correct because it is computed from the full list before truncation.
    #
    # F-1 (msg-2418 §4-4 / msg-2436 §4) — PER-SECTION ROW FLOOR. What the earlier accounting got
    # wrong, and why the fix is a computation rather than a bigger constant:
    #
    #   The former reserve was two constants — $overflowMarker = 60 and $trailingReserve = 400,
    #   the latter documented as "判断待ち header + fetch-error rows : ~80". It reserved the
    #   HEADERS of the later sections and none of their ROWS. So the first row-emitting section
    #   was allowed to eat the budget down to (Budget - 460) and every later section then found
    #   ~0 characters left. Every later section still printed its header and its true count, then
    #   a bare "+N 件（省略）" — a correct-looking section with nothing in it.
    #
    #   Measured on production, not derived: the digest delivered 2026-09-03 10:50 (payload 1735
    #   chars, the first full delivery since 08-30) rendered 4 of 21 判断待ち rows and 1 of 3 飢餓
    #   rows. On 09-02, with 12 quarantine entries instead of 3, the same renderer rendered 0 of
    #   21 判断待ち rows. The visible row count of a section is therefore a DECREASING FUNCTION OF
    #   THE PRECEDING SECTIONS' LOAD, not a constant — which also means an unrelated edit to an
    #   earlier section's line length silently changes how much of the human's decision queue is
    #   visible. That is not a property to manage by tuning; it is the defect.
    #
    #   The fix: every row-emitting section declares a FLOOR of one row that no earlier section
    #   may consume. An earlier section's reserve is therefore not an estimate but the exact
    #   character cost of "every later section reduced to its floor" — headers, one row each,
    #   their overflow markers, and the footer — computed HERE, at render time, from the real
    #   lists. Both constants are retired rather than retuned: a constant cannot know that a
    #   later section is empty (it over-reserves) nor that its first row is 170 characters wide
    #   (it under-reserves, which is what starved 判断待ち). Keeping either one alongside the
    #   computation would be the same double-bookkeeping this thread already closed once in E-2,
    #   where the test harness kept its own copy of $DigestBudget.
    #
    #   The upper bound $digest.Length ≤ $Budget holds only while the always-emitted lines fit
    #   $Budget: the ladder bounds rows, and the headers, `+N 件` lines and other fixed lines are
    #   emitted regardless (T-daily-digest-over-discord-limit-drops-body: 2067 chars against 1950
    #   on 2026-12-01). The earlier wording here, "absolute", was false and is withdrawn. Two layers
    #   now: this renderer is given the WHOLE-BODY budget (Get-DigestRenderBudget, $DigestMaxParts
    #   messages), and Split-DigestMessage holds each message to $DigestBudget and the count to
    #   $DigestMaxParts for every input. The floor is satisfiable for every input where one row
    #   per non-empty section fits at all; when even that does not fit, the renderer says so in
    #   the section instead of quietly printing none (msg-2436 §4 item 4).

    function _EntryLine {
        param($Entry)
        if ($Entry -is [PSCustomObject] -and $Entry.PSObject.Properties.Name -contains 'Line') { return $Entry.Line }
        return [string]$Entry
    }
    # The "+N 件（省略）" line has exactly one home so the budget arithmetic below measures the
    # same string the renderer emits. $FloorUnmet is the msg-2436 §4 item-4 case: the section had
    # rows and not one of them fit, which must be visible rather than silent.
    function _SectionOverflowLine {
        param([string]$Indent, [int]$Count, [bool]$FloorUnmet = $false)
        if ($FloorUnmet) { return "$Indent+$Count 件（省略 — 予算不足で 0 行）" }
        return "$Indent+$Count 件（省略）"
    }
    function _LinesCost {
        param([array]$Lines)
        $n = 0
        foreach ($l in $Lines) { $n += 1 + ([string]$l).Length }
        return $n
    }
    # The floor cost of a row-emitting section: its first row (entries are already ordered so that
    # index 0 is the one that matters most) plus the widest line the section can append after it.
    # Summed, not maxed, because that is exactly the test _AddSectionEntries applies at index 0 —
    # the two have to agree or the floor is only reserved on paper.
    function _SectionFloorCost {
        param([array]$Entries, [string]$Indent)
        if ($Entries.Count -eq 0) { return 0 }
        $row = 1 + (_EntryLine $Entries[0]).Length
        $marker = 1 + (_SectionOverflowLine -Indent $Indent -Count $Entries.Count -FloorUnmet $true).Length
        return $row + $marker
    }
    function _AddSectionEntries {
        param([array]$Entries, [int]$MaxLen, [int]$Reserve, [ref]$RunningLen, [string]$Indent = '  ')
        # Returns @{ Emitted; Dropped; FloorUnmet }. Adds newline+entry pairs from $Entries in
        # order, stopping when the NEXT line plus the line this section would itself append plus
        # $Reserve (the floor-inclusive cost of everything still to come) would pass $MaxLen.
        $out = @()
        $dropped = 0
        # Width of each line this section can append after its rows. Measured from the same
        # formatter the renderer emits, so the reserve equals the emission exactly — the old flat
        # 60 was a bound, and a bound leaves slack that is indistinguishable from starvation.
        $plainWidth = 1 + (_SectionOverflowLine -Indent $Indent -Count $Entries.Count -FloorUnmet $false).Length
        $unmetWidth = 1 + (_SectionOverflowLine -Indent $Indent -Count $Entries.Count -FloorUnmet $true).Length
        for ($i = 0; $i -lt $Entries.Count; $i++) {
            $line = _EntryLine $Entries[$i]
            # +1 for the newline that will join this line to whatever came before.
            $cost = 1 + $line.Length
            # What this section can still append, by position: at index 0 the alternative branch is
            # the floor-unmet line (the widest); after that only the plain marker is reachable; and
            # emitting the LAST entry appends nothing at all.
            $append = if ($i -eq 0) { $unmetWidth } elseif ($i -lt $Entries.Count - 1) { $plainWidth } else { 0 }
            if ($MaxLen -gt 0 -and ($RunningLen.Value + $cost + $append + $Reserve) -gt $MaxLen) {
                $dropped = $Entries.Count - $i
                break
            }
            $out += $line
            $RunningLen.Value += $cost
        }
        return @{ Emitted = $out; Dropped = $dropped; FloorUnmet = ($Entries.Count -gt 0 -and $out.Count -eq 0) }
    }
    # One call site for "emit the rows, then whatever line the truncation needs", so no section can
    # drift into reporting its overflow differently from the others.
    function _SectionOverflowLines {
        param($Result, [string]$Indent)
        if ($Result.Dropped -le 0) { return @() }
        return @(_SectionOverflowLine -Indent $Indent -Count $Result.Dropped -FloorUnmet ([bool]$Result.FloorUnmet))
    }

    # ---- every row list is built BEFORE anything is emitted -------------------------------------
    # The reserve ladder below has to know the width of the FIRST row of every later section, so
    # the rows cannot be built lazily inside their own emit blocks any more. Building them here
    # changes no row content; it only moves construction ahead of the first budget decision.

    # 判断待ち rows — T-decision-request-composer S4 (msg-1370 §0 defect 2 / §4 / A-4; D-32 for the
    # grammar-ownership rule). Row order is the caller's (msg-1370), with one exception: since
    # DECIDED 2e-2 rows Jev annotated are re-ordered by should_ask_human (see below).
    # The count and the row order come from $HumanParked, which is itself the output of
    # scripts/parked_humans.py — so this section restores fully from a wiped pending-decisions.json
    # (A-14); the cache only enriches the row with the composer's question.
    #
    # T-decider-conductor-hook DECIDED 2e-1c (msg-5141): a merge wait (lane merge_wait — a PR-gate
    # APPROVE whose merge is Takahito's) is not a question, so its row goes to its own section
    # below instead of this list. DECIDED 2e-2: rows Jev annotated are ordered by should_ask_human,
    # lowest last; rows without an annotation keep their order ahead of them (an unjudged row is
    # never pushed under a judged one). Display only — nothing here changes what reaches the human.
    $laneOfRow = { param($x) if ($x.PSObject.Properties.Name -contains 'lane' -and $x.lane) { "$($x.lane)" } else { 'decision' } }
    $jevScoreOf = {
        param($x)
        if (($x.PSObject.Properties.Name -contains 'jev_ask_score') -and ($null -ne $x.jev_ask_score)) { return [double]$x.jev_ask_score }
        return $null
    }
    $ordered = @()
    $mergeWaitEntries = @()
    for ($i = 0; $i -lt $HumanParked.Count; $i++) {
        $row = $HumanParked[$i]
        if ((& $laneOfRow $row) -eq 'merge_wait') {
            $mergeWaitEntries += [PSCustomObject]@{ Line = "  $($row.key)   [$($row.head_msg_id)]"; AgeSeconds = 0 }
            continue
        }
        $score = & $jevScoreOf $row
        # Unannotated rows sort as 2.0 — above every possible p in [0, 1].
        $ordered += [PSCustomObject]@{ Row = $row; Index = $i; Score = $(if ($null -eq $score) { 2.0 } else { $score }) }
    }
    $ordered = @($ordered | Sort-Object -Property @{ Expression = 'Score'; Descending = $true }, @{ Expression = 'Index'; Descending = $false })
    $parkedEntries = @()
    foreach ($o in $ordered) {
        $p = $o.Row
        $key = $p.key
        $head = $p.head_msg_id
        # Look up the composer question by (key, signature = "human:<head>"). Any other
        # signature shape came from a different reason and does not match this row — the
        # cache row is intentionally strict on signature equality (S2 A-3).
        $sig = "human:$head"
        $questionSnippet = $null
        if ($PendingDecisionsState.ContainsKey($key)) {
            $row = $PendingDecisionsState[$key]
            if ($row -is [hashtable]) { $rowSig = $row['signature']; $env = $row['envelope'] }
            else { $rowSig = $row.signature; $env = $row.envelope }
            if ($rowSig -eq $sig -and $env) {
                $status = if ($env.PSObject.Properties.Name -contains 'composer_status') { $env.composer_status } else { $null }
                $output = if ($env.PSObject.Properties.Name -contains 'output') { $env.output } else { $null }
                if ($status -eq 'ok' -and $output) {
                    $q = if ($output.PSObject.Properties.Name -contains 'question') { $output.question } else { $null }
                    if ($q) {
                        # One-line-per-row readability: cap at 80 chars, flatten any
                        # embedded newlines, so a multi-line composed question cannot wrap
                        # the digest layout.
                        $flat = ($q -replace "`r?`n", ' ').Trim()
                        if ($flat.Length -gt 80) { $flat = $flat.Substring(0, 79) + '…' }
                        $questionSnippet = $flat
                    }
                }
            }
        }
        $suffix = if ($questionSnippet) { "   — $questionSnippet" } else { "   — (問い未生成)" }
        # D7: the lane tag (operator 作業 / 宛先誤り / merge 待ち / protocol 違反) — see Get-ParkedRowTag.
        $suffix = Get-ParkedRowTag -Row $p -Default $suffix
        # DECIDED 2e-2: Jev's line, spelled by spirrow_mindwire.decider.annotation (via
        # parked_humans.py), placed under its row as part of the same entry so the budget ladder
        # keeps or drops the two together.
        $jevLine = if ($p.PSObject.Properties.Name -contains 'jev_line') { "$($p.jev_line)" } else { '' }
        $rowLine = "  $key   [$head]$suffix"
        if ($jevLine) { $rowLine += "`n    $jevLine" }
        $parkedEntries += [PSCustomObject]@{ Line = $rowLine; AgeSeconds = 0 }
    }

    # 取得失敗 rows (I-2 "黙って劣化しない").
    $errorEntries = @()
    foreach ($e in $ParkedPollErrors) {
        $tid = if ($e.PSObject.Properties.Name -contains 'thread_id') { $e.thread_id } else { $e['thread_id'] }
        $reason = if ($e.PSObject.Properties.Name -contains 'reason') { $e.reason } else { $e['reason'] }
        $errorEntries += [PSCustomObject]@{ Line = "    $tid — $reason"; AgeSeconds = 0 }
    }

    # 停止中 rows — T-sweep-intake-and-quarantine-stalls msg-5889 D-1 (Operator Board §F.1 row 3,
    # RES-A-GAP). Threads whose last message still ends in NEXT: human and has not moved for at
    # least $StaleHumanThreshold, oldest first. A different list from 判断待ち above: that one is
    # "everything parked on a human now, in candidate order"; this one is "parked AND old".
    #
    # The age is derived here, from $Now and the row's last_msg_at, every time the digest is
    # rendered. It is never written anywhere (§F.1: "スレッド末尾からその場で導く。永続化しない"), and
    # there is no mute list (§F.1: a thread that waits on a human every day belongs here every day).
    #
    # Only rows that CARRY a last_msg_at property are considered. Invoke-ParkedHumansProbe always
    # sets it; a caller that builds $HumanParked without it predates this section.
    #
    # Fail direction (msg-5889 D-1, endorsed by Einstein msg-5891): a row whose last_msg_at is $null
    # or does not parse is LISTED, as 経過不明, ahead of every dated row. Its age is unknown, so it
    # cannot be shown to be under N, and dropping it would be the silent kind of failure this thread
    # exists to remove. parked_humans.py has already put the cause in 取得失敗.
    $staleHumanList = @()
    foreach ($p in $HumanParked) {
        if (-not ($p.PSObject.Properties.Name -contains 'last_msg_at')) { continue }
        $at = $null
        try { $at = ConvertTo-UtcInstant -Value $p.last_msg_at } catch { $at = $null }
        $ageText = '経過不明（timestamp 読めず）'
        $ageSeconds = [int64]::MaxValue
        if ($null -ne $at) {
            $age = $Now.ToUniversalTime() - $at
            if ($age -lt $StaleHumanThreshold) { continue }
            $ageText = Format-DurationDigest -Span $age
            $ageSeconds = [int64]$age.TotalSeconds
        }
        $tag = Get-ParkedRowTag -Row $p -Default ''
        $staleHumanList += [PSCustomObject]@{ Line = "  $($p.key)   [$($p.head_msg_id)]   $ageText$tag"; AgeSeconds = $ageSeconds }
    }
    # Oldest first. Ties are broken by the row text so the order is identical across ticks for the
    # same input.
    $staleHumanList = @($staleHumanList | Sort-Object -Property @{ Expression = 'AgeSeconds'; Descending = $true }, @{ Expression = 'Line'; Descending = $false })

    # ---- the fixed text of every later section, named once and emitted from the same variable ---
    # These are the lines the renderer WILL emit whatever the budget does, so their cost is known
    # exactly. Emitting them from the same variables the ladder measures is what makes the reserve
    # a measurement instead of the former "~80 / ~200, call it 400" estimate.
    $staleHeadLine = "  [stale] — 直すか、スレッドを畳むか決めよ"
    $escHeadLine   = "  [escalated] — 24h 以上経過"
    $quarHeadLine  = "  [quarantined]"
    # Emitted only when something is pending; the summary line carries the 0 every day.
    $retryHeadLines = @()
    if ($retryList.Count -gt 0) {
        $retryHeadLines = @("", "再試行待ち [retry-pending]: $($retryList.Count) 件（1 回目の失敗後、次の tick 以降で 1 回だけ再試行）")
    }

    # D7: the header counts decisions only; operator work and misroutes are named next to it.
    # #465 PR-gate (msg-6631, upheld by the human): the header is counted from the SAME split that
    # built the lists above — $parkedEntries for 判断待ち, $mergeWaitEntries for merge 待ち, with the
    # one lane classifier $laneOfRow — never re-derived from $HumanParked. A header whose count
    # comes from a second derivation can drift from the list it heads; this one cannot.
    $operatorCount = @($ordered | Where-Object { (& $laneOfRow $_.Row) -eq 'operator_work' }).Count
    $misrouteCount = @($ordered | Where-Object { (& $laneOfRow $_.Row) -eq 'misroute' }).Count
    # msg-4361: a merge wait is not a decision; the merge-wait PR list carries it.
    $mergeWaitCount = $mergeWaitEntries.Count
    $decisionCount = $parkedEntries.Count - $operatorCount - $misrouteCount
    $parkedHeader = "判断待ち: $decisionCount 件"
    if ($operatorCount -gt 0 -or $misrouteCount -gt 0) {
        $parkedHeader += "（ほか operator 作業 $operatorCount 件 / 宛先誤り $misrouteCount 件）"
    }
    $parkedHeadLines = @("", $parkedHeader)
    if ($parkedEntries.Count -eq 0) { $parkedHeadLines += "  (該当なし)" }

    # merge 待ち (DECIDED 2e-1c, msg-5141): APPROVE 済みで merge を待つだけの PR。判断の一覧の外に
    # 置く。表示だけで routing は変えない。Emitted only when there is one — the merge-wait PR list
    # (/dashboard/prs) is where they are worked, so a 0 line here would only spend budget.
    $mergeWaitHeadLines = @()
    if ($mergeWaitEntries.Count -gt 0) {
        $mergeWaitHeadLines = @("", "merge 待ち（APPROVE 済み・判断不要、PR 一覧で merge）: $mergeWaitCount 件")
    }

    # The count-line stays unconditional (PR-gate review round 2, 2026-08-30): the operator needs
    # to see "取得失敗: N" even when the individual rows had to be dropped for budget.
    $fetchErrHeadLines = @()
    if ($ParkedPollErrors.Count -gt 0) {
        $fetchErrHeadLines = @("  取得失敗: $($ParkedPollErrors.Count) 件（判断待ちに含まれていない可能性あり）")
    }

    # Emitted at 0 件 too, like 飢餓 below (msg-5889 D-1). The header deliberately does not START with
    # "NEXT:": a line that does reads as a handoff to anything running the NEXT: grammar over text.
    $staleHumanHeadLines = @("", "停止中（末尾 NEXT: human のまま $([int]$StaleHumanThreshold.TotalHours)h 以上、古い順）: $($staleHumanList.Count) 件")
    if ($staleHumanList.Count -eq 0) { $staleHumanHeadLines += "  (該当なし)" }

    # 未登録（登録不可）(msg-5889 D-2). Reasons are derived from this tick's intake and never stored;
    # "?" rows (unmeasured project / probe failure) come first so a blind day cannot be truncated away.
    $unregEntries = @()
    $unregHeadLines = @()
    if ($null -ne $UnregisteredIntake) {
        $unregEntries = Get-UnregisteredIntakeDigestRows -Intake $UnregisteredIntake
        $unregHeadLines = @("", (Get-UnregisteredIntakeHeader -Intake $UnregisteredIntake))
        if ($unregEntries.Count -eq 0) { $unregHeadLines += "  (該当なし)" }
    }

    $starvedHeadLines = @("", "飢餓 (24h 以上評価されていない): $($starvedList.Count) 件")
    if ($starvedList.Count -eq 0) { $starvedHeadLines += "  (該当なし)" }

    # 起動待ち飢餓 (T-sweep-starves-deep-candidates §5): evaluated every tick but not launched.
    # Emitted at 0 件 too, like 飢餓 above. It is a separate section because it is a separate
    # failure: these candidates DO get evaluated, which is why 飢餓 could not show them.
    $launchWaitHeadLines = @("", "起動待ち飢餓 (LAUNCH 判定のまま $([int]$LaunchWaitThreshold.TotalHours)h 以上起動されていない): $($launchWaitList.Count) 件")
    if ($launchWaitList.Count -eq 0) { $launchWaitHeadLines += "  (該当なし)" }

    $footerLines = @(
        ""
        "(0 件でも送信しています — 通知チャネル自体の生存確認を兼ねます。"
        " 人間がこのダイジェストを読まない状態はチャネル故障ではなく運用の放棄であり、機械では検知できません。)"
    )

    # ---- the reserve ladder ----------------------------------------------------------------------
    # Read bottom-up. Each value is the exact number of characters the renderer will still emit
    # after the named section, with every later row-emitting section reduced to its floor. Passed
    # as -Reserve so a section physically cannot consume a later section's floor.
    $reserveAfterLaunchWait = _LinesCost $footerLines
    $reserveAfterStarved  = (_LinesCost $launchWaitHeadLines) +
                            (_SectionFloorCost -Entries $launchWaitList -Indent '  ') + $reserveAfterLaunchWait
    $reserveAfterUnreg    = (_LinesCost $starvedHeadLines) +
                            (_SectionFloorCost -Entries $starvedList -Indent '  ') + $reserveAfterStarved
    $reserveAfterStaleHuman = (_LinesCost $unregHeadLines) +
                            (_SectionFloorCost -Entries $unregEntries -Indent '  ') + $reserveAfterUnreg
    $reserveAfterMergeWait = (_LinesCost $staleHumanHeadLines) +
                            (_SectionFloorCost -Entries $staleHumanList -Indent '  ') + $reserveAfterStaleHuman
    $reserveAfterFetchErr = (_LinesCost $mergeWaitHeadLines) +
                            (_SectionFloorCost -Entries $mergeWaitEntries -Indent '  ') + $reserveAfterMergeWait
    $reserveAfterParked   = (_LinesCost $fetchErrHeadLines) +
                            (_SectionFloorCost -Entries $errorEntries -Indent '    ') + $reserveAfterFetchErr
    $reserveAfterRetry    = (_LinesCost $parkedHeadLines) +
                            (_SectionFloorCost -Entries $parkedEntries -Indent '  ') + $reserveAfterParked
    $reserveAfterQuar     = (_LinesCost $retryHeadLines) +
                            (_SectionFloorCost -Entries $retryList -Indent '  ') + $reserveAfterRetry
    $reserveAfterEsc      = $reserveAfterQuar
    if ($quarantinedList.Count -gt 0) {
        $reserveAfterEsc += (_LinesCost @($quarHeadLine)) + (_SectionFloorCost -Entries $quarantinedList -Indent '  ')
    }
    $reserveAfterStale    = $reserveAfterEsc
    if ($escalatedList.Count -gt 0) {
        $reserveAfterStale += (_LinesCost @($escHeadLine)) + (_SectionFloorCost -Entries $escalatedList -Indent '  ')
    }

    # 駐機中 repo (T-clone-guard-pin-ignored-only-in-mindwire D-3d). The first section, so its
    # reserve is the floor-inclusive cost of EVERYTHING after it: its own trailing blank, the 隔離中
    # count line, the 隔離中 body at its floor, and $reserveAfterStale. PR #435 gate round 3: the rows
    # were previously spliced in before the ladder with no bound on their number, so 10+ parked
    # repos could alone push the digest past $Budget — and no later truncation can undo that.
    $quarCountLine = "隔離中: $totalQ 件"
    $reserveAfterCloneParked = (_LinesCost @($quarCountLine))
    if ($totalQ -eq 0) { $reserveAfterCloneParked += (_LinesCost @("  (該当なし)")) + $reserveAfterQuar }
    else {
        # $reserveAfterStale already carries the escalated AND quarantined tiers at their floors
        # (via $reserveAfterEsc above) plus everything below 隔離中; only the stale tier — the
        # first one rendered — is added here. PR #435 gate round 4 read this as missing the
        # quarantine floor; Test-DirtyClone.ps1 "many parked + quarantine" pins all three tiers.
        $reserveAfterCloneParked += $reserveAfterStale
        if ($staleList.Count -gt 0) {
            $reserveAfterCloneParked += (_LinesCost @($staleHeadLine)) + (_SectionFloorCost -Entries $staleList -Indent '  ')
        }
    }
    # 材料未送信 (D-3). Placed before 駐機中, so its reserve is everything after it: the 駐機中
    # section at its floor, the stop-reason lines, and $reserveAfterCloneParked.
    if ($MaterialMissingLines.Count -gt 0) {
        $reserveAfterMaterialMissing = $reserveAfterCloneParked + (_LinesCost $StopClassLines)
        if ($ParkedCloneLines.Count -gt 0) {
            $cloneFloorRows = @()
            if ($ParkedCloneLines.Count -gt 2) { $cloneFloorRows = @($ParkedCloneLines[1..($ParkedCloneLines.Count - 2)]) }
            $reserveAfterMaterialMissing += (_LinesCost @($ParkedCloneLines[0], "")) +
                (_SectionFloorCost -Entries $cloneFloorRows -Indent '  ')
        }
        $mmHead = $MaterialMissingLines[0]
        $mmRows = @()
        if ($MaterialMissingLines.Count -gt 2) { $mmRows = @($MaterialMissingLines[1..($MaterialMissingLines.Count - 2)]) }
        $mmTail = @("")
        $lines += $mmHead
        $runLen = [ref]($lines -join "`n").Length
        $result = _AddSectionEntries -Entries $mmRows -MaxLen $Budget `
            -Reserve ($reserveAfterMaterialMissing + (_LinesCost $mmTail)) -RunningLen $runLen
        $lines += $result.Emitted
        $lines += _SectionOverflowLines -Result $result -Indent '  '
        $lines += $mmTail
    }
    if ($ParkedCloneLines.Count -gt 0) {
        $cloneHead = $ParkedCloneLines[0]
        $cloneRows = @()
        if ($ParkedCloneLines.Count -gt 2) { $cloneRows = @($ParkedCloneLines[1..($ParkedCloneLines.Count - 2)]) }
        $cloneTail = @("")
        $lines += $cloneHead
        $runLen = [ref]($lines -join "`n").Length
        $result = _AddSectionEntries -Entries $cloneRows -MaxLen $Budget `
            -Reserve ($reserveAfterCloneParked + (_LinesCost $cloneTail)) -RunningLen $runLen
        $lines += $result.Emitted
        $lines += _SectionOverflowLines -Result $result -Indent '  '
        $lines += $cloneTail
    }
    if ($StopClassLines.Count -gt 0) { $lines += $StopClassLines }
    if ($N3UnresolvedLines.Count -gt 0) { $lines += $N3UnresolvedLines }
    if ($LedgerDriftLines.Count -gt 0) { $lines += $LedgerDriftLines }

    $lines += $quarCountLine
    if ($totalQ -eq 0) {
        $lines += "  (該当なし)"
    }
    else {
        # Sections in order of urgency: stale (7d+) → escalated (24h+) → quarantined (fresh). The
        # order was already this in the legacy renderer; the change is only that within each
        # section, entries are oldest-first (see the sort step above). msg-2436 §4 item 3: the
        # floor changes who is guaranteed a row, NOT who gets the surplus — the surplus is still
        # handed out greedily in this same urgency order.
        if ($staleList.Count -gt 0) {
            $lines += $staleHeadLine
            $runLen = [ref]($lines -join "`n").Length
            $result = _AddSectionEntries -Entries $staleList -MaxLen $Budget -Reserve $reserveAfterStale -RunningLen $runLen
            $lines += $result.Emitted
            $lines += _SectionOverflowLines -Result $result -Indent '  '
        }
        if ($escalatedList.Count -gt 0) {
            $lines += $escHeadLine
            $runLen = [ref]($lines -join "`n").Length
            $result = _AddSectionEntries -Entries $escalatedList -MaxLen $Budget -Reserve $reserveAfterEsc -RunningLen $runLen
            $lines += $result.Emitted
            $lines += _SectionOverflowLines -Result $result -Indent '  '
        }
        if ($quarantinedList.Count -gt 0) {
            $lines += $quarHeadLine
            $runLen = [ref]($lines -join "`n").Length
            $result = _AddSectionEntries -Entries $quarantinedList -MaxLen $Budget -Reserve $reserveAfterQuar -RunningLen $runLen
            $lines += $result.Emitted
            $lines += _SectionOverflowLines -Result $result -Indent '  '
        }
    }

    # 再試行待ち (T-retry-once-before-quarantine D-6). Between 隔離 and 判断待ち: it is the tier
    # just below quarantine, and it gets the same floor discipline as every other section.
    if ($retryList.Count -gt 0) {
        $lines += $retryHeadLines
        $runLen = [ref]($lines -join "`n").Length
        $result = _AddSectionEntries -Entries $retryList -MaxLen $Budget -Reserve $reserveAfterRetry -RunningLen $runLen
        $lines += $result.Emitted
        $lines += _SectionOverflowLines -Result $result -Indent '  '
    }

    # 判断待ち — emitted even at 0 件, mirroring the "silent day is the point" contract of 飢餓
    # (msg-814 §5). Rows were built above; only the emission happens here.
    $lines += $parkedHeadLines
    if ($parkedEntries.Count -gt 0) {
        $runLen = [ref]($lines -join "`n").Length
        $result = _AddSectionEntries -Entries $parkedEntries -MaxLen $Budget -Reserve $reserveAfterParked -RunningLen $runLen
        $lines += $result.Emitted
        $lines += _SectionOverflowLines -Result $result -Indent '  '
    }
    # Fetch-error surface (I-2 "黙って劣化しない"). When scripts/parked_humans.py could not read
    # some threads' bodies, the section stays but the count above under-reports. Say so out loud.
    #
    # PR-gate review round 2 (2026-08-30): the per-row loop was unconditional, so a spike of ~20+
    # fetch errors could push the total past $Budget and trigger the exact Discord 400 the D-1
    # work exists to prevent. Route the row list through _AddSectionEntries so the same budget
    # discipline that governs every other row-emitting section governs this one too.
    if ($ParkedPollErrors.Count -gt 0) {
        $lines += $fetchErrHeadLines
        $runLen = [ref]($lines -join "`n").Length
        $result = _AddSectionEntries -Entries $errorEntries -MaxLen $Budget -Reserve $reserveAfterFetchErr -RunningLen $runLen -Indent '    '
        $lines += $result.Emitted
        $lines += _SectionOverflowLines -Result $result -Indent '    '
    }

    # merge 待ち (DECIDED 2e-1c). Rows were built above; same floor discipline as every other section.
    if ($mergeWaitEntries.Count -gt 0) {
        $lines += $mergeWaitHeadLines
        $runLen = [ref]($lines -join "`n").Length
        $result = _AddSectionEntries -Entries $mergeWaitEntries -MaxLen $Budget -Reserve $reserveAfterMergeWait -RunningLen $runLen
        $lines += $result.Emitted
        $lines += _SectionOverflowLines -Result $result -Indent '  '
    }

    # 停止中 (msg-5889 D-1). Rows were built above; same floor discipline as every other section.
    $lines += $staleHumanHeadLines
    if ($staleHumanList.Count -gt 0) {
        $runLen = [ref]($lines -join "`n").Length
        $result = _AddSectionEntries -Entries $staleHumanList -MaxLen $Budget -Reserve $reserveAfterStaleHuman -RunningLen $runLen
        $lines += $result.Emitted
        $lines += _SectionOverflowLines -Result $result -Indent '  '
    }

    # 未登録（登録不可）(msg-5889 D-2). Same floor discipline as every other section.
    if ($unregHeadLines.Count -gt 0) {
        $lines += $unregHeadLines
        if ($unregEntries.Count -gt 0) {
            $runLen = [ref]($lines -join "`n").Length
            $result = _AddSectionEntries -Entries $unregEntries -MaxLen $Budget -Reserve $reserveAfterUnreg -RunningLen $runLen
            $lines += $result.Emitted
            $lines += _SectionOverflowLines -Result $result -Indent '  '
        }
    }

    $lines += $starvedHeadLines
    if ($starvedList.Count -gt 0) {
        # 飢餓 is the LAST list-emitting section, so only the footer is still to come — but it gets
        # a floor like everyone else. Before F-1 this section was the second victim of the same
        # defect: on 2026-09-03 it rendered 1 of 3 rows because 隔離 and 判断待ち had already run.
        $runLen = [ref]($lines -join "`n").Length
        $result = _AddSectionEntries -Entries $starvedList -MaxLen $Budget -Reserve $reserveAfterStarved -RunningLen $runLen
        $lines += $result.Emitted
        $lines += _SectionOverflowLines -Result $result -Indent '  '
    }

    # 起動待ち飢餓 is now the last row-emitting section; only the footer follows it.
    $lines += $launchWaitHeadLines
    if ($launchWaitList.Count -gt 0) {
        $runLen = [ref]($lines -join "`n").Length
        $result = _AddSectionEntries -Entries $launchWaitList -MaxLen $Budget -Reserve $reserveAfterLaunchWait -RunningLen $runLen
        $lines += $result.Emitted
        $lines += _SectionOverflowLines -Result $result -Indent '  '
    }

    $lines += $footerLines
    return ($lines -join "`n")
}

# The starvation view. Pivoted on the LIVE sweep candidates ($LiveKeys), not on the keys that
# happen to have accumulated in $EvaluatedState. See the header of New-DailyDigest for why: pivoting
# on the state file opens exactly the two failure modes this whole design refuses (silently dropping
# never-launched candidates, and permanently spamming for folded ones).
#
# A live key IS starved when its effective evaluation age (last_evaluated_at, or first_seen_at when
# never launched) is at least $Threshold. Quarantined threads are INCLUDED — their timestamps are
# never refreshed while quarantined, so they age past the threshold on their own; the spec is
# explicit that this metric's honesty depends on the quarantine-induced dark area being visible
# (msg-814 Q4).
function Get-StarvedKeys {
    param(
        [hashtable]$EvaluatedState,
        [datetime]$Now,
        [TimeSpan]$Threshold = $script:StarvedThreshold,
        [string[]]$LiveKeys = @()
    )
    $out = @()
    foreach ($key in $LiveKeys) {
        $entry = if ($EvaluatedState.ContainsKey($key)) { $EvaluatedState[$key] } else { $null }
        $lastAtRaw = if ($entry) { $entry.last_evaluated_at } else { $null }
        $firstSeenRaw = if ($entry) { $entry.first_seen_at } else { $null }
        # ConvertTo-UtcInstant handles both string (freshly written) and [DateTime] (JSON round-
        # tripped) shapes. See its header for why raw [datetime]::Parse on a DateTime is brittle.
        $lastAt = ConvertTo-UtcInstant $lastAtRaw
        $firstSeen = ConvertTo-UtcInstant $firstSeenRaw
        $ageBase = if ($lastAt) { $lastAt } elseif ($firstSeen) { $firstSeen } else { $Now }
        if (($Now - $ageBase) -ge $Threshold) { $out += $key }
    }
    return $out
}

# --- parse the conductor's own verdict ----------------------------------------------------------
# The daemon's last word on stdout looks like:
#   conductor stopped: reason=none rounds=0 forced_naysayer=0 ... last_msg=msg-1919
# Returns @{ reason; rounds; last_msg; error_code; blocked_target }; nulls mean "could not tell".
# `blocked_target=` is only on `reason=unspawnable_target_to_human` (T-next-names-unspawnable-identity
# msg-8709 D2): the ADR-11 key of the identity the run could not spawn, after `last_msg=`.
# `error_code=` is only on the adapter-error line loop_runner.main prints when an adapter's
# deliver_event raised (`reason=adapter_error`, T-successful-turn-quarantined-on-sdk-lifecycle-
# failure Bohr msg-4440 D-2'); every other stop line has none and leaves it $null.
function Get-ConductorVerdict {
    param([string[]]$Output)

    $line = $Output | Where-Object { $_ -match 'conductor stopped:' } | Select-Object -Last 1
    $verdict = @{ reason = $null; rounds = $null; last_msg = $null; error_code = $null; blocked_target = $null
                  claim_verdict = $null; claim_holder = $null; claim_holders = $null; detail = $null }
    if (-not $line) { return $verdict }
    if ($line -match 'reason=(\S+)') { $verdict.reason = $Matches[1] }
    if ($line -match 'error_code=(\S+)') { $verdict.error_code = $Matches[1] }
    if ($line -match 'rounds=(\d+)') { $verdict.rounds = [int]$Matches[1] }
    # `last_msg=None` is Python's None reaching stdout, i.e. the conductor had no message to report.
    # Matched by \S+ like any id, so without this it was stored as the literal head "None" — never
    # equal to a real id (so it failed open, harmlessly) but it made "no head recorded yet"
    # indistinguishable from a real head in both the state file and the log.
    if ($line -match 'last_msg=(\S+)' -and $Matches[1] -ne 'None') { $verdict.last_msg = $Matches[1] }
    if ($line -match '(^|\s)blocked_target=(\S+)') { $verdict.blocked_target = $Matches[2] }
    if ($line -match '(^|\s)claim_verdict=(\S+)') { $verdict.claim_verdict = $Matches[2] }
    if ($line -match '(^|\s)claim_holder=(\S+)') { $verdict.claim_holder = $Matches[2] }
    # T-stall-ledger-shows-symptoms-not-roots (Bohr msg-12955 item 3): every holder of a refused
    # duplicate claim with its class, `<uuid>:<class>,...`, handed to commit-terminal as is.
    if ($line -match '(^|\s)claim_holders=(\S+)') { $verdict.claim_holders = $Matches[2] }
    # `detail=` (msg-11624 D1, PR-A receiving side): copied only when the token matches the same
    # rule as stop_detail.DETAIL_TOKEN_RE (`^[a-z_]{1,40}$`); anything else leaves it $null, so a
    # malformed value never reaches a card or a log key. Pinned by tests/Test-SweepHeadCache.ps1.
    if ($line -match '(^|\s)detail=(\S+)') { $d = $Matches[2]; if ($d -cmatch '^[a-z_]{1,40}$') { $verdict.detail = $d } }
    return $verdict
}

# T-session-board-recover-without-claim-store (Bohr msg-11737 D-1 / msg-11739 Obj-1-6): the claim
# detail a `reason=claim_refused` notice shows, from the stop line's `claim_verdict=` (always on that
# line: duplicate / stale_read / undeclared / unreadable) and `claim_holder=` (the first other open
# row's uuid, on a duplicate). It fills the `{0}` of the 'claim_refused' phrase (deploy/lib/
# StopReason.ps1) through the -BlockedTarget slot; an empty result reads as 不明 there. Every other
# reason gets its own `blocked_target=` back unchanged.
function Get-StopPhraseDetail {
    param([hashtable]$Verdict)
    if ("$($Verdict.reason)" -ne 'claim_refused') { return "$($Verdict.blocked_target)" }
    if (-not $Verdict.claim_verdict) { return '' }
    $detail = "verdict: $($Verdict.claim_verdict)"
    if ($Verdict.claim_holder) { $detail += ", holder: $($Verdict.claim_holder)" }
    return $detail
}

# The notification signature of one stopped run: `<reason>:<last_msg>`, so a thread that changes
# *how* it is stuck re-alerts even when last_msg has not moved. A `claim_refused` stop also keys on
# its claim verdict (`claim_refused:<verdict>:<last_msg>`, msg-11739 Obj-1-6): a duplicate that
# turns into a board fault on the same head is a different cause and is heard again.
function Get-StopNotificationSignature {
    param([hashtable]$Verdict)
    if ("$($Verdict.reason)" -eq 'claim_refused') {
        return "claim_refused:$($Verdict.claim_verdict):$($Verdict.last_msg)"
    }
    return "$($Verdict.reason):$($Verdict.last_msg)"
}

# --- adapter-error quarantine wording (T-successful-turn-quarantined-on-sdk-lifecycle-failure) ---
# Bohr msg-4436 D-3 (carried by msg-4438 / msg-4440): a quarantine caused by an adapter's
# deliver_event raising names the adapter's error code in its stop reason, so the notification and
# the record say WHAT failed instead of `reason=` (empty). Any other verdict passes its reason
# through unchanged — including $null, which is what a run that died before printing any stop line
# still produces.
function Get-QuarantineStopReason {
    param($Verdict)
    if ($Verdict.reason -eq 'adapter_error' -and $Verdict.error_code) {
        return "adapter_error:$($Verdict.error_code)"
    }
    return $Verdict.reason
}

# The K-budget systemic alert's cause line. $Codes holds one entry per quarantine of this sweep:
# the adapter error code, or '' for a quarantine that carried none. When every entry is an
# `adapter.*` code the alert says the adapter lifecycle is the suspect, not the threads — the
# 2026-09-30 wave (msg-4420) sent the reader looking at the threads first. The K count is unchanged.
function Get-SystemicCauseHint {
    param([string[]]$Codes)
    $all = @($Codes)
    if ($all.Count -eq 0) { return '' }
    $shown = ($all | ForEach-Object { if ($_) { $_ } else { '(no error_code)' } }) -join ', '
    $hint = " error_code: $shown。"
    $adapterOnly = @($all | Where-Object { $_ -like 'adapter.*' }).Count -eq $all.Count
    if ($adapterOnly) { $hint += "スレッドではなく adapter のライフサイクルが疑わしい。" }
    return $hint
}

# --- push notification (C-2) --------------------------------------------------------------------
# Delivers "the loop is waiting on Takahito" to his phone via a Discord webhook. Chosen over the
# Claude Code PushNotification tool because that one only exists inside a live Claude Code session
# with Remote Control; this conductor is an unattended Windows scheduled task driving headless SDK
# roles, so it has no such session to notify from.
#
# The webhook URL is a bearer secret (anyone holding it can post to the channel), so it is read from
# the environment, never committed, and never written to the log — including on failure, where the
# URL is scrubbed out of the exception text before logging.
#
# Delivery goes through the local squid proxy on purpose: pwsh.exe has no outbound firewall
# permission of its own, so a request that skipped the proxy would be blocked rather than silently
# escaping the egress chokepoint.
#
# Read via `$env:` (process environment block) rather than
# `[Environment]::GetEnvironmentVariable(..., 'User')`, so the webhook is picked up whether it is
# configured in User or Machine scope — Windows merges both into the process env at task start.
# The prior `'User'` explicit read silently skipped Discord on hosts placing the webhook in
# Machine scope (T-deploy-required-env-outage-is-silent human msg-3588, aligning this line with
# the same access pattern the fatal init trap above already uses).
$notifyWebhook = $env:MINDWIRE_NOTIFY_DISCORD_WEBHOOK
$notifyProxy = if ($env:MINDWIRE_NOTIFY_PROXY) { $env:MINDWIRE_NOTIFY_PROXY } else { "http://127.0.0.1:3128" }

# T-digest-exceeds-discord-limit-and-is-dropped D-5 (msg-2099): the CONSUMPTION contract for a
# failure class is defined by this thread — the STATUS→CLASS mapping is not. That mapping's proper
# home is T-gate-review-submit-failure-handling; while it lands, the inline switch below is the
# provisional table with the caveat spelled out here so a reader knows to check the other thread
# once it merges (and to update `provisional=$true` → `$false` in one place).
#
# Three classes are meaningful to the caller:
#   - deterministic-payload: the request itself was rejected by the peer. Retrying with the SAME
#     payload will fail the SAME way. Only path that can succeed is a SMALLER payload → degraded
#     fallback (D-2). Digest cadence: mark last_sent_period so we do not spam, do NOT mark
#     last_full_success_period so ⚠ stays lit.
#   - deterministic-permanent: the webhook itself is gone (401/403/404). Retrying anything to this
#     URL will fail the same way. Do NOT send a second POST (that is the whole point of "permanent").
#     Digest cadence: mark last_sent_period (webhook-less days should not spam either).
#   - transient: network flake, proxy hiccup, Discord outage, or a rate-limit. Retryable on the
#     next tick. This is the ONLY class where digest cadence should hold its clock.
#   - unknown: fail-safe = transient (D-5). If we cannot tell, assume it might resolve on retry.
function Get-NotificationFailureClass {
    param([int]$HttpStatus, [string]$ExceptionMessage)
    # Payload-derived rejections. 400 is the exact failure msg-2013 measured 63 times in 3 days.
    # 413 (Payload Too Large) is included even though Discord returns 400 for oversize `content` —
    # some intermediaries (proxies, WAFs) translate one into the other, and both mean the same thing
    # to the caller: sending SMALLER is the only way through.
    if ($HttpStatus -eq 400 -or $HttpStatus -eq 413) { return 'deterministic-payload' }
    # Webhook itself is gone. 401 (bad token) / 403 (forbidden) / 404 (webhook deleted from the
    # Discord side) all mean "this URL will never accept your POST"; retrying with a smaller
    # payload will not help, so degraded fallback is skipped.
    if ($HttpStatus -eq 401 -or $HttpStatus -eq 403 -or $HttpStatus -eq 404) { return 'deterministic-permanent' }
    # 429 is 4xx but transient — the whole point of the class is that its taxonomy is not "status
    # code >= 400" but "same POST retries succeed". This is exactly why D-5 refuses to define the
    # taxonomy inline: too many rules and only one place they can drift out of sync.
    if ($HttpStatus -eq 429) { return 'transient' }
    # 5xx: server-side, retryable.
    if ($HttpStatus -ge 500 -and $HttpStatus -lt 600) { return 'transient' }
    # No status code at all: network / DNS / proxy. Retryable.
    if ($HttpStatus -eq 0) { return 'transient' }
    # Unknown 4xx that wasn't caught above — safest default is transient (D-5, fail-safe = do the
    # thing that already worked, per #138 round 2's rationale for the outage case).
    return 'transient'
}

function Send-Notification {
    param([string]$Message)

    Confirm-LogWorthKeeping
    if (-not $notifyWebhook) {
        # 'skipped' — no webhook configured. Distinct from 'failed' because the operator has
        # deliberately chosen not to run with Discord alerts, and a retry loop makes no sense: the
        # webhook will not appear on its own. The digest gate advances its clock on 'skipped' so
        # a webhook-less run does not permanently flood the log with "sending daily digest" and
        # "notification skipped" on every tick forever. (Tier B naysayer, PR #138 round 5.)
        Write-Log "notification skipped (MINDWIRE_NOTIFY_DISCORD_WEBHOOK not set)"
        return @{ status = 'skipped'; class = 'no-webhook'; http_status = 0; error = $null }
    }
    try {
        $payload = @{ content = $Message } | ConvertTo-Json -Compress
        $null = Invoke-WebRequest -Uri $notifyWebhook -Method Post `
            -ContentType 'application/json; charset=utf-8' `
            -Body ([System.Text.Encoding]::UTF8.GetBytes($payload)) `
            -Proxy $notifyProxy -TimeoutSec 30 -ErrorAction Stop
        # First line only, so a multi-line digest does not spam the log with its own body.
        $firstLine = ($Message -split "`n", 2)[0]
        Write-Log "notification sent: $firstLine"
        return @{ status = 'sent'; class = 'ok'; http_status = 200; error = $null }
    }
    catch {
        # 'failed' — webhook configured but the send failed. NEVER fail the sweep because the
        # notifier failed — the conductor's work already happened. Redaction: scrub the webhook
        # out of any exception text before it touches the log or a record. Quarantine records /
        # digest lines / this log line all go through this branch, so no path that touches user
        # data can leak the bearer secret.
        $reason = "$($_.Exception.Message)".Replace($notifyWebhook, '<webhook-redacted>')
        # Extract the HTTP status from the exception if the response object survived. 0 = no status
        # (network / DNS / proxy failure). See Get-NotificationFailureClass for the taxonomy.
        $httpStatus = 0
        $resp = $_.Exception.Response
        if ($null -ne $resp) {
            try { $httpStatus = [int]$resp.StatusCode } catch { $httpStatus = 0 }
        }
        $class = Get-NotificationFailureClass -HttpStatus $httpStatus -ExceptionMessage $reason
        Write-Log "notification FAILED (non-fatal, class=$class, http=$httpStatus): $reason"
        return @{ status = 'failed'; class = $class; http_status = $httpStatus; error = $reason }
    }
}

# The dedup predicate the notification path consults. Extracted from Send-NotificationIfChanged so
# the material-push path (T-decision-material-push §DM-3, msg-1445) can consult the SAME predicate
# — a same-signature repeat tick must not fire the PUT any more than it fires the notification. Two
# independent predicates would drift; there is only one truth about "have we already alerted on this
# signature", so there is only one function that answers it.
function Test-NotificationSuppressed {
    param([hashtable]$State, [string]$Key, [string]$Signature)
    return ($State.ContainsKey($Key) -and $State[$Key] -eq $Signature)
}

# A thread parked on `NEXT: human` stays parked until Takahito acts, and the sweep re-reads it on
# every tick. Without this, one unattended weekend would fire the same alert repeatedly and the
# channel would be trained into noise. Fires only when $Signature differs from the last alert.
function Send-NotificationIfChanged {
    param([hashtable]$State, [string]$Key, [string]$Signature, [string]$Message)

    if (Test-NotificationSuppressed -State $State -Key $Key -Signature $Signature) {
        Write-Log "notification suppressed (unchanged since last alert: $Key = $Signature)"
        return
    }
    # The dedup record is intentional on every outcome (sent / skipped / any failure class). A
    # failed send does NOT undo the dedup, or a webhook outage would repeat on every tick forever,
    # retraining the channel into noise. A 'skipped' status (no webhook) is treated the same: mark
    # the signature so we do not spam the log with skip messages on every re-attempt.
    # (Endorsed by Tier B naysayer on round 2 of #138.)
    #
    # T-digest-exceeds-discord-limit-and-is-dropped: an earlier revision of this PR skipped
    # recording on `deterministic-payload` (400/413) failures, chasing the letter of msg-2099 D-3.
    # That was wrong and the PR-gate naysayer caught it (2026-08-30): the dedup MAP IS KEYED BY
    # $Key (the thread id), not by $Signature. A DIFFERENT signature for the SAME key already
    # bypasses the check naturally — `Test-NotificationSuppressed` returns false when the recorded
    # $State[$Key] does not equal the new $Signature — so recording the failed signature never
    # blocks a new-signature alert from firing. Skipping the record produced the exact spam loop
    # this path exists to prevent: same alert, same signature, 400 on every tick, forever.
    #
    # The msg-2013 §3(b) concern ("永久に失われる") that D-3 was addressing is already covered by
    # msg-2099 D-4: the digest is a state sync and re-lists every currently-waiting thread daily,
    # so a "lost" delta alert re-surfaces in the digest regardless of what notified.json records.
    # ∴ ALWAYS record. D-3 is superseded on this specific point; the letter of D-3 predicted an
    # asymmetry that the map-shape does not actually create. (msg-2013 → msg-2099 → PR-gate review.)
    $null = Send-Notification -Message $Message
    $State[$Key] = $Signature
}

# --- stops the stall-ledger notifies (T-unified-stop-watchdog PR-2) ---
# The stall-ledger tick (deploy/run-stall-ledger-tick.ps1) is the one watch over every stop, and
# sends its own notices when MINDWIRE_STALL_NOTIFY is `on`. A stop it was shown to catch -- in the
# parallel run of 2026-11-30..12-02 (both channels caught it), or by a reproduction test in
# tests/test_unified_stop_watchdog_pr2.py -- is then not notified here as well: the call goes
# through Send-StopNotificationIfChanged instead of Send-NotificationIfChanged. Any other value
# (unset / shadow / off) leaves this wrapper's notice in place, so the switch and the merge of this
# change are independent and no stop is ever notified by neither.
# The value is read the way spirrow_mindwire.stall_ledger.notify.mode_from_env reads it.
function Test-StallLedgerNotifies {
    return ("$env:MINDWIRE_STALL_NOTIFY".Trim().ToLowerInvariant() -eq 'on')
}

# Send-NotificationIfChanged for a stop the stall-ledger also notifies. While the stall-ledger
# notifies, the signature is still recorded (so turning it back off does not resend every open
# stop at once) and the log says where the notice went.
function Send-StopNotificationIfChanged {
    param([hashtable]$State, [string]$Key, [string]$Signature, [string]$Message)
    if (Test-StallLedgerNotifies) {
        if (-not (Test-NotificationSuppressed -State $State -Key $Key -Signature $Signature)) {
            Write-Log "notification left to the stall-ledger (MINDWIRE_STALL_NOTIFY=on): $Key = $Signature"
        }
        $State[$Key] = $Signature
        return
    }
    Send-NotificationIfChanged -State $State -Key $Key -Signature $Signature -Message $Message
}

# --- launches this sweep held back, for the stall-ledger (T-unified-stop-watchdog PR-2b) ---
# A thread this sweep keeps not launching for a machine cause is stopped, but the stall-ledger's
# per-thread threshold sees that only after 6h, and as 理由不明. So the sweep writes each such cause
# to $launchDeferredStatePath and the ledger reports it from its next tick (stall_ledger/standing.py,
# Takahito 2026-12-04). One flat map:
#   "thread:<project>/<thread>" -> { cause, since, last_at, detail, head }  a candidate held back
#   "host:<cause>"              -> { cause, since, last_at, detail }        the whole sweep held back
# The thread part is the candidate key (Read-SweepConfig: "<project>/<thread_id>"), which is the
# stall-ledger's own thread key. `head` is the thread's head msg id when it was held back. `since`
# is when the cause began and is kept while the cause and the head hold; a thread row goes when the
# thread gets any other outcome, when its head moves, or when it leaves the candidate list; a host
# row goes when its cause clears.
# Candidate disposition -> the cause the stall-ledger names (stall_ledger/playbook.py `deferred_*`),
# '' for an outcome that clears the row, $null for one that says nothing new (the row stays).
# Functions, not script variables, so the AST-lift tests see the same table.
function Get-LaunchDeferredCause {
    param([string]$Disposition)
    switch ($Disposition) {
        'git-sync-deferred'          { return 'git_sync' }
        'ref-snapshot-unrecorded'    { return 'ref_snapshot' }
        'preflight-deferred'         { return 'preflight_deferred' }
        'preflight-deferred-skipped' { return 'preflight_deferred' }
        'preflight-refused'          { return 'preflight_refused' }
        'env-terminal'               { return 'credential' }
        'slot-waiting'               { return 'slot_wait' }
    }
    $keep = @('not-reached', 'held', 'head-deferred', 'quarantined-skipped', 'dirty-clone-skip',
              'dirty-clone-parked', 'spawn-refused', 'spawn-refused-wait', 'naysayer-held',
              'naysayer-hold-wait')
    if ($keep -contains $Disposition) { return $null }
    return ''
}

# Read the state file back into plain rows. Get-JsonState turns ISO strings into [datetime], so
# every value is written back as ISO here (the dirty-clone `since` bug, PR-2).
function ConvertTo-LaunchDeferred {
    param([hashtable]$State)
    $out = @{}
    if ($null -eq $State) { return $out }
    foreach ($k in @($State.Keys)) {
        $v = $State[$k]
        if ($null -eq $v -or -not ("$k".StartsWith('thread:') -or "$k".StartsWith('host:'))) { continue }
        $row = @{}
        foreach ($f in 'cause', 'since', 'last_at', 'detail', 'head') {
            $val = if ($v -is [hashtable]) { $v[$f] } elseif ($v.PSObject.Properties.Name -contains $f) { $v.$f } else { $null }
            $row[$f] = if ($val -is [datetime]) { $val.ToUniversalTime().ToString('o') }
                       elseif ($null -ne $val) { "$val" } else { $null }
        }
        if (-not $row.cause) { continue }
        $out["$k"] = $row
    }
    return $out
}

# Set (or keep) one row. `since` stays while the cause is the same; -Since overrides it when the
# cause carries its own start (a slot wait's waiting_since).
# A start the sweep read from JSON arrives as a [datetime] (ConvertFrom-Json); "$value" would be
# the culture's short form, which the stall-ledger cannot read. ISO either way.
function ConvertTo-LaunchDeferredIso {
    param($Value)
    if ($Value -is [datetime]) { return $Value.ToUniversalTime().ToString('o') }
    if ($Value -is [DateTimeOffset]) { return $Value.UtcDateTime.ToString('o') }
    if ($null -eq $Value) { return '' }
    return "$Value"
}

function Set-LaunchDeferredRow {
    param([hashtable]$State, [string]$Unit, [string]$Cause, [string]$Detail = '', [string]$NowIso,
          $Since = '', [string]$Head = '')
    $Since = ConvertTo-LaunchDeferredIso $Since
    $prev = $State[$Unit]
    $same = $null -ne $prev -and $prev.cause -eq $Cause -and "$($prev.head)" -eq $Head
    $start = if ($Since) { $Since }
             elseif ($same -and $prev.since) { $prev.since }
             else { $NowIso }
    $row = @{ cause = $Cause; since = $start; last_at = $NowIso; detail = $Detail }
    if ($Head) { $row.head = $Head }
    $State[$Unit] = $row
}

# Fold one sweep's candidate outcomes into the thread rows.
#   $Details / $Since : candidate key -> the cause's detail / start, where the sweep had one
#   $Heads            : candidate key -> the head msg id this sweep read ('' / absent = not read)
function Update-LaunchDeferredThreads {
    param([hashtable]$State, [hashtable]$Dispositions, [string[]]$CandidateKeys, [string]$NowIso,
          [hashtable]$Details = @{}, [hashtable]$Since = @{}, [hashtable]$Heads = @{})
    $live = @{}
    foreach ($k in @($CandidateKeys)) { if ($k) { $live["thread:$k"] = $true } }
    foreach ($unit in @($State.Keys)) {
        if ("$unit".StartsWith('thread:') -and -not $live.ContainsKey("$unit")) { $State.Remove($unit) }
    }
    foreach ($key in @($Dispositions.Keys)) {
        $unit = "thread:$key"
        $disposition = "$($Dispositions[$key])"
        $cause = Get-LaunchDeferredCause -Disposition $disposition
        $head = "$($Heads[$key])"
        if ($cause) {
            Set-LaunchDeferredRow -State $State -Unit $unit -Cause $cause -Detail "$($Details[$key])" `
                -NowIso $NowIso -Since $Since[$key] -Head $head
        }
        elseif ($null -ne $cause) { $State.Remove($unit) }
        elseif ($head -and $State.ContainsKey($unit) -and $State[$unit].head -and "$($State[$unit].head)" -ne $head) {
            # Not launched this tick, but the thread moved on: the reason it was held back is old.
            $State.Remove($unit)
        }
    }
}

# Set or clear one whole-sweep cause.
function Update-LaunchDeferredHost {
    param([hashtable]$State, [string]$Cause, [bool]$Active, [string]$NowIso, [string]$Detail = '',
          $Since = '')
    $unit = "host:$Cause"
    if ($Active) { Set-LaunchDeferredRow -State $State -Unit $unit -Cause $Cause -Detail $Detail -NowIso $NowIso -Since $Since }
    elseif ($State.ContainsKey($unit)) { $State.Remove($unit) }
}

# The end-of-sweep write: the whole-sweep causes, then the thread rows, then the file.
#   $Starved     : Get-LaunchWaitStarved's rows ({ key; age })
#   $SystemicHit : the K-budget hit of this sweep in words, '' when it was not hit. A wave stays
#                  open until a sweep runs a role to the end without hitting K again.
function Save-LaunchDeferred {
    param([hashtable]$State, [string]$Path, [datetime]$NowUtc, [hashtable]$Dispositions, $Candidates,
          [hashtable]$Details = @{}, [hashtable]$Since = @{}, $Starved = @(), [string]$SystemicHit = '',
          [hashtable]$Heads = @{})
    $nowIso = $NowUtc.ToString('o')
    $rows = @($Starved | Where-Object { $null -ne $_ })
    $starvedSince = ''
    if ($rows.Count -gt 0) {
        $oldest = ($rows | ForEach-Object { ([timespan]$_.age).TotalSeconds } | Measure-Object -Maximum).Maximum
        $starvedSince = $NowUtc.AddSeconds(-[double]$oldest).ToString('o')
    }
    Update-LaunchDeferredHost -State $State -Cause 'launch_wait_starved' -Active ($rows.Count -gt 0) `
        -NowIso $nowIso -Since $starvedSince -Detail (($rows | ForEach-Object { "$($_.key)" }) -join ', ')
    if ($SystemicHit) {
        Update-LaunchDeferredHost -State $State -Cause 'systemic' -Active $true -NowIso $nowIso -Detail $SystemicHit
    }
    elseif (@($Dispositions.Values | Where-Object { $_ -in @('worked', 'no-work') }).Count -gt 0) {
        Update-LaunchDeferredHost -State $State -Cause 'systemic' -Active $false -NowIso $nowIso
    }
    Update-LaunchDeferredThreads -State $State -Dispositions $Dispositions `
        -CandidateKeys @($Candidates | Where-Object { $null -ne $_ } | ForEach-Object { "$($_.key)" }) `
        -NowIso $nowIso -Details $Details -Since $Since -Heads $Heads
    Save-JsonState -Path $Path -State $State
}

# A machine-caused park (head_skip's terminal stop reasons): the stall-ledger reads it from
# head_skip.json itself, so its notice is the ledger's while the ledger notifies. A park a human
# asked for is not a stop, and stays here.
function Test-MachineParkReason {
    param([string]$StopReason)
    return $StopReason -in @('malformed_handoff', 'no_handoff_to_human', 'no_progress_to_human',
                             'self_handoff_to_human', 'stalled_to_human')
}

# --- dirty shared clone (T-timed-out-implementer-turn-leaves-dirty-shared-clone, design v4 D-2) ---
# The daemon exits $DirtyCloneExitCode when its pre-dispatch guard refused to run any role on the
# candidate's repo_dir. The clone is shared by every candidate with that repo_dir, so the rest of
# them would be refused the same way this tick; candidates on OTHER repos are unaffected and keep
# going (Einstein msg-5778 #1). Nobody is quarantined or put on retry-pending: the fault is the
# clone's, not a thread's, and the next tick's guard re-judges it. Only a human cleans the clone.

# Case-insensitive, separator-normalised identity for a repo_dir (Windows paths).
function ConvertTo-DirtyCloneRepoKey {
    param([string]$RepoDir)
    $full = [System.IO.Path]::GetFullPath($RepoDir)
    return $full.TrimEnd([char[]]@([char]'\', [char]'/')).ToLowerInvariant()
}

function Test-DirtyCloneSkip {
    param([string]$RepoDir, [hashtable]$DirtyRepoDirs)
    if ($null -eq $DirtyRepoDirs -or $DirtyRepoDirs.Count -eq 0) { return $false }
    return $DirtyRepoDirs.ContainsKey((ConvertTo-DirtyCloneRepoKey -RepoDir $RepoDir))
}

# Build the notification for one exit-$DirtyCloneExitCode run. The KEY is per repo and derived from
# the wrapper's own $cand.repo_dir, so it never depends on the payload; the payload only shapes the
# signature and the body. An unreadable payload still notifies (signature 'dirty-clone:parse-failed')
# and never borrows a GitHub key (Einstein msg-5776 #2).
function Get-DirtyCloneNotice {
    param([string]$RepoDir, [string]$CandidateKey, $Output, [int]$ExitCode)
    $repoKey = ConvertTo-DirtyCloneRepoKey -RepoDir $RepoDir
    $payload = $null
    foreach ($line in @($Output)) {
        if ("$line" -match '^MINDWIRE_DIRTY_CLONE_PAYLOAD\s+(.*)$') {
            try { $payload = $Matches[1] | ConvertFrom-Json -ErrorAction Stop } catch { $payload = $null }
            break
        }
    }
    $sig = 'dirty-clone:parse-failed'
    $detailLine = '(payload parse failed)'
    $reason = 'parse-failed'
    $head = $null
    $detail = ''
    if ($null -ne $payload -and $payload.PSObject.Properties.Name -contains 'reason') {
        $head = if ($payload.head) { "$($payload.head)" } else { '-' }
        $reason = "$($payload.reason)"
        $detail = if ($payload.detail) { "$($payload.detail)" } else { '' }
        $sig = "dirty-clone:$($payload.reason):$head"
        $detailLine = "reason=$($payload.reason) head=$head"
        if ($payload.detail) { $detailLine += " ($($payload.detail))" }
        $porcelain = @($payload.porcelain | Where-Object { $_ })
        if ($porcelain.Count -gt 0) {
            $detailLine += "`n" + (($porcelain | Select-Object -First 10 | ForEach-Object { "  $_" }) -join "`n")
        }
    }
    $body = ("MindWire: 共有 clone が汚れているため起動を拒否しました — **$CandidateKey** exit=$ExitCode。" +
             "スレッドは無傷（quarantine も STALLED のカウントもしない）。この clone は駐機し、clean に戻るまで同じ clone の候補は起動しません（毎 tick ``mindwire clone-check`` で再判定し、戻れば自動で再開）。`n" +
             "clone: $RepoDir`n$detailLine`n" +
             "clone を確認し、要る WIP は退避してからデフォルトブランチの clean な状態に戻してください（WIP は自動では片付けません。tree が clean で branch の commit が全部 remote にある wrong_head だけは、次の tick に clone-recover がデフォルトブランチへ自動で戻します）。")
    return @{ key = "__dirty_clone__/$repoKey"; signature = $sig; message = $body; repo_key = $repoKey
              reason = $reason; head = $head; detail = $detail }
}

# --- git-sync deferral (ADR-2026-10-09-23 unit 1, design v1.2 B-2) ---
# The daemon exits $GitSyncDeferredExitCode when the git-sync hook could not name the thread's
# branch because the GitHub API stayed transiently unavailable (5xx / timeout / rate limit) through
# its retries. Not the thread's fault and not the clone's: nobody is quarantined, put on
# retry-pending or parked, and other candidates keep going. The notification rides the same
# Send-NotificationIfChanged channel as the dirty clone, but on a per-CANDIDATE key (repo + thread):
# unlike a dirty clone, a deferral parks nothing, so several threads on one repo can defer in the
# same sweep, and on a shared per-repo key their differing signatures would overwrite each other
# and re-alert on every launch (PR #473 review, 3f026f8). Each candidate's key is dropped again as
# soon as that candidate gets past git-sync (Clear-GitSyncDeferredNotice), so the debounce means
# "once per outage episode per thread", not "once ever". An unreadable payload still notifies
# (signature 'git-sync-deferred:parse-failed') and never borrows a GitHub key.
function Get-GitSyncDeferredNoticeKey {
    param([string]$RepoDir, [string]$CandidateKey)
    $repoKey = ConvertTo-DirtyCloneRepoKey -RepoDir $RepoDir
    return "__git_sync_deferred__/$repoKey/$CandidateKey"
}

# Drops a candidate's deferral notice key once its launch ended any way other than a deferral.
# Returns $true when a key was removed (the caller persists the state).
function Clear-GitSyncDeferredNotice {
    param([hashtable]$State, [string]$RepoDir, [string]$CandidateKey)
    $key = Get-GitSyncDeferredNoticeKey -RepoDir $RepoDir -CandidateKey $CandidateKey
    if ($State.ContainsKey($key)) { $State.Remove($key); return $true }
    return $false
}

function Get-GitSyncDeferredNotice {
    param([string]$RepoDir, [string]$CandidateKey, $Output, [int]$ExitCode)
    $repoKey = ConvertTo-DirtyCloneRepoKey -RepoDir $RepoDir
    $payload = $null
    foreach ($line in @($Output)) {
        if ("$line" -match '^MINDWIRE_GIT_SYNC_DEFERRED_PAYLOAD\s+(.*)$') {
            try { $payload = $Matches[1] | ConvertFrom-Json -ErrorAction Stop } catch { $payload = $null }
            break
        }
    }
    $sig = 'git-sync-deferred:parse-failed'
    $detailLine = '(payload parse failed)'
    if ($null -ne $payload -and $payload.PSObject.Properties.Name -contains 'candidate') {
        $sig = "git-sync-deferred:$($payload.candidate)"
        $detailLine = "thread=$($payload.thread_id) branch=$($payload.candidate)"
        if ($payload.detail) { $detailLine += "`n$($payload.detail)" }
    }
    $body = ("MindWire: git 同期のブランチ名解決で GitHub API が一時的に使えず、ターンを見送りました — **$CandidateKey** exit=$ExitCode。" +
             "スレッドは無傷（park も quarantine もしない）。次の tick で最初から判定し直します。`n" +
             "clone: $RepoDir`n$detailLine")
    return @{ key = (Get-GitSyncDeferredNoticeKey -RepoDir $RepoDir -CandidateKey $CandidateKey)
              signature = $sig; message = $body; repo_key = $repoKey }
}

# --- ref snapshot unrecorded (T-ref-snapshot-unreadable-file-blocks-thread-forever, design v2 D-2) ---
# The daemon exits $RefSnapshotUnrecordedExitCode when the implementer launch's ref snapshot file
# under <state>/turn_ref_snapshots could not be read (OSError), recovered (the exclusive copy of an
# unreadable file, or the replace by the degraded file, failed) or written. The implementer was
# never started. It is one thread's state file, not the clone: unlike exit $DirtyCloneExitCode the
# repo is NOT parked, so the other candidates on the same repo_dir keep launching in this sweep
# (Fermi msg-9398 #3 / Bohr msg-9431: exit 8 here used to park the whole repo every tick). Same
# shape as the git-sync deferral: per-CANDIDATE notice key, launch reverted, no quarantine, no
# STALLED count, retried next tick; the key is dropped once that candidate gets past the snapshot.
function Get-RefSnapshotNoticeKey {
    param([string]$RepoDir, [string]$CandidateKey)
    $repoKey = ConvertTo-DirtyCloneRepoKey -RepoDir $RepoDir
    return "__ref_snapshot__/$repoKey/$CandidateKey"
}

# Drops a candidate's ref-snapshot notice key once its launch got past the snapshot. Returns $true
# when a key was removed (the caller persists the state).
function Clear-RefSnapshotNotice {
    param([hashtable]$State, [string]$RepoDir, [string]$CandidateKey)
    $key = Get-RefSnapshotNoticeKey -RepoDir $RepoDir -CandidateKey $CandidateKey
    if ($State.ContainsKey($key)) { $State.Remove($key); return $true }
    return $false
}

# Whether a launch that ended with $ExitCode proves the candidate got past the ref snapshot. Exit
# $DirtyCloneExitCode, $PreflightDeferredExitCode and $PreflightRefusedExitCode can stop before the
# snapshot is taken (clone guard, preflight), and $RefSnapshotUnrecordedExitCode is the snapshot
# failing itself: none of them ends the episode. Every other code means the snapshot step was passed
# (or not needed).
function Test-RefSnapshotEpisodeOver {
    param([int]$ExitCode)
    return ($ExitCode -ne $RefSnapshotUnrecordedExitCode -and $ExitCode -ne $DirtyCloneExitCode -and
            $ExitCode -ne $PreflightDeferredExitCode -and $ExitCode -ne $PreflightRefusedExitCode)
}

function Get-RefSnapshotNotice {
    param([string]$RepoDir, [string]$CandidateKey, $Output, [int]$ExitCode)
    $repoKey = ConvertTo-DirtyCloneRepoKey -RepoDir $RepoDir
    $payload = $null
    foreach ($line in @($Output)) {
        if ("$line" -match '^MINDWIRE_REF_SNAPSHOT_UNRECORDED_PAYLOAD\s+(.*)$') {
            try { $payload = $Matches[1] | ConvertFrom-Json -ErrorAction Stop } catch { $payload = $null }
            break
        }
    }
    $sig = 'ref-snapshot-unrecorded:parse-failed'
    $detailLine = '(payload parse failed)'
    $remedy = 'state ディレクトリの空き容量と権限を確認してください。ファイルを手で直す必要はありません。読めないファイルは自動で退避されます。'
    if ($null -ne $payload -and $payload.PSObject.Properties.Name -contains 'kind') {
        $sig = "ref-snapshot-unrecorded:$($payload.kind)"
        $detailLine = "reason=$($payload.reason) kind=$($payload.kind)`nfile: $($payload.path)"
        if ($payload.error) { $detailLine += "`nerror: $($payload.error)" }
        if ($payload.remedy) { $remedy = "$($payload.remedy)" }
    }
    $body = ("MindWire: ref snapshot を保存できなかったため implementer を起動しませんでした — **$CandidateKey** exit=$ExitCode。" +
             "clone ではなく state ファイルの問題です。スレッドは無傷（quarantine も STALLED のカウントもしない）、repo は駐機せず、同じ clone の他の候補は起動を続けます。次の tick で再試行します。`n" +
             "clone: $RepoDir`n$detailLine`n$remedy")
    return @{ key = (Get-RefSnapshotNoticeKey -RepoDir $RepoDir -CandidateKey $CandidateKey)
              signature = $sig; message = $body; repo_key = $repoKey }
}

# --- turn-isolation stop (ADR-2026-10-09-23 unit 2a wiring, Bohr msg-9439 / msg-9441) ---
# Reader of the notification: the operator of this host. The daemon printed exactly one
# "turn-isolation: STOP <reason>" line; the reason names a step and an object, never a value. The
# key is host-wide (one per sweep host) and the signature is the reason, so a persisting stop
# notifies once and a different reason notifies again.
function Get-TurnIsolationStopNotice {
    param([string]$CandidateKey, $Output, [int]$ExitCode)
    $reason = $null
    foreach ($line in @($Output)) {
        if ("$line" -match '^turn-isolation: STOP (.+)$') { $reason = $Matches[1].Trim(); break }
    }
    $sig = if ($reason) { "turn-isolation:$reason" } else { 'turn-isolation:stop-line-missing' }
    $shown = if ($reason) { $reason } else { '(停止行が見つからない)' }
    $body = ("MindWire: turn isolation の確認が通らなかったため、この tick の起動をすべて止めました — **$CandidateKey** exit=$ExitCode。" +
             "スレッドの不具合ではないので quarantine しません。`n" +
             "理由: $shown")
    return @{ key = '__turn_isolation__'; signature = $sig; message = $body; reason = $reason }
}

# --- preflight deferral (T-preflight-transient-gh-failure-quarantines-threads, design v3.2) ---
# The daemon exits $PreflightDeferredExitCode when preflight P1 could not confirm the target
# repo's server-side protection because GitHub stayed transiently unreachable (TLS / EOF / 5xx /
# 429 / timeout) or P1's shared deadline ran out, with no terminal problem established. The role
# never started (fail-closed is unchanged). Not the thread's fault: nobody is quarantined, any
# EXISTING retry-pending record is left exactly as it is (D-5a: the retry is not consumed), the
# LAUNCH commit is reverted, and the rest of this tick's candidates on the same repo_dir are
# skipped as 'preflight-deferred-skipped' (per tick only) so an outage is not hammered.
#
# Reader of the notification: the operator. One deferral EPISODE per GitHub repo
# ("<owner>/<repo>" from the payload; "dir:<repo key>" when the payload is unreadable) is kept in
# $preflightDeferredStatePath (D-5b): opened with one alert, escalated with exactly one more
# alert once it has lasted $PreflightDeferredEscalateAfter (a misclassified permanent failure
# must not stay silent forever), silent otherwise. It ends — record and notification key both
# dropped — when any later run of that repo prints MINDWIRE_PREFLIGHT_OK, whatever its exit
# code, so the next outage alerts again from 'open'.

function Get-PreflightDeferredPayload {
    param($Output)
    foreach ($line in @($Output)) {
        if ("$line" -match '^MINDWIRE_PREFLIGHT_DEFERRED_PAYLOAD\s+(.*)$') {
            try { return ($Matches[1] | ConvertFrom-Json -ErrorAction Stop) } catch { return $null }
        }
    }
    return $null
}

# @{ seen = [bool]; repos = [string[]] } — seen is true only when the daemon printed the row
# (the preflight passed in that run).
function Get-PreflightOkRepos {
    param($Output)
    foreach ($line in @($Output)) {
        if ("$line" -match '^MINDWIRE_PREFLIGHT_OK\s+(.*)$') {
            $repos = @()
            try {
                $p = $Matches[1] | ConvertFrom-Json -ErrorAction Stop
                if ($null -ne $p -and $p.PSObject.Properties.Name -contains 'repos') { $repos = @($p.repos | ForEach-Object { "$_" }) }
            } catch { $repos = @() }
            return @{ seen = $true; repos = $repos }
        }
    }
    return @{ seen = $false; repos = @() }
}

function Get-PreflightDeferredRepoKey {
    param($Payload, [string]$RepoDir)
    if ($null -ne $Payload -and $Payload.PSObject.Properties.Name -contains 'owner' -and
        $Payload.PSObject.Properties.Name -contains 'repo' -and $Payload.owner -and $Payload.repo) {
        return "$($Payload.owner)/$($Payload.repo)"
    }
    return "dir:$(ConvertTo-DirtyCloneRepoKey -RepoDir $RepoDir)"
}

function Get-PreflightDeferredNoticeKey {
    param([string]$RepoKey)
    return "__preflight_deferred__/$RepoKey"
}

# Normalise the state file's rows into hashtables (Get-JsonState returns PSCustomObjects inside).
function ConvertTo-PreflightDeferredEpisodes {
    param($State)
    $out = @{}
    if ($null -eq $State) { return $out }
    $pairs = if ($State -is [hashtable]) { $State.GetEnumerator() | ForEach-Object { @{ k = $_.Key; v = $_.Value } } }
             else { $State.PSObject.Properties | ForEach-Object { @{ k = $_.Name; v = $_.Value } } }
    foreach ($pair in $pairs) {
        $v = $pair.v
        if ($null -eq $v) { continue }
        $get = { param($n) if ($v -is [hashtable]) { $v[$n] } else { $v.$n } }
        $out[$pair.k] = @{
            first_at  = ConvertTo-RetryIso (& $get 'first_at')
            last_at   = ConvertTo-RetryIso (& $get 'last_at')
            count     = [int](& $get 'count')
            escalated = [bool](& $get 'escalated')
            repo_dir  = "$(& $get 'repo_dir')"
        }
    }
    return $out
}

# The episode transition for one exit-$PreflightDeferredExitCode run (D-5b). Pure apart from
# mutating $Episodes; the clock is a parameter. Returns @{ action; signature; record } where
# action is 'open' (alert), 'escalate' (alert once more) or 'quiet' (no alert).
function Update-PreflightDeferredEpisode {
    param([hashtable]$Episodes, [string]$RepoKey, [string]$RepoDir, [datetime]$NowUtc,
          [TimeSpan]$EscalateAfter = $PreflightDeferredEscalateAfter)
    $nowIso = $NowUtc.ToUniversalTime().ToString('o')
    if (-not $Episodes.ContainsKey($RepoKey)) {
        $rec = @{ first_at = $nowIso; last_at = $nowIso; count = 1; escalated = $false; repo_dir = $RepoDir }
        $Episodes[$RepoKey] = $rec
        return @{ action = 'open'; signature = "preflight-deferred:${RepoKey}:open"; record = $rec }
    }
    $rec = $Episodes[$RepoKey]
    $rec.last_at = $nowIso
    $rec.count = [int]$rec.count + 1
    if ($RepoDir) { $rec.repo_dir = $RepoDir }
    $first = $null
    try { $first = ConvertTo-UtcInstant $rec.first_at } catch { $first = $null }
    if ($null -eq $first) { $first = $NowUtc.ToUniversalTime(); $rec.first_at = $nowIso }
    if (-not $rec.escalated -and ($NowUtc.ToUniversalTime() - $first) -ge $EscalateAfter) {
        $rec.escalated = $true
        return @{ action = 'escalate'; signature = "preflight-deferred:${RepoKey}:escalated"; record = $rec }
    }
    return @{ action = 'quiet'; signature = $null; record = $rec }
}

# End every episode a passing preflight proves over: the repos the OK row names, and the fallback
# 'dir:…' episode of this same repo_dir (opened after an unreadable payload). A named
# '<owner>/<repo>' episode ends ONLY when the OK row names that repo: a clone whose remotes moved
# from A to B proves nothing about A, so the same repo_dir alone never clears it (PR #573 gate).
# Drops the notification key with the record, so the next outage alerts from 'open' again.
# Returns the repo keys removed.
function Clear-PreflightDeferredEpisodes {
    param([hashtable]$Episodes, [hashtable]$NotifyState, [string[]]$Repos, [string]$RepoDir)
    $dirKey = if ($RepoDir) { ConvertTo-DirtyCloneRepoKey -RepoDir $RepoDir } else { $null }
    $removed = @()
    foreach ($k in @($Episodes.Keys)) {
        $rec = $Episodes[$k]
        $isDirEpisode = "$k".StartsWith('dir:')
        $sameDir = $isDirEpisode -and $dirKey -and $rec.repo_dir -and
            ((ConvertTo-DirtyCloneRepoKey -RepoDir "$($rec.repo_dir)") -eq $dirKey)
        $namedOk = (-not $isDirEpisode) -and (@($Repos) -contains $k)
        if ($namedOk -or $sameDir -or ($dirKey -and $k -eq "dir:$dirKey")) {
            [void]$Episodes.Remove($k)
            $nk = Get-PreflightDeferredNoticeKey -RepoKey $k
            if ($null -ne $NotifyState -and $NotifyState.ContainsKey($nk)) { [void]$NotifyState.Remove($nk) }
            $removed += $k
        }
    }
    return ,$removed
}

function Get-PreflightDeferredNotice {
    param([string]$RepoKey, [hashtable]$Transition, [string]$CandidateKey, [string]$RepoDir, $Payload, [int]$ExitCode)
    $detail = '(payload parse failed)'
    if ($null -ne $Payload) {
        $detail = "endpoint=$($Payload.endpoint) attempts=$($Payload.attempts) reason=$($Payload.reason)"
        if ($Payload.last_stderr) { $detail += "`n$($Payload.last_stderr)" }
    }
    $rec = $Transition.record
    if ($Transition.action -eq 'escalate') {
        $body = ("MindWire: preflight の GitHub API 確認が一時的な失敗と判定され続けています — **$RepoKey**（first_at=$($rec.first_at)、$($rec.count) 回）。" +
                 "分類の誤り（恒常的な失敗を一時的と判定している）を疑ってください。role は起動していません（fail-closed）。スレッドは quarantine していません。`n" +
                 "直近: $CandidateKey exit=$ExitCode clone: $RepoDir`n$detail")
    }
    else {
        $body = ("MindWire: preflight で GitHub API が一時的に使えず、起動を見送りました — **$RepoKey**（$CandidateKey exit=$ExitCode）。" +
                 "role は起動していません（fail-closed）。quarantine せず、retry-pending もそのまま。同じ repo の候補はこの tick では起動せず、次の tick で再確認します。`n" +
                 "clone: $RepoDir`n$detail")
    }
    return @{ key = (Get-PreflightDeferredNoticeKey -RepoKey $RepoKey); signature = $Transition.signature; message = $body }
}

# --- preflight refusal (T-preflight-failure-counts-toward-stall, design v3: Bohr msg-9812) ---
# The daemon exits $PreflightRefusedExitCode when the preflight refused the run (a terminal
# P0/P1/P2/P3 failure, or an unexpected exception it wrapped). The role was never spawned.
#
# Reader of the notification: the operator. The key is PER CANDIDATE
# ('preflight-refused:<candidate key>', Obj-2-1): a refusal shared by every candidate of a repo
# notifies once per candidate, and only that candidate's own MINDWIRE_PREFLIGHT_OK clears it, so a
# passing run in another clone of the same repo never hides a refusal that still stands. The
# signature is the check plus the normalised detail: one alert per distinct refusal, a changed
# refusal alerts again, and after the candidate's OK the same refusal alerts again from scratch.
# The body names the stop reason 'preflight_refused' through the shared phrase map
# (StopReason.ps1), so it never reads as "the role posted nothing".
function Get-PreflightRefusedPayload {
    param($Output)
    foreach ($line in @($Output)) {
        if ("$line" -match '^MINDWIRE_PREFLIGHT_REFUSED_PAYLOAD\s+(.*)$') {
            try { return ($Matches[1] | ConvertFrom-Json -ErrorAction Stop) } catch { return $null }
        }
    }
    return $null
}

# The MINDWIRE_SPAWN_REFUSED_PAYLOAD row of an exit-$SpawnRefusedBeforeStartExitCode run, as
# @{ role; exc_type; detail }. An unreadable or missing row yields 'unknown' fields — the exit code
# alone already says nothing was started.
function Get-SpawnRefusedPayload {
    param($Output)
    $out = @{ role = ''; exc_type = 'unknown'; detail = '' }
    foreach ($line in @($Output)) {
        if ("$line" -match '^MINDWIRE_SPAWN_REFUSED_PAYLOAD\s+(.*)$') {
            try {
                $p = $Matches[1] | ConvertFrom-Json -ErrorAction Stop
                if ($p.role) { $out.role = "$($p.role)" }
                if ($p.exc_type) { $out.exc_type = "$($p.exc_type)" }
                if ($p.detail) { $out.detail = "$($p.detail)" }
            } catch { }
            break
        }
    }
    return $out
}

# The one line the quarantine notice gains when an exit-$SpawnRefusedBeforeStartExitCode run falls
# back to the generic path — which happens only when its LAUNCH could not be reverted. The line says
# no role was started, and (PR #626 gate round 1, objection 2) never claims the run was left out of
# launches_same_head: the failed revert means it was counted.
function Get-SpawnRefusedBeforeStartNote {
    param($Output, [string]$RevertError)
    $p = Get-SpawnRefusedPayload -Output $Output
    $roleText = if ($p.role) { " role=$($p.role)" } else { '' }
    $line = "どの role も起動していません（spawn 前に拒否: $($p.exc_type)$roleText）。"
    $why = if ($RevertError) { "（$RevertError）" } else { '' }
    return $line + "LAUNCH の取り消しに失敗したため、この run は launches_same_head に数えられています$why。"
}

# The deferral state (state\spawn-refused.json), one entry per candidate key:
# @{ first_at; last_at; attempts; next_at; role; exc_type; detail; project; thread_id }.
function ConvertTo-SpawnRefusedState {
    param($State)
    $out = @{}
    if ($null -eq $State) { return $out }
    $pairs = if ($State -is [hashtable]) { $State.GetEnumerator() | ForEach-Object { @{ k = $_.Key; v = $_.Value } } }
             else { $State.PSObject.Properties | ForEach-Object { @{ k = $_.Name; v = $_.Value } } }
    foreach ($pair in $pairs) {
        $v = $pair.v
        if ($null -eq $v) { continue }
        $get = { param($n) if ($v -is [hashtable]) { $v[$n] } else { $v.$n } }
        $out[$pair.k] = @{
            first_at  = ConvertTo-RetryIso (& $get 'first_at')
            last_at   = ConvertTo-RetryIso (& $get 'last_at')
            next_at   = ConvertTo-RetryIso (& $get 'next_at')
            attempts  = [int](& $get 'attempts')
            role      = "$(& $get 'role')"
            exc_type  = "$(& $get 'exc_type')"
            detail    = "$(& $get 'detail')"
            project   = "$(& $get 'project')"
            thread_id = "$(& $get 'thread_id')"
        }
    }
    return $out
}

# Record one more refusal of $Key and schedule its next attempt: $Base after the first refusal,
# doubling, never more than $Cap. Pure apart from mutating $State; the clock is a parameter.
function Update-SpawnRefusedDeferral {
    param([hashtable]$State, [string]$Key, [string]$Project, [string]$ThreadId, [hashtable]$Payload,
          [datetime]$NowUtc, [TimeSpan]$Base = $SpawnRefusedRetryBase, [TimeSpan]$Cap = $SpawnRefusedRetryCap)
    $now = $NowUtc.ToUniversalTime()
    $prev = $State[$Key]
    $attempts = if ($null -ne $prev) { [int]$prev.attempts + 1 } else { 1 }
    $minutes = [Math]::Min($Cap.TotalMinutes, $Base.TotalMinutes * [Math]::Pow(2, [Math]::Min($attempts - 1, 10)))
    $first = if ($null -ne $prev -and $prev.first_at) { "$($prev.first_at)" } else { $now.ToString('o') }
    $rec = @{
        first_at  = $first
        last_at   = $now.ToString('o')
        next_at   = $now.AddMinutes($minutes).ToString('o')
        attempts  = $attempts
        role      = "$($Payload.role)"
        exc_type  = "$($Payload.exc_type)"
        detail    = "$($Payload.detail)"
        project   = $Project
        thread_id = $ThreadId
    }
    $State[$Key] = $rec
    return $rec
}

# Whether $Key is still inside its backoff (its next attempt is later than $NowUtc).
function Test-SpawnRefusedWaiting {
    param([hashtable]$State, [string]$Key, [datetime]$NowUtc)
    if ($null -eq $State -or -not $State.ContainsKey($Key)) { return $false }
    $next = $null
    try { $next = ConvertTo-UtcInstant $State[$Key].next_at } catch { $next = $null }
    if ($null -eq $next) { return $false }
    return $NowUtc.ToUniversalTime() -lt $next
}

# Whether a run ends a refusal episode: only proof that a role was spawned does (PR #626 gate round
# 2, objection 2). That proof is the conductor's own stop line reporting at least one dispatched
# round (`rounds=N`, N > 0, from Get-ConductorVerdict). An exit code alone proves nothing: exit 1
# also covers spawn failures whose start state is unknown, and exit 0 also covers a stand-down that
# spawned nothing (12-01: STALLED, rounds=0). Exits that stop before the spawn (clone guard,
# git-sync, ref snapshot, preflight) and exit $SpawnRefusedBeforeStartExitCode never end it. An
# episode that is not ended stays until a run proves a spawn or the thread leaves the sweep.
function Test-SpawnRefusedEpisodeOver {
    param([int]$ExitCode, $Rounds)
    if ($ExitCode -eq $SpawnRefusedBeforeStartExitCode -or $ExitCode -eq $GitSyncDeferredExitCode -or
        -not (Test-RefSnapshotEpisodeOver -ExitCode $ExitCode)) { return $false }
    return ($null -ne $Rounds -and "$Rounds" -match '^\d+$' -and [int]$Rounds -gt 0)
}

# Drop entries whose thread left the sweep (closed, unregistered): nothing will retry them, and the
# watchdog would keep listing them. Returns the removed keys.
function Remove-SpawnRefusedNotCandidates {
    param([hashtable]$State, [string[]]$CandidateKeys)
    $removed = @()
    foreach ($k in @($State.Keys)) {
        if (@($CandidateKeys) -notcontains $k) { [void]$State.Remove($k); $removed += $k }
    }
    return ,$removed
}

function Get-PreflightRefusedNoticeKey {
    param([string]$CandidateKey)
    return "preflight-refused:$CandidateKey"
}

# Whitespace runs collapse to one space, so the same refusal printed with a different line layout
# keeps one signature. The signature is the SHA-256 of the COMPLETE normalised detail (PR #596 gate
# round 1, objection 2): a truncated prefix would give two refusals that differ only after it one
# signature and swallow the "changed refusal alerts again" notice. The payload detail is already
# bounded by the daemon; the body shows it in full and no display cap feeds the signature.
function ConvertTo-PreflightRefusedSignatureDetail {
    param([string]$Detail)
    $d = ("$Detail" -replace '\s+', ' ').Trim()
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try { $hash = $sha.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($d)) } finally { $sha.Dispose() }
    return (-join ($hash | ForEach-Object { $_.ToString('x2') }))
}

function Get-PreflightRefusedNotice {
    param([string]$CandidateKey, [string]$RepoDir, $Output, [int]$ExitCode)
    $payload = Get-PreflightRefusedPayload -Output $Output
    $check = 'unknown'
    $detail = '(payload parse failed)'
    if ($null -ne $payload -and $payload.PSObject.Properties.Name -contains 'check') {
        $check = "$($payload.check)"
        if ($payload.PSObject.Properties.Name -contains 'detail' -and "$($payload.detail)") { $detail = "$($payload.detail)" }
    }
    $sig = "preflight-refused:${check}:$(ConvertTo-PreflightRefusedSignatureDetail -Detail $detail)"
    $phrase = Get-StopReasonPhrase -StopReason 'preflight_refused'
    $body = ("MindWire: **$CandidateKey** — $phrase (reason=preflight_refused, exit=$ExitCode)`n" +
             "role は起動していません。preflight の $check が次の理由で拒否しました（clone: $RepoDir）。" +
             "スレッドの不具合ではないので quarantine せず、STALLED のカウントにも入れません。retry-pending もそのままです。" +
             "拒否の原因を解消すれば次の tick で起動します。`n$detail")
    return @{ key = (Get-PreflightRefusedNoticeKey -CandidateKey $CandidateKey); signature = $sig; message = $body; check = $check }
}

# End this candidate's refusal episode (its OK row was seen). Returns $true when a key was removed.
function Clear-PreflightRefusedNotice {
    param([hashtable]$State, [string]$CandidateKey)
    $key = Get-PreflightRefusedNoticeKey -CandidateKey $CandidateKey
    if ($null -ne $State -and $State.ContainsKey($key)) { [void]$State.Remove($key); return $true }
    return $false
}

# --- repo-level parking of a dirty clone (T-clone-guard-pin-ignored-only-in-mindwire, v2.1 D-3) ---
# An exit $DirtyCloneExitCode used to be counted like any launch: the LAUNCH commit stayed in
# head_skip.json, so three refused runs on one head reached T42's threshold and the conductor
# posted a generic STALLED `NEXT: human` into a thread that had done nothing wrong (msg-6109).
# Design v2.1 (Bohr msg-6162 / msg-6164, endorsed Einstein msg-6165):
#   a. the refused run's LAUNCH commit is reverted (Invoke-HeadSkipRevertLaunch) — no backoff,
#      no launches_same_head, no STALLED;
#   b. the REPO is parked in $dirtyClonesStatePath: { repo_key: { repo_dir, reason, head, detail,
#      since, signature } } (repo_dir is kept so the re-judge knows what to probe);
#   c. at the head of every tick each parked repo gets ONE `mindwire clone-check` (no session, no
#      MCP): exit 0 releases it, exit 8 re-reads the payload and keeps it parked (its candidates
#      are skipped as 'dirty-clone-parked', no LAUNCH commit, no daemon), anything else keeps it
#      parked as 'probe-failed' — an unjudgeable clone stays stopped;
#   d. the reader is the operator (cleaning a clone is operator work, not a decision): the
#      notification is the per-repo `__dirty_clone__/<repo>` key through Send-NotificationIfChanged
#      (re-fires only when reason / head changes), plus one 駐機中 row per repo in the daily digest.
#      Nothing is posted into any thread.

# Normalise the state file's rows into hashtables (Get-JsonState returns PSCustomObjects inside).
function ConvertTo-DirtyCloneParking {
    param([hashtable]$State)
    $out = @{}
    if ($null -eq $State) { return $out }
    foreach ($k in @($State.Keys)) {
        $v = $State[$k]
        if ($null -eq $v) { continue }
        $row = @{}
        foreach ($f in 'repo_dir', 'reason', 'head', 'detail', 'since', 'signature') {
            $val = if ($v -is [hashtable]) { $v[$f] } elseif ($v.PSObject.Properties.Name -contains $f) { $v.$f } else { $null }
            # Get-JsonState's ConvertFrom-Json turns an ISO `since` into a [datetime], and "$val"
            # would write it back in the culture's short form ("12/02/2026 03:00:00"): the
            # stall-ledger could no longer read it, and its notice id (which carries `since`)
            # changed on the first re-save, so one parked clone was notified as cleared and new.
            $row[$f] = if ($val -is [datetime]) { $val.ToUniversalTime().ToString('o') }
                       elseif ($null -ne $val) { "$val" } else { $null }
        }
        if (-not $row.repo_dir) { continue }  # unprobeable without it; a fresh exit 8 re-adds it
        $out["$k"] = $row
    }
    return $out
}

# Park (or re-park) one repo from a dirty-clone notice. `since` is the FIRST time it was parked and
# is never moved by a later refusal or re-judge.
function Set-DirtyCloneParked {
    param([hashtable]$Parked, [string]$RepoDir, [hashtable]$Notice, [string]$NowIso)
    # The notice is Get-DirtyCloneNotice's hashtable. Check its keys here, so a later rename or drop
    # there throws instead of writing empty fields into dirty-clones.json (PR #435 gate round 2).
    # `head` and `detail` must be present but may be empty: a parse-failed notice has no head.
    $missing = @('repo_key', 'reason', 'head', 'detail', 'signature' | Where-Object { -not $Notice.ContainsKey($_) })
    if ($missing.Count -gt 0) { throw "Set-DirtyCloneParked: notice is missing key(s): $($missing -join ', ')" }
    foreach ($f in 'repo_key', 'reason', 'signature') {
        if (-not "$($Notice[$f])") { throw "Set-DirtyCloneParked: notice key '$f' is empty" }
    }
    $key = $Notice.repo_key
    $since = $NowIso
    if ($Parked.ContainsKey($key) -and $Parked[$key].since) { $since = "$($Parked[$key].since)" }
    $Parked[$key] = @{
        repo_dir = $RepoDir; reason = "$($Notice.reason)"; head = $Notice.head
        detail = "$($Notice.detail)"; since = $since; signature = "$($Notice.signature)"
    }
}

# Run `python -m spirrow_mindwire.cli clone-check --repo-dir <dir>` once, bounded. Returns
# @{ code; output (stdout lines); stderr }. A probe that could not run or timed out reports code -1.
function Invoke-CloneCheck {
    param([string]$RepoDir)
    $r = Invoke-BoundedUvProbe -Label 'clone-check' -TimeoutSeconds $CloneCheckTimeoutSeconds `
        -Arguments @('-m', 'spirrow_mindwire.cli', 'clone-check', '--repo-dir', $RepoDir)
    if (-not $r.ok) { return @{ code = -1; output = @(); stderr = "$($r.error)" } }
    $out = @()
    if ($r.stdout) { $out = @($r.stdout -split "`r?`n" | Where-Object { $_ -ne '' }) }
    return @{ code = [int]$r.code; output = $out; stderr = "$($r.stderr)" }
}

# T-ephemeral-impl-clone-slot-per-thread A3 (Bohr msg-9386 D-1 改訂 2, msg-9754 §1): borrow a slot
# for one launch. Returns @{ code; stdout; stderr }; a probe that could not run or timed out reports
# code -1 (Get-SlotPrepDecision parks the thread with clone_slot_prep_crashed). --branch and --base
# are left to slot-prep: loop/<stem> (the git-sync name) and the mirror's default branch.
# A8 (Bohr msg-10088 fix 1): -HooksPath is the shared clone's core.hooksPath, which slot-prep copies
# into the slot. It goes as one '--hooks-path=<value>' token so an empty value still reaches
# slot-prep (which parks the turn with a reason) instead of being dropped from the argv.
function Invoke-SlotPrep {
    param([string]$SlotsRoot, [string]$Repo, [string]$OriginUrl, [string]$HooksPath, [string]$StateDir,
          [int]$SlotsPerRepo, [string]$ThreadId, [string]$TurnId)
    $perRepo = "$SlotsPerRepo"
    $wrapperPid = "$PID"
    $hooksArg = "--hooks-path=$HooksPath"
    $r = Invoke-BoundedUvProbe -Label 'slot-prep' -TimeoutSeconds $SlotPrepTimeoutSeconds `
        -Arguments @('-m', 'spirrow_mindwire.cli', 'slot-prep', '--slots-root', $SlotsRoot, '--repo', $Repo,
                     '--origin-url', $OriginUrl, $hooksArg, '--state-dir', $StateDir, '--slots-per-repo', $perRepo,
                     '--thread-id', $ThreadId, '--turn-id', $TurnId, '--wrapper-pid', $wrapperPid)
    if (-not $r.ok) { return @{ code = -1; stdout = ''; stderr = "$($r.error)" } }
    return @{ code = [int]$r.code; stdout = "$($r.stdout)"; stderr = "$($r.stderr)" }
}

# A3 (msg-9400 §1-§2, msg-9402 Obj-36-4): the turn-end step for a borrowed slot — save check against
# origin, the slot_turn_result row, then release / quarantine. Returns @{ code; stdout; stderr }.
function Invoke-SlotFinish {
    param([string]$SlotsRoot, [string]$Repo, [string]$Project, [string]$StateDir,
          [string]$SlotName, [string]$ThreadId, [string]$TurnId, [string]$GuardReason = '')
    # A5 D-5: on exit 8 the guard's reason rides along, and slot-finish quarantines the slot. Two
    # literal call sites, so tests/test_bounded_probe_cli_contract.py checks each argv.
    if ($GuardReason) {
        $r = Invoke-BoundedUvProbe -Label 'slot-finish-guard' -TimeoutSeconds $SlotFinishTimeoutSeconds `
            -Arguments @('-m', 'spirrow_mindwire.cli', 'slot-finish', '--slots-root', $SlotsRoot, '--repo', $Repo,
                         '--project', $Project, '--state-dir', $StateDir, '--slot', $SlotName,
                         '--thread-id', $ThreadId, '--turn-id', $TurnId, '--guard-reason', $GuardReason)
    } else {
        $r = Invoke-BoundedUvProbe -Label 'slot-finish' -TimeoutSeconds $SlotFinishTimeoutSeconds `
            -Arguments @('-m', 'spirrow_mindwire.cli', 'slot-finish', '--slots-root', $SlotsRoot, '--repo', $Repo,
                         '--project', $Project, '--state-dir', $StateDir, '--slot', $SlotName,
                         '--thread-id', $ThreadId, '--turn-id', $TurnId)
    }
    if (-not $r.ok) { return @{ code = -1; stdout = ''; stderr = "$($r.error)" } }
    return @{ code = [int]$r.code; stdout = "$($r.stdout)"; stderr = "$($r.stderr)" }
}

# A3: move one lease (spawning before the conductor starts; release when a borrowed slot is not
# launched after all). Returns the exit code, -1 when the probe could not run.
# A5 D-6 (Bohr msg-9901 / msg-9903 / msg-9905): one bounded quarantine GC pass per tick, slot mode
# only, before any candidate launches. It deletes only quarantines whose export it re-verified;
# everything it keeps comes back as notices, sent once each (key + signature dedup). A failure is
# logged and the sweep goes on: GC is housekeeping, it never stops a launch.
function Invoke-QuarantineGc {
    param([string]$SlotsRoot, [string]$StateDir)
    try {
        $r = Invoke-BoundedUvProbe -Label 'quarantine-gc' -TimeoutSeconds $QuarantineGcTimeoutSeconds `
            -Arguments @('-m', 'spirrow_mindwire.cli', 'quarantine-gc', '--slots-root', $SlotsRoot, '--state-dir', $StateDir)
        if (-not $r.ok) { Write-Log "WARN quarantine-gc: did not run ($($r.error)) — the sweep goes on"; return }
        $row = Get-SlotRow -Stdout "$($r.stdout)" -Prefix 'MINDWIRE_QUARANTINE_GC '
        if ($null -eq $row) { Write-Log "WARN quarantine-gc: exit=$($r.code), no row — $($r.stderr)"; return }
        Send-SlotNotices -NotifyState $notifyState -Notices (Get-QuarantineGcNotices -Row $row)
        Save-JsonState -Path $notifyStatePath -State $notifyState
        Write-Log ("quarantine-gc: deleted=$(@($row.deleted).Count) verified=$($row.verified) remaining_due=$($row.remaining_due) " +
                   "deleting_pending=$($row.deleting_pending) kept_noticed=$(@($row.notices).Count) seconds=$($row.seconds)")
    }
    catch { Write-Log "WARN quarantine-gc: $($_.Exception.Message) — the sweep goes on" }
}

# T-discretion-precedents-inject-into-role-turns (PR #679 ruling, condition 1): once per sweep tick,
# report a run of precedent snapshot failures (each such turn ran WITHOUT precedents) to the
# operator. The notice is sent once per run (key + signature dedup). A failure is logged and the
# sweep goes on: this is observation, it never stops a launch.
function Invoke-PrecedentsHealth {
    param([string]$StateDir)
    try {
        $r = Invoke-BoundedUvProbe -Label 'precedents-health' -TimeoutSeconds $PrecedentsHealthTimeoutSeconds `
            -Arguments @('-m', 'spirrow_mindwire.cli', 'precedents-health', '--state-dir', $StateDir)
        if (-not $r.ok) { Write-Log "WARN precedents-health: did not run ($($r.error)) — the sweep goes on"; return }
        $row = Get-SlotRow -Stdout "$($r.stdout)" -Prefix 'MINDWIRE_PRECEDENTS_HEALTH '
        if ($null -eq $row) { Write-Log "WARN precedents-health: exit=$($r.code), no row — $($r.stderr)"; return }
        foreach ($n in @($row.notices)) {
            if ($null -eq $n) { continue }
            Send-NotificationIfChanged -State $notifyState -Key $n.key -Signature $n.signature -Message $n.message
        }
        Save-JsonState -Path $notifyStatePath -State $notifyState
        if ([int]$row.snapshot_failed_streak -gt 0) {
            Write-Log "precedents-health: snapshot_failed_streak=$($row.snapshot_failed_streak) threshold=$($row.threshold)"
        }
    }
    catch { Write-Log "WARN precedents-health: $($_.Exception.Message) — the sweep goes on" }
}

function Invoke-SlotLease {
    param([string]$Action, [string]$StateDir, [string]$Repo, [string]$SlotName, [string]$TurnId)
    $r = Invoke-BoundedUvProbe -Label 'slot-lease' -TimeoutSeconds $SlotLeaseTimeoutSeconds `
        -Arguments @('-m', 'spirrow_mindwire.cli', 'slot-lease', $Action, '--state-dir', $StateDir,
                     '--repo', $Repo, '--slot', $SlotName, '--turn-id', $TurnId)
    if (-not $r.ok) { return -1 }
    return [int]$r.code
}

# The candidate's own clone's origin URL: what the slot pool's bare mirror follows. '' when unreadable
# (slot-prep then fails to clone the mirror and parks the thread with a reason).
function Get-SlotOriginUrl {
    param([string]$RepoDir)
    $url = git -C $RepoDir remote get-url origin 2>$null
    if ($LASTEXITCODE -ne 0) { return '' }
    return "$url".Trim()
}

# A8 (Bohr msg-10088 fix 1): the candidate's own clone's effective core.hooksPath, the secret guard
# the slot is armed with. Effective and with --path, as preflight P3 reads it. '' when unset or
# unreadable (slot-prep then parks the thread with provision_failed and a reason).
function Get-SlotHooksPath {
    param([string]$RepoDir)
    $value = git -C $RepoDir config --get --path core.hooksPath 2>$null
    if ($LASTEXITCODE -ne 0) { return '' }
    return "$value".Trim()
}

# A borrowed slot that is not launched after all goes back to the pool: it was checked and nothing
# has run in it since. Called on every not-launched path after the borrow. $null lease: no-op.
function Undo-SlotBorrow {
    param($Lease, [string]$StateDir, [string]$CandidateKey)
    if ($null -eq $Lease) { return }
    $rc = Invoke-SlotLease -Action 'release' -StateDir $StateDir -Repo $Lease.repo `
        -SlotName $Lease.slot_name -TurnId $Lease.turn_id
    Write-Log "slot-released ${CandidateKey}: $($Lease.slot) (not launched, exit=$rc)"
}

# A3: the turn-end step for a borrowed slot — slot-finish, its notices, its log line. Returns the
# Get-SlotFinishDecision result (park_code set when this thread must park).
function Complete-SlotTurn {
    param($Lease, [string]$SlotsRoot, [string]$Project, [string]$StateDir, [string]$ThreadId, [string]$CandidateKey,
          [string]$GuardReason = '')
    $finRun = Invoke-SlotFinish -SlotsRoot $SlotsRoot -Repo $Lease.repo -Project $Project -StateDir $StateDir `
        -SlotName $Lease.slot_name -ThreadId $ThreadId -TurnId $Lease.turn_id -GuardReason $GuardReason
    $finRow = Get-SlotRow -Stdout $finRun.stdout -Prefix 'MINDWIRE_SLOT_FINISH '
    $decision = Get-SlotFinishDecision -Code $finRun.code -Row $finRow -Repo $Lease.repo `
        -SlotName $Lease.slot_name -CandidateKey $CandidateKey -Stderr $finRun.stderr
    Send-SlotNotices -NotifyState $notifyState -Notices $decision.notices
    Write-Log "slot-finish ${CandidateKey}: $($Lease.slot) outcome=$($decision.outcome) exit=$($finRun.code)"
    return $decision
}

# A3/A4: what happens to a borrowed slot once the run returned. Exit 7 is a kill that could not be
# confirmed: a session may still be writing in the slot, so slot-finish does not run and the lease
# stays held (PR #594 gate Obj-1-1; the same rule as the inflight row), with one notice. Every other
# code, including the hard budget's confirmed kill (exit 6), runs slot-finish. Either way the
# lease is no longer open for the top-level finally. Returns @{ retained; park_code; unused }.
# Exit 14 (slot mode refused a CONTINUE, A4) is raised before any implementer turn ran in this
# borrow, so the borrow is UNUSED: it goes back to the pool by a plain release, with NO
# slot_turn_result row (PR #598 gate Obj-1-1). A slot-finish here would record this unused clean
# slot as `pushed`, and judge_slot_continuation, which reads the thread's LAST recorded turn,
# would then admit the refused CONTINUE on its next retry or unpark although the earlier turn's
# work is still unsaved (rescue_failed) or unrecorded (no_record). Releasing without a row keeps
# the earlier turn the last one, so the refusal stands until that turn's work is dealt with.
# Exit 8 (A5 D-5, Bohr msg-9899 §1): the clone guard refused the borrowed slot. slot-finish runs with
# -GuardReason (the reason in the run's MINDWIRE_DIRTY_CLONE_PAYLOAD row, Get-DirtyClonePayloadReason),
# so the slot is rescued, recorded and quarantined, never handed back as it is; a failed rename parks
# this thread only (park_code). The repo is not parked.
function Complete-SlotAfterRun {
    param($Lease, [int]$Code, [string]$SlotsRoot, [string]$Project, [string]$StateDir, [string]$ThreadId, [string]$CandidateKey,
          [string]$Output = '')
    $script:slotOpen = $null
    if ($Code -eq $SlotContinueRefusedExitCode) {
        Undo-SlotBorrow -Lease $Lease -StateDir $StateDir -CandidateKey $CandidateKey
        Write-Log "slot-returned-unused ${CandidateKey}: $($Lease.slot) turn=$($Lease.turn_id) — exit=$Code (CONTINUE refused before any turn ran); no slot_turn_result row"
        return @{ retained = $false; park_code = $null; unused = $true }
    }
    if ($Code -eq $ConductorKillUnconfirmedExitCode) {
        Send-SlotNotices -NotifyState $notifyState -Notices @(Get-SlotRetainedNotice -Repo $Lease.repo `
            -SlotName $Lease.slot_name -Slot $Lease.slot -TurnId $Lease.turn_id -ThreadId $ThreadId `
            -CandidateKey $CandidateKey -Cause "exit=$Code, kill not confirmed")
        Write-Log "slot-retained ${CandidateKey}: $($Lease.slot) turn=$($Lease.turn_id) — exit=$Code, end not confirmed; lease kept, no slot-finish"
        return @{ retained = $true; park_code = $null; unused = $false }
    }
    $guardReason = if ($Code -eq $DirtyCloneExitCode) { Get-DirtyClonePayloadReason -Output $Output } else { '' }
    $finish = Complete-SlotTurn -Lease $Lease -SlotsRoot $SlotsRoot -Project $Project `
        -StateDir $StateDir -ThreadId $ThreadId -CandidateKey $CandidateKey -GuardReason $guardReason
    return @{ retained = $false; park_code = $finish.park_code; unused = $false }
}

# A3: the top-level finally's backstop for a lease still open when the tick ends by a throw. A
# borrow that never spawned goes back to the pool: nothing has run in it. A spawned turn that threw
# out of the run has no confirmed end, so it is NOT finished (PR #594 gate Obj-1-1): a session may
# still be writing in the slot. The lease stays held and the operator is told
# (Get-SlotRetainedNotice). Never throws: it runs inside `finally`.
function Close-OpenSlot {
    param($Open)
    if ($null -eq $Open) { return }
    try {
        if ($Open.spawned) {
            $l = $Open.lease
            Send-SlotNotices -NotifyState $notifyState -Notices @(Get-SlotRetainedNotice -Repo $l.repo -SlotName $l.slot_name `
                -Slot $l.slot -TurnId $l.turn_id -ThreadId $Open.thread -CandidateKey $Open.key -Cause 'the run threw')
            Write-Log "slot-retained $($Open.key): $($l.slot) turn=$($l.turn_id) — the run threw, end not confirmed; lease kept, no slot-finish"
        }
        else { Undo-SlotBorrow -Lease $Open.lease -StateDir $Open.state_dir -CandidateKey $Open.key }
    }
    catch { Write-Log "WARN slot $($Open.key): closing the open lease failed: $($_.Exception.Message) — the lease stays held" }
}

# Send each notice of a slot decision through the sweep's dedup (key + signature).
# A slot wait is a held-back launch the stall-ledger reports (PR-2b, launch-deferred.json `slot_wait`);
# the slot pool's other notices (kept, retained, rescue failed, park) stay here.
function Send-SlotNotices {
    param([hashtable]$NotifyState, [object[]]$Notices)
    foreach ($n in @($Notices)) {
        if ($null -eq $n) { continue }
        if ("$($n.key)".StartsWith('__slot_wait__/')) {
            Send-StopNotificationIfChanged -State $NotifyState -Key $n.key -Signature $n.signature -Message $n.message
            continue
        }
        Send-NotificationIfChanged -State $NotifyState -Key $n.key -Signature $n.signature -Message $n.message
    }
}

# T-dirty-clone-wip-retreat-and-silent-stall-alerts PR-0 (operator msg-7774, Takahito 2026-11-04
# §2): run `mindwire clone-recover --repo-dir <dir>` once, bounded. It changes the clone only when
# the guard says wrong_head, the fetch succeeded, and every commit on the branch is already on
# origin/<default> (or origin/develop). Then it switches to <default>, fast-forwards, and deletes the
# local branch. Returns @{ code; row (the MINDWIRE_CLONE_RECOVER json text or ''); stderr }.
# A probe that could not run or timed out reports code -1.
# -Preserve (T-role-exit-leaves-clone-off-default-branch PR-A, Bohr msg-8698; launch end only):
# also switches back a clean clone whose commits are not all on the remote (or a detached HEAD),
# after keeping them on a LOCAL wip/<branch|detached-sha8>-<ts> ref. Nothing is pushed. The kept ref
# is recorded in -StateDir\clone-retreats.jsonl for -ThreadId's next implementer turn.
function Invoke-CloneRecover {
    param([string]$RepoDir, [switch]$Preserve, [string]$ThreadId = '', [string]$StateDir = '')
    # Two literal call sites, so tests/test_bounded_probe_cli_contract.py checks each argv.
    if ($Preserve) {
        $r = Invoke-BoundedUvProbe -Label 'clone-recover-preserve' -TimeoutSeconds $CloneCheckTimeoutSeconds `
            -Arguments @('-m', 'spirrow_mindwire.cli', 'clone-recover', '--repo-dir', $RepoDir, '--preserve', '--thread-id', $ThreadId, '--state-dir', $StateDir)
    } else {
        $r = Invoke-BoundedUvProbe -Label 'clone-recover' -TimeoutSeconds $CloneCheckTimeoutSeconds `
            -Arguments @('-m', 'spirrow_mindwire.cli', 'clone-recover', '--repo-dir', $RepoDir)
    }
    if (-not $r.ok) { return @{ code = -1; row = ''; stderr = "$($r.error)" } }
    $row = ''
    foreach ($line in @("$($r.stdout)" -split "`r?`n")) {
        if ($line.StartsWith('MINDWIRE_CLONE_RECOVER ')) { $row = $line.Substring(23) }
    }
    return @{ code = [int]$r.code; row = $row; stderr = "$($r.stderr)" }
}

# T-dirty-clone-wip-retreat-and-silent-stall-alerts PR-1a (design v1.5, Bohr msg-7913; go msg-7914;
# human Tier-C decision 2026-11-06 on msg-7916, re-confirming msg-7863 §1). After a launch that ran a
# session, whatever its stop reason: `mindwire clone-retreat` commits a dirty clone's WIP to
# wip/<thread_id>-<UTC ts>, tries to push it and switches back to the default branch; when that
# cannot run (op in progress, unmerged paths) it first writes state/<repo>-discarded-<thread>-<ts>
# .patch + .untracked.txt, then runs the five --abort commands unconditionally, then reset --hard +
# clean -fd. It never posts to a thread. Returns @{ code; row; stderr } like Invoke-CloneRecover.
function Invoke-CloneRetreat {
    param([string]$RepoDir, [string]$ThreadId, [string]$HeadMsg, [string]$StopReason, [string]$StateDir)
    $head = if ($HeadMsg) { $HeadMsg } else { '-' }
    $stop = if ($StopReason) { $StopReason } else { '-' }
    $r = Invoke-BoundedUvProbe -Label 'clone-retreat' -TimeoutSeconds $CloneRetreatTimeoutSeconds `
        -Environment @{ GIT_EDITOR = 'true' } `
        -Arguments @('-m', 'spirrow_mindwire.cli', 'clone-retreat', '--repo-dir', $RepoDir,
                     '--thread-id', $ThreadId, '--head-msg', $head, '--stop-reason', $stop,
                     '--state-dir', $StateDir)
    if (-not $r.ok) { return @{ code = -1; row = ''; stderr = "$($r.error)" } }
    $row = ''
    foreach ($line in @("$($r.stdout)" -split "`r?`n")) {
        if ($line.StartsWith('MINDWIRE_CLONE_RETREAT ')) { $row = $line.Substring(23) }
    }
    return @{ code = [int]$r.code; row = $row; stderr = "$($r.stderr)" }
}

# PR-1a: run $Retreat (Invoke-CloneRetreat in production, a stub in tests) once for a finished launch
# and write its tick-log line. The exit-8 (dirty clone refused, no session ran) and exit-9 (git-sync
# deferred, no session ran) launches are skipped: whatever dirt the clone has, this launch did not
# make it. The one-line kinds are dirty-clone-retreated / dirty-clone-discarded thread=<id>
# patch=<path> / dirty-clone-discard-incomplete thread=<id> marker=<name> patch=<path>; the full
# row (with every git step's stderr) follows it so 4b stops can be investigated. Returns the outcome.
# T-role-exit-leaves-clone-off-default-branch PR-A (G3, Bohr msg-8698): when the retreat says
# not_eligible, $Recover (Invoke-CloneRecover -Preserve in production, a stub in tests) runs once,
# right away. It changes the clone only for a clean wrong_head (its own guard decides that), so for
# every other not_eligible it is a no-op. Whether the clone stays parked is still decided by
# clone-check, as before. Returns 'recovered' (switched back, no commit to keep), 'preserved'
# (switched back after keeping commits on a local wip/ ref, record written), 'recover_failed', or
# 'not_eligible' when recover did nothing either.
function Invoke-LaunchEndRetreat {
    param([string]$RepoDir, [string]$ThreadId, [string]$CandidateKey, [string]$HeadMsg,
          [string]$StopReason, [int]$ExitCode, [string]$StateDir, [scriptblock]$Retreat,
          [scriptblock]$Recover = $null)
    if ($ExitCode -eq $PreflightRefusedExitCode -or
        $ExitCode -eq $DirtyCloneExitCode -or $ExitCode -eq $GitSyncDeferredExitCode -or
        $ExitCode -eq $PreflightDeferredExitCode -or $ExitCode -eq $RefSnapshotUnrecordedExitCode) { return 'skipped' }
    $rr = & $Retreat $RepoDir $ThreadId $HeadMsg $StopReason $StateDir
    $rcode = if ($null -ne $rr -and $null -ne $rr.code) { [int]$rr.code } else { -1 }
    $rrow = if ($null -ne $rr) { "$($rr.row)" } else { '' }
    $p = $null
    if ($rrow) { try { $p = $rrow | ConvertFrom-Json -ErrorAction Stop } catch { $p = $null } }
    if ($null -eq $p) {
        Write-Log "dirty-clone-retreat-failed ${RepoDir}: thread=$ThreadId clone-retreat exit=$rcode, no row — $($rr.stderr)"
        return 'failed'
    }
    $outcome = "$($p.outcome)"
    switch ($outcome) {
        'clean' { return 'clean' }
        'not_eligible' {
            Write-Log "dirty-clone-retreat-skipped ${RepoDir}: thread=$ThreadId $($p.detail)"
            if ($null -eq $Recover) { return $outcome }
            return (Invoke-LaunchEndRecover -RepoDir $RepoDir -ThreadId $ThreadId -StateDir $StateDir -Recover $Recover)
        }
        'retreated' {
            $pushNote = if ($p.pushed) { 'pushed' } else { 'NOT pushed (local branch only)' }
            Write-Log "dirty-clone-retreated ${RepoDir}: thread=$ThreadId ($CandidateKey) stop=$StopReason branch=$($p.branch) files=$($p.files) +$($p.insertions)/-$($p.deletions) $pushNote — back on the default branch"
        }
        'discarded' { Write-Log "dirty-clone-discarded thread=$ThreadId patch=$($p.patch) repo=$RepoDir untracked=$($p.untracked) stop=$StopReason" }
        'discard_incomplete' { Write-Log "dirty-clone-discard-incomplete thread=$ThreadId marker=$($p.marker) patch=$($p.patch) repo=$RepoDir — parking stays; .git/ left as is" }
        default { Write-Log "dirty-clone-retreat-failed ${RepoDir}: thread=$ThreadId outcome=$outcome exit=$rcode" }
    }
    Write-Log "clone-retreat row ${RepoDir}: $rrow"
    return $outcome
}

# PR-A (G3): the launch-end clone-recover --preserve, run once after a not_eligible retreat. Only
# logs and reports; clone-check still decides the parking. See Invoke-LaunchEndRetreat for returns.
function Invoke-LaunchEndRecover {
    param([string]$RepoDir, [string]$ThreadId, [string]$StateDir, [scriptblock]$Recover)
    $rr = & $Recover $RepoDir $ThreadId $StateDir
    $rcode = if ($null -ne $rr -and $null -ne $rr.code) { [int]$rr.code } else { -1 }
    $rrow = if ($null -ne $rr) { "$($rr.row)" } else { '' }
    $p = $null
    if ($rrow) { try { $p = $rrow | ConvertFrom-Json -ErrorAction Stop } catch { $p = $null } }
    if ($rcode -eq 3) { return 'not_eligible' }  # not a clean wrong_head (or fetch failed): nothing changed
    if ($rcode -eq 0 -and $null -ne $p) {
        if ($p.preserved_ref) {
            Write-Log "dirty-clone-preserved ${RepoDir}: thread=$ThreadId branch=$($p.branch) unpushed commits kept on LOCAL ref $($p.preserved_ref) ($($p.preserved_sha)), not pushed — back on the default branch — $rrow"
            return 'preserved'
        }
        Write-Log "dirty-clone-recovered ${RepoDir}: thread=$ThreadId wrong_head $($p.branch) switched to the default branch at launch end, no commit lost — $rrow"
        return 'recovered'
    }
    $err = if ($null -ne $rr) { "$($rr.stderr)" } else { '' }
    Write-Log "dirty-clone-recover-failed ${RepoDir}: thread=$ThreadId clone-recover --preserve exit=$rcode — $rrow $err"
    return 'recover_failed'
}

# D-3c: re-judge every parked repo once. $Probe is a scriptblock taking the repo_dir and returning
# Invoke-CloneCheck's shape (Invoke-CloneCheck in production, a stub in tests). Returns the repo
# keys released this tick. Mutates $Parked and $NotifyState.
# $Recover (optional; Invoke-CloneRecover in production) runs first, and only for a repo parked as
# wrong_head (PR-0). It only logs. The probe that follows still decides whether to release, so a
# recovery that did nothing, or failed, leaves the parking exactly as it was before PR-0.
# PR-2 (D-2): every alert sent here goes through Get-DirtyCloneStagedAlert, so the signature carries
# the parking stage (0 / 1h / 6h / 24h from `since`) and the body names the repo_dir, how long it has
# been parked, $ParkedCounts[<repo key>] parked candidates, `cause: unknown`, and the latest retreat
# record of $RecordsPath for the repo when there is one.
function Update-DirtyCloneParking {
    param([hashtable]$Parked, [hashtable]$NotifyState, [scriptblock]$Probe, [string]$NowIso,
          [scriptblock]$Recover = $null, [hashtable]$ParkedCounts = @{}, [string]$RecordsPath = '')
    $nowDt = ConvertFrom-AlertIso -Iso $NowIso
    if ($null -eq $nowDt) { $nowDt = (Get-Date).ToUniversalTime() }
    $released = @()
    # Read the retreat records once per call, not once per parked clone (PR-2 gate advisory).
    $recordsByRepo = if ($Parked.Count -gt 0) { Read-LatestRetreatRecordsByRepo -RecordsPath $RecordsPath } else { @{} }
    foreach ($key in @($Parked.Keys)) {
        $rec = $Parked[$key]
        $repoDir = "$($rec.repo_dir)"
        if ($null -ne $Recover -and "$($rec.reason)" -eq 'wrong_head') {
            $rr = & $Recover $repoDir
            $rcode = if ($null -ne $rr -and $null -ne $rr.code) { [int]$rr.code } else { -1 }
            $rrow = if ($null -ne $rr) { "$($rr.row)" } else { '' }
            if ($rcode -eq 0) {
                Write-Log "dirty-clone-recovered ${repoDir}: wrong_head $($rec.head) switched to the default branch, no commit lost — $rrow"
            } else {
                Write-Log "dirty-clone-recover-skipped ${repoDir}: clone-recover exit=$rcode — $rrow"
            }
        }
        $res = & $Probe $repoDir
        $code = if ($null -ne $res -and $null -ne $res.code) { [int]$res.code } else { -1 }
        if ($code -eq 0) {
            $Parked.Remove($key)
            # Forget the alert signature too, so the SAME fault coming back later alerts again.
            $NotifyState.Remove("__dirty_clone__/$key")
            $released += $key
            Write-Log "dirty-clone-released ${repoDir}: clone-check exit 0 (parked since $($rec.since)) — candidates on it launch normally from this tick"
            continue
        }
        if ($code -eq $DirtyCloneExitCode) {
            # An unparseable payload falls into Get-DirtyCloneNotice's existing parse-failed path.
            $notice = Get-DirtyCloneNotice -RepoDir $repoDir -CandidateKey '(clone-check)' -Output $res.output -ExitCode $code
            Set-DirtyCloneParked -Parked $Parked -RepoDir $repoDir -Notice $notice -NowIso $NowIso
            $staged = Get-DirtyCloneStagedAlert -Signature $notice.signature -Message $notice.message -RepoDir $repoDir `
                -SinceIso "$($Parked[$key].since)" -Now $nowDt -ParkedCount ([int]$ParkedCounts[$key]) -RecordsPath $RecordsPath -RecordsByRepo $recordsByRepo
            Send-StopNotificationIfChanged -State $NotifyState -Key $notice.key -Signature $staged.signature -Message $staged.message
            Write-Log "dirty-clone-parked ${repoDir}: clone-check exit 8 sig=$($staged.signature) (since $($Parked[$key].since))"
            continue
        }
        # Exit 1 (could not judge), a timeout, or anything else: stay parked — an unjudgeable clone
        # is not a clean one — and say so on the same per-repo key.
        $tailLines = @("$($res.stderr)" -split "`r?`n" | Where-Object { $_ -ne '' } | Select-Object -Last 5)
        $sig = "dirty-clone:probe-failed:$code"
        $rec.reason = 'probe-failed'
        $rec.detail = ($tailLines -join ' / ')
        $rec.signature = $sig
        $tailText = if ($tailLines.Count -gt 0) { $tailLines -join "`n" } else { '(stderr なし)' }
        $body = ("MindWire: 駐機中の共有 clone を再判定できませんでした（mindwire clone-check exit=$code）。駐機は続けます。`n" +
                 "clone: $repoDir`n$tailText")
        $staged = Get-DirtyCloneStagedAlert -Signature $sig -Message $body -RepoDir $repoDir `
            -SinceIso "$($rec.since)" -Now $nowDt -ParkedCount ([int]$ParkedCounts[$key]) -RecordsPath $RecordsPath -RecordsByRepo $recordsByRepo
        Send-StopNotificationIfChanged -State $NotifyState -Key "__dirty_clone__/$key" -Signature $staged.signature -Message $staged.message
        Write-Log "dirty-clone-probe-failed ${repoDir}: clone-check exit=$code — stays parked"
    }
    return , $released
}

# One 駐機中 row per parked repo for the daily digest (D-3d), oldest first. Each row is bounded so
# a long detail cannot crowd out the budgeted sections below it. Empty when nothing is parked, so
# a digest without parked repos is byte-identical to before.
function Get-DirtyCloneDigestLines {
    param([hashtable]$Parked)
    if ($null -eq $Parked -or $Parked.Count -eq 0) { return , @() }
    $rows = foreach ($k in $Parked.Keys) {
        $r = $Parked[$k]
        $head = if ($r.head) { "$($r.head)" } else { '-' }
        $line = "  $($r.repo_dir)   reason=$($r.reason) head=$head since=$($r.since)"
        if ($line.Length -gt 200) { $line = $line.Substring(0, 199) + '…' }
        [PSCustomObject]@{ Line = $line; Since = "$($r.since)" }
    }
    $lines = @("駐機中 repo（共有 clone が汚れて起動拒否中・operator 作業）: $($Parked.Count) 件")
    $lines += @($rows | Sort-Object -Property Since, Line | ForEach-Object { $_.Line })
    $lines += ""
    return , $lines
}

# --- staged re-alerts (T-dirty-clone-wip-retreat-and-silent-stall-alerts PR-2, D-2) ---------------
# Design v2.0 (Bohr msg-8091) as revised by v2.1 (Bohr msg-8093); naysayer go Einstein on the reply
# to msg-8093 (objections []). On 10/29 the dirty-clone alert fired once and then
# `notification suppressed (unchanged since last alert)` ran for 9.5 hours (msg-7637 §0): the
# signature never changed, so nothing told a person the loop was still stopped. These helpers add a
# STAGE to the signature, so the same fault alerts again once it has lasted longer:
#   * a parked clone (`__dirty_clone__/<repo>`): stages 0 (under 1h), 1h, 6h, 24h, nothing after.
#     The stage stays at 24h from then on, so the signature stops changing; the daily digest
#     (Get-DirtyCloneDigestLines) keeps listing the clone once a day after that (v2.1 Obj-10-2).
#   * launch-wait starved threads (`__launch_wait_starved__`, one key for all of them): stages 6h
#     and 24h, nothing after. The key is cleared when no thread is starved any more.
# Reader: the operator, through the notification webhook. Nothing here posts into a thread.
#
# The alert never names a cause (v2.1 Obj-10-1): a retreat record for the same repo_dir does not
# show who dirtied the clone — a retreat that succeeded left it clean, so it cannot be the cause of
# the dirt that is there now. When a record exists it is shown on its own line, marked as not
# confirmed as the cause.

# Parse an ISO-8601 timestamp into a UTC [datetime]; $null when empty or unparseable.
function ConvertFrom-AlertIso {
    param([string]$Iso)
    if (-not $Iso) { return $null }
    $dto = [DateTimeOffset]::MinValue
    $styles = [System.Globalization.DateTimeStyles]::AssumeUniversal
    if ([DateTimeOffset]::TryParse($Iso, [System.Globalization.CultureInfo]::InvariantCulture, $styles, [ref]$dto)) {
        return $dto.UtcDateTime
    }
    return $null
}

# Stage of a parked clone from how long it has been parked: '0', '1h', '6h' or '24h' (and '24h'
# for ever after — there is no 48h stage, v2.1 requirement 1).
function Get-DirtyCloneAlertStage {
    param([TimeSpan]$Age)
    if ($Age -ge [TimeSpan]::FromHours(24)) { return '24h' }
    if ($Age -ge [TimeSpan]::FromHours(6)) { return '6h' }
    if ($Age -ge [TimeSpan]::FromHours(1)) { return '1h' }
    return '0'
}

# Stage of a launch-wait starved thread: '6h' until it has waited 24h, then '24h' for ever after.
# Get-LaunchWaitStarved only returns threads past $LaunchWaitStarvedThreshold (6h), so there is no
# earlier stage (v2.1 requirement 3).
function Get-LaunchWaitAlertStage {
    param([TimeSpan]$Age)
    if ($Age -ge [TimeSpan]::FromHours(24)) { return '24h' }
    return '6h'
}

# How many sweep candidates use each repo_dir, keyed by ConvertTo-DirtyCloneRepoKey: while a repo
# is parked every one of them is skipped, so this is the alert's "parked candidates" count.
function Get-CandidateCountsByRepo {
    param($Candidates)
    $counts = @{}
    foreach ($c in @($Candidates)) {
        if ($null -eq $c -or -not $c.repo_dir) { continue }
        try { $k = ConvertTo-DirtyCloneRepoKey -RepoDir "$($c.repo_dir)" } catch { continue }
        $prev = if ($counts.ContainsKey($k)) { [int]$counts[$k] } else { 0 }
        $counts[$k] = $prev + 1
    }
    return $counts
}

# The latest `retreat` row of state/clone-retreats.jsonl (written by `mindwire clone-retreat`,
# PR-1b) whose repo_dir is this repo, or $null. A missing or unreadable file and malformed lines are
# not errors: the alert then simply has no record line (v2.1: never fill the gap with a guess).
function Get-LatestRetreatRecordForRepo {
    param([string]$RecordsPath, [string]$RepoDir)
    $byRepo = Read-LatestRetreatRecordsByRepo -RecordsPath $RecordsPath
    return (Find-RetreatRecordForRepo -RecordsByRepo $byRepo -RepoDir $RepoDir)
}

# Read state/clone-retreats.jsonl once and keep, per repo key, its latest `retreat` row. Callers that
# build several alerts in one tick (Update-DirtyCloneParking) read the file once with this and pass
# the table down, instead of re-reading the whole file per parked clone. Same tolerance as above:
# a missing or unreadable file gives an empty table, malformed lines are skipped.
function Read-LatestRetreatRecordsByRepo {
    param([string]$RecordsPath)
    $byRepo = @{}
    if (-not $RecordsPath -or -not (Test-Path -LiteralPath $RecordsPath)) { return $byRepo }
    try { $lines = @(Get-Content -LiteralPath $RecordsPath -Encoding UTF8 -ErrorAction Stop) } catch { return $byRepo }
    foreach ($line in $lines) {
        if (-not "$line".Trim()) { continue }
        try { $row = "$line" | ConvertFrom-Json -ErrorAction Stop } catch { continue }
        if ($null -eq $row -or "$($row.kind)" -ne 'retreat' -or -not $row.repo_dir) { continue }
        try { $k = ConvertTo-DirtyCloneRepoKey -RepoDir "$($row.repo_dir)" } catch { continue }
        $byRepo[$k] = $row  # file order is append order: the last match is newest
    }
    return $byRepo
}

# The latest record for $RepoDir in a table from Read-LatestRetreatRecordsByRepo, or $null.
function Find-RetreatRecordForRepo {
    param([hashtable]$RecordsByRepo, [string]$RepoDir)
    if ($null -eq $RecordsByRepo -or $RecordsByRepo.Count -eq 0) { return $null }
    try { $want = ConvertTo-DirtyCloneRepoKey -RepoDir $RepoDir } catch { return $null }
    if ($RecordsByRepo.ContainsKey($want)) { return $RecordsByRepo[$want] }
    return $null
}

# The one line an alert carries for a retreat record. Its heading says it is not the cause.
function Format-RetreatRecordAlertLine {
    param($Record)
    # ConvertFrom-Json turns an ISO string into a [datetime]; print it back as UTC ISO, not in the
    # host's locale format.
    $at = $Record.at
    $atText = if ($at -is [datetime]) { $at.ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ') } else { "$at" }
    $parts = @("at=$atText", "thread=$($Record.thread_id)", "stop=$($Record.stop_reason)",
               "outcome=$($Record.outcome)")
    if ($Record.branch) { $parts += "branch=$($Record.branch)" }
    if ($Record.patch) { $parts += "patch=$($Record.patch)" }
    return 'latest retreat record for this repo (not confirmed as the cause of this parking): ' + ($parts -join ' ')
}

# Add the stage to one `__dirty_clone__/<repo>` alert and the v2.1 context lines to its body. Used
# on all three paths (exit 8 after a launch, clone-check exit 8, clone-check probe-failed). Returns
# @{ signature; message; stage }.
function Get-DirtyCloneStagedAlert {
    # -RecordsByRepo is declared here (since PR-2, fcce3ea); the exit-8 branch and the parking sweep both
    # pass it. tests/Test-DirtyCloneStagedAlerts.ps1 checks every named argument of the exit-8 call against this block.
    param([string]$Signature, [string]$Message, [string]$RepoDir, [string]$SinceIso, [datetime]$Now,
          [int]$ParkedCount, [string]$RecordsPath, [hashtable]$RecordsByRepo = $null)
    $since = ConvertFrom-AlertIso -Iso $SinceIso
    $age = if ($null -ne $since) { $Now.ToUniversalTime() - $since } else { [TimeSpan]::Zero }
    if ($age -lt [TimeSpan]::Zero) { $age = [TimeSpan]::Zero }
    $stage = Get-DirtyCloneAlertStage -Age $age
    $lines = @(
        "repo_dir: $RepoDir",
        "parked for: $(Format-DurationDigest -Span $age) (since $SinceIso, stage=$stage)",
        "parked candidates: $ParkedCount",
        'cause: unknown'
    )
    # $RecordsByRepo, when given, is the table the caller already read this tick; otherwise read the file.
    $rec = if ($null -ne $RecordsByRepo) { Find-RetreatRecordForRepo -RecordsByRepo $RecordsByRepo -RepoDir $RepoDir }
           else { Get-LatestRetreatRecordForRepo -RecordsPath $RecordsPath -RepoDir $RepoDir }
    if ($null -ne $rec) { $lines += (Format-RetreatRecordAlertLine -Record $rec) }
    return @{ signature = "$Signature|stage=$stage"; message = ($Message + "`n" + ($lines -join "`n")); stage = $stage }
}

# The `__launch_wait_starved__` alert for this tick, or $null when no thread is starved. $Starved is
# Get-LaunchWaitStarved's output ({ key; age }); $RepoDirByKey maps a candidate key to its
# repo_dir; $Parked is the dirty-clone parking table. The signature is the sorted
# `<thread key>@<stage>` list, so a new thread, a thread leaving, or a thread reaching 24h re-alerts.
function Get-LaunchWaitStarvedAlert {
    param($Starved, [hashtable]$Parked, [hashtable]$RepoDirByKey)
    $rows = @($Starved | Where-Object { $null -ne $_ })
    if ($rows.Count -eq 0) { return $null }
    $sigParts = @()
    $lines = @()
    foreach ($r in $rows) {
        $stage = Get-LaunchWaitAlertStage -Age $r.age
        $sigParts += "$($r.key)@$stage"
        $blocked = 'not parked (cause unknown)'
        $repoDir = ''
        if ($null -ne $RepoDirByKey -and $RepoDirByKey.ContainsKey("$($r.key)")) { $repoDir = "$($RepoDirByKey["$($r.key)"])" }
        if ($repoDir -and (Test-DirtyCloneSkip -RepoDir $repoDir -DirtyRepoDirs $Parked)) {
            $blocked = "parked clone $repoDir"
        }
        $lines += "  $($r.key) — waited $(Format-DurationDigest -Span $r.age) (stage=$stage) — blocked by: $blocked"
    }
    $sig = 'launch-wait-starved:' + ((@($sigParts | Sort-Object)) -join ',')
    $body = ("MindWire: LAUNCH と判定されたのに起動されていないスレッドが $($rows.Count) 件あります（launch-wait starved）。`n" +
             ($lines -join "`n"))
    return @{ key = '__launch_wait_starved__'; signature = $sig; message = $body }
}

# Send the launch-wait alert when its signature changed, or clear its key when nothing is starved
# (so starvation coming back later alerts again). Returns $true when $NotifyState changed.
function Update-LaunchWaitStarvedAlert {
    param([hashtable]$NotifyState, $Starved, [hashtable]$Parked, [hashtable]$RepoDirByKey)
    $alert = Get-LaunchWaitStarvedAlert -Starved $Starved -Parked $Parked -RepoDirByKey $RepoDirByKey
    if ($null -eq $alert) {
        if ($NotifyState.ContainsKey('__launch_wait_starved__')) {
            $NotifyState.Remove('__launch_wait_starved__')
            return $true
        }
        return $false
    }
    if (Test-NotificationSuppressed -State $NotifyState -Key $alert.key -Signature $alert.signature) { return $false }
    Send-StopNotificationIfChanged -State $NotifyState -Key $alert.key -Signature $alert.signature -Message $alert.message
    return $true
}

# --- discard alerts (T-dirty-clone-wip-retreat-and-silent-stall-alerts PR-3, Bohr v3.3 msg-8121) ---
# msg-7863 §1: a discard the wrapper does at the end of a launch must reach the alert channel. A
# discard leaves the clone clean, so it never parks and the D-2 parking alert never fires for it;
# before PR-3 it reached the tick log only. Reader: the operator watching the Discord alert channel.
# These functions post to the webhook only, never into a chatroom thread.
#
# Why NOT Send-NotificationIfChanged: that helper marks an alert as sent on every outcome (#138,
# msg-2099 D-4) because the daily digest re-lists the current STATE, so a lost alert comes back.
# A discard is an EVENT: the clone is already clean and the digest never shows it again. So the
# cursor in state/clone-discard-notify.json moves past a record only once a message about it has
# reached the channel (status=sent). When the webhook cannot deliver, the fallback surface is that
# durable state file plus one tick-log line per hold: the records wait there, from the cursor on.
#
# State: { initialized: true, cursor_record_id: <record_id or "">,
#          hold: null | { kind: "no-webhook" | "payload-rejected", record_ids: [<id>],
#                         payload_sha256, webhook_sha256, since } }
# Order is the LINE ORDER of state/clone-retreats.jsonl; record ids are never compared by value.

# The `retreat` rows of the records file, in file order, as @{ line = <1-based line>; row }. Rows
# without a string record_id and malformed lines are skipped. A missing file is no rows; a file
# that exists but cannot be read gives $null, so the caller skips the tick instead of mistaking an
# unreadable file for an empty one (which would lose the cursor).
function Read-CloneRetreatRecordLines {
    param([string]$RecordsPath)
    $out = New-Object System.Collections.Generic.List[object]
    if (-not $RecordsPath -or -not (Test-Path -LiteralPath $RecordsPath)) { return , $out.ToArray() }
    try { $lines = @(Get-Content -LiteralPath $RecordsPath -Encoding UTF8 -ErrorAction Stop) } catch { return $null }
    for ($i = 0; $i -lt $lines.Count; $i++) {
        $line = "$($lines[$i])"
        if (-not $line.Trim()) { continue }
        try { $row = $line | ConvertFrom-Json -ErrorAction Stop } catch { continue }
        if ($null -eq $row -or "$($row.kind)" -ne 'retreat') { continue }
        if ($row.record_id -isnot [string] -or -not $row.record_id) { continue }
        $out.Add(@{ line = $i + 1; row = $row })
    }
    return , $out.ToArray()
}

# The random suffix of a record_id (`<thread>@<at>#<12 hex>`, clone_retreat_log.build_record): ASCII
# and short, unlike the thread part. 'none' when the id has no such suffix.
function Get-CloneDiscardRecordUuid {
    param([string]$RecordId)
    $m = [regex]::Match($RecordId, '#([0-9A-Za-z-]{1,64})$')
    if ($m.Success) { return $m.Groups[1].Value }
    return 'none'
}

function Get-CloneDiscardSha256 {
    param([string]$Text)
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try { $hash = $sha.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($Text)) } finally { $sha.Dispose() }
    return (-join ($hash | ForEach-Object { $_.ToString('x2') }))
}

# The lines one discard record contributes to an alert. Each outcome has its own wording (PR-1b
# fixed the same outcome/wording mismatch): only `discarded` says the discard completed. Neither
# wording claims a cause.
function Format-CloneDiscardRecordLines {
    param($Record)
    $thread = "$($Record.thread_id)"
    $at = $Record.at
    $atText = if ($at -is [datetime]) { $at.ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ') } else { "$at" }
    $detail = "  repo_dir=$($Record.repo_dir) thread=$thread stop=$($Record.stop_reason) outcome=$($Record.outcome) at=$atText"
    $patch = if ($Record.patch) { "  patch: $($Record.patch)" } else { '  patch: (none recorded)' }
    $idLine = "  record: $($Record.record_id)"
    if ("$($Record.outcome)" -eq 'discarded') {
        return , @("- discarded by wrapper at end of launch $thread (completed; the clone is clean)", $detail, $patch, $idLine)
    }
    return , @("- the wrapper tried to discard at end of launch $thread, but the discard did not complete",
               $detail, $patch, $idLine,
               '  check the clone (git status / current branch) and check whether the patch exists before recovering')
}

# The lines every discard alert message starts with. The cursor-missing notice comes first.
function Get-CloneDiscardPrefix {
    param([switch]$CursorMissing)
    $p = @()
    if ($CursorMissing) { $p += 'cursor not found — re-sending every discard record; some may repeat' }
    $p += "MindWire: discard record(s) from the wrapper's end-of-launch clone cleanup (state/clone-retreats.jsonl)"
    return , $p
}

# Cut $Text into pieces of at most $Max characters, nothing dropped, never between a surrogate pair.
function Split-CloneDiscardText {
    param([string]$Text, [int]$Max)
    $pieces = @()
    $s = $Text
    while ($s.Length -gt $Max) {
        $cut = $Max
        if ([char]::IsHighSurrogate($s[$cut - 1])) { $cut-- }
        $pieces += $s.Substring(0, $cut)
        $s = $s.Substring($cut)
    }
    $pieces += $s
    return , $pieces
}

# The message(s) for ONE record. One message when it fits in $Budget; otherwise `(part i/n)` parts,
# split at line boundaries where possible and inside a line (a long patch path) at character
# boundaries, so the full record_id and path survive across the parts. Every message, prefix and
# marker included, is at most $Budget characters.
function New-CloneDiscardRecordMessages {
    param([string[]]$Prefix, [string[]]$Lines, [int]$Budget)
    $head = $Prefix -join "`n"
    $whole = $head + "`n" + ($Lines -join "`n")
    if ($whole.Length -le $Budget) { return , @($whole) }
    $markerReserve = '(part 9999/9999)'.Length
    $body = $Budget - $head.Length - 1 - $markerReserve - 1
    if ($body -lt 16) { throw "discard alert budget $Budget is too small for its prefix" }
    $chunks = New-Object System.Collections.Generic.List[string]
    $cur = $null
    foreach ($ln in $Lines) {
        foreach ($piece in (Split-CloneDiscardText -Text $ln -Max $body)) {
            if ($null -eq $cur) { $cur = $piece }
            elseif (($cur.Length + 1 + $piece.Length) -le $body) { $cur += "`n" + $piece }
            else { $chunks.Add($cur); $cur = $piece }
        }
    }
    if ($null -ne $cur) { $chunks.Add($cur) }
    $n = $chunks.Count
    $msgs = @()
    for ($k = 0; $k -lt $n; $k++) { $msgs += ($head + "`n(part $($k + 1)/$n)`n" + $chunks[$k]) }
    return , $msgs
}

# The fallback for a record whose own message the webhook rejected as a payload: fixed text plus
# three values of known format (HTTP status, line number, record uuid). No repo_dir, no thread_id,
# no full record_id — those have no length limit and may be non-ASCII (Obj-13-2).
function New-CloneDiscardFallback {
    param([int]$HttpStatus, [int]$LineNo, [string]$RecordId)
    return "discard alert rejected by webhook (http=$HttpStatus); see state/clone-retreats.jsonl line $LineNo, record uuid $(Get-CloneDiscardRecordUuid -RecordId $RecordId)"
}

# Pre-send check of a fallback: printable ASCII and within the budget. Can only fail on a bug.
function Test-CloneDiscardFallbackSafe {
    param([string]$Text, [int]$Budget)
    return ($Text.Length -gt 0 -and $Text.Length -le $Budget -and $Text -cmatch '^[\x20-\x7E]+$')
}

# The hash a payload-rejected hold is keyed on: the record's own message(s) and its fallback, as the
# current code builds them. A code fix that changes either changes the hash and lifts the hold.
function Get-CloneDiscardPayloadHash {
    param($Entry, [int]$Budget)
    $msgs = New-CloneDiscardRecordMessages -Prefix (Get-CloneDiscardPrefix) -Lines (Format-CloneDiscardRecordLines -Record $Entry.row) -Budget $Budget
    $fb = New-CloneDiscardFallback -HttpStatus 0 -LineNo $Entry.line -RecordId "$($Entry.row.record_id)"
    $sep = "`n" + [char]0x1e + "`n"
    return (Get-CloneDiscardSha256 -Text (($msgs -join $sep) + $sep + $fb))
}

# Send-Notification's return as one word: sent / skipped / <failure class>, plus the HTTP status.
function Resolve-CloneDiscardSendResult {
    param($Result)
    if ($null -eq $Result) { return @{ kind = 'unknown'; http = 0 } }
    $http = if ($null -ne $Result.http_status) { [int]$Result.http_status } else { 0 }
    switch ("$($Result.status)") {
        'sent' { return @{ kind = 'sent'; http = $http } }
        'skipped' { return @{ kind = 'skipped'; http = $http } }
    }
    $class = if ($Result.class) { "$($Result.class)" } else { 'unknown' }
    return @{ kind = $class; http = $http }
}

# Deliver ONE record: its message(s), or, when the webhook rejects one of them as a payload, its
# fallback. Returns @{ outcome = 'delivered' | 'stop'; hold = $null | <hold> }. 'stop' with no hold
# means retry next tick (transient and every other failure class).
function Send-CloneDiscardRecord {
    param($Entry, [string[]]$Prefix, [int]$Budget, [scriptblock]$Send, [string]$NowIso, [string]$WebhookFingerprint)
    $id = "$($Entry.row.record_id)"
    $msgs = New-CloneDiscardRecordMessages -Prefix $Prefix -Lines (Format-CloneDiscardRecordLines -Record $Entry.row) -Budget $Budget
    $rejectedHttp = $null
    foreach ($m in $msgs) {
        $res = Resolve-CloneDiscardSendResult (& $Send $m)
        if ($res.kind -eq 'sent') { continue }
        if ($res.kind -eq 'skipped') {
            return @{ outcome = 'stop'; hold = @{ kind = 'no-webhook'; record_ids = @($id); payload_sha256 = $null; webhook_sha256 = $null; since = $NowIso } }
        }
        if ($res.kind -ne 'deterministic-payload') { return @{ outcome = 'stop'; hold = $null } }
        $rejectedHttp = $res.http
        break
    }
    if ($null -eq $rejectedHttp) { return @{ outcome = 'delivered'; hold = $null } }
    $rejHold = @{ kind = 'payload-rejected'; record_ids = @($id); since = $NowIso; webhook_sha256 = $WebhookFingerprint
                  payload_sha256 = (Get-CloneDiscardPayloadHash -Entry $Entry -Budget $Budget) }
    $fb = New-CloneDiscardFallback -HttpStatus $rejectedHttp -LineNo $Entry.line -RecordId $id
    if (-not (Test-CloneDiscardFallbackSafe -Text $fb -Budget $Budget)) {
        Write-Log "discard-alert-held: the fallback for $id failed its pre-send check (ASCII, <= $Budget chars) — not sent; held (payload-rejected) until the payload or webhook changes"
        return @{ outcome = 'stop'; hold = $rejHold }
    }
    $res = Resolve-CloneDiscardSendResult (& $Send $fb)
    if ($res.kind -eq 'sent') {
        Write-Log "discard-alert-fallback-sent: record $id was rejected by the webhook (http=$rejectedHttp); the short fallback was delivered"
        return @{ outcome = 'delivered'; hold = $null }
    }
    if ($res.kind -eq 'deterministic-payload') {
        Write-Log "discard-alert-held: record $id and its fallback were both rejected by the webhook (http=$($res.http)) — held (payload-rejected) until the payload or webhook changes"
        return @{ outcome = 'stop'; hold = $rejHold }
    }
    if ($res.kind -eq 'skipped') {
        return @{ outcome = 'stop'; hold = @{ kind = 'no-webhook'; record_ids = @($id); payload_sha256 = $null; webhook_sha256 = $null; since = $NowIso } }
    }
    return @{ outcome = 'stop'; hold = $null }
}

# Once per tick: alert every `discarded` / `discard_incomplete` record after the cursor. $Send takes
# one message and returns Send-Notification's shape (Send-Notification in production, a stub in
# tests). $WebhookConfigured / $WebhookFingerprint describe MINDWIRE_NOTIFY_DISCORD_WEBHOOK (the
# fingerprint is a hash; the URL itself is never stored or logged).
function Update-CloneDiscardAlerts {
    param([string]$RecordsPath, [string]$StatePath, [string]$NowIso, [bool]$WebhookConfigured,
          [string]$WebhookFingerprint, [scriptblock]$Send, [int]$Budget = $DecisionMessageDiscordBudget)
    # The records file is read once per tick, as one ordered list (not the per-repo table of PR-2,
    # which keeps one record per repo and would drop the second of two discards in the same repo).
    $entries = Read-CloneRetreatRecordLines -RecordsPath $RecordsPath
    if ($null -eq $entries) { Write-Log "discard-alert-deferred: $RecordsPath could not be read this tick"; return }
    $lastId = if ($entries.Count -gt 0) { "$($entries[$entries.Count - 1].row.record_id)" } else { '' }
    $state = @{ cursor = ''; hold = $null }
    $persist = { Save-JsonState -Path $StatePath -State @{ initialized = $true; cursor_record_id = $state.cursor; hold = $state.hold } }

    # First run (no state file): take the last existing record as the baseline and send nothing, so
    # records written before this code was deployed are not alerted. The state file is written even
    # when the records file is empty or missing (cursor ""), so this suppression happens exactly
    # once: the first discard written after it is alerted (Obj-11-2).
    if (-not (Test-Path -LiteralPath $StatePath)) {
        $state.cursor = $lastId
        & $persist
        Write-Log "discard-alert-baseline: no $StatePath yet — cursor set to the last existing record ('$lastId'); records already in the file are not alerted"
        return
    }
    $stateOk = $false
    try {
        $st = Get-Content -LiteralPath $StatePath -Raw -Encoding UTF8 -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
        if ($null -ne $st -and $st.initialized -eq $true -and $st.cursor_record_id -is [string]) {
            $state.cursor = $st.cursor_record_id
            $state.hold = $st.hold
            $stateOk = $true
        }
    } catch { $stateOk = $false }

    # Where to start. A cursor that is not in the file (truncated, replaced, edited) re-sends every
    # discard record, with a notice: repeats are better than silence.
    $missing = $false
    $start = 0
    if (-not $stateOk) {
        $missing = $true
        Write-Log "discard-cursor-missing: $StatePath is unreadable — re-sending every discard record"
    } elseif ($state.cursor -ne '') {
        $pos = -1
        for ($i = $entries.Count - 1; $i -ge 0; $i--) {
            if ("$($entries[$i].row.record_id)" -ceq $state.cursor) { $pos = $i; break }
        }
        if ($pos -lt 0) {
            $missing = $true
            Write-Log "discard-cursor-missing: cursor '$($state.cursor)' is not in $RecordsPath — re-sending every discard record"
        } else { $start = $pos + 1 }
    }
    $targets = @()
    for ($i = $start; $i -lt $entries.Count; $i++) {
        if ("$($entries[$i].row.outcome)" -in @('discarded', 'discard_incomplete')) { $targets += $entries[$i] }
    }
    if ($targets.Count -eq 0) {
        # Nothing to alert: rows after the cursor (if any) are not discards, so the cursor may skip them.
        if (-not $stateOk -or $state.cursor -cne $lastId -or $null -ne $state.hold) {
            $state.cursor = $lastId
            $state.hold = $null
            & $persist
        }
        return
    }

    # Holds. Neither moves the cursor; each writes one log line when it starts, none per tick.
    $holdKind = if ($null -ne $state.hold) { "$($state.hold.kind)" } else { '' }
    if (-not $WebhookConfigured) {
        if ($holdKind -ne 'no-webhook') {
            $state.hold = @{ kind = 'no-webhook'; record_ids = @("$($targets[0].row.record_id)"); payload_sha256 = $null; webhook_sha256 = $null; since = $NowIso }
            & $persist
            Write-Log "discard-alert-held: no webhook configured — $($targets.Count) discard record(s) wait from the cursor and are sent once MINDWIRE_NOTIFY_DISCORD_WEBHOOK is set"
        }
        return
    }
    if ($holdKind -eq 'no-webhook') {
        Write-Log "discard-alert-hold-ended: a webhook is configured — sending the held discard record(s)"
        $state.hold = $null
        & $persist
    } elseif ($holdKind -eq 'payload-rejected') {
        $heldId = "$(@($state.hold.record_ids)[0])"
        $hash = Get-CloneDiscardPayloadHash -Entry $targets[0] -Budget $Budget
        if ($heldId -ceq "$($targets[0].row.record_id)" -and "$($state.hold.payload_sha256)" -eq $hash -and
            "$($state.hold.webhook_sha256)" -eq $WebhookFingerprint) {
            return  # same payload to the same webhook: do not resend
        }
        Write-Log "discard-alert-hold-ended: the payload-rejected hold on $heldId is lifted (payload, webhook or record changed) — sending again"
        $state.hold = $null
        & $persist
    }

    $prefix = Get-CloneDiscardPrefix -CursorMissing:$missing
    $i = 0
    while ($i -lt $targets.Count) {
        # Group as many whole records as fit in one message.
        $text = $prefix -join "`n"
        $group = @()
        $j = $i
        while ($j -lt $targets.Count) {
            $block = (Format-CloneDiscardRecordLines -Record $targets[$j].row) -join "`n"
            if (($text.Length + 1 + $block.Length) -gt $Budget) { break }
            $text += "`n" + $block
            $group += $targets[$j]
            $j++
        }
        if ($group.Count -ge 2) {
            $res = Resolve-CloneDiscardSendResult (& $Send $text)
            if ($res.kind -eq 'sent') {
                $state.cursor = "$($group[$group.Count - 1].row.record_id)"
                & $persist
                $i = $j
                continue
            }
            if ($res.kind -eq 'skipped') {
                $state.hold = @{ kind = 'no-webhook'; record_ids = @("$($group[0].row.record_id)"); payload_sha256 = $null; webhook_sha256 = $null; since = $NowIso }
                & $persist
                return
            }
            if ($res.kind -ne 'deterministic-payload') { return }  # retry next tick; the cursor stays
            Write-Log "discard-alert-batch-rejected: $($group.Count) records in one message were rejected (http=$($res.http)) — resending one record per message"
            $singles = $group
        } else {
            # One record: on its own, split into parts when it does not fit (Obj-12-2).
            $singles = @($targets[$i])
            $j = $i + 1
        }
        foreach ($t in $singles) {
            $r = Send-CloneDiscardRecord -Entry $t -Prefix $prefix -Budget $Budget -Send $Send -NowIso $NowIso -WebhookFingerprint $WebhookFingerprint
            if ($r.outcome -ne 'delivered') {
                if ($null -ne $r.hold) { $state.hold = $r.hold; & $persist }
                return
            }
            $state.cursor = "$($t.row.record_id)"
            & $persist
        }
        $i = $j
    }
    # Everything delivered: rows after the last discard are not discards, so move to the last row.
    $state.cursor = $lastId
    & $persist
}

# --- decision-request composer (T-decision-request-composer S2) ---------------------------------
# Turns the current bare "the loop is waiting on Takahito" ping into a self-contained question by
# invoking `mindwire-compose-decision` on every NEW human-terminal stop, then caching the result in
# pending-decisions.json so a re-notify or a dashboard read (S6' / S5') never re-fires the composer.
#
# Two invariants this block is on the hook for:
#   I-2 — a broken composer NEVER sinks the notification. Every failure mode below (missing repo,
#         CLI usage error, timeout, non-zero exit, unparseable stdout) falls through to a $null
#         envelope, and the caller's raw ping fires exactly as it did before this block existed.
#         Silence-on-failure is the failure mode the whole thread was opened to end (msg-1370 §1).
#   I-3 — the composer is invoked ONCE per (project/thread_id, signature) stop. The dedup is done
#         BEFORE the CLI is invoked, by consulting pending-decisions.json: same signature => cached
#         envelope, no CLI call. That is what makes the composer affordable at the sweep's cadence
#         (measured 08-20: the same signature straddled several ticks; naive dispatch would burn
#         one inference per tick).
#
# The pending-decisions.json shape is defined by DecisionRequestEnvelope.to_json (see
# src/spirrow_mindwire/decision_request/value_objects.py) — the wrapper never writes fields the
# Python side does not know about, so a reader can trust the shape end-to-end. The wrapper wraps
# each envelope in a row {signature; envelope; cached_at} so a future addition (renotify_count for
# S6', last_notified_at) can grow on the row without touching the envelope itself.

# The Discord notification budget. 2000 is the Discord single-message limit; the truncation ladder
# below reserves a small margin for the tail marker so the ladder cannot itself overflow.
$DecisionMessageDiscordBudget = 1950

# Bounded tail for the composer input (I-4). S2 does not fetch the tail bodies — the stub does not
# need them and S3 lands the tail-fetching path with the real composer. Keeping the bound here (as
# opposed to inlined in Get-DecisionEnvelope) means the config lever is in one place when S3 wires
# it in.
$DecisionComposerTailLimit = 5

# How long the wrapper waits for the CLI. On timeout the wrapper KILLS the process and returns
# $null — I-2 says a stuck composer must never delay the raw ping.
#
# D-57 (Tier-C, 2026-09-15) sets this by rule, not by argument: **the longest elapsed on record
# for a run that SUCCEEDED, plus buffer**, revised upward whenever a longer successful run is
# measured. 240s = the 153,183 ms A-19 rev2 v3 run + ~57%. A run that TIMED OUT never sets the
# ceiling — it is not evidence about how long the work takes.
#
# Why the rule leans generous: this service has no users waiting on it. Too high costs a slower
# fallback to the raw ping on a rare failure; too low costs the composed question on a perfectly
# good run. Composer failure fails open through I-2 either way, and the measured 8-11h human
# response latency dwarfs any value in this range.
#
# History: 30s -> 60s (D-45, after A-18 measured 33,812 ms) -> 240s. D-45 clause 4 told the
# implementer to report rather than raise; that report was the v2 prompt producing
# composer_status=timeout at 60s on a live thread, and D-57 is Tier-C's answer to it.
#
# The three sites (this constant, the Python DEFAULT_TIMEOUT_SECONDS, and the CLI's
# --timeout-seconds default) MUST stay in sync.
$DecisionComposerTimeoutSeconds = 240

# The default composer backend when the env var is unset. S1/S2 ships 'stub'; S3 will ship
# 'claude-code' and flip the default from a config change, not a code edit.
$DecisionComposerBackend = if ($env:MINDWIRE_DECISION_COMPOSER_BACKEND) {
    $env:MINDWIRE_DECISION_COMPOSER_BACKEND
} else { 'stub' }

# The persona label the composer records into the envelope (I-5: MUST NOT be one of the design
# roster names Bohr / Heisenberg / Einstein). The Python side has its own default; this only makes
# the identity a config knob on the deploy side.
$DecisionComposerIdentity = if ($env:MINDWIRE_DECISION_COMPOSER_IDENTITY) {
    $env:MINDWIRE_DECISION_COMPOSER_IDENTITY
} else { 'Composer' }

# Dashboard base URL for D-29 (the link always survives the truncation ladder). Resolved from
# ``MINDWIRE_DECISION_DASHBOARD_URL`` (env). The env is **required** — unset raises a loud
# PowerShell `throw` at init time. There is no in-code fallback (ADR-2026-09-18-22 D-1):
#
#   (i) the hard-coded fallback that used to live here landed a tailnet MagicDNS FQDN + port into
#       the public source repository (T-public-repo-carries-real-infra-values Bohr msg-2734 §5.1),
#       and that value class is one the registry hook does not detect;
#   (ii) if the env is unset the material PUT and the human-facing Discord link both target the
#        wrong place. The PUT is fail-open (D-4, D-34) so it swallows a 1-line log, but the
#        Discord link is not — a human clicks it and hits 404 / dead host, silently believing the
#        material is stored somewhere it never landed. Loud fail at init > silent misroute.
#
# D-1's invariant scope is disjoint from D-4's material-side fail-open: D-1 covers deploy-time
# config errors (deploy not complete), D-4 covers runtime material-service outages (magickit down,
# network partition). The two are subject-disjoint and both hold at once (ADR-22 D-4 invariant
# scope paragraph).
#
# Path composition (`/dashboard/decisions/<project>/<thread>` for the human link,
# `/v1/decisions/<project>/<thread>/material` for the magickit PUT) lives in New-DecisionLink /
# New-MaterialUrl below — a URL-shape change is one edit in one place, not a search across the
# wrapper.
if (-not $env:MINDWIRE_DECISION_DASHBOARD_URL) {
    throw "MINDWIRE_DECISION_DASHBOARD_URL is not set. Resolve the decision-material dashboard " +
          "base URL from [[platform:infra-registry]] and set it in the environment before " +
          "launching the scheduled sweep. There is no in-code default (ADR-2026-09-18-22 D-1 — " +
          "fail-fast to prevent silent misroute of the human-facing Discord link, which is not " +
          "covered by the D-4 fail-open that shields material PUTs; T-public-repo-carries-real-" +
          "infra-values msg-2734 §5.1 for the underlying repo-visibility rationale)."
}
$DecisionDashboardBaseUrl = $env:MINDWIRE_DECISION_DASHBOARD_URL.TrimEnd('/')

# --- decision-material push (T-decision-material-push, msg-1445) -------------------------------
# The material push (mindwire composer → magickit `/v1/decisions/.../material`) shares a base URL,
# a {project}/{thread_id} encoding, and a dedup predicate with the human-facing Discord link. The
# functions below hold I-17: the link in the notification and the PUT target are BUILT FROM THE SAME
# VARIABLES, in one place. A second independent assembly would let the human open page X while the
# material lands at Y and the page correctly shows "material absent" — the exact split the composer
# was written to close.
#
# Wire measurements and the derived direct-request / no-proxy decision live in the composer thread
# (msg-1445 §6); this wrapper does not re-carry the measurement fixtures (host FQDN, RTT,
# squid-403 detail). The two facts this file actually needs from that measurement — a ~190 ms RTT
# ceiling and "do not route this call through the notification proxy" — are re-stated where the
# code enforces them below (the $DecisionMaterialTimeoutSeconds comment and the Invoke-MaterialPut
# proxy note).
#
# The push is fail-open (D-34, msg-1443 §3): every failure — HTTP 4xx/5xx, TLS, DNS, connect refused,
# timeout — writes ONE log line and returns to the caller. The notification then fires REGARDLESS
# of the PUT's fate. A material-side outage must not turn into a notification-side outage; that
# would trade an easy-to-see problem (dashboard says "material not stored") for the exact problem
# the composer exists to end (nobody knows they are being asked).

# How long the wrapper waits for the material PUT. Kept small (10 s) because a slow PUT would delay
# the notification that follows; the notification is the "someone is being asked" signal and must
# not wait on the material store. Measured RTT (msg-1445 §6): ~190 ms round trip for a fresh
# connection — a ceiling of 10 s allows for a 50× stall before the wrapper gives up and moves on. If a live
# measurement ever comes back over 2 s, that is the signal that the assumption behind this constant
# is wrong; raise the alarm before raising the ceiling.
$DecisionMaterialTimeoutSeconds = 10

# Build the URL a human will open in Discord. Same {project}/{thread_id} encoding as the PUT target;
# see New-MaterialUrl. The single source of truth for the D-29 dashboard link.
function New-DecisionLink {
    param([string]$Project, [string]$ThreadId)
    $encodedProject = [uri]::EscapeDataString($Project)
    $encodedThread = [uri]::EscapeDataString($ThreadId)
    return "$DecisionDashboardBaseUrl/dashboard/decisions/$encodedProject/$encodedThread"
}

# Build the URL the wrapper PUTs the material to. Uses the SAME base URL and the SAME
# EscapeDataString call as New-DecisionLink; the two must never diverge (I-17). If a future
# environment splits the material API off onto a different host, the split is one variable
# (add a `$DecisionMaterialBaseUrl` env override here), not two independent assemblies.
function New-MaterialUrl {
    param([string]$Project, [string]$ThreadId)
    $encodedProject = [uri]::EscapeDataString($Project)
    $encodedThread = [uri]::EscapeDataString($ThreadId)
    return "$DecisionDashboardBaseUrl/v1/decisions/$encodedProject/$encodedThread/material"
}

# The SEAM the tests override. Isolated for the same reason Invoke-ComposerCli is: a real HTTP
# request cannot run inside pytest / Test-DecisionComposerWiring, and reaching for the network from
# inside the higher-level Push-DecisionMaterial would make its unit-test coverage impossible.
#
# Return shape mirrors the composer's: `@{ ok=$bool; status=$int|$null; body=$string|$null;
# elapsed_ms=$int; error=$string|$null }`. Never throws — the caller (Push-DecisionMaterial) is
# fail-open by design, and any exception escaping this seam is a wiring bug, not a runtime failure
# the caller should handle.
function Invoke-MaterialPut {
    param(
        [string]$Url,
        [string]$BodyJson,
        [int]$TimeoutSec = $DecisionMaterialTimeoutSeconds
    )
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    try {
        # UTF-8 bytes on purpose: the body carries Japanese and .NET's default encoding on this host
        # is not UTF-8. Same pattern as Send-Notification below.
        $bytes = [System.Text.Encoding]::UTF8.GetBytes($BodyJson)
        # -SkipHttpErrorCheck so a 4xx / 5xx returns a response object instead of throwing — the
        # caller wants to log the status code, not a "The remote server returned an error" wrapper.
        # Not routed through $notifyProxy: msg-1445 §6 confirmed the tailnet host is reachable
        # directly and the notification proxy denies the tunnel. Keep this call OUT of the proxy path.
        $resp = Invoke-WebRequest -Uri $Url -Method Put `
            -ContentType 'application/json; charset=utf-8' `
            -Body $bytes -TimeoutSec $TimeoutSec `
            -SkipHttpErrorCheck -ErrorAction Stop
        $sw.Stop()
        $status = [int]$resp.StatusCode
        $body = if ($resp.Content) { "$($resp.Content)" } else { '' }
        $ok = ($status -ge 200 -and $status -lt 300)
        return @{
            ok = $ok
            status = $status
            body = $body
            elapsed_ms = [int]$sw.ElapsedMilliseconds
            error = if ($ok) { $null } else { "HTTP $status" }
        }
    }
    catch {
        $sw.Stop()
        return @{
            ok = $false
            status = $null
            body = $null
            elapsed_ms = [int]$sw.ElapsedMilliseconds
            error = "$($_.Exception.GetType().Name): $($_.Exception.Message)"
        }
    }
}

# The `jev` object of the material PUT for the head the composer read (T-decider-conductor-hook
# 2e-2b-2, Bohr msg-8616 against magickit#109). A SEAM, like Invoke-MaterialPut: the tests override
# it so Push-DecisionMaterial's unit tests never shell out.
#
# Asks scripts/jev_material.py, which owns the mapping (spirrow_mindwire.decider.annotation.
# jev_material) and the join on (project, thread_id, head). Looked up at push time, not carried on
# the parked-humans rows: the PUT is sent from the sweep loop right after the Conductor run, and
# that probe runs later, for the digest. The Conductor has already written the annotation by then.
#
# Returns @{ jev = <PSCustomObject>|$null; error = $string|$null }. Never throws. The object is
# returned as the script printed it: the wrapper does not validate or strip it (msg-6648 — a
# stripped-and-resent body would mask the defect; magickit's 400 and the push log line show it).
function Get-JevMaterial {
    param([string]$Project, [string]$ThreadId, [string]$HeadMsgId)
    $jevScript = Join-Path $repoRoot "scripts\jev_material.py"
    $annPath = Get-Variable -Name tiercAnnotationsPath -ValueOnly -ErrorAction SilentlyContinue
    if (-not $annPath) { $annPath = 'tierc_annotations.absent.jsonl' }
    try {
        $r = Invoke-BoundedUvProbe -Label "jev-material-$Project" -TimeoutSeconds $JevMaterialProbeTimeoutSeconds `
            -Arguments @($jevScript, '--annotations', "$annPath", '--project', $Project,
                '--thread-id', $ThreadId, '--head-msg-id', $HeadMsgId)
    }
    catch { return @{ jev = $null; error = "invocation failed: $($_.Exception.Message)" } }
    if (-not $r.ok) {
        $why = if ($r.timedOut) { 'timed out' } elseif ($r.error) { "$($r.error)" } else { "exit $($r.code)" }
        $tail = (ConvertTo-SingleLogLine "$($r.stderr)").Trim()
        if ($tail.Length -gt 120) { $tail = $tail.Substring(0, 120) + '…' }
        if ($tail) { $why = "$why — $tail" }
        return @{ jev = $null; error = $why }
    }
    try { $obj = "$($r.stdout)" | ConvertFrom-Json -ErrorAction Stop }
    catch { return @{ jev = $null; error = 'output unparseable' } }
    if ($null -eq $obj -or -not ($obj.PSObject.Properties.Name -contains 'jev')) {
        return @{ jev = $null; error = 'output has no jev key' }
    }
    return @{ jev = $obj.jev; error = $null }
}

# Read one named field off an envelope-shaped object, returning $null on absence. Handles BOTH the
# JSON-loaded shape (PSCustomObject; all wrapper-facing production envelopes come from
# `ConvertFrom-Json` in Invoke-ComposerCli) AND the freshly-written / test-authored shape
# (hashtable or [ordered]@{}). The two shapes are exchangeable in the sweep — a value written into
# a state map as a hashtable and later re-read from disk comes back as a PSCustomObject — so any
# reader that only understands one of them silently drops fields for the other. That drop is exactly
# the bug PR #171 pre-merge review flagged: `.PSObject.Properties.Name` on a hashtable returns
# ["Count","IsFixedSize","IsReadOnly","Keys","SyncRoot",…] (properties of the hashtable OBJECT, not
# its keys), so a `-contains 'question'` check on a hashtable envelope returns $false and the PUT
# body ships without the material fields. `IDictionary` covers both `[hashtable]` and
# `[System.Collections.Specialized.OrderedDictionary]` (`[ordered]@{}`).
function Get-EnvelopeField {
    param($Object, [string]$Name)
    if ($null -eq $Object) { return $null }
    if ($Object -is [System.Collections.IDictionary]) {
        if ($Object.Contains($Name)) { return $Object[$Name] }
        return $null
    }
    if ($Object.PSObject.Properties.Name -contains $Name) { return $Object.$Name }
    return $null
}

# Extract the head msg id the composer *actually read* (see cli.py: `extras.head_msg_id_read`).
# Duck-types both the freshly-written hashtable shape and the JSON-loaded PSCustomObject shape,
# same as Get-CachedDecision.
#
# DM-4 forbids fallback to `last_msg_id` (which is the conductor stop line, not what the composer
# read). If `head_msg_id_read` is missing, this returns $null and the caller (Push-DecisionMaterial)
# SKIPS the PUT — "material absent" (J-absent) is the safe display, "read from something we did not
# read" would defeat the receiver's freshness check.
function Get-ComposerReadHead {
    param($Envelope)
    $extras = Get-EnvelopeField -Object $Envelope -Name 'extras'
    $val = Get-EnvelopeField -Object $extras -Name 'head_msg_id_read'
    if (-not $val) { return $null }
    return "$val"
}

# The parked-lane fields of the material PUT body, read from the envelope's extras (cli.py
# `_parked_lane_extras`; T-decision-material-parked-lane-push, Bohr msg-6236 §3). Returns an
# ordered dictionary holding only the keys to send; an empty one sends none.
#
#   parked_lane / operator_task — strings; sent when `-not [string]::IsNullOrEmpty`, the same
#     guard as stop_reason (never `if ($x)`: the string "0" is falsy in PowerShell).
#   protocol_violation — extras is dict[str, str], so it arrives as the STRING "true"/"false".
#     `[bool]"false"` is $true (any non-empty string is), so a cast — or IsNullOrEmpty, or
#     `if ($pv)` — would turn a false into a true or drop it. It is mapped explicitly: "true" ->
#     $true, "false" -> $false, anything else (including $null / "" / "yes") -> $null, and the key
#     is sent only when `$null -ne $pv`. An absent key is NULL on the receiver, which the board
#     shows as a decision (magickit D7) — the safe side. `$false` in the body goes through
#     ConvertTo-Json as the literal `false`, which magickit stores distinctly from NULL.
function Get-ParkedLaneFields {
    param($Envelope)
    $out = [ordered]@{}
    $extras = Get-EnvelopeField -Object $Envelope -Name 'extras'
    if ($null -eq $extras) { return $out }
    $lane = Get-EnvelopeField -Object $extras -Name 'parked_lane'
    if (-not [string]::IsNullOrEmpty($lane)) { $out['parked_lane'] = "$lane" }
    $task = Get-EnvelopeField -Object $extras -Name 'operator_task'
    if (-not [string]::IsNullOrEmpty($task)) { $out['operator_task'] = "$task" }
    $raw = Get-EnvelopeField -Object $extras -Name 'protocol_violation'
    $pv = $null
    if ($raw -is [string]) {
        if ($raw -ceq 'true') { $pv = $true }
        elseif ($raw -ceq 'false') { $pv = $false }
    }
    if ($null -ne $pv) { $out['protocol_violation'] = $pv }
    return $out
}

# The human-stop fields of the material PUT body, read from the envelope's extras (cli.py
# `_human_stop_extras`; magickit "判例による一次対応" §C). Returns an ordered dictionary holding only
# the keys to send; an empty one sends none, which is how every head was sent before: magickit
# stores NULL and drafts nothing from it.
#
#   human_stop — `already_reviewed` (the R6 note) or `guard_i_redirect` (the guard (i) relay).
#   human_stop_pr_ref — the PR ref on the R6 note's heading, only with `already_reviewed`.
#   Both are strings, sent when `-not [string]::IsNullOrEmpty` (never `if ($x)`, the "0" trap).
#   The values are not checked here: the CLI is their only writer, and magickit validates.
function Get-HumanStopFields {
    param($Envelope)
    $out = [ordered]@{}
    $extras = Get-EnvelopeField -Object $Envelope -Name 'extras'
    if ($null -eq $extras) { return $out }
    $kind = Get-EnvelopeField -Object $extras -Name 'human_stop'
    if (-not [string]::IsNullOrEmpty($kind)) { $out['human_stop'] = "$kind" }
    $ref = Get-EnvelopeField -Object $extras -Name 'human_stop_pr_ref'
    if (-not [string]::IsNullOrEmpty($ref)) { $out['human_stop_pr_ref'] = "$ref" }
    return $out
}

# The v2 Tier-C rule file hash for the material PUT body, read from the envelope's extras (cli.py
# `_rules_hash_extras`; T-material-put-sends-rules-hash, Bohr msg-9992 §3 / msg-9994). Returns
# @{ hash; note }:
#   hash — the string to send as `rules_hash`, or $null when extras carries none (or an empty one:
#          the IsNullOrEmpty guard, never `if ($x)`). With $null the key is LEFT OUT of the body,
#          never sent as null.
#   note — the token for the push log line: `rules_hash=<sha>` or `rules_hash=absent`, plus
#          ` (rules_hash_error: ...)` when the composer could not hash the file and
#          ` rules_snapshot=<saved|failed>` when it reported one. The `material push` line is the
#          "value B sent" source for Done-when (1); the snapshot file is secondary (Obj-1-1).
# A PUT without the key: magickit writes material with INSERT OR REPLACE on (project, thread_id),
# so an earlier `rules_hash` stored for that thread is cleared to NULL, not kept (same as `jev`
# below). That is right — a hash belongs to the head it was sent with, and labels copy it only
# when head_msg_id matches (S-1). Read from a local magickit checkout, not from production
# (Bohr msg-9994 Obj-1-3).
#
# T-material-put-sends-rules-list (Bohr msg-11053 §3 / msg-11055 §3') adds two fields:
#   rules      — the `rules=[{id, text}]` array for the body, or $null. Built from extras.rules_json
#                (the CLI's list, made from the same load as the hash) by ConvertFrom-RulesJson.
#                $null whenever hash is $null: magickit answers 400 to `rules` without `rules_hash`
#                (pinned by Test-DecisionComposerWiring.ps1 'rules_json without a hash -> no rules
#                key').
#   rules_note — `rules=sent(n=<count>)`, `rules=absent`, or `rules=dropped (<why>)` for the log
#                line. Kept apart from `note` because a rejected first PUT rewrites it
#                (Push-DecisionMaterial). `rules=sent(n=6)` is the Done-when 2 log source.
function Get-RulesHashField {
    param($Envelope)
    $extras = Get-EnvelopeField -Object $Envelope -Name 'extras'
    $hash = Get-EnvelopeField -Object $extras -Name 'rules_hash'
    $err = Get-EnvelopeField -Object $extras -Name 'rules_hash_error'
    $snap = Get-EnvelopeField -Object $extras -Name 'rules_snapshot'
    $out = @{ hash = $null; rules = $null; note = 'rules_hash=absent'; rules_note = 'rules=absent' }
    if (-not [string]::IsNullOrEmpty($hash)) {
        $out.hash = "$hash"
        $out.note = "rules_hash=$hash"
    }
    if (-not [string]::IsNullOrEmpty($err)) { $out.note += " (rules_hash_error: $err)" }
    if (-not [string]::IsNullOrEmpty($snap)) { $out.note += " rules_snapshot=$snap" }
    # T-tierc-rules-source-in-spirrow-docs (Bohr msg-11809 §2 / Obj-1-2): the spirrow-docs commit
    # of the version on the PUT, and whether it is the version Jev judged with (`judged`) or one
    # read at PUT time because no judgement exists (`fetched`). Log line only — the PUT body is
    # unchanged. Read by deploy_facts_server._push_fields.
    $commit = Get-EnvelopeField -Object $extras -Name 'rules_commit'
    $origin = Get-EnvelopeField -Object $extras -Name 'rules_origin'
    if (-not [string]::IsNullOrEmpty($commit)) { $out.note += " rules_commit=$commit" }
    if (-not [string]::IsNullOrEmpty($origin)) { $out.note += " rules_origin=$origin" }

    $listJson = Get-EnvelopeField -Object $extras -Name 'rules_json'
    $listErr = Get-EnvelopeField -Object $extras -Name 'rules_list_error'
    if (-not [string]::IsNullOrEmpty($listErr)) {
        $out.rules_note = "rules=dropped ($listErr)"
    }
    elseif ($null -ne $listJson -and -not ($listJson -is [string] -and $listJson.Length -eq 0)) {
        if ($null -eq $out.hash) {
            $out.rules_note = 'rules=dropped (wrapper: no rules_hash)'
        }
        else {
            $conv = ConvertFrom-RulesJson -Json $listJson
            if ($null -ne $conv.rules) {
                $out.rules = $conv.rules
                $out.rules_note = "rules=sent(n=$($conv.rules.Count))"
            }
            else {
                $out.rules_note = "rules=dropped (wrapper: $($conv.error))"
            }
        }
    }
    return $out
}

# extras.rules_json -> the body's `rules` array (Bohr msg-11055 §3'). The full receiver check is
# on the Python side (validate_rules_catalog); this only confirms the JSON survived the trip, and
# it checks each type BEFORE rebuilding, never after a "$x" cast (Einstein Obj-1-2). Stages, in
# order: the value is a string whose first non-blank character is `[` (top level is an array,
# checked before parsing, so no reliance on -NoEnumerate), it parses, it has 1..50 items, each item
# is an object whose `id` and `text` are non-blank strings. Only then is each item rebuilt as
# [ordered]@{ id; text }, which drops every other key.
# Returns @{ rules = <object[]>|$null; error = <stage: why>|$null }. Never throws.
# Every stage's refusal is pinned in Test-DecisionComposerWiring.ps1 ('ConvertFrom-RulesJson ...').
function ConvertFrom-RulesJson {
    param($Json)
    if (-not ($Json -is [string])) { return @{ rules = $null; error = "not a string ($($Json.GetType().Name))" } }
    if (-not $Json.TrimStart().StartsWith('[')) { return @{ rules = $null; error = 'top level is not an array' } }
    try { $items = @($Json | ConvertFrom-Json -ErrorAction Stop) }
    catch { return @{ rules = $null; error = "unparseable ($($_.Exception.Message))" } }
    if ($items.Count -lt 1 -or $items.Count -gt 50) {
        return @{ rules = $null; error = "$($items.Count) items (want 1..50)" }
    }
    $list = New-Object System.Collections.Generic.List[object]
    for ($i = 0; $i -lt $items.Count; $i++) {
        $it = $items[$i]
        if (-not ($it -is [System.Management.Automation.PSCustomObject])) {
            return @{ rules = $null; error = "item $i is not an object" }
        }
        $idProp = $it.PSObject.Properties['id']
        $textProp = $it.PSObject.Properties['text']
        $id = if ($null -ne $idProp) { $idProp.Value } else { $null }
        $text = if ($null -ne $textProp) { $textProp.Value } else { $null }
        if (-not ($id -is [string]) -or [string]::IsNullOrWhiteSpace($id)) {
            return @{ rules = $null; error = "item $i id is not a non-blank string" }
        }
        if (-not ($text -is [string]) -or [string]::IsNullOrWhiteSpace($text)) {
            return @{ rules = $null; error = "item $i text is not a non-blank string" }
        }
        $list.Add([ordered]@{ id = $id; text = $text })
    }
    return @{ rules = $list.ToArray(); error = $null }
}

# The spawnability map for the material PUT's `spawn_blocked` (T-decision-material-carries-spawn-
# blocked, Bohr msg-11446 §3 / msg-11448 §3, Einstein go). The map is built in Python
# (cli.py `_spawn_blocked_extras`: the Conductor's own embodiment table and `blocked_embodiment`
# rule); the wrapper only carries it. Returns @{ map; note }:
#   map  — an [ordered] dictionary for the body, or $null. `{}` is a real value ("nobody is
#          blocked") and IS sent; $null means the key is LEFT OUT of the body, never sent as null,
#          and the receiver reads that as "not determined".
#   note — the push log token: `spawn_blocked=sent(n=<count>)`, `spawn_blocked=absent` (plus
#          ` (spawn_blocked_error: ...)` when the CLI could not build the map), or
#          `spawn_blocked=dropped (wrapper: <why>)`.
# The checks below are a pre-filter for the log, not a copy of the receiver's validation: they
# are not claimed to match it, so a 400 caused by `spawn_blocked` is still possible. Such a
# refusal is NOT retried without the field (same as `jev`): it ends as an ordinary failed PUT
# (`put_http_400`, outcome 'missing'). Stages, in order: a string whose first non-blank character
# is `{`, it parses, every key is a non-blank string and every value a non-blank string. Only then
# is it rebuilt as [ordered]@{}, keys in the CLI's order. Never throws. Each case is pinned in
# Test-DecisionComposerWiring.ps1 ('spawn_blocked ...').
function Get-SpawnBlockedField {
    param($Envelope)
    $extras = Get-EnvelopeField -Object $Envelope -Name 'extras'
    $json = Get-EnvelopeField -Object $extras -Name 'spawn_blocked_json'
    $err = Get-EnvelopeField -Object $extras -Name 'spawn_blocked_error'
    if ($null -eq $json) {
        $note = 'spawn_blocked=absent'
        if (-not [string]::IsNullOrEmpty($err)) { $note += " (spawn_blocked_error: $err)" }
        return @{ map = $null; note = $note }
    }
    if (-not ($json -is [string])) {
        return @{ map = $null; note = "spawn_blocked=dropped (wrapper: not a string ($($json.GetType().Name)))" }
    }
    if (-not $json.TrimStart().StartsWith('{')) {
        return @{ map = $null; note = 'spawn_blocked=dropped (wrapper: top level is not an object)' }
    }
    try { $obj = $json | ConvertFrom-Json -ErrorAction Stop }
    catch { return @{ map = $null; note = "spawn_blocked=dropped (wrapper: unparseable ($($_.Exception.Message)))" } }
    if (-not ($obj -is [System.Management.Automation.PSCustomObject])) {
        return @{ map = $null; note = 'spawn_blocked=dropped (wrapper: top level is not an object)' }
    }
    $map = [ordered]@{}
    foreach ($prop in $obj.PSObject.Properties) {
        if ([string]::IsNullOrWhiteSpace($prop.Name)) {
            return @{ map = $null; note = 'spawn_blocked=dropped (wrapper: a key is blank)' }
        }
        if (-not ($prop.Value -is [string]) -or [string]::IsNullOrWhiteSpace($prop.Value)) {
            return @{ map = $null; note = "spawn_blocked=dropped (wrapper: value of $($prop.Name) is not a non-blank string)" }
        }
        $map[$prop.Name] = $prop.Value
    }
    return @{ map = $map; note = "spawn_blocked=sent(n=$($map.Count))" }
}

# Whether a failed material PUT was the receiver refusing the `rules` list (Bohr msg-11055 §4'):
# HTTP 409 whose body names RuleCatalogConflict, or HTTP 400 whose body names
# InvalidMaterialPayload. Returns that code, or $null for any other failure (other 4xx bodies, 5xx,
# transport errors). Pinned in Test-DecisionComposerWiring.ps1 ('no retry: ...').
function Get-RulesRejectionCode {
    param($Result)
    if ($null -eq $Result -or $Result.ok -or $null -eq $Result.status) { return $null }
    $text = if ($null -ne $Result.body) { "$($Result.body)" } else { '' }
    if ([int]$Result.status -eq 409 -and $text.Contains('RuleCatalogConflict')) { return 'RuleCatalogConflict' }
    if ([int]$Result.status -eq 400 -and $text.Contains('InvalidMaterialPayload')) { return 'InvalidMaterialPayload' }
    return $null
}

# Push the composer's material to magickit's `/v1/decisions/{project}/{thread_id}/material`.
# Never throws, never blocks the notification path.
#
# Returns @{ outcome; reason; put } (T-composer-entrypoint-missing-drops-decision-cards D-3):
#   outcome = 'suppressed' — same signature as the last alert (DM-3); nothing attempted.
#             'pushed'     — the PUT returned ok.
#             'missing'    — a parked decision whose material did NOT reach magickit: no envelope
#                            (composer failed), any of the three skip branches, or a failed PUT.
#   reason  = a short machine-greppable cause for 'missing' (composer_failed / composer_status=X /
#             no_head_msg_id_read[: tail_fetch_error] / no_output / put_http_N / put_error).
#   put     = the raw Invoke-MaterialPut result when a PUT was attempted, else $null.
# Before D-3 the caller ignored the outcome (D-34: the notification body did not branch on the PUT).
# D-3 amends that on one point only: on 'missing' the caller prepends a ⚠ line to the SAME
# notification, because six skips on 2026-10-04 went unseen while the notifications themselves
# were delivered. The PUT stays fail-open: the notification still fires on every outcome.
#
# Log lines (DM-5, msg-1445 §3): every branch produces exactly one line and calls Confirm-
# LogWorthKeeping so nothing gets dropped by the idle-tick collapse. Textually pinned so an
# operator grep can tell success from a skip from a failure.
# The switch for PR-3 of T-discretion-precedents-inject-into-role-turns (design rev.3 Obj-2-2,
# Bohr msg-11555; Einstein go msg-11983): `MINDWIRE_MATERIAL_PUT_OPERATOR_WORK=on` turns on both
#   * the decision-material PUT on an `operator_work_to_human` stop (Push-OperatorWorkMaterial), and
#   * `precedents_hash` on every decision-material PUT (Get-PrecedentsHashField).
# Any other value (unset included) is OFF, and OFF sends exactly what was sent before this change:
# no operator-work PUT, no precedents key, and the same push log lines. Pinned in
# tests/Test-DecisionComposerWiring.ps1 ('(f) ... switch off' and '(p) ... switch off').
# Turn it on only after magickit's A-6 (operator_task) and B-6 (precedents_hash) receiving contract
# is merged AND deployed; check deploy_history first (msg-11555).
function Test-MaterialPutOperatorWork {
    return ("$env:MINDWIRE_MATERIAL_PUT_OPERATOR_WORK".Trim().ToLowerInvariant() -eq 'on')
}

# `precedents_hash` for a material PUT body, read from the precedents keys the Python side copied
# off the head's marker (cli.py `_precedents_extras`, operator_material.py). Returns @{ hash; note }:
#   hash -- the value to send, or $null to leave the key out (never sent as null).
#   note -- the push-log token: `precedents_hash=sent`, `precedents_hash=absent (state=<s>)` (the
#           head's marker had no hash; `no_marker` when it had no marker), or
#           `precedents_hash=withheld (local: ...)` when the marker's hash is not the form magickit
#           B-6 accepts (`^pv1:[0-9a-f]{64}$`, a 400 otherwise, which would drop the whole material).
#           Since PR-4 a turn whose precedents came from magickit carries magickit's B-5 `pv1:`
#           set hash and it is sent; an older marker's bare 64-hex hash is withheld. The note says
#           `local` because the refusal is ours, not magickit's (Einstein msg-11983).
# Pinned in tests/Test-DecisionComposerWiring.ps1 ('(p) Get-PrecedentsHashField').
function Get-PrecedentsHashField {
    param($Fields)
    $state = Get-EnvelopeField -Object $Fields -Name 'precedents_state'
    $hash = Get-EnvelopeField -Object $Fields -Name 'precedents_hash'
    if ([string]::IsNullOrEmpty($hash)) {
        $s = if ([string]::IsNullOrEmpty($state)) { 'no_marker' } else { "$state" }
        return @{ hash = $null; note = "precedents_hash=absent (state=$s)" }
    }
    if ("$hash" -cmatch '\Apv1:[0-9a-f]{64}\z') { return @{ hash = "$hash"; note = 'precedents_hash=sent' } }
    return @{ hash = $null; note = 'precedents_hash=withheld (local: not the pv1 form magickit B-6 accepts)' }
}

# The operator-material lookup's stdout, read as the narrow protocol operator_material.py emits
# (PR #730 gate round 1 Obj-1-2, round 2 Obj-2-3): one JSON object carrying `fields` (an object
# whose values are strings or null) or `skip` (a string). A non-null `fields` wins and `skip` is
# then not read; with no usable `fields`, `skip` must be a string. Other top-level keys are
# ignored (round 3, Obj-3-3). No other value kinds are converted, so the wrapper maintains no
# general deserializer. System.Text.Json is used because pwsh's
# ConvertFrom-Json turns an ISO-8601-looking string into a [datetime] (-DateKind String exists only
# from pwsh 7.5); GetString() returns every value exactly as written. Returns
# @{ fields = <PSCustomObject>|$null; skip = $string|$null; error = $string|$null }. Never throws.
# Pinned in tests/Test-DecisionComposerWiring.ps1 ('real op: ...', incl. 'ISO timestamp task kept
# verbatim' and 'non-string field -> error') and
# tests/test_operator_material.py::test_iso_timestamp_task_reaches_the_wrapper_verbatim.
function ConvertFrom-OperatorMaterialJson {
    param([string]$Text)
    if ([string]::IsNullOrWhiteSpace($Text)) { return @{ fields = $null; skip = $null; error = 'output empty' } }
    try { $doc = [System.Text.Json.JsonDocument]::Parse($Text) }
    catch { return @{ fields = $null; skip = $null; error = 'output unparseable' } }
    try {
        $root = $doc.RootElement
        if ($root.ValueKind -ne 'Object') { return @{ fields = $null; skip = $null; error = 'output is not a JSON object' } }
        $f = [System.Text.Json.JsonElement]::new()
        if ($root.TryGetProperty('fields', [ref]$f) -and $f.ValueKind -ne 'Null') {
            if ($f.ValueKind -ne 'Object') { return @{ fields = $null; skip = $null; error = 'fields is not a JSON object' } }
            $o = [ordered]@{}
            foreach ($p in $f.EnumerateObject()) {
                switch ($p.Value.ValueKind) {
                    'String' { $o[$p.Name] = $p.Value.GetString() }
                    'Null' { $o[$p.Name] = $null }
                    default { return @{ fields = $null; skip = $null; error = "fields.$($p.Name) is not a string" } }
                }
            }
            return @{ fields = [PSCustomObject]$o; skip = $null; error = $null }
        }
        $k = [System.Text.Json.JsonElement]::new()
        if ($root.TryGetProperty('skip', [ref]$k)) {
            if ($k.ValueKind -ne 'String') { return @{ fields = $null; skip = $null; error = 'skip is not a string' } }
            return @{ fields = $null; skip = $k.GetString(); error = $null }
        }
        return @{ fields = $null; skip = $null; error = 'output has neither fields nor skip' }
    }
    # A value can pass Parse and still fail to decode (an escaped unpaired surrogate such as
    # "\uD800" throws in GetString()); that is unparseable output too (PR #730 gate round 3,
    # Obj-3-2). Pinned in tests/Test-DecisionComposerWiring.ps1 ('real op: unpaired surrogate').
    catch { return @{ fields = $null; skip = $null; error = 'output unparseable' } }
    finally { $doc.Dispose() }
}

# One physical log line from text that may carry line breaks (a probe's stderr traceback, an
# exception message, a transport error): CR, LF, NEL, LS and PS runs become one space, so each
# outcome of Push-OperatorWorkMaterial stays ONE line (PR #730 gate round 2, Obj-2-1). Pinned in
# tests/Test-DecisionComposerWiring.ps1 ('one line: ...').
function ConvertTo-SingleLogLine {
    param([string]$Text)
    return ($Text -replace "[\r\n\u0085\u2028\u2029]+", ' ')
}

# The fields of an operator-work material PUT for the thread's current head. A SEAM, like
# Get-JevMaterial: the tests override it so Push-OperatorWorkMaterial never shells out.
# Asks spirrow_mindwire.decision_request.operator_material (its docstring is the contract). Returns
# @{ fields = <object>|$null; skip = $string|$null; error = $string|$null }. Never throws.
function Get-OperatorWorkMaterial {
    param([string]$Project, [string]$ThreadId)
    try {
        $r = Invoke-BoundedUvProbe -Label "operator-material-$Project" -TimeoutSeconds $OperatorMaterialProbeTimeoutSeconds `
            -Arguments @('-m', 'spirrow_mindwire.decision_request.operator_material',
                '--project', $Project, '--thread-id', $ThreadId)
    }
    catch { return @{ fields = $null; skip = $null; error = "invocation failed: $($_.Exception.Message)" } }
    if (-not $r.ok) {
        $why = if ($r.timedOut) { 'timed out' } elseif ($r.error) { "$($r.error)" } else { "exit $($r.code)" }
        $tail = (ConvertTo-SingleLogLine "$($r.stderr)").Trim()
        if ($tail.Length -gt 120) { $tail = $tail.Substring(0, 120) + '…' }
        if ($tail) { $why = "$why — $tail" }
        return @{ fields = $null; skip = $null; error = $why }
    }
    return ConvertFrom-OperatorMaterialJson -Text "$($r.stdout)"
}

# The decision-material PUT of an `operator_work_to_human` stop (PR-3, design rev.1 D-6 / rev.3
# Obj-2-2; magickit A-6). Called by Send-HumanParkAlert only while Test-MaterialPutOperatorWork is
# on. No composer: the body is `head_msg_id`, `parked_lane=operator_work`, `operator_task` (the
# HUMAN-TASK text exactly as the head carries it -- never cut, never excerpted) and, when
# Get-PrecedentsHashField allows it, `precedents_hash`. D2' (msg-5934) is amended for this PUT only:
# the Discord ping stays the raw fallback and the parked index keeps its 5 keys (W6).
#
# Same dedup predicate as the notification (DM-3). Fail-open like Push-DecisionMaterial: nothing
# here can stop the ping. Every outcome writes ONE log line, and the line says WHO stopped the PUT,
# so a refusal is only ever reported as magickit's when magickit answered (Einstein msg-11983):
#   outcome 'skipped'      -- `operator material push skipped (local): ...` -- we did not send: the
#                             head could not be read, the head now read is not work by hand, or
#                             it is not the head the stop is on ($ExpectedHeadId).
#   outcome 'put_error'    -- `operator material push FAILED (transport, no magickit response): ...`
#                             -- sent, but no HTTP answer came back (DNS, refused, timeout, TLS).
#   outcome 'rejected'     -- `operator material push REJECTED by magickit (HTTP 4xx): ...` --
#                             magickit answered 4xx. A task over A-6's 500 characters lands here: it
#                             is sent whole and magickit's 400 is the record; the line carries
#                             `operator_task_chars=<n>` (code points, as Python counts them).
#   outcome 'server_error' -- `operator material push FAILED (magickit answered HTTP 5xx): ...`.
#   outcome 'pushed'       -- `operator material push: ...`.
# No retry: the next signature (a new head) sends again; the same signature is deduped like the ping.
# Pinned in tests/Test-DecisionComposerWiring.ps1 ('(f2) ... switch on').
function Push-OperatorWorkMaterial {
    param(
        [hashtable]$NotifyState,
        [string]$Key,
        [string]$Signature,
        [string]$Project,
        [string]$ThreadId,
        # The head the stop (and so the ping and $Signature) describes. The lookup reads the head
        # again; if that is a different message, even another work-by-hand one, the PUT is skipped
        # locally so the card can never describe a different head from the ping (PR #730 gate
        # round 1, Obj-1-1). Pinned in tests/Test-DecisionComposerWiring.ps1 ('head moved').
        [string]$ExpectedHeadId
    )
    if (Test-NotificationSuppressed -State $NotifyState -Key $Key -Signature $Signature) {
        return @{ outcome = 'suppressed'; reason = $null; put = $null }
    }
    $lookup = $null
    try { $lookup = Get-OperatorWorkMaterial -Project $Project -ThreadId $ThreadId }
    catch { $lookup = @{ fields = $null; skip = $null; error = "unhandled from Get-OperatorWorkMaterial: $($_.Exception.Message)" } }
    $fields = if ($null -ne $lookup) { $lookup.fields } else { $null }
    $head = Get-EnvelopeField -Object $fields -Name 'head_msg_id'
    $task = Get-EnvelopeField -Object $fields -Name 'operator_task'
    $lane = Get-EnvelopeField -Object $fields -Name 'parked_lane'
    $why = $null
    if ($null -eq $lookup) { $why = 'no lookup result' }
    elseif ($null -eq $fields) {
        $why = if (-not [string]::IsNullOrEmpty($lookup.skip)) { "$($lookup.skip)" } else { "head unreadable: $($lookup.error)" }
    }
    elseif ([string]::IsNullOrEmpty($head)) { $why = 'fields carry no head_msg_id' }
    elseif ([string]::IsNullOrEmpty($ExpectedHeadId)) { $why = "no expected head to compare with (read $head)" }
    elseif ("$head" -cne $ExpectedHeadId) { $why = "head moved: the stop is on $ExpectedHeadId, the lookup read $head" }
    elseif ("$lane" -cne 'operator_work') { $why = "fields carry parked_lane=$lane, not operator_work" }
    elseif ([string]::IsNullOrEmpty($task)) { $why = 'fields carry no operator_task' }
    if ($null -ne $why) {
        Confirm-LogWorthKeeping
        Write-Log (ConvertTo-SingleLogLine "operator material push skipped (local): $Key — $why")
        return @{ outcome = 'skipped'; reason = "local: $why"; put = $null }
    }

    $body = [ordered]@{
        head_msg_id   = "$head"
        parked_lane   = "$lane"
        operator_task = "$task"
    }
    $prec = Get-PrecedentsHashField -Fields $fields
    if ($null -ne $prec.hash) { $body['precedents_hash'] = $prec.hash }
    $bodyJson = $body | ConvertTo-Json -Depth 4 -Compress
    $url = New-MaterialUrl -Project $Project -ThreadId $ThreadId
    try { $result = Invoke-MaterialPut -Url $url -BodyJson $bodyJson }
    catch {
        $result = @{
            ok = $false; status = $null; body = $null; elapsed_ms = 0
            error = "unhandled from Invoke-MaterialPut: $($_.Exception.GetType().Name): $($_.Exception.Message)"
        }
    }
    $taskNote = "operator_task_chars=$(@("$task".EnumerateRunes()).Count)"
    Confirm-LogWorthKeeping
    if ($result.ok) {
        Write-Log (ConvertTo-SingleLogLine "operator material push: $Key head=$head $taskNote $($prec.note) ($($result.elapsed_ms) ms) url=$url")
        return @{ outcome = 'pushed'; reason = $null; put = $result }
    }
    if ($result.status) {
        $snippet = if ($result.body) {
            $flat = ($result.body -replace "\s+", ' ').Trim()
            if ($flat.Length -gt 120) { $flat.Substring(0, 120) + '…' } else { $flat }
        } else { '<no body>' }
        $code = [int]$result.status
        if ($code -ge 400 -and $code -lt 500) {
            Write-Log (ConvertTo-SingleLogLine "operator material push REJECTED by magickit (HTTP $code): $Key head=$head $taskNote $($prec.note) — $snippet — 通知は継続")
            return @{ outcome = 'rejected'; reason = "magickit_http_$code"; put = $result }
        }
        Write-Log (ConvertTo-SingleLogLine "operator material push FAILED (magickit answered HTTP $code): $Key head=$head $taskNote $($prec.note) — $snippet — 通知は継続")
        return @{ outcome = 'server_error'; reason = "magickit_http_$code"; put = $result }
    }
    Write-Log (ConvertTo-SingleLogLine "operator material push FAILED (transport, no magickit response): $Key head=$head $taskNote $($prec.note) — $($result.error) — 通知は継続")
    return @{ outcome = 'put_error'; reason = 'transport'; put = $result }
}

function Push-DecisionMaterial {
    param(
        [hashtable]$NotifyState,
        [string]$Key,
        [string]$Signature,
        [string]$Project,
        [string]$ThreadId,
        [string]$StopReason,
        $Envelope,
        # The stop line's detail= (T-naysayer-go-to-implementer-stalls-without-stop-record PR-A2
        # item 5). Written with stop_reason= right after the key on every `material push` line;
        # '-' when the stop line carried none (a line written before PR-A1).
        [string]$Detail = ''
    )
    $stopNote = "stop_reason=$(if ($StopReason) { $StopReason } else { '-' }) detail=$(if ($Detail) { $Detail } else { '-' })"

    # DM-3: same dedup predicate as the notification. A same-signature repeat tick must not
    # re-fire the PUT any more than it re-fires the notification. Without this gate the tick-
    # driven cadence would hammer the receiver with an unbounded PUT stream on every parked
    # thread — the YAGNI-rejected "retry queue" fallen in through the back door.
    if (Test-NotificationSuppressed -State $NotifyState -Key $Key -Signature $Signature) {
        # Silent-by-design: the same tick will also suppress the notification below, and we already
        # logged this same signature once. Adding another line would double the log volume on every
        # parked-thread tick.
        return @{ outcome = 'suppressed'; reason = $null; put = $null }
    }

    if ($null -eq $Envelope) {
        # No composer output at all — the wrapper will fire the raw ping. Do not PUT; there is
        # nothing to PUT. Still a decision with no material on the board (D-3).
        Confirm-LogWorthKeeping
        Write-Log "material push skipped: $Key $stopNote — composer が envelope を返さなかった ∴ 材料を送らない"
        return @{ outcome = 'missing'; reason = 'composer_failed'; put = $null }
    }

    # Every field access below goes through Get-EnvelopeField so a hashtable envelope (from a
    # freshly-written cache row) is read identically to a PSCustomObject envelope (from a JSON
    # round-trip). Reading these with `.PSObject.Properties.Name` on a hashtable silently returns
    # $false for every material key — PR #171 pre-merge review flagged exactly that regression on
    # this function's earlier version.
    $status = Get-EnvelopeField -Object $Envelope -Name 'composer_status'
    $status = if ($null -ne $status) { "$status" } else { $null }
    # DM-6: magickit's S5 slice §1.3 says a `composer_status != "ok"` PUT is rejected with 400 and
    # no partial save. Sending it produces a guaranteed 400 that does nothing useful. Skip cleanly.
    if ($status -and $status -ne 'ok') {
        Confirm-LogWorthKeeping
        Write-Log "material push skipped: $Key $stopNote — composer_status=$status ∴ 材料なし"
        return @{ outcome = 'missing'; reason = "composer_status=$status"; put = $null }
    }

    # DM-4 (I-16): the head msg id must be the one the composer *actually read*. If missing (e.g.
    # tail_fetch_error path), skip — do NOT fall back to `last_msg_id` (that would claim a head the
    # composer never observed, which the receiver cannot detect).
    $head = Get-ComposerReadHead -Envelope $Envelope
    if (-not $head) {
        Confirm-LogWorthKeeping
        Write-Log "material push skipped: $Key $stopNote — composer が読んだ head が不明 (extras.head_msg_id_read 無し) ∴ 材料を送らない (ページは J-absent)"
        # The composer records why it has no head (2026-10-04: `tail_fetch_error: ModuleNotFoundError:
        # No module named 'ulid'`). Carrying it into the reason is what makes the ⚠ line and the
        # digest row say what broke instead of only that something did.
        $why = 'no_head_msg_id_read'
        $tailErr = Get-EnvelopeField -Object (Get-EnvelopeField -Object $Envelope -Name 'extras') -Name 'tail_fetch_error'
        if (-not [string]::IsNullOrEmpty($tailErr)) { $why = "no_head_msg_id_read: $tailErr" }
        return @{ outcome = 'missing'; reason = $why; put = $null }
    }

    # Build the PUT body. Follows magickit's S5 slice §1.1 field table verbatim. All fields except
    # head_msg_id are optional; we send whatever the envelope carries.
    $output = Get-EnvelopeField -Object $Envelope -Name 'output'

    # DM-6 second half (msg-1445 §DM-6): "composer_status != ok / output 無しには PUT しない".
    # The Python-side value-object validator refuses to construct a DecisionRequestEnvelope with
    # composer_status=ok AND output=None (see value_objects.py post_init), so this branch fires
    # ONLY on a pathologically shaped envelope (hand-edit, corrupt JSON re-read, future-refactor
    # bug). Sending it anyway would either land on the receiver as a valid empty material
    # (making the page render J-fresh with an empty prompt, worse than J-absent) or produce a
    # 400 the sweep would then re-generate on every parked-thread tick until the signature
    # advances. DM-6's headline explicitly rules it out — the wrapper enforces both halves, not
    # just the composer_status half.
    if ($null -eq $output) {
        Confirm-LogWorthKeeping
        Write-Log "material push skipped: $Key $stopNote — envelope に output が無い (composer_status=ok だが output=null) ∴ 材料を送らない"
        return @{ outcome = 'missing'; reason = 'no_output'; put = $null }
    }

    # $output is guaranteed non-null here by the DM-6 guard above.
    $question             = Get-EnvelopeField -Object $output -Name 'question'
    $rawOptions           = Get-EnvelopeField -Object $output -Name 'options'
    $recommendation       = Get-EnvelopeField -Object $output -Name 'recommendation'
    $recommendationReason = Get-EnvelopeField -Object $output -Name 'recommendation_reason'
    $rawUnknowns          = Get-EnvelopeField -Object $output -Name 'unknowns'

    $options = if ($null -eq $rawOptions) { @() } else { @($rawOptions) }
    $unknowns = if ($null -eq $rawUnknowns) { @() } else { @($rawUnknowns) }

    $body = [ordered]@{
        head_msg_id     = $head
        signature       = $Signature
        composer_status = 'ok'
    }
    # Why the conductor stopped, as the bare StopReason token. magickit renders it on the
    # やること board card so a Tier-C decision and a `round_cap` anomaly stop looking alike
    # (magickit spec S5-decision-materials.md §1.1).
    #
    # It is also inside `$Signature` -- that string is "$reason:$last_msg" -- but the receiver
    # is forbidden to parse that field ("Magickit は parse しない", same §1.1). Sending the
    # reason as its own field is what lets the reader have it without reading our signature
    # format, which we are free to respell.
    #
    # Guarded with IsNullOrEmpty, not `if ($StopReason)`: same PowerShell trap the question /
    # recommendation lines below carry a comment about. No StopReason token is the string "0"
    # today, but the guard costs nothing and the next one might be.
    if (-not [string]::IsNullOrEmpty($StopReason)) { $body['stop_reason'] = "$StopReason" }
    # The board lane of the head the composer read (T-decision-material-parked-lane-push). The
    # extras -> body mapping lives in Get-ParkedLaneFields; read its comment before touching it.
    $parked = Get-ParkedLaneFields -Envelope $Envelope
    foreach ($k in $parked.Keys) { $body[$k] = $parked[$k] }
    # Which conductor stop the head is (R6 note / guard (i) relay), for magickit's drafts.
    # Get-HumanStopFields' comment says what an absent key means.
    $humanStop = Get-HumanStopFields -Envelope $Envelope
    foreach ($k in $humanStop.Keys) { $body[$k] = $humanStop[$k] }
    # The v2 rule file hash (T-material-put-sends-rules-hash). Get-RulesHashField's comment says
    # what an absent key means on the receiver.
    $rulesHash = Get-RulesHashField -Envelope $Envelope
    if ($null -ne $rulesHash.hash) { $body['rules_hash'] = $rulesHash.hash }
    # The rule list from the same load (T-material-put-sends-rules-list). [object[]] keeps a
    # one-rule list an array through ConvertTo-Json. Never set without rules_hash (see above).
    if ($null -ne $rulesHash.hash -and $null -ne $rulesHash.rules) { $body['rules'] = [object[]]@($rulesHash.rules) }
    $rulesNote = $rulesHash.rules_note
    # Who the Conductor will not spawn (T-decision-material-carries-spawn-blocked). Sent whenever
    # the CLI built a map, `{}` included; otherwise the key is left out ("not determined").
    # Get-SpawnBlockedField's comment says why a refusal of it is not retried.
    $spawnBlocked = Get-SpawnBlockedField -Envelope $Envelope
    if ($null -ne $spawnBlocked.map) { $body['spawn_blocked'] = $spawnBlocked.map }
    $spawnNote = $spawnBlocked.note
    # PR-3 (T-discretion-precedents-inject-into-role-turns): `precedents_hash`, only while the
    # switch is on. Off, neither the body nor the log line changes (Test-MaterialPutOperatorWork).
    if (Test-MaterialPutOperatorWork) {
        $prec = Get-PrecedentsHashField -Fields (Get-EnvelopeField -Object $Envelope -Name 'extras')
        if ($null -ne $prec.hash) { $body['precedents_hash'] = $prec.hash }
        $spawnNote = "$spawnNote $($prec.note)"
    }
    # PR #171 pre-merge review round 2: the guard here must NOT use `if ($x)`. PowerShell
    # evaluates the string literal `"0"` as $false under implicit boolean cast, so a composer
    # output where `question` or `recommendation` or `recommendation_reason` equals "0"
    # would be silently DROPPED from the PUT body — J-fresh would render an empty question,
    # or the recommendation card would vanish. `[string]::IsNullOrEmpty` treats "0" as a
    # non-empty string, which is what "present" actually means here. The Python composer's
    # own validator (`DecisionRequestOutput`) rejects empty / whitespace-only questions and
    # requires a non-empty reason when there is a recommendation, so we cannot silently lose
    # those on the wire.
    #
    # Note: `if (-not $head)` above is intentionally left alone — msg ids in this repo carry
    # the "msg-" prefix (e.g. "msg-2702"), so the string "0" is not a reachable value for a
    # head msg id. The trap applies where a payload string could plausibly BE "0".
    if (-not [string]::IsNullOrEmpty($question)) { $body['question'] = "$question" }
    if ($options.Count -gt 0) {
        $body['options'] = @($options | ForEach-Object {
            # Same duck-typing dance for each option element — a hashtable-authored envelope
            # will have hashtable options too, and stripping gain / loss to '' silently would
            # let J-fresh render option cards without the trade-off text the operator needs.
            $optId    = Get-EnvelopeField -Object $_ -Name 'id'
            $optLabel = Get-EnvelopeField -Object $_ -Name 'label'
            $optGain  = Get-EnvelopeField -Object $_ -Name 'gain'
            $optLoss  = Get-EnvelopeField -Object $_ -Name 'loss'
            [ordered]@{
                id    = "$optId"
                label = "$optLabel"
                gain  = if ($null -ne $optGain) { "$optGain" } else { '' }
                loss  = if ($null -ne $optLoss) { "$optLoss" } else { '' }
            }
        })
    }
    if (-not [string]::IsNullOrEmpty($recommendation)) { $body['recommendation'] = "$recommendation" }
    if (-not [string]::IsNullOrEmpty($recommendationReason)) { $body['recommendation_reason'] = "$recommendationReason" }
    if ($unknowns.Count -gt 0) { $body['unknowns'] = @($unknowns | ForEach-Object { "$_" }) }
    # 2e-2b-2 (Bohr msg-8616 §4/§5): Jev's annotation for exactly this head, display only on the
    # decision page. Sent only when there is one. Without it the key is left out, and magickit's
    # INSERT OR REPLACE then clears a `jev` stored for an earlier head, which is right: the page
    # must not show a p from another head. A failed lookup is the same absence (fail-open) and its
    # reason goes on the push log line. One push, no retry without `jev` (msg-6649).
    $jevLookup = $null
    try { $jevLookup = Get-JevMaterial -Project $Project -ThreadId $ThreadId -HeadMsgId $head }
    catch { $jevLookup = @{ jev = $null; error = "unhandled from Get-JevMaterial: $($_.Exception.Message)" } }
    $jevNote = 'jev=absent'
    if ($null -ne $jevLookup -and $null -ne $jevLookup.jev) {
        $body['jev'] = $jevLookup.jev
        $jevNote = 'jev=present'
    }
    elseif ($null -ne $jevLookup -and $jevLookup.error) {
        $jevNote = "jev=absent (lookup failed: $($jevLookup.error))"
    }

    $bodyJson = $body | ConvertTo-Json -Depth 6 -Compress
    $url = New-MaterialUrl -Project $Project -ThreadId $ThreadId
    $link = New-DecisionLink -Project $Project -ThreadId $ThreadId

    # Belt and braces (msg-1445 §DM-5): Invoke-MaterialPut already promises never to throw, but the
    # caller catches too so a wiring bug in the seam cannot sink the notification path. Fail-open
    # is the whole point of D-34; a single try-catch here is the physical barrier that makes it so.
    try {
        $result = Invoke-MaterialPut -Url $url -BodyJson $bodyJson
    }
    catch {
        $result = @{
            ok = $false; status = $null; body = $null; elapsed_ms = 0
            error = "unhandled from Invoke-MaterialPut: $($_.Exception.GetType().Name): $($_.Exception.Message)"
        }
    }
    Confirm-LogWorthKeeping
    # T-material-put-sends-rules-list (Bohr msg-11055 §4'): a 409 RuleCatalogConflict or a 400
    # InvalidMaterialPayload drops the WHOLE material, not just the list, so a PUT that carried
    # `rules` and got one of those two is sent again exactly once with only `rules` removed (every
    # other key, rules_hash, jev and spawn_blocked included, unchanged and in the same order). Unlike `jev`
    # (msg-6649, no retry), a refused list would otherwise lose the decision card. A 409 on the
    # FIRST put is the sign the catalog conversion drifted (TestRulesCatalogConversionPin); a
    # failure of the retry is an ordinary material PUT failure. Pinned in
    # Test-DecisionComposerWiring.ps1 ('retry: ...' / 'no retry: ...').
    $retryNote = $null
    $rejectCode = if ($body.Contains('rules')) { Get-RulesRejectionCode -Result $result } else { $null }
    if ($null -ne $rejectCode) {
        $firstStatus = $result.status
        $firstSnippet = if ($result.body) {
            $flat = ($result.body -replace "\s+", ' ').Trim()
            if ($flat.Length -gt 120) { $flat.Substring(0, 120) + '…' } else { $flat }
        } else { '<no body>' }
        Write-Log "material push FAILED (rules rejected: HTTP $firstStatus $rejectCode; retrying without rules): $Key $stopNote head=$head $jevNote $($rulesHash.note) $rulesNote $spawnNote — $firstSnippet"
        $body.Remove('rules')
        $bodyJson = $body | ConvertTo-Json -Depth 6 -Compress
        $rulesNote = "rules=dropped (first_put=http_$firstStatus/$rejectCode)"
        try {
            $result = Invoke-MaterialPut -Url $url -BodyJson $bodyJson
        }
        catch {
            $result = @{
                ok = $false; status = $null; body = $null; elapsed_ms = 0
                error = "unhandled from Invoke-MaterialPut: $($_.Exception.GetType().Name): $($_.Exception.Message)"
            }
        }
        if (-not $result.ok) {
            $retryNote = if ($result.status) { "retry=http_$($result.status)" } else { 'retry=error' }
        }
    }
    $rulesLog = if ($retryNote) { "$rulesNote $retryNote" } else { $rulesNote }
    if ($result.ok) {
        $replaced = 'unknown'
        if ($result.body) {
            try {
                $parsed = $result.body | ConvertFrom-Json -ErrorAction Stop
                if ($parsed.PSObject.Properties.Name -contains 'replaced') { $replaced = "$($parsed.replaced)" }
            }
            catch { }
        }
        Write-Log "material push: $Key $stopNote head=$head replaced=$replaced $jevNote $($rulesHash.note) $rulesLog $spawnNote ($($result.elapsed_ms) ms) url=$url link=$link"
    }
    elseif ($result.status) {
        $bodySnippet = if ($result.body) {
            $flat = ($result.body -replace "\s+", ' ').Trim()
            if ($flat.Length -gt 120) { $flat.Substring(0, 120) + '…' } else { $flat }
        } else { '<no body>' }
        Write-Log "material push FAILED (non-fatal): $Key $stopNote head=$head $jevNote $($rulesHash.note) $rulesLog $spawnNote — HTTP $($result.status) $bodySnippet — 通知は継続"
    }
    else {
        Write-Log "material push FAILED (non-fatal): $Key $stopNote head=$head $jevNote $($rulesHash.note) $rulesLog $spawnNote — $($result.error) — 通知は継続"
    }
    if ($result.ok) { return @{ outcome = 'pushed'; reason = $null; put = $result } }
    $why = if ($result.status) { "put_http_$($result.status)" } else { 'put_error' }
    return @{ outcome = 'missing'; reason = $why; put = $result }
}

# The composer's uv argument string (T-composer-entrypoint-missing-drops-decision-cards D-1').
#
# `run --no-sync python -m spirrow_mindwire.decision_request.cli`, NOT `run mindwire-compose-decision`:
#   * By entry-point name, uv resolved `mindwire-compose-decision` from PATH when the venv's
#     `.venv\Scripts\mindwire-compose-decision.exe` was missing (a partial `uv sync`). In production
#     that fell through to a global Python's stale editable install pointing at the implementer's
#     working clone, and every material push from 2026-10-04 02:23 JST was skipped. `python -m`
#     runs the project venv's python.exe and imports from it; there is no PATH fallback.
#   * `--no-sync` keeps uv from syncing the venv in the middle of a tick (while the conductor runs).
#     The venv is synced in one place only: deploy/sync-repo.ps1, with `uv sync --locked`.
# Its own function so Test-DecisionComposerWiring.ps1 can pin the shape without spawning uv.
function Get-ComposerCliArguments {
    param([string]$Backend, [string]$Identity, [int]$TailCount = 0)
    # S3 spec D-38: pass --tail N when the caller asks for it (currently: only the claude-code
    # backend does).
    $tailArg = if ($TailCount -gt 0) { " --tail $TailCount" } else { '' }
    return "run --no-sync python -m spirrow_mindwire.decision_request.cli --backend $Backend --identity `"$Identity`"$tailArg"
}

# --- refer-back tick (T-decision-composer-prompt-v4-question-etiquette, PR-C rev.5 msg-14333) ----
# Once per sweep, AFTER every Send-HumanParkAlert and the state saves, the wrapper runs
# `python -m spirrow_mindwire.decision_request.refer_back_tick` once and logs its summary. All of the
# tick's rules (on/off, eligibility, store access, recovery repair) live in Python; this side only
# passes the state dir and the prompt version and logs the result. It never decides anything and
# never opens the database.
#   * The composer start path is unchanged (rev.4): the composer has already run for this sweep when
#     the tick starts, and the tick's result is not read by anything else.
#   * I-2: a failed tick (non-zero exit, timeout, unparsable output, a throw) is one log line and
#     never stops the sweep or a notification (pinned by tests/Test-DecisionComposerWiring.ps1
#     ('refer-back tick: ...')).
#   * One switch (rev.2 §1 / rev.3 (a)): the tick is on only for prompt version '5'. The composer
#     call above passes no --prompt-version yet, so it runs the CLI default '3'; this value is that
#     same '3'. Turning v5 on (F) changes this one variable and passes it to the composer as well.
#     Until PR-G wires the tick's ports, '5' makes the tick exit 2 with NotWired.
$DecisionComposerPromptVersion = '3'
$ReferBackTickTimeoutSeconds = 60

# The seam tests override. Returns @{ ok; exitCode; summary; error }: summary is the parsed JSON line
# (the tick prints ids, states, result classes, exception class names and counts only).
# Runs through Invoke-BoundedUvProbe (PR #770 gate round 1, objection 3): one bound covers the
# process exit and both stream drains, and a timeout kills the whole tree (uv -> python), so a stuck
# tick or a grandchild holding the pipe never holds the sweep. Pinned by
# tests/Test-DecisionComposerWiring.ps1 ('refer-back tick adapter: ...'), which runs this function
# with a fake launcher for a hung child, malformed output and a valid summary.
function Invoke-ReferBackTickCli {
    param(
        [string]$StateDir,
        [string]$PromptVersion = $DecisionComposerPromptVersion,
        [int]$TimeoutSeconds = $ReferBackTickTimeoutSeconds,
        [string[]]$Launcher = @('uv', 'run', '--no-sync', 'python')
    )
    $p = Invoke-BoundedUvProbe -Label 'refer-back-tick' -TimeoutSeconds $TimeoutSeconds -Launcher $Launcher `
        -Arguments @('-m', 'spirrow_mindwire.decision_request.refer_back_tick', '--state-dir', $StateDir, '--prompt-version', $PromptVersion)
    if (-not $p.ok) {
        $why = if ($p.timedOut) { "timed out after ${TimeoutSeconds}s" } else { 'not run to completion' }
        return @{ ok = $false; exitCode = $p.code; summary = $null; error = $why }
    }
    $line = Get-ProbeJsonLine -Result $p
    $summary = $null
    if ($line) { try { $summary = $line | ConvertFrom-Json } catch { $summary = $null } }
    if ($null -eq $summary) {
        return @{ ok = $false; exitCode = $p.code; summary = $null; error = 'no summary line' }
    }
    return @{ ok = ($p.code -eq 0); exitCode = $p.code; summary = $summary; error = $null }
}

# One tick, one log line, never throws (I-2).
function Invoke-ReferBackTickStep {
    param([string]$StateDir, [string]$PromptVersion = $DecisionComposerPromptVersion)
    try {
        $r = Invoke-ReferBackTickCli -StateDir $StateDir -PromptVersion $PromptVersion
        $s = $r.summary
        if ($null -ne $s) {
            $counts = if ($s.counts) { ($s.counts | ConvertTo-Json -Compress -Depth 3) } else { '{}' }
            $entries = @($s.entries).Where({ $null -ne $_ }).Count
            $text = "refer-back tick: exit=$($r.exitCode) result=$($s.result) enabled=$($s.enabled) error_class=$($s.error_class) counts=$counts entries=$entries"
        }
        else {
            $text = "refer-back tick: exit=$($r.exitCode) result=error error=$($r.error)"
        }
        if (-not $r.ok) { Confirm-LogWorthKeeping }
        Write-Log (ConvertTo-SingleLogLine $text)
    }
    catch {
        Confirm-LogWorthKeeping
        Write-Log (ConvertTo-SingleLogLine "refer-back tick: FAILED (wrapper error) $($_.Exception.GetType().Name) — sweep continues")
    }
}

# --- attach tick (T-naysayer-reads-the-repo-read-only PR 1c, msg-15797 Obj-26-1/-2, msg-15982) ----
# Once per sweep the wrapper runs `python -m spirrow_mindwire.naysayer.attach_tick tick`. Python
# loads the settings in this process's environment, appends one line to
# <data_dir>/state/attach-effective.jsonl and keeps the report-due state; this side only sends the
# notice it returns and, after the send succeeded, runs `mark-notified` for the summary's
# `activation` (the activation the notice belongs to). A send that did not succeed is not marked,
# so the next tick returns the same notice again (msg-15797 advisory 7); that holds across a later
# switch off and on, because Python keeps an undelivered notice's state until it is marked and only
# then moves to the latest activation (round 1 Obj-1-4). A failed step is one log line and never
# stops the sweep. Pinned by tests/Test-AttachTickWiring.ps1 and
# tests/test_naysayer_attach_tick.py::test_undelivered_notice_survives_reactivation.
$AttachTickTimeoutSeconds = 60

# The seams tests override. Each returns @{ ok; exitCode; summary }: summary is the parsed JSON line.
function Invoke-AttachTickCli {
    param([int]$TimeoutSeconds = $AttachTickTimeoutSeconds)
    $p = Invoke-BoundedUvProbe -Label 'attach-tick' -TimeoutSeconds $TimeoutSeconds `
        -Arguments @('-m', 'spirrow_mindwire.naysayer.attach_tick', 'tick')
    return (ConvertFrom-AttachTickProbe -Probe $p)
}

function Invoke-AttachMarkNotifiedCli {
    param([string]$Activation, [int]$TimeoutSeconds = $AttachTickTimeoutSeconds)
    $p = Invoke-BoundedUvProbe -Label 'attach-mark-notified' -TimeoutSeconds $TimeoutSeconds `
        -Arguments @('-m', 'spirrow_mindwire.naysayer.attach_tick', 'mark-notified', '--activation', $Activation)
    return (ConvertFrom-AttachTickProbe -Probe $p)
}

# ConvertFrom-Json turns an ISO-looking string into a [datetime], and [string] of that loses the
# original text and its fractional seconds, so mark-notified would no longer name the activation
# (PR #811 gate round 2 Obj-2-3). The timestamp fields are therefore re-read verbatim with
# System.Text.Json, as ConvertFrom-OperatorMaterialJson does. Pinned by
# tests/Test-AttachTickWiring.ps1 ('real converter: fractional activation kept verbatim').
function ConvertFrom-AttachTickProbe {
    param($Probe)
    if (-not $Probe.ok) { return @{ ok = $false; exitCode = $Probe.code; summary = $null } }
    $line = Get-ProbeJsonLine -Result $Probe
    $summary = $null
    if ($line) {
        try {
            $summary = $line | ConvertFrom-Json
            $doc = [System.Text.Json.JsonDocument]::Parse($line)
            try {
                foreach ($name in @('activation', 'latest_activation', 'crossed_at')) {
                    $el = [System.Text.Json.JsonElement]::new()
                    if ($doc.RootElement.TryGetProperty($name, [ref]$el)) {
                        $val = if ($el.ValueKind -eq 'String') { $el.GetString() } else { $null }
                        $summary | Add-Member -NotePropertyName $name -NotePropertyValue $val -Force
                    }
                }
            }
            finally { $doc.Dispose() }
        }
        catch { $summary = $null }
    }
    return @{ ok = ($Probe.code -eq 0 -and $null -ne $summary); exitCode = $Probe.code; summary = $summary }
}

function Invoke-AttachTickStep {
    try {
        $r = Invoke-AttachTickCli
        $s = $r.summary
        if (-not $r.ok) {
            Confirm-LogWorthKeeping
            $cls = if ($null -ne $s) { $s.error_class } else { 'no summary line' }
            Write-Log (ConvertTo-SingleLogLine "attach tick: exit=$($r.exitCode) result=error error=$cls")
            return
        }
        Write-Log (ConvertTo-SingleLogLine "attach tick: enabled=$($s.attach_enabled) source=$($s.source) activation=$($s.activation) crossed_at=$($s.crossed_at) notified=$($s.notified)")
        if ($s.notice) {
            $sent = Send-Notification -Message ([string]$s.notice)
            if ($sent.status -eq 'sent') {
                $m = Invoke-AttachMarkNotifiedCli -Activation ([string]$s.activation)
                $res = if ($null -ne $m.summary) { $m.summary.result } else { 'no summary line' }
                if (-not $m.ok -or $res -ne 'ok') {
                    # sent, acknowledgment unconfirmed (the state may or may not have been written),
                    # so keep this log
                    Confirm-LogWorthKeeping
                    $cls = if ($null -ne $m.summary -and $m.summary.error_class) { " error=$($m.summary.error_class)" } else { '' }
                    Write-Log (ConvertTo-SingleLogLine "attach tick: notice sent, mark-notified FAILED exit=$($m.exitCode) result=$res$cls; delivery acknowledgment unconfirmed; notice may be retried")
                }
                else {
                    Write-Log (ConvertTo-SingleLogLine "attach tick: notice sent, mark-notified result=$res")
                }
            }
            else {
                Write-Log (ConvertTo-SingleLogLine "attach tick: notice not sent (status=$($sent.status)); retried next tick")
            }
        }
    }
    catch {
        Confirm-LogWorthKeeping
        Write-Log (ConvertTo-SingleLogLine "attach tick: FAILED (wrapper error) $($_.Exception.GetType().Name) — sweep continues")
    }
}

# Invoke the CLI with the input JSON on stdin, return @{ ok; envelope; error }. This is the seam
# tests override: replacing the function with a stub lets the wiring be exercised without spawning
# uv. On success `ok=$true` and `envelope` holds the parsed hash; on any failure `ok=$false` and
# `error` describes what happened (used for logging only — the caller falls back to the raw ping
# either way per I-2).
function Invoke-ComposerCli {
    param(
        [string]$InputJson,
        [string]$Backend = $DecisionComposerBackend,
        [string]$Identity = $DecisionComposerIdentity,
        [int]$TimeoutSeconds = $DecisionComposerTimeoutSeconds,
        [int]$TailCount = 0
    )

    if (-not (Test-Path -LiteralPath $repoRoot)) {
        return @{ ok = $false; envelope = $null; error = "repo root not found: $repoRoot" }
    }

    # System.Diagnostics.Process for real stdio streams. `& uv run ... < $tmp` in PowerShell buffers
    # stdout across the venv sync and prints occasional progress lines to stderr, which turn the
    # parse below into guesswork. A raw Process gives clean separated streams and a hard kill on
    # timeout — the composer runs unattended, so a stuck process must not hold the sweep back.
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = 'uv'
    # S3 spec D-38: pass --tail N when the caller asks for it (currently: only the claude-code
    # backend does). The stub backend explicitly leaves TailCount=0 so its existing behaviour
    # (payload tail is what the CLI sees) is untouched. Kept as a caller-supplied parameter rather
    # than an in-function branch on $Backend so the seam stays testable without threading the
    # backend through Format-DecisionMessage etc.
    $psi.Arguments = Get-ComposerCliArguments -Backend $Backend -Identity $Identity -TailCount $TailCount
    $psi.WorkingDirectory = $repoRoot
    $psi.RedirectStandardInput = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.UseShellExecute = $false
    # UTF-8 both ways — the input carries Japanese and the CLI output is also UTF-8.
    $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
    $psi.StandardErrorEncoding = [System.Text.Encoding]::UTF8

    $proc = $null
    try {
        $proc = [System.Diagnostics.Process]::Start($psi)
    }
    catch {
        return @{ ok = $false; envelope = $null; error = "cannot start uv: $($_.Exception.Message)" }
    }
    try {
        # StandardInput needs an explicit UTF-8 write; the default writer would honour the console's
        # code page, which is usually not UTF-8 on Windows.
        $utf8 = New-Object System.Text.UTF8Encoding($false)
        $bytes = $utf8.GetBytes($InputJson)
        $proc.StandardInput.BaseStream.Write($bytes, 0, $bytes.Length)
        $proc.StandardInput.BaseStream.Flush()
        $proc.StandardInput.Close()

        # Read the streams in tasks so the process cannot deadlock on a full stderr pipe.
        $stdoutTask = $proc.StandardOutput.ReadToEndAsync()
        $stderrTask = $proc.StandardError.ReadToEndAsync()

        if (-not $proc.WaitForExit([int]([TimeSpan]::FromSeconds($TimeoutSeconds).TotalMilliseconds))) {
            try { $proc.Kill() } catch { }
            return @{ ok = $false; envelope = $null; error = "composer CLI timed out after ${TimeoutSeconds}s" }
        }

        $stdout = $stdoutTask.GetAwaiter().GetResult()
        $stderr = $stderrTask.GetAwaiter().GetResult()

        if ($proc.ExitCode -ne 0) {
            $tail = if ($stderr) { ($stderr -split "`r?`n" | Select-Object -Last 5) -join ' | ' } else { '<no stderr>' }
            return @{ ok = $false; envelope = $null;
                error = "composer CLI exit=$($proc.ExitCode) stderr=$tail" }
        }

        # The CLI writes exactly one JSON object on stdout on the ok path. uv may print progress on
        # stderr while syncing the environment — that noise stays out of the parse because we only
        # look at stdout.
        $line = ($stdout -split "`r?`n" | Where-Object { $_.TrimStart().StartsWith('{') } | Select-Object -Last 1)
        if (-not $line) {
            return @{ ok = $false; envelope = $null; error = "composer CLI produced no JSON on stdout" }
        }
        try {
            $envelope = $line | ConvertFrom-Json
            return @{ ok = $true; envelope = $envelope; error = $null }
        }
        catch {
            return @{ ok = $false; envelope = $null; error = "composer CLI output not JSON: $($_.Exception.Message)" }
        }
    }
    finally {
        if ($proc -and -not $proc.HasExited) { try { $proc.Kill() } catch { } }
        if ($proc) { $proc.Dispose() }
    }
}

# Build the JSON payload the CLI expects. Extracted so tests can compare a real payload against a
# known-good literal without spawning the CLI itself.
function New-ComposerInputJson {
    param(
        [string]$Project,
        [string]$ThreadId,
        [string]$LastMsgId,
        [string]$StopReason,
        [int]$Rounds,
        [string]$ThreadTitle = '',
        [int]$TailRequested = 0,
        [int]$TotalMessages = 0,
        [array]$Tail = @()
    )
    $payload = @{
        schema_version = 1
        project        = $Project
        thread_id      = $ThreadId
        last_msg_id    = $LastMsgId
        stop_reason    = $StopReason
        rounds         = $Rounds
        thread_title   = $ThreadTitle
        tail_requested = $TailRequested
        total_messages = $TotalMessages
        tail           = @($Tail)
    }
    return ($payload | ConvertTo-Json -Depth 6 -Compress)
}

# The pending-decisions cache. Same JSON shape as notified.json / evaluated.json, keyed by the sweep's
# "project/thread_id" key. Rows carry {signature; envelope; cached_at}. On a corrupt file
# Get-JsonState logs and returns an empty map — the composer will fire fresh, one signature at most
# once per (project/thread_id, signature), so a lost cache costs at most one extra CLI call per
# parked thread and self-heals on the next tick.
function Get-CachedDecision {
    param([hashtable]$State, [string]$Key, [string]$Signature)

    if (-not $State.ContainsKey($Key)) { return $null }
    $row = $State[$Key]
    if ($null -eq $row) { return $null }
    # Duck-type on either shape (freshly written hashtable vs. JSON-loaded PSCustomObject).
    if ($row -is [hashtable]) {
        $rowSig = $row['signature']
        $rowEnv = $row['envelope']
    }
    else {
        $rowSig = $row.signature
        $rowEnv = $row.envelope
    }
    if ($rowSig -ne $Signature) { return $null }
    return $rowEnv
}

# Compose (or return the cached envelope for) one stop. Returns the parsed envelope hash on
# success, or $null on any failure — including a CLI usage error — so the caller falls back to the
# raw ping. Two side effects: writes a fresh row into $State on a successful compose (and only
# then, so a broken composer never pollutes the cache), and logs one line per outcome so A-3 is
# observable in the log.
function Get-DecisionEnvelope {
    param(
        [hashtable]$State,
        [string]$Key,
        [string]$Project,
        [string]$ThreadId,
        [string]$Signature,
        [string]$LastMsgId,
        [string]$StopReason,
        [int]$Rounds,
        [string]$ThreadTitle = ''
    )

    # I-3 dedup: same signature -> reuse the cache. This is the ONLY branch that must not fire the
    # CLI; every other branch (missing row / different signature) proceeds to compose. Logged so the
    # dedup is visible in the sweep log (A-3 verification).
    $cached = Get-CachedDecision -State $State -Key $Key -Signature $Signature
    if ($null -ne $cached) {
        Write-Log "composer reuse: $Key signature=$Signature (cache hit — no CLI call)"
        return $cached
    }

    $inputJson = New-ComposerInputJson `
        -Project $Project -ThreadId $ThreadId -LastMsgId $LastMsgId `
        -StopReason $StopReason -Rounds $Rounds -ThreadTitle $ThreadTitle `
        -TailRequested $DecisionComposerTailLimit -TotalMessages 0 -Tail @()

    # S3 spec D-38: only claude-code fetches the tail via chatroom_get_thread (Python side, per
    # D-36). The stub keeps its empty-payload path unchanged. If a future backend also wants a
    # fetched tail, add it here — the CLI's --tail flag is the single shared knob.
    $tailForBackend = if ($DecisionComposerBackend -eq 'claude-code') { $DecisionComposerTailLimit } else { 0 }

    $result = Invoke-ComposerCli -InputJson $inputJson `
        -Backend $DecisionComposerBackend -Identity $DecisionComposerIdentity `
        -TimeoutSeconds $DecisionComposerTimeoutSeconds `
        -TailCount $tailForBackend
    if (-not $result.ok) {
        # I-2: never let a composer failure delay or block the raw ping. Log the failure so it is
        # visible in the sweep log, do NOT cache the failure (a future S6' renotify would keep
        # replaying the failed envelope forever), and return $null. The caller falls back to the
        # bare "you have a decision to make" body.
        Write-Log "composer failed: $Key signature=$Signature — $($result.error) — raw ping will fire"
        return $null
    }

    # Cache the fresh envelope. Log with the composer_status so A-3 (dedup) and A-2 (composer
    # broken but envelope reported non-ok) are distinguishable in the log.
    $envelope = $result.envelope
    $status = if ($envelope.PSObject.Properties.Name -contains 'composer_status') { $envelope.composer_status } else { '<unknown>' }
    Write-Log "composer fire: $Key signature=$Signature status=$status"
    $State[$Key] = @{
        signature = $Signature
        envelope  = $envelope
        cached_at = (Get-Date).ToUniversalTime().ToString('o')
    }
    return $envelope
}

# Compose the Discord message body from an envelope + the raw "someone is waiting" context. The
# ladder (D-9 msg-1373 / D-29 msg-1384) reserves a background block (header + dashboard link) that
# is ALWAYS present — a truncated message that lost its link would tell an operator to go look at
# nothing in particular, which is worse than the pre-composer ping. Everything else falls off in
# reverse priority order: unknowns first, then recommendation reason, then option gains/losses,
# then option labels, then finally the question — the last thing to drop, followed by a "詳細は
# chatroom" marker. In the extreme failure case the caller falls back to the raw ping entirely.
function Format-DecisionMessage {
    param(
        [string]$Project,
        [string]$ThreadId,
        [string]$StopReason,
        [int]$Rounds,
        [string]$LastMsgId,
        [string]$RawFallback,
        $Envelope = $null,
        [int]$Budget = $DecisionMessageDiscordBudget,
        # The stop line's blocked_target= (T-next-names-unspawnable-identity D2); feeds the
        # header phrase's {0} only.
        [string]$BlockedTarget = ''
    )

    # Background: 2 lines the ladder never touches (D-29). A truncated form without them collapses
    # to the raw ping in the caller — we do NOT render a headerless body.
    # I-17 (T-decision-material-push §DM-2): the link is built by the SAME function the material
    # PUT target is built with (New-DecisionLink / New-MaterialUrl share $DecisionDashboardBaseUrl
    # and the same EscapeDataString call). Do NOT re-build the link inline here.
    $link = New-DecisionLink -Project $Project -ThreadId $ThreadId
    # Header phrasing per T-park-alert-says-judgement-when-it-is-a-fault msg-1465 §2: pick the
    # phrase for the actual stop reason from the SOT map in deploy/lib/StopReason.ps1 instead of
    # the fixed "判断待ち" literal. Every other field on this line is preserved byte-for-byte.
    $header = New-NotificationHeader -ThreadId $ThreadId -Project $Project `
        -StopReason $StopReason -Rounds $Rounds -LastMsgId $LastMsgId -BlockedTarget $BlockedTarget
    $background = "$header`n$link"

    if (-not $Envelope) { return $null }   # caller falls back to $RawFallback
    $status = if ($Envelope.PSObject.Properties.Name -contains 'composer_status') { $Envelope.composer_status } else { $null }
    if ($status -ne 'ok') { return $null } # non-ok envelope carries no question — fall back to raw ping

    $output = if ($Envelope.PSObject.Properties.Name -contains 'output') { $Envelope.output } else { $null }
    if (-not $output) { return $null }

    $question = if ($output.PSObject.Properties.Name -contains 'question') { $output.question } else { '' }
    if (-not $question) { return $null }

    # Build layered slices. Each slice is a string; we try to append them in priority order and
    # stop when the next one would exceed the budget. The tail marker is only added if at least one
    # slice was dropped.
    $slices = New-Object System.Collections.Generic.List[string]
    $slices.Add("`n$question")

    $options = @()
    if ($output.PSObject.Properties.Name -contains 'options') { $options = @($output.options) }

    if ($options.Count -gt 0) {
        # Option labels only — the cheap slice.
        $labelLines = @('選択肢:')
        foreach ($o in $options) { $labelLines += "  $($o.id): $($o.label)" }
        $slices.Add("`n" + ($labelLines -join "`n"))

        # Gains / losses — richer slice, dropped one below labels.
        $gainLossLines = @()
        foreach ($o in $options) {
            if ($o.gain) { $gainLossLines += "  $($o.id) 得: $($o.gain)" }
            if ($o.loss) { $gainLossLines += "  $($o.id) 失: $($o.loss)" }
        }
        if ($gainLossLines.Count -gt 0) {
            $slices.Add("`n" + ($gainLossLines -join "`n"))
        }
    }

    $recommendation = if ($output.PSObject.Properties.Name -contains 'recommendation') { $output.recommendation } else { $null }
    $recReason = if ($output.PSObject.Properties.Name -contains 'recommendation_reason') { $output.recommendation_reason } else { $null }
    if ($recommendation -and $recReason) {
        $slices.Add("`n推奨: $recommendation — $recReason")
    }

    $unknowns = @()
    if ($output.PSObject.Properties.Name -contains 'unknowns') { $unknowns = @($output.unknowns) }
    if ($unknowns.Count -gt 0) {
        $unknownLines = @('未確認:')
        foreach ($u in $unknowns) { $unknownLines += "  - $u" }
        $slices.Add("`n" + ($unknownLines -join "`n"))
    }

    # Ladder: keep the background, then try to append slices in the DROP order (recommendation
    # reason / unknowns / gains-losses / labels / question) from LAST to FIRST — we walk the
    # priority list forward from the question and stop appending as soon as one does not fit. That
    # way "question" is the first slice we try and "unknowns" is the last; if unknowns don't fit
    # we drop unknowns, if gains/losses don't fit we drop both, and so on.
    $body = $background
    $tailMarker = "`n… 詳細は chatroom を参照してください。"
    $tailMarkerLen = $tailMarker.Length
    $droppedAny = $false
    foreach ($slice in $slices) {
        # Reserve space for the tail marker in case a LATER slice is dropped. If nothing gets
        # dropped we strip the reservation.
        $projected = $body + $slice
        if ($projected.Length + $tailMarkerLen -le $Budget) {
            $body = $projected
        }
        else {
            $droppedAny = $true
            break
        }
    }
    if ($droppedAny) {
        # If even the header+link+question doesn't fit... only slot the tail marker and return the
        # background; the caller can decide whether to fall back to the raw ping when we return
        # something too small. In practice a 1950-char budget swallows the header + link + a normal
        # question line, so this is a defensive branch, not a common one.
        $body = $body + $tailMarker
    }
    return $body
}

# --- material-missing (T-composer-entrypoint-missing-drops-decision-cards D-3) -------------------
# A parked decision whose material never reached magickit has no card on the board: on 2026-10-04
# three real Tier-C escalations dropped off the live column this way, and the six skips behind it
# were only log lines nobody reads. state\material-missing.json makes that a STATE:
#
#   { "<project>/<thread>": { signature, reason, first_seen, last_attempt, attempts,
#                              project, thread_id, last_msg_id, stop_reason, rounds } }
#
# Recorded on every 'missing' outcome of Push-DecisionMaterial (composer failed, the three skip
# branches, a failed PUT). Removed when a PUT succeeds, when the thread's signature advances, or
# when the key leaves the sweep list. Surfaced on two paths: a ⚠ line at the top of that tick's
# notification, and a section of the daily digest. Retried at most once per
# $MaterialMissingRetryInterval, without re-notifying (see Invoke-MaterialMissingRetry).
#
# I-16 still holds: a retry re-runs the composer and PUTs only the head it read. Nothing here fills
# a missing head from last_msg_id.
$MaterialMissingRetryInterval = [TimeSpan]::FromHours(1)

# The ⚠ line, in one place so the notification and the tests read the same string.
function Get-MaterialMissingWarningLine {
    param([string]$Reason)
    $r = "$Reason"
    if ($r.Length -gt 160) { $r = $r.Substring(0, 159) + '…' }
    return "⚠ 判断材料を送れていない（$r）— ボードに判断カードが出ません"
}

# Upsert. The same signature as the existing record = another failed attempt at the same stop: keep
# first_seen, bump attempts. A different signature is a new stop: start over.
function Set-MaterialMissing {
    param(
        [hashtable]$State, [string]$Key, [string]$Signature, [string]$Reason,
        [string]$Project, [string]$ThreadId, [string]$LastMsgId, [string]$StopReason, [int]$Rounds,
        [datetime]$Now = (Get-Date).ToUniversalTime(),
        # The stop line's detail= (PR-A2 item 5); $null in the record when the stop line had none.
        [string]$Detail = ''
    )
    $nowIso = $Now.ToUniversalTime().ToString('o')
    $prev = if ($State.ContainsKey($Key)) { $State[$Key] } else { $null }
    $prevSig = if ($null -ne $prev) { "$(Get-EnvelopeField -Object $prev -Name 'signature')" } else { '' }
    $firstSeen = $nowIso
    $attempts = 1
    if ($null -ne $prev -and $prevSig -eq $Signature) {
        # Through ConvertTo-UtcInstant: a re-read state file hands back a [DateTime], not the string.
        $fs = Get-EnvelopeField -Object $prev -Name 'first_seen'
        if ($fs) { $firstSeen = (ConvertTo-UtcInstant $fs).ToString('o') }
        $attempts = 1 + [int](Get-EnvelopeField -Object $prev -Name 'attempts')
    }
    $State[$Key] = @{
        signature = $Signature; reason = $Reason
        first_seen = $firstSeen; last_attempt = $nowIso; attempts = $attempts
        project = $Project; thread_id = $ThreadId; last_msg_id = $LastMsgId
        stop_reason = $StopReason; detail = $(if ($Detail) { $Detail } else { $null }); rounds = $Rounds
    }
}

# The sweep calls this with every verdict's "$reason:$last_msg". Once the signature moves, the stop
# the record describes is over, and so is the record (D-3: "signature が進んだとき").
function Clear-MaterialMissingIfAdvanced {
    param([hashtable]$State, [string]$Key, [string]$Signature)
    if ($null -eq $State -or -not $State.ContainsKey($Key)) { return }
    if ("$(Get-EnvelopeField -Object $State[$Key] -Name 'signature')" -ne $Signature) { $State.Remove($Key) }
}

# The bounded retry (D-3). For each record whose last_attempt is at least $Interval old: run the
# composer again (dropping a cached envelope that could not be pushed) and PUT, bypassing the
# notification dedup but NOT notifying. DM-3 rejected an unbounded PUT stream to every parked thread
# on every tick. This covers only the keys that failed, at most once per $Interval each, and it
# stops at the first success. A key no longer in the sweep list is dropped instead of retried.
function Invoke-MaterialMissingRetry {
    param(
        [hashtable]$MissingState,
        [hashtable]$PendingDecisionsState,
        [string[]]$LiveKeys,
        [datetime]$Now = (Get-Date).ToUniversalTime(),
        [TimeSpan]$Interval = $MaterialMissingRetryInterval
    )
    $retried = 0
    foreach ($key in @($MissingState.Keys)) {
        if ($LiveKeys -notcontains $key) {
            Write-Log "material-missing dropped: $key — no longer in the sweep list"
            $MissingState.Remove($key)
            continue
        }
        $rec = $MissingState[$key]
        $rawLast = Get-EnvelopeField -Object $rec -Name 'last_attempt'
        $last = if ($rawLast) { ConvertTo-UtcInstant $rawLast } else { $null }
        if ($null -ne $last -and ($Now.ToUniversalTime() - $last) -lt $Interval) { continue }

        $sig = "$(Get-EnvelopeField -Object $rec -Name 'signature')"
        $reason = "$(Get-EnvelopeField -Object $rec -Name 'reason')"
        # A cached envelope is reused only when the PUT was what failed: the envelope itself was
        # fine. Every other reason means the envelope was the problem, so compose again.
        if (-not $reason.StartsWith('put_') -and $PendingDecisionsState.ContainsKey($key)) {
            $PendingDecisionsState.Remove($key)
        }
        $project = "$(Get-EnvelopeField -Object $rec -Name 'project')"
        $thread = "$(Get-EnvelopeField -Object $rec -Name 'thread_id')"
        $lastMsg = "$(Get-EnvelopeField -Object $rec -Name 'last_msg_id')"
        $stopReason = "$(Get-EnvelopeField -Object $rec -Name 'stop_reason')"
        $stopDetail = "$(Get-EnvelopeField -Object $rec -Name 'detail')"
        $rounds = [int](Get-EnvelopeField -Object $rec -Name 'rounds')

        Confirm-LogWorthKeeping
        Write-Log "material-missing retry: $key signature=$sig (previous reason: $reason)"
        $envelope = Get-DecisionEnvelope -State $PendingDecisionsState `
            -Key $key -Project $project -ThreadId $thread `
            -Signature $sig -LastMsgId $lastMsg -StopReason $stopReason -Rounds $rounds
        # An empty NotifyState: the retry bypasses the notification dedup on purpose. The
        # notification for this signature already went out, with its ⚠ line.
        $push = Push-DecisionMaterial -NotifyState @{} -Key $key -Signature $sig `
            -Project $project -ThreadId $thread -StopReason $stopReason -Envelope $envelope `
            -Detail $stopDetail
        $retried++
        if ($push.outcome -eq 'pushed') {
            Write-Log "material-missing recovered: $key — material pushed on retry"
            $MissingState.Remove($key)
        }
        else {
            Set-MaterialMissing -State $MissingState -Key $key -Signature $sig -Reason "$($push.reason)" `
                -Project $project -ThreadId $thread -LastMsgId $lastMsg -StopReason $stopReason `
                -Rounds $rounds -Now $Now -Detail $stopDetail
        }
    }
    return $retried
}

# The digest section (D-3): header, one row per key (oldest first), trailing blank. Same shape as
# Get-DirtyCloneDigestLines, so New-DailyDigest budgets its rows the same way. Empty when nothing is
# missing, so such a digest is byte-identical to before.
function Get-MaterialMissingDigestLines {
    param([hashtable]$State, [datetime]$Now)
    if ($null -eq $State -or $State.Count -eq 0) { return , @() }
    $rows = foreach ($k in $State.Keys) {
        $r = $State[$k]
        $rawFirst = Get-EnvelopeField -Object $r -Name 'first_seen'
        $since = if ($rawFirst) { ConvertTo-UtcInstant $rawFirst } else { $null }
        $first = if ($null -ne $since) { $since.ToString('o') } else { '' }
        $age = if ($null -ne $since) { Format-DurationDigest -Span ($Now.ToUniversalTime() - $since) } else { '?' }
        $line = "  $k   reason=$(Get-EnvelopeField -Object $r -Name 'reason') 経過=$age 試行=$(Get-EnvelopeField -Object $r -Name 'attempts')"
        if ($line.Length -gt 200) { $line = $line.Substring(0, 199) + '…' }
        [PSCustomObject]@{ Line = $line; Since = $first }
    }
    $lines = @("材料未送信の判断待ち（ボードに判断カードが出ていない）: $($State.Count) 件")
    $lines += @($rows | Sort-Object -Property Since, Line | ForEach-Object { $_.Line })
    $lines += ""
    return , $lines
}

# The full "the loop is parked on a human decision" sequence, extracted from the sweep tick so the
# order (material PUT → notification) and the fail-open behaviour (a broken PUT never suppresses
# the notification) are testable in isolation (msg-1445 §5 / W-3). Inlined, this sequence is
# unreachable from the AST-lift test harness — the only way to pin that the PUT precedes the
# notification, and that below the D-3 ⚠ line the notification body is 1 character identical
# whether the PUT threw or returned 4xx or 5xx, is to make the sequence a named function.
#
# Contract (msg-1443 §3 D-34 / msg-1445 §DM-1 / §DM-5, amended by
# T-composer-entrypoint-missing-drops-decision-cards D-3):
#   1. Compose (or reuse the cached) envelope for this ({Key}, {Signature}).
#   2. Push the material to magickit — non-blocking, fail-open. Its outcome is used for one thing
#      only: on 'missing', record material-missing.json and prepend the ⚠ line (D-3).
#   3. Format the Discord body from the envelope. If enrichment fails for any reason, use the
#      $RawFallback the caller built.
#   4. Send-NotificationIfChanged: the notification fires whether the PUT succeeded, failed, or
#      was skipped. The body is the enrichment's output, preceded by the ⚠ line when material is
#      missing; nothing else in it depends on the PUT.
#
# The dedup on step 2 is `Test-NotificationSuppressed` (the SAME predicate step 4 consults) —
# without it the PUT would fire on every tick against a driven-by-human-response wait,
# which is the "無設計の再試行" msg-1445 §DM-3 rules out.
function Send-HumanParkAlert {
    param(
        [hashtable]$PendingDecisionsState,
        [hashtable]$NotifyState,
        [string]$Key,
        [string]$Project,
        [string]$ThreadId,
        [string]$Signature,
        [string]$LastMsgId,
        [string]$StopReason,
        [int]$Rounds,
        [string]$RawFallback,
        # D-3: state\material-missing.json. $null (tests that predate D-3) records nothing; the ⚠
        # line is added either way, because it depends only on this tick's outcome.
        [hashtable]$MaterialMissingState = $null,
        # The stop line's blocked_target= (T-next-names-unspawnable-identity D2), for the header.
        [string]$BlockedTarget = '',
        # The stop line's detail= (PR-A2 item 5), carried into the material push line and the
        # material-missing record.
        [string]$StopDetail = ''
    )

    # T-next-operator-is-silent D4' (Bohr msg-5932 / msg-5934): operator work is not a decision,
    # so there is no question for the composer to write. The notification is the raw ping alone —
    # the phrase and last_msg, never the task text; the task itself is on the digest's
    # operator-work lane. D2' is amended for the decision-material PUT only
    # (T-discretion-precedents-inject-into-role-turns PR-3, D-6): while
    # MINDWIRE_MATERIAL_PUT_OPERATOR_WORK=on, Push-OperatorWorkMaterial sends the task text to
    # magickit's card BEFORE the ping, fail-open. Off (the default), nothing is pushed.
    # T-session-board-recover-without-claim-store D-1: a refused session board claim is not a
    # decision either. Nobody has to choose anything; the blocking row has to end, and the next
    # backoff launch resumes on its own once it has. Same raw ping, no composer, no card.
    if ($StopReason -in @('operator_work_to_human', 'claim_refused')) {
        if ($StopReason -eq 'operator_work_to_human' -and (Test-MaterialPutOperatorWork)) {
            try {
                Push-OperatorWorkMaterial -NotifyState $NotifyState -Key $Key -Signature $Signature `
                    -Project $Project -ThreadId $ThreadId -ExpectedHeadId $LastMsgId | Out-Null
            }
            catch {
                Confirm-LogWorthKeeping
                # One line like every other operator-material outcome (PR #730 gate round 3, Obj-3-1).
                # Pinned in tests/Test-DecisionComposerWiring.ps1 ('one line: wrapper error ...').
                Write-Log (ConvertTo-SingleLogLine "operator material push FAILED (local, wrapper error): $Key — $($_.Exception.Message) — 通知は継続")
            }
        }
        Send-NotificationIfChanged -State $NotifyState -Key $Key `
            -Signature $Signature -Message $RawFallback
        return
    }

    $envelope = Get-DecisionEnvelope -State $PendingDecisionsState `
        -Key $Key -Project $Project -ThreadId $ThreadId `
        -Signature $Signature -LastMsgId $LastMsgId `
        -StopReason $StopReason -Rounds $Rounds

    # STEP 2 (D-34: ①→②) — material PUT BEFORE the notification. Fail-open: its failure never
    # suppresses the notification. The body below branches on it in exactly one way (D-3, which
    # amends D-34): a 'missing' outcome prepends the ⚠ line; the rest of the body is unchanged.
    $push = Push-DecisionMaterial -NotifyState $NotifyState -Key $Key -Signature $Signature `
        -Project $Project -ThreadId $ThreadId -StopReason $StopReason -Envelope $envelope `
        -Detail $StopDetail

    # D-3: record the outcome, and on 'missing' put a ⚠ line at the top of this notification. On
    # 2026-10-04 the notifications reached a person while the skips did not, so this is the
    # quickest place to be seen. The body's budget gives up the line's length, so the total stays
    # within $DecisionMessageDiscordBudget.
    $warning = $null
    if ($push.outcome -eq 'missing') {
        $warning = Get-MaterialMissingWarningLine -Reason $push.reason
        if ($null -ne $MaterialMissingState) {
            Set-MaterialMissing -State $MaterialMissingState -Key $Key -Signature $Signature `
                -Reason "$($push.reason)" -Project $Project -ThreadId $ThreadId -LastMsgId $LastMsgId `
                -StopReason $StopReason -Rounds $Rounds -Detail $StopDetail
        }
    }
    elseif ($push.outcome -eq 'pushed' -and $null -ne $MaterialMissingState -and $MaterialMissingState.ContainsKey($Key)) {
        $MaterialMissingState.Remove($Key)
    }

    $formatBudget = $DecisionMessageDiscordBudget
    if ($warning) { $formatBudget -= ($warning.Length + 1) }
    $enriched = Format-DecisionMessage -Project $Project -ThreadId $ThreadId `
        -StopReason $StopReason -Rounds $Rounds `
        -LastMsgId $LastMsgId -RawFallback $RawFallback -Envelope $envelope -Budget $formatBudget `
        -BlockedTarget $BlockedTarget
    $message = if ($enriched) { $enriched } else { $RawFallback }
    if ($warning) { $message = "$warning`n$message" }

    # PR-2b: a machine-caused park is a stop the stall-ledger reads from head_skip.json itself.
    if (Test-MachineParkReason -StopReason $StopReason) {
        Send-StopNotificationIfChanged -State $NotifyState -Key $Key `
            -Signature $Signature -Message $message
        return
    }
    Send-NotificationIfChanged -State $NotifyState -Key $Key `
        -Signature $Signature -Message $message
}

# --- the sweep list (config, NOT code) -----------------------------------------------------------
# Each candidate is a (project, thread_id, repo_dir) triple. Two reasons it is a file and not a
# literal in this script:
#   1. adding one thread to the loop used to require a PR against this repo — absurd friction for
#      what is an operational decision, and it meant a live thread simply did not get worked;
#   2. a thread that is not listed is never picked up *at all*, silently. That is how
#      `T-pr-gate-adr-index-scope` sat stranded after being opened.
#
# It is JSON, not TOML, and separate from mindwire.toml on purpose: the sweep is the wrapper's
# concern, not the daemon's, and `MindwireSettings` is a strict model — putting it there would force
# a package change for what is a deployment list. PowerShell also parses JSON natively and has no
# TOML reader.
#
# `T-pr-review-*` threads must NOT be listed: they resolve to `NEXT: pr-review <ref>`, which fires
# the Tier B PR-gate against the paid Lexora/Gemini backend. Driving those from an unattended sweep
# would spend money on a timer, so it stays an explicit human action.
function Get-SweepCandidates {
    param([string]$Path)

    if (-not (Test-Path -LiteralPath $Path)) {
        # Fail loud. A silent fallback to a hardcoded list is exactly the failure this file exists
        # to end — the operator would never learn the config was not being read.
        throw ("sweep config not found: $Path — copy deploy/sweep.json.example there and edit it. " +
               "Refusing to fall back to a built-in list.")
    }
    $raw = Get-Content -LiteralPath $Path -Raw -Encoding utf8 | ConvertFrom-Json
    $out = @()
    foreach ($c in @($raw.candidates)) {
        # Reject `$null`, `""`, AND whitespace-only strings uniformly and loudly. PowerShell's `-not`
        # operator handles the first two but treats `" "` as truthy, which would silently pass a bad
        # value downstream. `IsNullOrWhiteSpace` closes that hole here — at the single validation
        # point — so every consumer of a candidate can trust that all three required fields are
        # non-blank. This is the load-bearing check for the CWD-probing attack path the T-new-
        # project-gate-bootstrap PR-gate identified on PR #192: an empty/whitespace `repo_dir` that
        # reached `gate_bootstrap_tick.py` would resolve `Path("") / ".mindwire-gate"` against the
        # sweep's CWD (this MindWire host repo) and falsely report `DECLARED`. The Python side of
        # the same defence lives in `inspect_gate`, which returns `UNUSABLE` for a non-absolute
        # `repo_dir` regardless of caller — but this upstream check is what makes the failure mode
        # uniform: a broken sweep config halts the sweep, it does not silently skip candidates.
        foreach ($f in 'project', 'thread_id', 'repo_dir') {
            if ([string]::IsNullOrWhiteSpace([string]$c.$f)) {
                throw "sweep config entry missing or blank '$f': $($c | ConvertTo-Json -Compress)"
            }
        }
        # `repo_dir` MUST be an absolute path — this is the contract documented in
        # `deploy/sweep.json.example` ("repo_dir is the implementer's own CLONE for that project").
        # A relative value like `"some/relative/path"` would pass the blank check above and reach
        # `gate_bootstrap_tick.py`, where `inspect_gate` correctly returns `UNUSABLE` — but a
        # UNUSABLE verdict is a silent SKIP of that candidate, not a loud halt. The T-new-project-
        # gate-bootstrap PR-gate identified this asymmetry: if the goal is uniform failure modes,
        # the PowerShell side must enforce the same absolute-path contract the Python side does,
        # so a broken config `throw`s from `Get-SweepCandidates` instead of quietly disappearing
        # into the fail-closed Python branch.
        #
        # `IsPathFullyQualified` is the correct predicate here (not `IsPathRooted`, which the
        # earlier revision used): `IsPathRooted` returns `$true` for drive-relative paths like
        # `C:foo` (drive but no root) and root-relative paths like `\foo` (root but no drive),
        # both of which Python's `pathlib.PureWindowsPath.is_absolute()` correctly rejects.
        # Managing the same "must be absolute" rule with two different definitions is exactly the
        # dual-management asymmetry the PR-gate flagged (2026-08-29 review #3). Empirically
        # verified on pwsh 7 / .NET on the daemon host: `IsPathFullyQualified` returns `False`
        # for `'C:foo'`, `'\relative\path'`, `''`, `' '`, `'./relative'` — matching Python
        # `PureWindowsPath.is_absolute()` for each. The shebang (`#!/usr/bin/env pwsh`) and the
        # Task Scheduler invocation both pin PowerShell 7+, where `IsPathFullyQualified` is
        # available (added in .NET Core 2.1).
        if (-not [System.IO.Path]::IsPathFullyQualified([string]$c.repo_dir)) {
            throw ("sweep config entry has non-absolute 'repo_dir': $($c | ConvertTo-Json -Compress) " +
                   "— use a fully-qualified absolute path (see deploy/sweep.json.example).")
        }
        $out += [pscustomobject]@{
            project   = $c.project
            thread_id = $c.thread_id
            repo_dir  = $c.repo_dir
            key       = "$($c.project)/$($c.thread_id)"   # state key: thread ids are only unique per project
        }
    }
    if ($out.Count -eq 0) { throw "sweep config has no candidates: $Path" }
    return $out
}

# --- config writer --------------------------------------------------------------------------------
# Line-oriented, section-aware: only the named key inside the named section is touched, everything
# else (comments, ordering, [conductor.roster], [naysayer_gating]) is preserved byte-for-byte.
function Set-TomlValue {
    param([string]$Path, [string]$Section, [string]$Key, [string]$Value)

    if (-not (Test-Path -LiteralPath $Path)) {
        throw "config not found: $Path (set MINDWIRE_PATHS__DATA_DIR to the data root holding config/mindwire.toml)"
    }

    $lines = [System.IO.File]::ReadAllLines($Path)
    $section = ""
    $index = -1
    $current = $null

    for ($i = 0; $i -lt $lines.Count; $i++) {
        if ($lines[$i] -match '^\s*\[([^\]]+)\]\s*$') { $section = $Matches[1]; continue }
        if ($section -eq $Section -and $lines[$i] -match ('^\s*' + [regex]::Escape($Key) + '\s*=\s*"(' + $TomlBasicStringBodyPattern + ')"\s*$')) {
            $index = $i
            $current = $Matches[1]
            break
        }
    }

    if ($index -lt 0) {
        throw "no [$Section].$Key line found in $Path — refusing to guess; fix the config by hand."
    }
    # A7 (msg-10049): the value is written as a TOML basic string (lib/TomlString.ps1), so a slot
    # path with backslashes stays exactly what slot-prep returned and the settings loader can read
    # it. The comparison is on the decoded value, or the same path would be rewritten every turn; a
    # line that does not decode is refused like a missing one.
    try { $decoded = ConvertFrom-TomlBasicString -Text $current }
    catch { throw "[$Section].$Key in $Path is not a valid TOML basic string ($($_.Exception.Message)) — refusing to guess; fix the config by hand." }
    if ($decoded -ceq $Value) { return }
    $encoded = ConvertTo-TomlBasicString -Value $Value

    $lines[$index] = $Key + ' = "' + $encoded + '"'
    # UTF-8 without BOM, LF-preserving via explicit join (ReadAllLines already stripped the endings).
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($Path, ($lines -join "`n") + "`n", $utf8NoBom)
    Write-Log "[$Section].$Key : `"$decoded`" -> `"$Value`""
}

# --- head probe ----------------------------------------------------------------------------------
# Returns @{ thread_id = latest_msg_id } for every thread the chatroom reports, or $null when the
# probe could not run. $null and "thread absent from the map" both mean UNKNOWN, and the caller
# launches the conductor for those — see the fail-open note in the header.
function Invoke-HeadProbe {
    param([string]$Project)

    $probe = Join-Path $repoRoot "scripts\thread_heads.py"
    if (-not (Test-Path -LiteralPath $probe)) {
        Write-Log "head probe not found at $probe — failing open (every candidate will be launched)"
        return $null
    }
    try {
        $r = Invoke-BoundedUvProbe -Label "head-probe-$Project" -TimeoutSeconds $HeadProbeTimeoutSeconds `
            -Arguments @($probe, '--project', $Project)
        if (-not $r.ok) {
            Write-Log "head probe did not complete ($($r.error)) — failing open"
            return $null
        }
        $code = $r.code
        $raw = Get-ProbeOutputLines -Result $r

        if ($code -ne 0) {
            Write-Log "head probe exited $code — failing open. Output: $(($raw | ForEach-Object { "$_" }) -join ' / ')"
            return $null
        }
        $json = Get-ProbeJsonLine -Result $r
        if (-not $json) { Write-Log "head probe produced no JSON — failing open"; return $null }

        $obj = $json | ConvertFrom-Json
        $map = @{}
        foreach ($p in $obj.heads.PSObject.Properties) { $map[$p.Name] = $p.Value }
        return $map
    }
    catch {
        Write-Log "head probe failed ($($_.Exception.Message)) — failing open"
        return $null
    }
}

# --- unregistered-threads probe (T-sweep-intake-and-quarantine-stalls msg-5889 D-2) -------------
# Runs scripts/unregistered_threads.py over sweep.json and returns @{ report; error }. Exactly one of
# the two is set. Never throws: any failure (script missing, timeout, non-zero exit, no JSON) becomes
# `error`, which Resolve-UnregisteredIntake turns into "nothing auto-registered this tick" plus a "?"
# row in the digest. Failing that way is safe in both directions: the listed candidates still run,
# and the operator sees that the intake did not look.
#
# -Liveness (T-digest-lacks-project-liveness-view; PR #544 gate advisory 3): the walk also asks for
# parked and closed threads for the liveness view. Only the digest tick reads that, so the caller
# passes it only when the digest is due (Test-DailyDigestDue); an ordinary intake tick keeps the
# narrow live-status walk and does not page through closed history. Two literal calls, so the CLI
# contract test checks both argv shapes.
function Invoke-UnregisteredThreadsProbe {
    param([string]$SweepConfigPath, [switch]$Liveness)
    $probe = Join-Path $repoRoot "scripts\unregistered_threads.py"
    if (-not (Test-Path -LiteralPath $probe)) { return @{ report = $null; error = "script not found: $probe" } }
    try {
        if ($Liveness) {
            $r = Invoke-BoundedUvProbe -Label 'unregistered-threads-liveness' -TimeoutSeconds $UnregisteredThreadsProbeTimeoutSeconds `
                -Arguments @($probe, '--sweep-config', $SweepConfigPath, '--liveness')
        }
        else {
            $r = Invoke-BoundedUvProbe -Label 'unregistered-threads' -TimeoutSeconds $UnregisteredThreadsProbeTimeoutSeconds `
                -Arguments @($probe, '--sweep-config', $SweepConfigPath)
        }
    }
    catch { return @{ report = $null; error = "invocation failed: $($_.Exception.Message)" } }
    if ($r.timedOut) { return @{ report = $null; error = "timed out after ${UnregisteredThreadsProbeTimeoutSeconds}s (process tree killed)" } }
    if (-not $r.ok) { return @{ report = $null; error = "invocation failed: $($r.error)" } }
    if ($r.code -ne 0) {
        $tail = ((Get-ProbeOutputLines -Result $r) | ForEach-Object { "$_" }) -join ' / '
        return @{ report = $null; error = "exit=$($r.code): $tail" }
    }
    $json = Get-ProbeJsonLine -Result $r
    if (-not $json) { return @{ report = $null; error = 'no JSON on stdout' } }
    try { return @{ report = ($json | ConvertFrom-Json); error = $null } }
    catch { return @{ report = $null; error = "JSON unparseable: $($_.Exception.Message)" } }
}

# --- open-PRs-by-project probe (T-digest-lacks-project-liveness-view) -----------------------------
# Runs scripts/open_prs_by_project.py and returns @{ report; error }, exactly one set, like the
# unregistered-threads probe above. Never throws. Called only on the tick that sends the digest, so
# it costs one GitHub listing per clones repo per day. Its only reader is the liveness view: a
# failure makes every project's PR count unmeasured (ConvertFrom-LivenessProbeReports), never 0.
function Invoke-OpenPrsByProjectProbe {
    param([string]$SweepConfigPath)
    $probe = Join-Path $repoRoot "scripts\open_prs_by_project.py"
    if (-not (Test-Path -LiteralPath $probe)) { return @{ report = $null; error = "script not found: $probe" } }
    try {
        $r = Invoke-BoundedUvProbe -Label 'open-prs-by-project' -TimeoutSeconds $OpenPrsByProjectProbeTimeoutSeconds `
            -Arguments @($probe, '--sweep-config', $SweepConfigPath)
    }
    catch { return @{ report = $null; error = "invocation failed: $($_.Exception.Message)" } }
    if ($r.timedOut) { return @{ report = $null; error = "timed out after ${OpenPrsByProjectProbeTimeoutSeconds}s (process tree killed)" } }
    if (-not $r.ok) { return @{ report = $null; error = "invocation failed: $($r.error)" } }
    if ($r.code -ne 0) {
        $tail = ((Get-ProbeOutputLines -Result $r) | ForEach-Object { "$_" }) -join ' / '
        return @{ report = $null; error = "exit=$($r.code): $tail" }
    }
    $json = Get-ProbeJsonLine -Result $r
    if (-not $json) { return @{ report = $null; error = 'no JSON on stdout' } }
    try { return @{ report = ($json | ConvertFrom-Json); error = $null } }
    catch { return @{ report = $null; error = "JSON unparseable: $($_.Exception.Message)" } }
}

# --- thread-references probe (T-thread-relations-unused-so-parallel-rule-cannot-be-checked) ------
# Runs scripts/thread_references.py once per tick, before any thread is launched: it refreshes the
# per-tick index the conductor reads for the D-2 references block of every dispatched turn, and
# returns the D-3 digest lines. Returns @{ report; error }, exactly one set. Never throws. Observation
# only: a failure costs the references block and the digest lines, never a launch.
function Invoke-ThreadReferencesProbe {
    param([string]$SweepConfigPath)
    $probe = Join-Path $repoRoot "scripts\thread_references.py"
    if (-not (Test-Path -LiteralPath $probe)) { return @{ report = $null; error = "script not found: $probe" } }
    try {
        $r = Invoke-BoundedUvProbe -Label 'thread-references' -TimeoutSeconds $ThreadReferencesProbeTimeoutSeconds `
            -Arguments @($probe, '--sweep-config', $SweepConfigPath, '--state-dir', (Join-Path $dataDir 'state'))
    }
    catch { return @{ report = $null; error = "invocation failed: $($_.Exception.Message)" } }
    if ($r.timedOut) { return @{ report = $null; error = "timed out after ${ThreadReferencesProbeTimeoutSeconds}s (process tree killed)" } }
    if (-not $r.ok) { return @{ report = $null; error = "invocation failed: $($r.error)" } }
    if ($r.code -ne 0) {
        $tail = ((Get-ProbeOutputLines -Result $r) | ForEach-Object { "$_" }) -join ' / '
        return @{ report = $null; error = "exit=$($r.code): $tail" }
    }
    $json = Get-ProbeJsonLine -Result $r
    if (-not $json) { return @{ report = $null; error = 'no JSON on stdout' } }
    try { return @{ report = ($json | ConvertFrom-Json); error = $null } }
    catch { return @{ report = $null; error = "JSON unparseable: $($_.Exception.Message)" } }
}

# D-3 (msg-9729): the merge lines of the last 24h, capped at -MaxLines with the dropped count shown.
# Nothing is posted into any thread (msg-9544 §3). A failed probe is one `?` line, never silence; an
# empty report (no merge with an open referencing thread) is no line at all. A project read only
# partly this tick (`complete` false: unread or failed threads) gets a warning line, because its merge
# lines can be missing (PR #593 gate Obj-1).
function Get-ThreadReferencesDigestLines {
    param($Report, [string]$ProbeError, [int]$MaxLines = 5)
    if ($ProbeError) { return @("参照のある merge: ? — $ProbeError") }
    if ($null -eq $Report) { return @() }
    $out = @()
    $all = @($Report.digest_lines | Where-Object { $_ })
    if ($all.Count -gt 0) {
        $out += "参照のある merge (24h): $($all.Count) 件"
        $out += @($all | Select-Object -First $MaxLines | ForEach-Object { "  $_" })
        if ($all.Count -gt $MaxLines) { $out += "  +$($all.Count - $MaxLines) 件" }
    }
    foreach ($p in @($Report.projects)) {
        if ($p.error) { $out += "参照のある merge [$($p.project)]: ? — $($p.error)" }
        elseif ($p.complete -eq $false) {
            $out += "参照のある merge [$($p.project)]: 部分的な観測 — 未読 $($p.pending) 本・読み取り失敗 $($p.fetch_errors) 本、merge 行が欠けている可能性"
        }
    }
    return $out
}

# --- parked-humans probe (T-decision-request-composer S4 / D-32) --------------------------------
# Poll the sweep candidates and return the subset currently parked on a human decision. Delegates
# to ``scripts/parked_humans.py``, which re-uses the ``spirrow_mindwire.conductor.handoff``
# parser (msg-1391 §13.2 / §13.3 for the D-32 grammar-ownership rule): a previous S4 (commit
# 31a0373, since reverted) derived parking from notified.json signatures — a *derived* record,
# not a judgment — and Einstein correctly rejected it as a D-24' violation. This wrapper's
# ONLY job is to shell out; the parking answer is produced Python-side, by the module that owns
# the ``NEXT:`` grammar. There is NO regex in this file.
#
# Input: list of candidates for one project ($Project + array of @{ thread_id; head_msg_id }).
# Output: a hashtable @{ parked = [...]; errors = [...]; polled = <int> } — order-preserved from
# the input. Each parked entry has { thread_id; head_msg_id; token }. A whole-poll failure
# (script missing, non-zero exit, unparseable JSON) is treated as fail-CLOSED on the parked side:
# no parked entries, but an error row so the digest never silently blanks. This is opposite to
# Invoke-HeadProbe's fail-OPEN — same as msg-1391 §13.3 (different question, different safe
# answer).
function Invoke-ParkedHumansProbe {
    param(
        [string]$Project,
        [array]$Candidates,
        [hashtable]$HeadsByProject,
        # msg-5889 D-1: unregistered threads the intake could NOT register (lib/UnregisteredIntake.ps1
        # `refused`), objects { project; thread_id }. Polled with head_msg_id '' — parked_humans.py
        # then trusts the fetched tail without a head cross-check — so a thread that stalls on a human
        # is listed in 停止中 even though the sweep cannot drive it.
        [array]$ExtraThreads = @()
    )

    $empty = @{ parked = @(); errors = @(); polled = 0 }

    $probe = Join-Path $repoRoot "scripts\parked_humans.py"
    if (-not (Test-Path -LiteralPath $probe)) {
        Write-Log "parked-humans probe not found at $probe — treating as no-parked (fail-closed, digest under-reports)"
        # An error row, not a bare empty result: the board parked index must not read a missing
        # script as a complete read of zero rows and erase the board (msg-10170 r2, Obj-1-2).
        return @{ parked = @(); errors = @(@{ thread_id = '__probe__'; reason = 'probe script not found' }); polled = 0 }
    }

    # Build the per-project candidate list. head_msg_id comes from the head probe when we have
    # it; empty string when the probe did not report the thread (parked_humans.py skips the
    # cross-check in that case and trusts the fetched head). All-or-nothing: an empty candidate
    # list means "no work for this project" and the probe returns polled=0 immediately.
    $projectCands = @($Candidates | Where-Object { $_.project -eq $Project })
    $projectExtra = @($ExtraThreads | Where-Object { $_.project -eq $Project })
    if ($projectCands.Count -eq 0 -and $projectExtra.Count -eq 0) { return $empty }

    $heads = if ($HeadsByProject.ContainsKey($Project)) { $HeadsByProject[$Project] } else { $null }
    $items = @()
    foreach ($c in $projectCands) {
        $hid = ''
        if ($null -ne $heads -and $heads.ContainsKey($c.thread_id)) { $hid = "$($heads[$c.thread_id])" }
        $items += @{ thread_id = "$($c.thread_id)"; head_msg_id = $hid }
    }
    foreach ($x in $projectExtra) { $items += @{ thread_id = "$($x.thread_id)"; head_msg_id = '' } }
    $payload = @{ candidates = $items } | ConvertTo-Json -Depth 5 -Compress

    # The candidates go through a temp file (`--input`), never stdin: the 2026-10-01 stall was
    # this exact call sitting at 0 CPU for 20+ minutes with no bound (T-parked-humans-probe-has-
    # no-timeout). Same `uv run` from the repo root as every other probe (Invoke-BoundedUvProbe).
    $tmp = $null
    try {
        $tmp = New-ProbeInputFile -Json $payload -Label "parked-humans-$Project"
        # DECIDED 2e-2: the Conductor's Jev annotations (display only). A harness that loads this
        # function without the script's path block has no $tiercAnnotationsPath; it gets a path
        # that does not exist, which parked_humans.py reads as "nothing annotated". Never an empty
        # value: an empty argv slot could vanish and leave '--annotations' without its argument.
        $annPath = Get-Variable -Name tiercAnnotationsPath -ValueOnly -ErrorAction SilentlyContinue
        if (-not $annPath) { $annPath = 'tierc_annotations.absent.jsonl' }
        $r = Invoke-BoundedUvProbe -Label "parked-humans-$Project" -TimeoutSeconds $ParkedHumansProbeTimeoutSeconds `
            -Arguments @($probe, '--project', $Project, '--input', $tmp, '--annotations', "$annPath")
    }
    catch {
        Write-Log "parked-humans probe [$Project] threw ($($_.Exception.Message)) — treating as no-parked (fail-closed)"
        return @{ parked = @(); errors = @(@{ thread_id = '__probe__'; reason = "invocation failed: $($_.Exception.Message)" }); polled = 0 }
    }
    finally { Remove-ProbeInputFile -Path $tmp }

    if ($r.timedOut) {
        # Fail-closed (no parked) like every whole-poll failure, but NOT silent: the error row
        # lands in the digest's fetch-error section (I-2). Before this, a hung probe produced
        # nothing at all until an operator killed it by hand.
        Write-Log "parked-humans probe [$Project] timed out after $($r.elapsedSec)s (bound ${ParkedHumansProbeTimeoutSeconds}s, pid=$($r.pid), killConfirmed=$($r.killConfirmed)) — treating as no-parked"
        return @{ parked = @(); errors = @(@{ thread_id = '__probe__'; reason = "timed out after ${ParkedHumansProbeTimeoutSeconds}s (process tree killed)" }); polled = 0 }
    }
    if (-not $r.ok) {
        Write-Log "parked-humans probe [$Project] did not complete ($($r.error)) — treating as no-parked (fail-closed)"
        return @{ parked = @(); errors = @(@{ thread_id = '__probe__'; reason = "invocation failed: $($r.error)" }); polled = 0 }
    }
    $code = $r.code
    $raw = Get-ProbeOutputLines -Result $r

    if ($code -ne 0) {
        $tail = ($raw | ForEach-Object { "$_" }) -join ' / '
        Write-Log "parked-humans probe [$Project] exited $code — treating as no-parked. Output: $tail"
        return @{ parked = @(); errors = @(@{ thread_id = '__probe__'; reason = "exit=${code}: $tail" }); polled = 0 }
    }

    $json = Get-ProbeJsonLine -Result $r
    if (-not $json) {
        Write-Log "parked-humans probe [$Project] produced no JSON — treating as no-parked"
        return @{ parked = @(); errors = @(@{ thread_id = '__probe__'; reason = 'no JSON on stdout' }); polled = 0 }
    }

    try {
        $obj = $json | ConvertFrom-Json
    }
    catch {
        Write-Log "parked-humans probe [$Project] JSON unparseable ($($_.Exception.Message)) — treating as no-parked"
        return @{ parked = @(); errors = @(@{ thread_id = '__probe__'; reason = 'JSON unparseable' }); polled = 0 }
    }

    # Convert each parked entry into a wrapper-side record. Add the composite key
    # ("project/thread_id") the digest and log line index by, so the downstream code does not
    # have to reconstruct it.
    $parkedOut = @()
    foreach ($p in @($obj.parked)) {
        $parkedOut += [PSCustomObject]@{
            key         = "$Project/$($p.thread_id)"
            project     = $Project
            thread_id   = "$($p.thread_id)"
            head_msg_id = "$($p.head_msg_id)"
            token       = "$($p.token)"
            # D7 (T-next-role-name-stands-down-to-human): the board lane, decided Python-side by
            # spirrow_mindwire.conductor.parked_lane. A probe that predates the field reads as
            # 'decision', which is how every park was listed before.
            lane               = if ($p.PSObject.Properties.Name -contains 'lane' -and $p.lane) { "$($p.lane)" } else { 'decision' }
            operator_task      = if ($p.PSObject.Properties.Name -contains 'operator_task') { "$($p.operator_task)" } else { '' }
            protocol_violation = ($p.PSObject.Properties.Name -contains 'protocol_violation') -and [bool]$p.protocol_violation
            # msg-5889 D-1: when the thread's last message was posted (ISO-8601 UTC), or $null when
            # parked_humans.py could not read it (that case also carries an errors[] row). Always
            # present on probe output, so New-DailyDigest's 停止中 section considers every row; the
            # renderer turns it into an age fresh each tick and nothing persists it.
            last_msg_at        = if ($p.PSObject.Properties.Name -contains 'last_msg_at') { $p.last_msg_at } else { $null }
            # DECIDED 2e-2: Jev's should_ask_human and its display line for this exact head, from
            # the Conductor's tierc_annotations.jsonl ($null / '' when there is none). Display only.
            jev_ask_score      = if ($p.PSObject.Properties.Name -contains 'jev_ask_score') { $p.jev_ask_score } else { $null }
            jev_line           = if ($p.PSObject.Properties.Name -contains 'jev_line') { "$($p.jev_line)" } else { '' }
        }
    }
    $errorsOut = @()
    foreach ($e in @($obj.errors)) {
        $errorsOut += [PSCustomObject]@{
            project   = $Project
            thread_id = "$($e.thread_id)"
            reason    = "$($e.reason)"
        }
    }
    $polled = if ($obj.PSObject.Properties.Name -contains 'polled') { [int]$obj.polled } else { $items.Count }
    return @{ parked = $parkedOut; errors = $errorsOut; polled = $polled }
}

# --- parked-humans poll + board parked index sync (msg-10170 r2; PR #617 gate round 1, obj. 2) ------
# One Invoke-ParkedHumansProbe per project of Get-BoardParkedSyncProjects, each followed by
# Invoke-ParkedIndexSync with the same result. The loop runs over the configured projects and the
# projects already in the sync state, not only the ones with a candidate this tick: a project whose
# last candidate disappeared is otherwise never polled again, never gets its empty replacement, and
# its old rows stay on the board. Such a project's probe is the empty, error-free result (a complete
# read of zero rows), so it PUTs `rows: []`. $SyncState is updated in place and pruned with
# Limit-BoardSyncState; the caller saves it. -Probe / -Put are seams for the tests.
# Returns @{ parked; errors; polled } aggregated over the projects, for the log line and the digest.
function Invoke-ParkedHumansPollAndSync {
    param(
        [array]$Candidates,
        [hashtable]$HeadsByProject,
        [array]$ExtraThreads = @(),
        [string[]]$ConfiguredProjects = @(),
        [hashtable]$SyncState,
        [string]$BaseUrl,
        [scriptblock]$Probe = { param($p, $c, $h, $x) Invoke-ParkedHumansProbe -Project $p -Candidates $c -HeadsByProject $h -ExtraThreads $x },
        [scriptblock]$Put = $null
    )
    $polledProjects = @(@($Candidates) + @($ExtraThreads) | Where-Object { $null -ne $_ } |
        ForEach-Object { "$($_.project)" } | Sort-Object -Unique)
    $keep = @(@($polledProjects) + @($ConfiguredProjects) | Sort-Object -Unique)
    $projects = Get-BoardParkedSyncProjects -Polled $polledProjects -Configured $ConfiguredProjects -State $SyncState
    $parked = @(); $errors = @(); $polled = 0
    foreach ($proj in $projects) {
        $pr = & $Probe $proj $Candidates $HeadsByProject $ExtraThreads
        $parked += @($pr.parked)
        $errors += @($pr.errors)
        $polled += [int]$pr.polled
        $nowIso = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
        if ($null -ne $Put) {
            $null = Invoke-ParkedIndexSync -State $SyncState -Project $proj -Probe $pr -BaseUrl $BaseUrl -NowIso $nowIso -Put $Put
        }
        else {
            $null = Invoke-ParkedIndexSync -State $SyncState -Project $proj -Probe $pr -BaseUrl $BaseUrl -NowIso $nowIso
        }
    }
    Limit-BoardSyncState -State $SyncState -Keep $keep
    return @{ parked = $parked; errors = $errors; polled = $polled }
}

# --- loop control probe --------------------------------------------------------------------------
# Returns the project's desired control state ("run" / "supervised" / "hold"), or $null when it
# could not be read. $null means UNKNOWN and the caller launches anyway.
#
# Failing OPEN here is deliberate and is not a hole: the conductor reads the same state itself every
# round and fails CLOSED on it, so an unreadable state stops the loop one round in regardless. What
# this probe buys is not safety but cost — a held project would otherwise pay for a process start, a
# venv resolve and an MCP round trip on every tick just to be stopped. Failing closed here instead
# would park every project the moment magickit hiccups, which is the silent-stop failure this
# wrapper exists to prevent.
function Invoke-ControlProbe {
    param([string]$Project)

    $probe = Join-Path $repoRoot "scripts\loop_control.py"
    if (-not (Test-Path -LiteralPath $probe)) {
        Write-Log "control probe not found at $probe — failing open (the conductor still enforces)"
        return $null
    }
    try {
        $r = Invoke-BoundedUvProbe -Label "control-probe-$Project" -TimeoutSeconds $ControlProbeTimeoutSeconds `
            -Arguments @($probe, '--project', $Project)
        if (-not $r.ok) {
            Write-Log "control probe did not complete ($($r.error)) — failing open (the conductor still enforces)"
            return $null
        }
        $code = $r.code
        $raw = Get-ProbeOutputLines -Result $r

        if ($code -ne 0) {
            Write-Log "control probe exited $code — failing open. Output: $(($raw | ForEach-Object { "$_" }) -join ' / ')"
            return $null
        }
        $json = Get-ProbeJsonLine -Result $r
        if (-not $json) { Write-Log "control probe produced no JSON — failing open"; return $null }
        return ($json | ConvertFrom-Json)
    }
    catch {
        Write-Log "control probe failed ($($_.Exception.Message)) — failing open"
        return $null
    }
}

# --- predicted-resource probe (T-loop-control-keyed-by-project-resource-is-the-repo §5a v2) -----
# For a batch of distinct `repo_dir` values, invoke the Python resolver and return
#   @{ <repo_dir> = @{ predicted_resource = <string or empty>; reason = <string or empty> } }
# or $null when the probe could not run at all (interpreter missing, script crashed, output not
# parseable as JSON). $null means UNKNOWN — the caller must treat it as fail-open (Test-HoldForCandidate
# does: any missing input yields $false = do not add a resource-hold on top of project-hold).
#
# The whole point of shelling out is to keep the D-KEY-1 normalisation in ONE language (Python) —
# managing the same graph traversal and URL parsing in PowerShell would be textbook Principle 2
# dual-management (E-53 in the specifying thread). The wrapper's job here is transport, not logic:
# feed the CLI a JSON list on stdin, read the JSON list back on stdout.
#
# Fail-open per D-KEY-4c(2). The CLI itself represents per-repo_dir resolution failures in its
# per-row `reason` field with a `resource: null` — it does NOT return non-zero on those, so the
# batch as a whole is usually usable even when one entry inside failed. This function only returns
# $null when the WHOLE call fails (systemic failure of the probe machinery itself).
function Invoke-PredictedResourceProbe {
    param([string[]]$RepoDirs)

    if ($null -eq $RepoDirs -or $RepoDirs.Count -eq 0) { return @{} }

    $probe = Join-Path $repoRoot "scripts\resolve_resource.py"
    if (-not (Test-Path -LiteralPath $probe)) {
        Write-Log "predicted-resource probe not found at $probe — failing open (resource-axis HOLD gate disabled)"
        return $null
    }

    # Compact JSON with `Depth 3` is enough for `{ "repo_dirs": [str, ...] }` and keeps the
    # single-line payload small so we can see it in a log if we need to. It goes through a temp
    # file (`--input`), not stdin and not one `--repo-dir` per entry in argv
    # (T-parked-humans-probe-has-no-timeout, Bohr msg-5410 / msg-5414 §3).
    $payload = @{ repo_dirs = $RepoDirs } | ConvertTo-Json -Depth 3 -Compress

    $tmp = $null
    try {
        $tmp = New-ProbeInputFile -Json $payload -Label 'predicted-resource'
        $r = Invoke-BoundedUvProbe -Label 'predicted-resource' -TimeoutSeconds $PredictedResourceProbeTimeoutSeconds `
            -Arguments @($probe, '--input', $tmp)
        if (-not $r.ok) {
            Write-Log "predicted-resource probe did not complete ($($r.error)) — failing open"
            return $null
        }
        $code = $r.code
        $raw = Get-ProbeOutputLines -Result $r

        if ($code -ne 0) {
            Write-Log "predicted-resource probe exited $code — failing open. Output: $(($raw | ForEach-Object { "$_" }) -join ' / ')"
            return $null
        }
        $json = Get-ProbeJsonLine -Result $r
        if (-not $json) {
            Write-Log "predicted-resource probe produced no JSON — failing open"
            return $null
        }
        $obj = $json | ConvertFrom-Json
    }
    catch {
        Write-Log "predicted-resource probe failed ($($_.Exception.Message)) — failing open"
        return $null
    }
    finally { Remove-ProbeInputFile -Path $tmp }

    $map = @{}
    if ($null -eq $obj.resolutions) {
        Write-Log "predicted-resource probe returned no 'resolutions' array — failing open"
        return $null
    }
    foreach ($row in @($obj.resolutions)) {
        $rd = [string]$row.repo_dir
        if ([string]::IsNullOrWhiteSpace($rd)) { continue }
        $entry = @{
            predicted_resource = if ($null -eq $row.resource) { '' } else { [string]$row.resource }
            reason             = if ($null -eq $row.reason)   { '' } else { [string]$row.reason }
        }
        $map[$rd] = $entry
    }
    return $map
}

# --- sweep.json discovery keys reader (T-sweep-intake-discovery-by-default, Bohr msg-6776) --------
# Returns ConvertFrom-SweepIntakeConfig's view of sweep.json's `clones` / `intake` / `exclude`
# (lib/UnregisteredIntake.ps1). Throws on a shape error, like Get-SweepOwnerMap: a malformed config
# stops the tick. A per-project environment problem in `clones` does not throw; it makes only that
# project 登録不可 in Resolve-UnregisteredIntake.
function Get-SweepIntakeConfig {
    param([string]$Path)
    # Get-SweepCandidates already threw on a missing file; defaults keep this reader from adding noise.
    if (-not (Test-Path -LiteralPath $Path)) { return (ConvertFrom-SweepIntakeConfig -Raw $null) }
    $raw = Get-Content -LiteralPath $Path -Raw -Encoding utf8 | ConvertFrom-Json
    return (ConvertFrom-SweepIntakeConfig -Raw $raw -Source $Path)
}

# --- sweep.json owner_map reader (T-loop-control-keyed-by-project-resource-is-the-repo §5a v2) --
# Returns @{ <predicted_resource> = <owning_project> } from sweep.json's top-level `owner_map`
# field, or @{} when the file has no such field. Missing = OFF (fully backward compatible):
# without an owner_map, `Test-HoldForCandidate` never returns $true and the gate reverts to the
# pre-change behaviour.
#
# `owner_map` is the ONE thing that MUST be declared (D-KEY-3b): the resource → owning-project
# mapping is a chatroom-side operational fact that no observation of the repo itself can reveal
# (which chatroom project "owns" a repo, in the sense of "when this project is HELD, that repo
# should stop", is a policy call not a fact of the filesystem). `repo_dir → resource` is
# deliberately NOT stored here — it is observed at tick prep time from the checkout's `origin`
# via D-KEY-1 (`Invoke-PredictedResourceProbe`). Storing it as a declaration would be the same
# `T-mindwire-checkout-pair-drifts-with-no-detector` bug shape the specifying thread's §2 (a)
# rejected — a writable copy of a value the system can read authoritatively silently reverses
# meaning the moment they disagree.
#
# Loud on inconsistency: an owner_map value that names a project no candidate references gets a
# WARN log line at tick prep time (typo in the map, or a project retired from the sweep). It
# does NOT fail closed: the extra key is harmless, and being loud about it beats blocking every
# tick over an operator's leftover row.
function Get-SweepOwnerMap {
    param([string]$Path)

    if (-not (Test-Path -LiteralPath $Path)) {
        # `Get-SweepCandidates` already threw on the same file; a duplicate throw here would
        # only add noise, so return an empty map and let the earlier throw be the one that
        # halts the tick.
        return @{}
    }
    $raw = Get-Content -LiteralPath $Path -Raw -Encoding utf8 | ConvertFrom-Json
    $map = @{}
    if ($null -eq $raw.owner_map) { return $map }
    # Type check the top-level shape BEFORE iterating properties. `ConvertFrom-Json` yields
    # `[PSCustomObject]` for JSON objects, `[string]` for strings, `[object[]]` for arrays.
    # Iterating `.PSObject.Properties` on any non-object silently walks the .NET reflection
    # surface — an array would yield `Length=2`, a string would yield `Length=8` and
    # `Chars`, both passing the `IsNullOrWhiteSpace` guard below and populating the map with
    # garbage. Fail LOUDLY here on a malformed shape instead (naysayer PR #252 objection 4).
    if ($raw.owner_map -isnot [System.Management.Automation.PSCustomObject]) {
        throw ("sweep.json 'owner_map' must be a JSON object (mapping predicted resource -> " +
               "owning project); found $($raw.owner_map.GetType().Name) in $Path. " +
               "Refusing to iterate — a string or array would silently walk .NET reflection " +
               "properties and produce garbage entries.")
    }
    foreach ($p in $raw.owner_map.PSObject.Properties) {
        $key = [string]$p.Name
        $val = [string]$p.Value
        if ([string]::IsNullOrWhiteSpace($key) -or [string]::IsNullOrWhiteSpace($val)) {
            throw ("sweep.json owner_map has a blank key or value: '$key' => '$val' (in $Path). " +
                   "Owner_map keys are predicted resource identities (<host>/<org>/<repo>) and " +
                   "values are chatroom project names — both must be non-blank.")
        }
        $map[$key] = $val
    }
    return $map
}

# --- sweep.json projects reader (T-next-line-carries-who-not-why Slice 3b, S3b-1; Bohr msg-6525) ---
# Returns @{ projects = <string[]>; error = <string or $null> } from sweep.json's OPTIONAL top-level
# `projects` array: the projects the park-wake tick classifies even when no candidate names them
# (msg-2014 §2 (4): a thread outside the sweep is otherwise never looked at). The scan set is the
# union of these and the candidates' projects. Only this file — mindwire's own, kept by the
# operator — names a mindwire project: magickit's listing would also return chatrooms that are not
# mindwire's (Einstein msg-6524), and loop_control has no listing and no row for an untouched
# project (msg-6525).
#
# Missing key = @() and no error: exactly the behaviour before the key existed. A root that is not
# a JSON object (a legacy array, Einstein's advisory on msg-6525) is read the same way — there is
# no `projects` to read — and is not this reader's to reject (Get-SweepCandidates owns the file's
# shape). A PRESENT but malformed key (not an array, a blank or non-string entry) is NOT silently
# treated as empty: `error` says what is wrong and `projects` is @(), so the caller can name it in
# the digest. Unlike owner_map's reader this does not throw: the key only widens the scan, and a
# typo in it must not stop the sweep that launches every other thread.
function Get-SweepDeclaredProjects {
    param([string]$Path)

    $none = @{ projects = @(); error = $null }
    if (-not (Test-Path -LiteralPath $Path)) { return $none }   # Get-SweepCandidates already threw
    $raw = Get-Content -LiteralPath $Path -Raw -Encoding utf8 | ConvertFrom-Json
    if ($raw -isnot [System.Management.Automation.PSCustomObject]) { return $none }
    if (-not ($raw.PSObject.Properties.Name -contains 'projects')) { return $none }
    $value = $raw.projects
    # `ConvertFrom-Json` yields [object[]] for a JSON array; anything else (string, object, number,
    # null) is a shape error.
    if ($value -isnot [System.Array]) {
        $kind = if ($null -eq $value) { 'null' } else { $value.GetType().Name }
        return @{ projects = @(); error = "sweep.json 'projects' must be an array of project names; found $kind" }
    }
    $out = @()
    foreach ($p in $value) {
        if ($p -isnot [string] -or [string]::IsNullOrWhiteSpace($p)) {
            return @{ projects = @(); error = "sweep.json 'projects' has a blank or non-string entry: $($p | ConvertTo-Json -Compress -Depth 10)" }
        }
        $out += $p.Trim()
    }
    return @{ projects = @($out | Sort-Object -Unique); error = $null }
}

# The S3b-1 scan of declared-only projects (Bohr msg-6525): every project Get-SweepDeclaredProjects
# returned that no candidate names gets the park-wake tick, so its open threads are classified (and
# its fired parks woken). Control first and the same HOLD skip as the candidate loop, so a held
# project gets no writes; no 1b and no head probe — with no candidate there is nothing to launch.
# The control answer is NOT put in $controlByProject: that map feeds the resource-axis HOLD gate
# and the digest's per-candidate view, and new rows would change them. It goes into -ControlSink
# instead (when given), which only the hold-ack pending set reads: a held project with no candidate
# is otherwise never acknowledged (F1, PR #571 gate round 1).
#
# Returns @{ byProject = @{ <project> = <tick JSON> }; failed = <string[]> } for
# Get-StopClassDigestLines. A tick that failed (thread listing unreadable, crash, no JSON) and a
# malformed `projects` key ('sweep.json:projects') are in `failed`, which the digest names: never a
# silent zero.
function Invoke-DeclaredProjectsParkWake {
    param([hashtable]$Declared, [string[]]$CandidateProjects = @(), [hashtable]$ControlSink = $null)

    $byProject = @{}
    $failed = @()
    if ($null -ne $Declared.error) {
        Write-Log "WARN $($Declared.error) — declared projects not scanned this tick"
        $failed += 'sweep.json:projects'
    }
    foreach ($proj in @($Declared.projects | Where-Object { $CandidateProjects -notcontains $_ })) {
        $control = Invoke-ControlProbe -Project $proj
        if ($null -ne $ControlSink) { $ControlSink[$proj] = $control }
        if (Test-HoldObserved -Control $control) { continue }
        $parkWake = Invoke-ParkWakeTick -Project $proj
        if ($null -ne $parkWake) { $byProject[$proj] = $parkWake } else { $failed += $proj }
    }
    return @{ byProject = $byProject; failed = $failed }
}

# --- Summon: origin/main of a candidate's clone (I-SY4, Bohr msg-6747) ------------------------------
# The summon_yield record compares origin/main when a thread first yielded with origin/main when it
# is launched again, so the turn can be told that main moved meanwhile. The sweep does not otherwise
# sync a candidate's clone, so this fetches `main` itself — only when the answer is used (a record is
# created, or a thread with a record is launched), at most once per clone per tick (plus a refresh
# right after a run and right before a launch). Bounded: a hung fetch is killed, never waited on
# (the T-parked-humans-probe-has-no-timeout lesson). Any failure answers 'unknown', which the
# conductor always shows (a range with an unknown end is never "empty") — never a stale SHA, which
# could hide that main moved.
$SummonGitTimeoutSeconds = 60
$script:SummonMainShaCache = @{}

# Runs through Invoke-BoundedUvProbe, the one helper whose bound is regression-tested
# (Test-BoundedProbe.ps1 H1-H4 and SG): on timeout the whole tree is killed and the kill is
# CONFIRMED (KILL-UNCONFIRMED is logged when it is not), an output pipe still held after exit is a
# failure rather than an empty success, and nothing is left running when it returns. A private
# copy of that logic previously swallowed a failed Kill() and still reported "(killed)".
# -Launcher exists for tests only; production always runs `git`.
function Invoke-SummonGit {
    param([string]$RepoDir, [string[]]$GitArgs, [int]$TimeoutSeconds = $SummonGitTimeoutSeconds,
        [string[]]$Launcher = @('git'))
    return Invoke-BoundedUvProbe -Launcher $Launcher -Arguments (@('-C', $RepoDir) + $GitArgs) `
        -TimeoutSeconds $TimeoutSeconds -Label "summon-git-$($GitArgs[0])" -WorkingDirectory $RepoDir `
        -Environment @{ GIT_TERMINAL_PROMPT = '0' }
}

function Get-SummonMainSha {
    param([string]$RepoDir, [switch]$Refresh)
    $key = ConvertTo-DirtyCloneRepoKey $RepoDir
    if (-not $Refresh -and $script:SummonMainShaCache.ContainsKey($key)) { return $script:SummonMainShaCache[$key] }
    $sha = $script:SummonUnknownSha
    $fetch = Invoke-SummonGit -RepoDir $RepoDir -GitArgs @('fetch', '--quiet', 'origin', '+refs/heads/main:refs/remotes/origin/main')
    if (-not $fetch.ok -or $fetch.code -ne 0) {
        $why = if (-not $fetch.ok) { $fetch.error } else { "exit $($fetch.code): $(("$($fetch.stderr)" -split "`n")[0])" }
        Write-Log "WARN summon: origin/main of $RepoDir unreadable ($why) — recorded as '$sha'"
    }
    else {
        $rev = Invoke-SummonGit -RepoDir $RepoDir -GitArgs @('rev-parse', '--verify', '--quiet', 'refs/remotes/origin/main')
        $text = "$($rev.stdout)".Trim()
        if ($rev.ok -and $rev.code -eq 0 -and $text -match '^[0-9a-f]{7,64}$') { $sha = $text }
        else { Write-Log "WARN summon: rev-parse origin/main failed in $RepoDir — recorded as '$sha'" }
    }
    $script:SummonMainShaCache[$key] = $sha
    return $sha
}

# --- deploy probe ---------------------------------------------------------------------------------
# Fast-forwards this checkout to origin/main before the tick decides anything. Returns the parsed
# verdict from deploy/sync-repo.ps1, or $null when it could not be run at all.
#
# Merging is not deploying: the scheduled task runs `uv run mindwire-loop` from this checkout and
# nothing pulled it, so a merged fix could sit undeployed indefinitely with GitHub showing it merged
# and the task history showing exit 0. Deploying merged `main` needs no separate approval — `main`
# only advances through a human's Tier-C merge — so what this adds is delivery, not authority.
function Invoke-RepoSync {
    $probe = Join-Path $PSScriptRoot "sync-repo.ps1"
    if (-not (Test-Path -LiteralPath $probe)) {
        Write-Log "repo sync script not found at $probe — running whatever code is checked out"
        return $null
    }
    try {
        $raw = & pwsh -NoProfile -File $probe -StatePath $venvSyncStatePath 2>&1
        $code = $LASTEXITCODE
        if ($code -ne 0) {
            Write-Log "repo sync exited $code — running whatever code is checked out. Output: $(($raw | ForEach-Object { "$_" }) -join ' / ')"
            return $null
        }
        $json = $raw | ForEach-Object { "$_" } | Where-Object { $_.TrimStart().StartsWith('{') } | Select-Object -Last 1
        if (-not $json) { Write-Log "repo sync produced no JSON — running whatever code is checked out"; return $null }
        return ($json | ConvertFrom-Json)
    }
    catch {
        Write-Log "repo sync failed ($($_.Exception.Message)) — running whatever code is checked out"
        return $null
    }
}

# The dedup signature of a non-happy deploy verdict (skipped / blocked / failed) for the
# `__deploy_health__` notification. A verdict carrying `deps_hash` is a venv-sync failure
# (T-composer-entrypoint-missing-drops-decision-cards D-2' + Einstein's closing [edge-case] advisory): it is
# keyed on the hash, not on uv's message text, so every failure of the same pyproject/uv.lock state
# (lock mismatch, import check, `os error 32`, …) alerts once while sync-repo retries it every tick,
# and a new commit that still fails (new hash) alerts again. Git-step verdicts keep their old key.
function Get-DeployHealthSignature {
    param($Sync)
    $hash = if ($Sync.PSObject.Properties.Name -contains 'deps_hash') { "$($Sync.deps_hash)" } else { '' }
    if ($hash) { return "$($Sync.status):deps:$hash" }
    return "$($Sync.status):$($Sync.reason)"
}

# --- gate-bootstrap tick -------------------------------------------------------------------------
# For each distinct (project, repo_dir) in the sweep list, delegate to
# scripts/gate_bootstrap_tick.py — the LLM-free predicate that opens
# `T-gate-bootstrap-<project>` idempotently when `.mindwire-gate` is not declared,
# and takes it back down (also idempotently) once it is.
#
# The full design lives in the chatroom thread `T-new-project-gate-bootstrap`
# (msg-1962 request; msg-1963/1965/1967 design; msg-1964/1966/1968 naysayer);
# see the module docstring on `src/spirrow_mindwire/gate_bootstrap.py` for the
# summary.
#
# Fail-open on the SWEEP. A broken gate-bootstrap tick MUST NOT stop the main sweep — the
# alert-opener is a nice-to-have; the sweep itself is load-bearing. Non-zero exits from the
# probe are logged and the loop moves on. This matches Invoke-ControlProbe's fail-open contract
# for the same reason: the main sweep is what actually runs conductors.
function Invoke-GateBootstrapTick {
    param([string]$Project, [string]$RepoDir)

    $probe = Join-Path $repoRoot "scripts\gate_bootstrap_tick.py"
    if (-not (Test-Path -LiteralPath $probe)) {
        Write-Log "gate-bootstrap probe not found at $probe — skipping (alert-opener is best-effort)"
        return $null
    }
    try {
        $r = Invoke-BoundedUvProbe -Label "gate-bootstrap-$Project" -TimeoutSeconds $GateBootstrapProbeTimeoutSeconds `
            -Arguments @($probe, '--project', $Project, '--repo-dir', $RepoDir)
        if (-not $r.ok) {
            Write-Log "gate-bootstrap [$Project]: probe did not complete ($($r.error)) — sweep continues (fail-open)"
            return $null
        }
        $code = $r.code

        $json = Get-ProbeJsonLine -Result $r
        if (-not $json) {
            Write-Log "gate-bootstrap [$Project]: no JSON on stdout (exit=$code) — failing open"
            return $null
        }
        $obj = $json | ConvertFrom-Json
        if ($code -ne 0) {
            # Non-zero is a magickit failure (open / close). Log the reason; the next tick retries.
            Write-Log "gate-bootstrap [$Project]: status=$($obj.status) action=$($obj.action) error=$($obj.error)"
        }
        else {
            Write-Log "gate-bootstrap [$Project]: status=$($obj.status) action=$($obj.action) reason=$($obj.reason)"
        }
        return $obj
    }
    catch {
        Write-Log "gate-bootstrap [$Project] failed ($($_.Exception.Message)) — sweep continues (fail-open)"
        return $null
    }
}

# --- 1b: PR events advance work threads ---------------------------------------------------------
# For each distinct project in the sweep list, run `python -m spirrow_mindwire.pr_event_advance`
# (docs/operator-board-design.md §F.1 row 1b / §F.1.1; chatroom T-pr-event-advances-thread). When a
# work thread's tail is a PR-gate relay and the PR has since been merged or closed — or CI has ended
# on the head a CI-pending hold named — it writes ONE message whose NEXT: moves the thread on.
#
# Runs after the project's HOLD check and BEFORE its head probe, so a held project gets no writes
# and a thread it just wrote to has a moved head and is launched this tick. Fail-open on the SWEEP, for the same reason as Invoke-GateBootstrapTick: a broken 1b tick must
# not stop the sweep that runs conductors. Every outcome other than a quiet no-op is logged.
# D-1 (T-sweep-preloop-overhead-exceeds-launch-budget): $Heads is this tick's head map for the project
# ($null = unknown). It goes to the module as `--heads-json`, with the project's tail cache, so a
# thread whose head has not moved is not read again. The returned object carries `posted_heads`,
# which the caller writes over its heads (Update-HeadsFromPosted).
function Invoke-PrEventAdvanceTick {
    param([string]$Project, [hashtable]$Heads = $null)

    $headsFile = $null
    try {
        $headsFile = New-ProbeInputFile -Json (ConvertTo-HeadsProbeJson -Heads $Heads) -Label "heads-$Project"
        $tailCachePath = Join-Path $tailCacheDir (Get-TailCacheFileName -Project $Project)
        $r = Invoke-BoundedUvProbe -Label "pr-event-advance-$Project" -TimeoutSeconds $PrEventAdvanceProbeTimeoutSeconds `
            -Arguments @('-m', 'spirrow_mindwire.pr_event_advance', '--project', $Project, '--sweep-config', $sweepConfigPath, '--heads-json', $headsFile, '--tail-cache', $tailCachePath)
        if (-not $r.ok) {
            Write-Log "pr-event-advance [$Project]: probe did not complete ($($r.error)) — sweep continues (fail-open)"
            return $null
        }
        $json = Get-ProbeJsonLine -Result $r
        if (-not $json) {
            Write-Log "pr-event-advance [$Project]: no JSON on stdout (exit=$($r.code)) — failing open"
            return $null
        }
        $obj = $json | ConvertFrom-Json
        if ($r.code -ne 0) {
            Write-Log "pr-event-advance [$Project]: tick failed (exit=$($r.code)): $($obj.error)"
            return $obj
        }
        if ($obj.posted -gt 0 -or @($obj.outcomes).Count -gt 0 -or $obj.roster_error) {
            Write-Log "pr-event-advance [$Project]: $json"
        }
        return $obj
    }
    catch {
        Write-Log "pr-event-advance [$Project] failed ($($_.Exception.Message)) — sweep continues (fail-open)"
        return $null
    }
    finally {
        if ($headsFile) { Remove-ProbeInputFile -Path $headsFile }
    }
}

# --- 1c: the first PR-gate fires without anyone writing NEXT: pr-review ---------------------------
# (chatroom T-gate-fires-on-pr-open.) One invocation per tick over every project whose HOLD check
# passed, so "at most 3 fires per tick" counts the tick. sweep.json `auto_gate` decides dry-run or
# live; absent means dry-run. A cap-stopped pass logs its one fixed line and nothing else. Fail-open
# on the SWEEP, for the same reason as Invoke-PrEventAdvanceTick.
function Invoke-AutoGateTick {
    param([string[]]$Projects)

    if (@($Projects).Count -eq 0) { return $null }
    try {
        $stateFile = Join-Path $dataDir "state\auto-gate-daily.json"
        $projectList = $Projects -join ','
        $r = Invoke-BoundedUvProbe -Label 'auto-gate' -TimeoutSeconds $PrEventAdvanceProbeTimeoutSeconds `
            -Arguments @('-m', 'spirrow_mindwire.pr_event_advance.auto_gate', '--projects', $projectList, '--sweep-config', $sweepConfigPath, '--state-file', $stateFile)
        if (-not $r.ok) {
            Write-Log "auto-gate: probe did not complete ($($r.error)) — sweep continues (fail-open)"
            return $null
        }
        $json = Get-ProbeJsonLine -Result $r
        if (-not $json) {
            Write-Log "auto-gate: no JSON on stdout (exit=$($r.code)) — failing open"
            return $null
        }
        $obj = $json | ConvertFrom-Json
        if ($r.code -ne 0) {
            Write-Log "auto-gate: pass failed (exit=$($r.code)): $($obj.error)"
        }
        elseif ($obj.message) {
            Write-Log $obj.message
        }
        else {
            Write-Log "auto-gate: $json"
        }
        return $obj
    }
    catch {
        Write-Log "auto-gate failed ($($_.Exception.Message)) — sweep continues (fail-open)"
        return $null
    }
}

# The projects 1c scans (PR #512 review): the ones that passed the candidate loop's HOLD check, plus
# every `clones` project no candidate names. A PR needs no live thread to be open, and this is the
# case 1c exists for: its design thread idles at NEXT: none and nobody is left to write the line.
# Only `clones` widens the scan, because a project's repo is read from its clone. Control first and
# the same HOLD skip as the candidate loop, so a held project gets no 1c write. As in
# Invoke-DeclaredProjectsParkWake, the answer stays out of $controlByProject and goes into
# -ControlSink (when given) for the hold-ack pending set only (F1, PR #571 gate round 1).
# -Clones is $sweepIntakeConfig.clones: the OrderedDictionary ConvertFrom-SweepIntakeConfig builds
# from sweep.json, not ConvertFrom-Json's PSCustomObject, so `.Keys` names the projects (PR #512
# review msg-7820 #1; Test-SweepDigest.ps1 pins it on the sweep.json path).
function Get-AutoGateProjects {
    param([string[]]$PassedHold = @(), [string[]]$CandidateProjects = @(), $Clones, [hashtable]$ControlSink = $null)

    $out = @($PassedHold)
    foreach ($proj in @($Clones.Keys | ForEach-Object { [string]$_ } | Where-Object { $CandidateProjects -notcontains $_ })) {
        $control = Invoke-ControlProbe -Project $proj
        if ($null -ne $ControlSink) { $ControlSink[$proj] = $control }
        if (Test-HoldObserved -Control $control) { continue }
        $out += $proj
    }
    return @($out | Sort-Object -Unique)
}

# --- park wake: BLOCKED-ON: threads wake when their trigger fires ------------------------------
# For each distinct project in the sweep list (and, since Slice 3b, each project sweep.json declares
# under `projects` — see Invoke-DeclaredProjectsParkWake), run `python -m spirrow_mindwire.park_wake`
# (T-next-line-carries-who-not-why Slice 3, D-7). It reads every open thread of the project,
# classifies each stopped head (done / blocked_on / unclassified / human_close — the counts the
# digest shows), and for a `BLOCKED-ON: <arm> <ref>` head above `NEXT: <persona>` whose trigger has
# fired writes ONE message ending in `NEXT: <persona>`. The conductor routes that like any handoff.
# (The legacy `STOP: blocked-on <arm>:<ref> wake:<persona>` line above `NEXT: none` is no longer
# read: it is MALFORMED, so it never parks.)
#
# Same placement and fail direction as 1b: after the HOLD check (a held project gets no writes),
# before the head probe (a thread it woke has a moved head and is launched this tick), and
# fail-open on the SWEEP — a broken tick returns $null and the sweep goes on. The classification is
# Python-side; this wrapper never parses a STOP: line.
# D-1: the heads after a step that may have written (1b, park-wake). The normal path writes the step's
# posted_heads over the heads (Update-HeadsFromPosted) and runs nothing. When the step's result is
# unusable (timeout, crash, exit 1) it may have posted to any thread, so the heads are read once more
# with the head probe — the same answer the old order (1b and park-wake BEFORE the probe) gave in that
# case. A failing step costs one listing call, rather than every candidate of the project counting as
# unknown on every tick while it keeps failing. If that probe fails too, the heads are unknown ($null).
function Get-HeadsAfterStep {
    param([string]$Project, [hashtable]$Heads, $Result, [string]$Step,
        [System.Collections.Specialized.OrderedDictionary]$Phases = $null)
    if ($null -eq $Heads) { return $null }
    $next = Update-HeadsFromPosted -Heads $Heads -Result $Result
    if ($null -ne $next) { return , $next }
    Confirm-LogWorthKeeping
    Write-Log "head probe [$Project]: $Step returned no usable result — re-reading heads (it may have posted)"
    # The re-read is a head probe, so its time is added to this project's head[...] phase (D-3):
    # otherwise it would vanish into the gap between the phases and the pre-loop total
    # (PR #517 gate round 1, objection 3).
    $reStartUtc = Get-SweepNowUtc
    $reread = Invoke-HeadProbe -Project $Project
    if ($null -ne $Phases) {
        Add-PreLoopPhase -Phases $Phases -Name "head[$Project]" -Seconds (Get-SweepElapsedSeconds -Since $reStartUtc -Now (Get-SweepNowUtc))
    }
    if ($null -eq $reread) { return $null }
    return , $reread
}

# D-1: $Heads as in Invoke-PrEventAdvanceTick. A project with no head probe (the declared-projects
# scan) passes none: every thread is then read in full, as before.
function Invoke-ParkWakeTick {
    param([string]$Project, [hashtable]$Heads = $null)

    $headsFile = $null
    try {
        $headsFile = New-ProbeInputFile -Json (ConvertTo-HeadsProbeJson -Heads $Heads) -Label "heads-$Project"
        $tailCachePath = Join-Path $tailCacheDir (Get-TailCacheFileName -Project $Project)
        $r = Invoke-BoundedUvProbe -Label "park-wake-$Project" -TimeoutSeconds $ParkWakeProbeTimeoutSeconds `
            -Arguments @('-m', 'spirrow_mindwire.park_wake', '--project', $Project, '--sweep-config', $sweepConfigPath, '--heads-json', $headsFile, '--tail-cache', $tailCachePath)
        if (-not $r.ok) {
            Write-Log "park-wake [$Project]: probe did not complete ($($r.error)) — sweep continues (fail-open)"
            return $null
        }
        $json = Get-ProbeJsonLine -Result $r
        if (-not $json) {
            Write-Log "park-wake [$Project]: no JSON on stdout (exit=$($r.code)) — failing open"
            return $null
        }
        $obj = $json | ConvertFrom-Json
        if ($r.code -ne 0) {
            Write-Log "park-wake [$Project]: tick failed (exit=$($r.code)): $($obj.error)"
            return $null
        }
        if (@($obj.woken).Count -gt 0 -or @($obj.notices).Count -gt 0 -or @($obj.errors).Count -gt 0) {
            Write-Log "park-wake [$Project]: $json"
        }
        return $obj
    }
    catch {
        Write-Log "park-wake [$Project] failed ($($_.Exception.Message)) — sweep continues (fail-open)"
        return $null
    }
    finally {
        if ($headsFile) { Remove-ProbeInputFile -Path $headsFile }
    }
}

# The digest's stop-reason line (T-next-line-carries-who-not-why Slice 3; magickit msg-1015 v11 §1):
# why each open settled thread (`STOP: done` / `BLOCKED-ON:` + `NEXT: <wake>`, or the legacy
# `NEXT: none`) stopped, summed over the projects whose park-wake tick ran this
# tick, plus the unclassified ones by name — those are the candidates for "nobody nominated anyone"
# (msg-2014 §1 (4)). A project whose tick failed is named instead of being counted as zero. Returns
# @() when no project reported, so the digest is unchanged.
function Get-StopClassDigestLines {
    param([hashtable]$ByProject, [string[]]$Failed = @())
    if (($null -eq $ByProject -or $ByProject.Count -eq 0) -and $Failed.Count -eq 0) { return , @() }
    $done = 0; $blocked = 0; $unclassified = 0; $humanClose = 0
    $names = @()
    foreach ($proj in ($ByProject.Keys | Sort-Object)) {
        $c = $ByProject[$proj].counts
        $done += [int]$c.done; $blocked += [int]$c.blocked_on
        $unclassified += [int]$c.unclassified; $humanClose += [int]$c.human_close
        $names += @($ByProject[$proj].unclassified | ForEach-Object { "$proj/$_" })
    }
    $line = "停止理由（決着・待ち）: 決着 $done / 着手条件待ち $blocked / 未分類 $unclassified / 人の close $humanClose"
    if ($Failed.Count -gt 0) { $line += "（取得失敗: $(($Failed | Sort-Object) -join ', ')）" }
    $lines = @($line)
    if ($names.Count -gt 0) {
        $list = "  未分類: " + ($names -join ', ')
        if ($list.Length -gt 300) { $list = $list.Substring(0, 299) + '…' }
        $lines += $list
    }
    $lines += ""
    return , $lines
}

# --- N-3 routing fail-safe surfacing (T-D8-codex-backend-adr14-15-amendment, Bohr msg-6582 gap 1) --
# The Python N-3 router writes a WARNING carrying the token `n3-routing-unresolved` whenever it could
# not read the trusted side and so routed a request to Gemini. That is already safe; what must not
# happen is that it stays that way unnoticed (msg-6477). Following the conductor.stalled /
# conductor.run_timeout pattern, the wrapper — not Python — surfaces it: each run's output is
# counted, the counts accumulate per repo in $n3UnresolvedStatePath, and the daily digest carries
# one line per repo. Not a quarantine, not a halt: the request has already gone to Gemini.
$N3UnresolvedToken = 'n3-routing-unresolved'

# Number of output lines carrying the token. Select-String -SimpleMatch for the same
# array-vs-scalar reason as the `loop control:` filter (Einstein msg-2787).
function Get-N3UnresolvedCount {
    param($Output)
    if ($null -eq $Output) { return 0 }
    return @($Output | Select-String -Pattern $N3UnresolvedToken -SimpleMatch).Count
}

# Adds $Count to $State[$Repo]; a zero count leaves the state untouched.
function Add-N3UnresolvedCount {
    param([hashtable]$State, [string]$Repo, [int]$Count)
    if ($Count -le 0) { return }
    $prev = 0
    if ($State.ContainsKey($Repo)) { $prev = [int]$State[$Repo] }
    $State[$Repo] = $prev + $Count
}

# Digest lines: @() when nothing was counted, so the digest is unchanged; otherwise one row per
# repo (sorted) with its count and the fail-safe it took, then a blank separator.
function Get-N3UnresolvedDigestLines {
    param([hashtable]$Counts)
    $rows = @()
    if ($null -ne $Counts) {
        foreach ($repo in ($Counts.Keys | Sort-Object)) {
            $n = [int]$Counts[$repo]
            if ($n -gt 0) { $rows += "  $repo   $N3UnresolvedToken x$n — routed to Gemini (fail-safe)" }
        }
    }
    if ($rows.Count -eq 0) { return , @() }
    $lines = @("N-3 routing unresolved (codex not used): $($rows.Count) repo(s)") + $rows + @("")
    return , $lines
}

# --- run ---------------------------------------------------------------------------------------
$exitCode = 0
try {
    Write-Log "=== scheduled conductor run starting (host $env:COMPUTERNAME, user $env:USERNAME) ==="
    # tickElapsed's origin (T-sweep-starves-deep-candidates, msg-5590): the START of the tick, so
    # LaunchBudgetSeconds bounds everything (sync, probes, decide, launches), not just the loop.
    $tickStartUtc = Get-SweepNowUtc
    # D-3 (T-sweep-preloop-overhead-exceeds-launch-budget): how long each pre-loop phase took, logged
    # as one line just before the launch loop. Each phase is timed with the same clock as the budget.
    $preLoopPhases = New-PreLoopPhaseLog
    $phaseStartUtc = Get-SweepNowUtc

    # Loaded before the deploy step, which already needs it to dedupe its own alerts.
    $notifyState = Get-JsonState -Path $notifyStatePath

    # Composer cache (T-decision-request-composer S2). Loaded up front for the same reason as
    # $notifyState — the human-terminal branch inside the candidate loop reads and writes it, and a
    # corrupt file collapses to an empty map (see Get-JsonState). An empty map costs at most one
    # fresh composer call per parked thread this tick and self-heals; a missing pending-decisions
    # file is not a fatal condition.
    $pendingDecisionsState = Get-JsonState -Path $pendingDecisionsPath
    # D-3 (T-composer-entrypoint-missing-drops-decision-cards): parked decisions whose material did
    # not reach magickit. Same lifetime as the composer cache: read here, written at the end of the
    # tick next to it. A corrupt file collapses to empty, which loses at most the retry of those
    # keys until their next failure records them again.
    $materialMissingState = Get-JsonState -Path $materialMissingPath

    # Deploy first, so a tick either updates the code or uses it — never both. When the pull moves
    # HEAD this tick STOPS: the wrapper was parsed from the old file at startup while
    # run-conductor.ps1 would be read from disk after the pull, and a sweep spanning two versions is
    # not a thing worth debugging later. The cost is one tick of latency after a merge.
    $sync = Invoke-RepoSync
    Add-PreLoopPhase -Phases $preLoopPhases -Name 'sync' -Seconds (Get-SweepElapsedSeconds -Since $phaseStartUtc -Now (Get-SweepNowUtc))
    if ($null -ne $sync) {
        if ($sync.status -eq 'updated') {
            Confirm-LogWorthKeeping
            $depsNote = if ($sync.synced_deps) { ", deps synced" } else { "" }
            Write-Log "deployed $($sync.from) -> $($sync.to) ($($sync.commits) commit(s)$depsNote)"
            Send-NotificationIfChanged -State $notifyState -Key "__deploy__" `
                -Signature "$($sync.from)->$($sync.to)" `
                -Message ("MindWire: main を取り込みました（$($sync.from) → $($sync.to)、$($sync.commits) commit$depsNote）。" +
                          "この tick は起動せず、次の tick から新しいコードで動きます。")
            Save-JsonState -Path $notifyStatePath -State $notifyState
            Save-JsonState -Path $pendingDecisionsPath -State $pendingDecisionsState
            Write-Log "not launching this tick — the next one runs entirely on the new code"
            return
        }
        elseif ($sync.status -eq 'current') {
            # Buffered, not committed: on an idle tick this collapses away with everything else.
            # Except a venv re-sync (D-2': first tick on a new sync-repo, or a retry after a failed
            # sync that has now succeeded) — that changed the environment, so keep it.
            if ($sync.PSObject.Properties.Name -contains 'synced_deps' -and $sync.synced_deps) {
                Confirm-LogWorthKeeping
                Write-Log "repo up to date ($($sync.head)); venv synced (deps_hash differed from the last successful sync)"
            }
            else { Write-Log "repo up to date ($($sync.head))" }
        }
        else {
            # skipped / blocked / failed. Deliberately NOT committed to the log on its own: the log is
            # not a channel anyone watches, so the notification is the report and the log line is
            # context that flushes with any tick that does something. Suppressed while unchanged, so a
            # week on a feature branch costs one alert, not 2016.
            Write-Log "repo sync $($sync.status): $($sync.reason)"
            Send-NotificationIfChanged -State $notifyState -Key "__deploy_health__" `
                -Signature (Get-DeployHealthSignature -Sync $sync) `
                -Message ("MindWire: main の自動取り込みが **$($sync.status)** です — $($sync.reason)。" +
                          "ループは現在チェックアウトされているコードで動き続けます（古い可能性があります）。")
        }
    }

    # Backstop for probe input files a previous run could not remove (T-parked-humans-probe-has-
    # no-timeout, Bohr msg-5414 §2). Before the sweep, so it runs every tick that sweeps.
    Remove-StaleProbeInputFiles

    # Launch budgets: argument > env > default, and GateBudgetSeconds < LaunchBudgetSeconds, or the
    # tick aborts here as a configuration error (Resolve-SweepBudgets throws). Resolved AFTER the
    # deploy step on purpose: a bad budget must not also stop the sync that could ship its fix.
    $sweepBudgets = Resolve-SweepBudgets -LaunchArgument $LaunchBudgetSeconds -GateArgument $GateBudgetSeconds `
        -LaunchEnv ([Environment]::GetEnvironmentVariable($script:SweepLaunchBudgetEnv)) `
        -GateEnv ([Environment]::GetEnvironmentVariable($script:SweepGateBudgetEnv))

    $candidates = Get-SweepCandidates -Path $sweepConfigPath
    Write-Log "sweep list ($($candidates.Count) candidates from $sweepConfigPath): $(($candidates | ForEach-Object { $_.key }) -join ', ')"

    # Discovery intake (T-sweep-intake-discovery-by-default msg-6776/msg-6778 D-2.5, on top of msg-5889
    # D-2 / msg-5893 D-2.1-D-2.4; lib/UnregisteredIntake.ps1). A live thread sweep.json does not list
    # joins THIS tick's candidates only with intake.mode=on, a usable clones[project], a last_activity_at
    # within intake.max_idle_days and no exclude entry — in memory only, sweep.json is not written. It MUST stay here, before the gate-bootstrap / probe / quarantine / retry-pending /
    # head-skip code below (D-2.3): every filter has to see the added threads, or a quarantined one
    # would launch on every tick. Added threads are ordinary candidates from here on (D-2.2). Refused
    # ones never join, so no state file can get their key (D-2.1); they are carried only to the
    # parked-humans poll and the digest. tests/Test-UnregisteredIntake.ps1 pins the order.
    $phaseStartUtc = Get-SweepNowUtc
    $sweepIntakeConfig = Get-SweepIntakeConfig -Path $sweepConfigPath
    foreach ($w in @(Get-CloneCandidateMismatches -Candidates $candidates -Clones $sweepIntakeConfig.clones)) { Write-Log $w }
    # The liveness walk is wanted only when this tick will send the digest (PR #544 gate advisory 3).
    # Same predicate as the digest branch below, read from the same state file; if the two ever
    # disagree, the digest branch finds no `liveness` key and every project renders unmeasured,
    # never quiet.
    $livenessWalk = Test-DailyDigestDue -DigestState (Get-JsonState -Path $digestStatePath) -Now ([DateTime]::UtcNow) `
        -DeliveryTime $DailyDigestDeliveryTime
    $unregProbe = Invoke-UnregisteredThreadsProbe -SweepConfigPath $sweepConfigPath -Liveness:$livenessWalk
    $unregisteredIntake = Resolve-UnregisteredIntake -Candidates $candidates -Report $unregProbe.report -ProbeError $unregProbe.error `
        -IntakeConfig $sweepIntakeConfig -DaemonRoot $repoRoot
    $candidates = Join-UnregisteredCandidates -Candidates $candidates -Intake $unregisteredIntake
    # The liveness view's "tracked" set: what the loop reaches this tick, i.e. sweep.json's entries
    # plus this tick's auto-registered threads. Captured here because $candidates is re-ordered and
    # filtered below.
    $livenessSweepEntries = @($candidates | ForEach-Object { [PSCustomObject]@{ project = "$($_.project)"; thread_id = "$($_.thread_id)" } })
    Add-PreLoopPhase -Phases $preLoopPhases -Name 'intake' -Seconds (Get-SweepElapsedSeconds -Since $phaseStartUtc -Now (Get-SweepNowUtc))
    if ($unregisteredIntake.probe_error) {
        Write-Log "unregistered intake: ? — $($unregisteredIntake.probe_error) (nothing auto-registered this tick)"
    }
    foreach ($u in @($unregisteredIntake.unmeasured)) {
        Write-Log "unregistered intake [$($u.project)]: ? — not measured ($($u.reason))"
    }
    # Schema drift (T-sweep-intake-discovery-by-default msg-7445): listed items with no last_activity_at
    # key at all. A WARN is kept even on an otherwise quiet tick — eight silent days is what this is for.
    $schemaWarnings = @(Get-UnregisteredIntakeSchemaWarnings -Intake $unregisteredIntake)
    if ($schemaWarnings.Count -gt 0) {
        Confirm-LogWorthKeeping
        foreach ($w in $schemaWarnings) { Write-Log $w }
    }
    # Tag reading (T-sweep-exclude-by-tag msg-8731 D-3): the lookup cap and an unmeasured listing null
    # are WARNs kept on a quiet tick; the listing's tags rollout (partial / complete) is INFO only.
    $tagWarnings = @(Get-UnregisteredIntakeTagWarnings -Intake $unregisteredIntake)
    if ($tagWarnings.Count -gt 0) {
        Confirm-LogWorthKeeping
        foreach ($w in $tagWarnings) { Write-Log $w }
    }
    foreach ($w in @(Get-UnregisteredIntakeTagInfo -Intake $unregisteredIntake)) { Write-Log $w }
    if (@($unregisteredIntake.added).Count -gt 0 -or @($unregisteredIntake.refused).Count -gt 0 -or
        @($unregisteredIntake.shadow).Count -gt 0 -or @($unregisteredIntake.idle).Count -gt 0 -or
        @($unregisteredIntake.time_unknown).Count -gt 0 -or $unregisteredIntake.excluded_count -gt 0) {
        Confirm-LogWorthKeeping
        # The "auto-registered N [...]" prefix is kept verbatim: the PR-2 migration runbook greps it.
        Write-Log ("unregistered intake: auto-registered $(@($unregisteredIntake.added).Count) " +
                   "[$((@($unregisteredIntake.added) | ForEach-Object { $_.key }) -join ', ')], " +
                   "refused $(@($unregisteredIntake.refused).Count) " +
                   "[$((@($unregisteredIntake.refused) | ForEach-Object { "$($_.key) ($($_.reason))" }) -join ', ')], " +
                   "shadow($($unregisteredIntake.mode)) $(@($unregisteredIntake.shadow).Count) " +
                   "[$((@($unregisteredIntake.shadow) | ForEach-Object { $_.key }) -join ', ')], " +
                   "idle>$($unregisteredIntake.max_idle_days)d $(@($unregisteredIntake.idle).Count) " +
                   "[$((@($unregisteredIntake.idle) | ForEach-Object { $_.key }) -join ', ')], " +
                   "time-unknown $(@($unregisteredIntake.time_unknown).Count) " +
                   "[$((@($unregisteredIntake.time_unknown) | ForEach-Object { "$($_.key) ($($_.reason))" }) -join ', ')], " +
                   "excluded $($unregisteredIntake.excluded_count) " +
                   "(list $($unregisteredIntake.excluded_list_count), tag $($unregisteredIntake.excluded_tag_count))")
    }

    # Gate-bootstrap tick, once per distinct (project, repo_dir). Runs BEFORE the main sweep so the
    # alert thread is open by the time the first candidate on a fresh project actually gets picked up.
    # Fail-open by design (Invoke-GateBootstrapTick swallows every kind of local failure and returns
    # $null): a broken alert-opener must not stop the main sweep, which is what actually runs conductors.
    #
    # `repo_dir` is guaranteed non-blank AND fully-qualified absolute here because
    # `Get-SweepCandidates` validates every required field with `IsNullOrWhiteSpace` and then
    # applies `IsPathFullyQualified` to `repo_dir` specifically — both `throw` loudly on the first
    # offender. That is the single validation point for sweep-config well-formedness; do NOT add a
    # silent `continue` here to tolerate what should have been rejected upstream — a broken config
    # must halt the sweep, not cause candidates to vanish without a log line. The PowerShell
    # `IsPathFullyQualified` and Python `PureWindowsPath.is_absolute()` predicates were verified
    # to agree on the same set of accepted paths, so a sweep-driven caller cannot reach Python's
    # fail-closed `UNUSABLE` branch — that branch is now only reachable by non-sweep callers (test
    # harness, ad-hoc CLI use), which is what the Python-side defence is for.
    $gateBootstrapPairs = @{}
    foreach ($c in $candidates) {
        $pairKey = "$($c.project)::$($c.repo_dir)"
        if (-not $gateBootstrapPairs.ContainsKey($pairKey)) {
            $gateBootstrapPairs[$pairKey] = @{ project = $c.project; repo_dir = $c.repo_dir }
        }
    }
    $phaseStartUtc = Get-SweepNowUtc
    foreach ($pair in $gateBootstrapPairs.Values) {
        [void](Invoke-GateBootstrapTick -Project $pair.project -RepoDir $pair.repo_dir)
    }
    Add-PreLoopPhase -Phases $preLoopPhases -Name 'gatebootstrap' -Seconds (Get-SweepElapsedSeconds -Since $phaseStartUtc -Now (Get-SweepNowUtc))

    # One probe per distinct project, not per candidate — the probe returns every thread of a project
    # in a single call, so N candidates in one project still cost one call.
    $headsByProject = @{}
    $controlByProject = @{}
    # Park-wake tick output per project (Slice 3), for the digest's stop-reason line.
    $stopClassByProject = @{}
    $stopClassFailed = @()
    # 1c runs once after this loop, over the projects that passed their HOLD check and every other
    # `clones` project (Get-AutoGateProjects).
    $autoGateProjects = @()
    foreach ($proj in ($candidates | ForEach-Object { $_.project } | Sort-Object -Unique)) {
        # Control first: a project whose hold has already landed needs no head probe at all, so asking
        # in this order keeps a settled HOLD to exactly one MCP read per project per tick. A hold the
        # loop has not acknowledged yet — or acknowledged only before this request (stale, F2) — still
        # gets probed and launched (see Test-HoldObserved) and, if nothing launches, is acknowledged
        # by the sweep after the candidate loop (F1).
        $phaseStartUtc = Get-SweepNowUtc
        $c = Invoke-ControlProbe -Project $proj
        Add-PreLoopPhase -Phases $preLoopPhases -Name "control[$proj]" -Seconds (Get-SweepElapsedSeconds -Since $phaseStartUtc -Now (Get-SweepNowUtc))
        $controlByProject[$proj] = $c
        if ($null -ne $c) {
            # F4b (Bohr msg-2789 §3): include desired_at/observed_at on the probe line, and — when
            # the operator has asked for HOLD but the acknowledgement is missing or stale — emit a
            # SEPARATE, greppable line with the prefix ``HOLD NOT ACKNOWLEDGED``. The separate line
            # is deliberate: msg-2733 §6 documents that prior instances of this defect were seen,
            # correctly suspected, then dismissed as timing noise because no named log entry pinned
            # them. A distinct substring makes classification stick — the operator's dashboard, a
            # grep, or an alert rule can hook it without pattern-matching a values-heavy probe row.
            $desiredAtDisplay = if ($null -eq $c.desired_at)  { '(null)' } else { "$($c.desired_at)" }
            $observedAtDisplay = if ($null -eq $c.observed_at) { '(null)' } else { "$($c.observed_at)" }
            Write-Log ("control probe [{0}]: desired={1} desired_at={2} observed={3} observed_at={4} configured={5}" -f `
                $proj, $c.desired_state, $desiredAtDisplay, $c.observed_state, $observedAtDisplay, $c.configured)

            if ($c.desired_state -eq 'hold') {
                # Fresh-vs-stale ack decision (F4b). Bohr msg-2789 §3 F2-a: comparison MUST be on
                # parsed [datetimeoffset] values, not on raw ISO-8601 strings — the parse and the
                # verdict live in Test-HoldAckStale (see that function's block-comment for the
                # false-positive and lag-source fixes from PR #279 naysayer review). The same verdict
                # gates the launch (Test-HoldObserved, F2) and puts the project up for the sweep's own
                # acknowledgement after the candidate loop (F1), so this line cannot disagree with
                # what the sweep does.
                $ackVerdict = Test-HoldAckStale -Control $c
                if ($null -ne $ackVerdict) {
                    # F4c: keep the warning on a tick that does nothing else too; Write-QuietSummary
                    # would drop the buffer, and this line is the record of how long a hold went
                    # unacknowledged. While the ack does not land (reports keep failing, an in-flight
                    # row stays) it is kept every tick, on purpose — there is no throttling.
                    Confirm-LogWorthKeeping
                    Write-Log ("HOLD NOT ACKNOWLEDGED [{0}] — desired_at={1} observed_at={2} ({3})" -f `
                        $proj, $desiredAtDisplay, $observedAtDisplay, $ackVerdict.Reason)
                }
            }
        }
        if (Test-HoldObserved -Control $c) { continue }
        $autoGateProjects += $proj
        # D-1 (T-sweep-preloop-overhead-exceeds-launch-budget, Bohr msg-7853): control -> head probe
        # -> 1b -> park-wake. The head probe runs first so 1b and park-wake can skip re-reading the
        # threads whose head has not moved (their tail cache). A thread they write to still shows a
        # moved head in this same tick: each returns `posted_heads`, which is written over the heads
        # before the next step (Update-HeadsFromPosted) — no second head probe. A step whose result
        # is unusable may have written anywhere, so the project's heads become unknown (fail-open).
        $phaseStartUtc = Get-SweepNowUtc
        $h = Invoke-HeadProbe -Project $proj
        Add-PreLoopPhase -Phases $preLoopPhases -Name "head[$proj]" -Seconds (Get-SweepElapsedSeconds -Since $phaseStartUtc -Now (Get-SweepNowUtc))
        if ($null -ne $h) { Write-Log "head probe [$proj]: $($h.Count) threads reported" }
        # 1b (T-pr-event-advances-thread): after the HOLD check, so a held project gets no 1b
        # writes either. Fail-open (see Invoke-PrEventAdvanceTick).
        $phaseStartUtc = Get-SweepNowUtc
        $prEvent = Invoke-PrEventAdvanceTick -Project $proj -Heads $h
        Add-PreLoopPhase -Phases $preLoopPhases -Name "1b[$proj]" -Seconds (Get-SweepElapsedSeconds -Since $phaseStartUtc -Now (Get-SweepNowUtc))
        $h = Get-HeadsAfterStep -Project $proj -Heads $h -Result $prEvent -Step '1b' -Phases $preLoopPhases
        # Park wake (Slice 3, D-7): same slot and same reasons as 1b above.
        $phaseStartUtc = Get-SweepNowUtc
        $parkWake = Invoke-ParkWakeTick -Project $proj -Heads $h
        Add-PreLoopPhase -Phases $preLoopPhases -Name "parkwake[$proj]" -Seconds (Get-SweepElapsedSeconds -Since $phaseStartUtc -Now (Get-SweepNowUtc))
        if ($null -ne $parkWake) { $stopClassByProject[$proj] = $parkWake } else { $stopClassFailed += $proj }
        $h = Get-HeadsAfterStep -Project $proj -Heads $h -Result $parkWake -Step 'park-wake' -Phases $preLoopPhases
        $headsByProject[$proj] = $h
    }

    # Control answers of the projects no candidate names (`clones` and sweep.json `projects`), probed by
    # Get-AutoGateProjects and Invoke-DeclaredProjectsParkWake. Kept apart from $controlByProject (see
    # those functions); only the hold-ack pending set below reads it, so a held project with zero
    # candidates is acknowledged too (F1, PR #571 gate round 1). Later probe of the same project wins.
    $offCandidateControl = @{}
    $phaseStartUtc = Get-SweepNowUtc
    $passedHoldProjects = Get-AutoGateProjects -PassedHold $autoGateProjects `
        -CandidateProjects @($candidates | ForEach-Object { $_.project } | Sort-Object -Unique) `
        -Clones $sweepIntakeConfig.clones -ControlSink $offCandidateControl
    $autoGate = Invoke-AutoGateTick -Projects $passedHoldProjects
    $autoGateDigestLines = @(if ($null -ne $autoGate -and $autoGate.cap_line) { $autoGate.cap_line })
    # T-gate-fires-on-review-request v1.1 §B: review-request notices that could not be written.
    $autoGateDigestLines += @(if ($null -ne $autoGate -and $autoGate.notice_line) { $autoGate.notice_line })
    Add-PreLoopPhase -Phases $preLoopPhases -Name 'autogate' -Seconds (Get-SweepElapsedSeconds -Since $phaseStartUtc -Now (Get-SweepNowUtc))

    # T-thread-relations-unused-so-parallel-rule-cannot-be-checked: once per tick, before any launch,
    # so every turn of this tick reads the same references index (D-2); the digest reads the lines (D-3).
    $phaseStartUtc = Get-SweepNowUtc
    $threadRefsProbe = Invoke-ThreadReferencesProbe -SweepConfigPath $sweepConfigPath
    if ($threadRefsProbe.error) { Write-Log "thread references: ? — $($threadRefsProbe.error) (no references block this tick)" }
    $threadRefsDigestLines = @(Get-ThreadReferencesDigestLines -Report $threadRefsProbe.report -ProbeError $threadRefsProbe.error `
        -MaxLines $ThreadReferencesDigestMaxLines)
    Add-PreLoopPhase -Phases $preLoopPhases -Name 'threadrefs' -Seconds (Get-SweepElapsedSeconds -Since $phaseStartUtc -Now (Get-SweepNowUtc))

    # settled_close (boundary 6): the same projects as 1c. Off by default, and off it spawns nothing.
    $phaseStartUtc = Get-SweepNowUtc
    $null = Invoke-SettledCloseTick -Projects $passedHoldProjects -SweepConfigPath $sweepConfigPath `
        -TimeoutSeconds $PrEventAdvanceProbeTimeoutSeconds `
        -Invoke { param($a, $t, $l) Invoke-BoundedUvProbe -Arguments $a -TimeoutSeconds $t -Label $l }
    Add-PreLoopPhase -Phases $preLoopPhases -Name 'settledclose' -Seconds (Get-SweepElapsedSeconds -Since $phaseStartUtc -Now (Get-SweepNowUtc))

    # ledger_drift (design v0.3): the same projects, read only. Off by default, and off it spawns nothing.
    $phaseStartUtc = Get-SweepNowUtc
    $null = Invoke-LedgerDriftTick -Projects $passedHoldProjects -SweepConfigPath $sweepConfigPath `
        -TimeoutSeconds $PrEventAdvanceProbeTimeoutSeconds `
        -Invoke { param($a, $t, $l) Invoke-BoundedUvProbe -Arguments $a -TimeoutSeconds $t -Label $l }
    Add-PreLoopPhase -Phases $preLoopPhases -Name 'ledgerdrift' -Seconds (Get-SweepElapsedSeconds -Since $phaseStartUtc -Now (Get-SweepNowUtc))

    # S3b-1 (Bohr msg-6525): projects sweep.json declares under `projects` that no candidate names
    # are classified too. See Invoke-DeclaredProjectsParkWake.
    $phaseStartUtc = Get-SweepNowUtc
    $declaredScan = Invoke-DeclaredProjectsParkWake `
        -Declared (Get-SweepDeclaredProjects -Path $sweepConfigPath) `
        -CandidateProjects @($candidates | ForEach-Object { $_.project } | Sort-Object -Unique) `
        -ControlSink $offCandidateControl
    foreach ($k in $declaredScan.byProject.Keys) { $stopClassByProject[$k] = $declaredScan.byProject[$k] }
    $stopClassFailed += @($declaredScan.failed)
    Add-PreLoopPhase -Phases $preLoopPhases -Name 'declaredparkwake' -Seconds (Get-SweepElapsedSeconds -Since $phaseStartUtc -Now (Get-SweepNowUtc))

    # --- resource-axis HOLD: one probe per DISTINCT repo_dir (§5a v2, D-KEY-4c) ----------------
    # Batch the resolver call once per tick. The distinct repo_dir set is small (7 today per
    # msg-2871), so this is bounded work; even in the worst case where every candidate has a
    # distinct clone, the CLI reads stdin once and answers once.
    #
    # Fail-open (D-KEY-4c(2)): a $null return, an empty owner_map, or an unresolved entry all
    # cause `Test-HoldForCandidate` to return $false — the candidate then falls through to the
    # existing project-only HOLD check, which is today's behaviour.
    #
    # Runs AFTER the control loop so we already know which projects the control probe reported
    # HELD; the resource-axis gate composes with those verdicts inside Test-HoldForCandidate.
    $distinctRepoDirs = @($candidates | ForEach-Object { $_.repo_dir } | Sort-Object -Unique)
    $phaseStartUtc = Get-SweepNowUtc
    $predictedResourceByRepoDir = Invoke-PredictedResourceProbe -RepoDirs $distinctRepoDirs
    Add-PreLoopPhase -Phases $preLoopPhases -Name 'resource' -Seconds (Get-SweepElapsedSeconds -Since $phaseStartUtc -Now (Get-SweepNowUtc))
    $sweepOwnerMap = Get-SweepOwnerMap -Path $sweepConfigPath

    if ($null -eq $predictedResourceByRepoDir) {
        Write-Log "resource-axis HOLD gate disabled this tick (probe failed) — project-axis only"
    }
    else {
        # Emit the observed resource for each repo_dir so the operator can copy it into
        # `sweep.json` owner_map without re-typing. Also emit each entry's reason on failure
        # (D-KEY-4c(4) requires the derivation chain be diagnosable).
        foreach ($rd in ($predictedResourceByRepoDir.Keys | Sort-Object)) {
            $entry = $predictedResourceByRepoDir[$rd]
            if ([string]::IsNullOrWhiteSpace($entry.predicted_resource)) {
                Write-Log "predicted resource [$rd]: UNRESOLVED — $($entry.reason)"
            }
            else {
                Write-Log "predicted resource [$rd]: $($entry.predicted_resource)"
            }
        }
        # Loudly report owner_map entries that match no observed resource (typo, or a repo
        # the sweep no longer touches). Loud, not fatal — the operator sees it, the sweep runs.
        $observedResources = @{}
        foreach ($e in $predictedResourceByRepoDir.Values) {
            if (-not [string]::IsNullOrWhiteSpace($e.predicted_resource)) {
                $observedResources[$e.predicted_resource] = $true
            }
        }
        foreach ($k in @($sweepOwnerMap.Keys)) {
            if (-not $observedResources.ContainsKey($k)) {
                Write-Log ("WARN sweep.json owner_map entry '$k' matches no observed resource this tick " +
                           "(typo? project retired from sweep?)")
            }
        }
    }
    # Summon (Bohr msg-6745 v1.1 指摘 3 (b)): the owning projects of owner_map that no candidate names
    # are read too, so a Summon in such a project holds the candidates writing to its repository on
    # this tick instead of being found by their conductor one launch later. The rows go into
    # $controlByProject, which the resource-axis HOLD gate also reads: a HOLD on such an owner now
    # holds those candidates here as well (before, its row was missing and the gate failed open).
    foreach ($ownerProj in @($sweepOwnerMap.Values | Sort-Object -Unique)) {
        if ($controlByProject.ContainsKey($ownerProj)) { continue }
        $oc = Invoke-ControlProbe -Project $ownerProj
        $controlByProject[$ownerProj] = $oc
        if ($null -ne $oc) {
            Write-Log ("control probe [{0}] (owner_map owner): desired={1} observed={2}" -f $ownerProj, $oc.desired_state, $oc.observed_state)
        }
    }

    $quarantineState = Get-JsonState -Path $quarantineStatePath
    $evaluatedState = Get-JsonState -Path $evaluatedStatePath
    $digestState = Get-JsonState -Path $digestStatePath
    # Snapshot the keys present at sweep start. Used by Merge-StateForWrite at flush time to
    # distinguish "operator removed this during the sweep" (must not resurrect) from "sweep never
    # touched this" (already-agreed value, keep). See Merge-StateForWrite's header for the full
    # contract. Only quarantine.json needs this — the head-skip state file has a single writer
    # (scripts/head_skip_decide.py) and is never edited by an operator during a sweep.
    $quarantineOriginalKeys = @($quarantineState.Keys)
    # T-retry-once-before-quarantine D-3. Single writer (this sweep), so no original-keys snapshot.
    $retryState = ConvertTo-RetryPendingState -Raw (Get-JsonState -Path $retryPendingStatePath)
    $nowUtc = [DateTime]::UtcNow

    # --- head-skip decide batch (Bohr msg-1430 §W-2) --------------------------------------------
    # One `--mode decide` invocation per project, over the candidates that have NOT already been
    # excluded by hold / quarantine. Held projects (the ones the loop has acknowledged) do not
    # need a decide at all — every candidate on them is dropped in the candidate loop below.
    # Verdicts are collected into a single map keyed by the "$project/$thread_id" sweep key so
    # the candidate loop can look one up without knowing which project it came from.
    #
    # W-3 layer 2: an `ok=$false` return is a SYSTEMIC failure (interpreter missing, decide
    # crashed, output not JSON). It THROWS out of the try{} above, which lands in the wrapper's
    # top-level catch → $exitCode=1 → tick aborts with no state writes. If `decide` is broken,
    # `commit-launch` is broken too (same interpreter, same module), and spawning a conductor
    # anyway would launch without recording — bypassing backoff entirely.
    #
    # W-2c: every candidate that got a decide verdict this tick (LAUNCH / DEFER / SKIP) is
    # counted as an evaluation for the starvation clock. Refreshed in a dedicated pass below,
    # before the launch loop, so a candidate that we then choose NOT to spawn (a DEFER, or a
    # LAUNCH-verdict candidate that arrives after the tick's first LAUNCH) still has its clock
    # updated. Without W-2c, the new SKIP verdicts (stop-token = human / none) would be
    # structurally invisible to the starvation metric and re-play msg-1427 §1's 12-hour silence
    # on the metric layer.
    $headSkipMode = Get-HeadSkipMode
    $decideStartUtc = Get-SweepNowUtc
    $decideVerdicts = @{}
    foreach ($proj in ($candidates | ForEach-Object { $_.project } | Sort-Object -Unique)) {
        $projControl = $controlByProject[$proj]
        if (Test-HoldObserved -Control $projControl) { continue }
        $projHeads = $headsByProject[$proj]
        $projCands = @($candidates | Where-Object { $_.project -eq $proj })
        # Exclude anything already quarantined — the wrapper does not launch it either way, and
        # asking `decide` about it would mint an observation-only record for a thread we will
        # not launch. Better to leave the CLI's state untouched for a thread we are not driving.
        $eligible = @()
        foreach ($c in $projCands) {
            if ($quarantineState.ContainsKey($c.key)) { continue }
            # A retry-pending thread is deliberately NOT excluded (T-retry-once-before-quarantine
            # D-1): its retry is fired only on a LAUNCH verdict, so backoff paces it like any launch.
            $hid = if ($null -ne $projHeads -and $projHeads.ContainsKey($c.thread_id)) { "$($projHeads[$c.thread_id])" } else { "" }
            $ctl = if ($null -ne $projControl) { "$($projControl.desired_state)" } else { "" }
            $eligible += @{ thread_id = $c.thread_id; head_msg_id = $hid; control_state = $ctl }
        }
        if ($eligible.Count -eq 0) { continue }
        $decideResult = Invoke-HeadSkipDecide -Project $proj -Candidates $eligible `
            -StateFilePath $headSkipStatePath -Mode $headSkipMode
        if (-not $decideResult.ok) {
            # W-3 layer 2 — fail closed. Any non-zero exit / crash / parse failure lands here.
            Confirm-LogWorthKeeping
            Write-Log "head_skip decide FAILED for project $proj — $($decideResult.error)"
            throw ("head_skip decide systemic failure on project '$proj': $($decideResult.error). " +
                   "The tick is aborted (fail-closed per Bohr msg-1430 §W-3): a broken decide " +
                   "implies a broken commit-launch, and launching conductors without recording " +
                   "them would bypass the backoff CAP.")
        }
        foreach ($tid in $decideResult.verdicts.Keys) {
            $decideVerdicts["$proj/$tid"] = $decideResult.verdicts[$tid]
        }
    }

    $decideSeconds = Get-SweepElapsedSeconds -Since $decideStartUtc -Now (Get-SweepNowUtc)
    Add-PreLoopPhase -Phases $preLoopPhases -Name 'decide' -Seconds $decideSeconds

    # W-2c: refresh the starvation clock for every candidate that received a decide verdict.
    # See Update-EvaluatedTimestamp's header for the full "which dispositions count as evaluated"
    # rule. Doing this BEFORE the launch loop guarantees a DEFER'd or SKIPped candidate cannot
    # slip through — even if a break earlier in the loop stops the sweep short.
    foreach ($k in $decideVerdicts.Keys) {
        Update-EvaluatedTimestamp -State $evaluatedState -Key $k -Now $nowUtc
    }

    # Age-driven state transitions on quarantine entries. Run BEFORE the candidate loop so the
    # transition notification fires even on ticks where nothing else happens (an escalated thread is
    # by definition one nobody has touched for 24h — we cannot wait for its own launch to notice).
    foreach ($k in @($quarantineState.Keys)) {
        $rec = $quarantineState[$k]
        if (-not $rec.first_failure_at) { continue }
        $firstAt = ConvertTo-UtcInstant $rec.first_failure_at
        $derived = Get-DerivedQuarantineState -FirstFailureAt $firstAt -Now $nowUtc
        if ($rec.state -ne $derived) {
            $prev = $rec.state
            $rec.state = $derived
            $quarantineState[$k] = $rec
            $age = Format-DurationDigest -Span ($nowUtc - $firstAt)
            Confirm-LogWorthKeeping
            Write-Log "quarantine state transition: $k $prev -> $derived (age $age)"
            $msg = switch ($derived) {
                'escalated' { "MindWire: 隔離スレッド **$k** が escalated になりました (経過 $age)。ダイジェスト先頭に別掲されます。" }
                'stale'     { "MindWire: 隔離スレッド **$k** が stale です (経過 $age)。直すか、スレッドを畳むか決めてください。" }
                default     { $null }
            }
            if ($msg) {
                Send-StopNotificationIfChanged -State $notifyState -Key "__quarantine_transition__/$k" `
                    -Signature "${derived}:$($rec.first_failure_at)" -Message $msg
            }
        }
    }

    # The live sweep list, as a bare key list. Passed to the starvation report (which pivots on it,
    # not on $EvaluatedState.Keys) and used below to prune stale keys and record first-seen times.
    $liveKeys = @($candidates | ForEach-Object { $_.key })

    # Prune any key that is no longer on the sweep list. Left in place, folded threads sit in the
    # state file forever and their timestamps eventually age past the threshold — spamming the daily
    # digest with entries the operator can no longer act on. Pruning is safe: a thread put back on
    # the list will get a fresh first_seen_at on the very same tick.
    foreach ($k in @($evaluatedState.Keys)) {
        if ($liveKeys -notcontains $k) { [void]$evaluatedState.Remove($k) }
    }
    # Same prune for retry-pending (Remove-RetryPendingNotLive's header). Report mode never writes
    # retry-pending.json, so pruning the in-memory copy there changes nothing on disk.
    foreach ($k in (Remove-RetryPendingNotLive -RetryState $retryState -LiveKeys $liveKeys)) {
        Confirm-LogWorthKeeping
        Write-Log "retry-dropped ${k}: no longer on the sweep list — pending retry discarded (not quarantined)"
    }

    # Record first-seen for every live candidate that has never entered the file. This is the
    # timestamp the starvation clock ticks from when the candidate never actually launches (held on
    # creation, immediately quarantined, or permanently 'not-reached' behind a K-budget hit). Set
    # BEFORE any per-candidate decision so a held/quarantined-on-creation thread still starts its
    # clock.
    foreach ($k in $liveKeys) {
        if (-not $evaluatedState.ContainsKey($k)) {
            $evaluatedState[$k] = @{ first_seen_at = $nowUtc.ToString("o") }
        }
    }

    # --- launch fairness (T-sweep-starves-deep-candidates, Bohr msg-5592 / msg-5596) ------------
    # launch_wait_since from the verdicts: SKIP clears it, LAUNCH sets it if absent, DEFER keeps it.
    # Each candidate that actually launches clears it again in the loop. Report mode is a dry run
    # that launches nothing, so it leaves the clock alone (otherwise every LAUNCH would accrue wait
    # and show up as launch-wait starvation for a sweep that was never meant to launch).
    if ($headSkipMode -ne 'report') {
        Update-LaunchWaitFromVerdicts -EvaluatedState $evaluatedState -Verdicts $decideVerdicts -Now $nowUtc
    }
    # Dispatch order: non-launch candidates first (sweep.json order), then the gate lane, then the
    # role lane, each lane oldest launch_wait_since first (Get-OrderedSweepCandidates). The dispatch
    # loop below must iterate `$candidates` (tests/Test-SweepSequentiality.ps1 S2), so the ordered
    # list is put in that variable for the loop and the sweep.json order is restored right after it.
    # Everything after the loop that walks $candidates (the not-reached pass, the parked-humans poll)
    # keeps sweep.json order.
    # Summon (T-human-call-priority-interrupt PR-2, v1.6 §2): what each candidate is this tick —
    # the Summon itself (lane 0), held by one, held because a Summon read was malformed, or not
    # affected — from the control rows already read above. No extra MCP call.
    $summonByKey = @{}
    foreach ($c in $candidates) {
        $summonByKey[$c.key] = Get-SummonDisposition -Candidate $c -ControlByProject $controlByProject `
            -PredictedResourceByRepoDir $predictedResourceByRepoDir -OwnerMap $sweepOwnerMap
    }
    foreach ($proj in @($controlByProject.Keys | Sort-Object)) {
        $ps = Get-ProjectSummon -ControlByProject $controlByProject -Project $proj
        if ($ps.kind -eq 'valid') {
            Confirm-LogWorthKeeping
            Write-Log "SUMMON ACTIVE [$proj]: thread=$($ps.thread_id) since=$($ps.since.ToString('o')) by=$($ps.by)"
        }
        elseif ($ps.kind -eq 'malformed') {
            Confirm-LogWorthKeeping
            Write-Log "WARN SUMMON MALFORMED [$proj]: active_summon does not match the contract — every candidate in its scope is HELD (fail-safe)"
        }
    }
    $sweepOrderCandidates = $candidates
    # Role-lane alternation (T-role-lane-starves-under-one-launch-per-tick): the saved class orders
    # the role lane; missing / bad state keeps the old order. Read once, at the start of the tick.
    $roleClassState = ConvertTo-RoleClassState (Get-JsonState -Path $roleClassStatePath)
    # The value as of the current run: moves only when a save this tick succeeds.
    $roleClassCurrent = $roleClassState
    $roleClassOldest = Get-RoleClassOldestWait -Candidates $sweepOrderCandidates -Verdicts $decideVerdicts `
        -EvaluatedState $evaluatedState -Now $nowUtc -SummonByKey $summonByKey
    $shortLaunched = 0
    $shortOver600 = 0
    $roleClassWorked = '-'
    $candidates = Get-OrderedSweepCandidates -Candidates $sweepOrderCandidates -Verdicts $decideVerdicts `
        -EvaluatedState $evaluatedState -Now $nowUtc -SummonByKey $summonByKey -LastServedRoleClass $roleClassState
    $gateCandidateCount = @($candidates | Where-Object {
        $decideVerdicts.ContainsKey($_.key) -and
        (Get-SweepLane -Verdict $decideVerdicts[$_.key] -Summon $summonByKey[$_.key]) -eq 'gate' }).Count
    $launchScheduler = New-LaunchScheduler -LaunchBudgetSeconds $sweepBudgets.launch -GateBudgetSeconds $sweepBudgets.gate
    # loopElapsed's origin: decide time is excluded, so a slow decide cannot close the gate lane
    # (Einstein msg-5589). The tick budget (tickElapsed) still includes it.
    $loopStartUtc = Get-SweepNowUtc
    $preLoopSeconds = Get-SweepElapsedSeconds -Since $tickStartUtc -Now $loopStartUtc
    # D-3: the per-phase line, every tick. What no phase covers (state loads, quarantine transitions,
    # the ordering pass) is the difference between their sum and pre-loop.
    $preLoopPhasesLine = Format-PreLoopPhasesLine -Phases $preLoopPhases
    Write-Log ("$preLoopPhasesLine (pre-loop={0}s launch budget={1}s)" -f (Format-PreLoopSeconds $preLoopSeconds), $sweepBudgets.launch)
    if ($preLoopSeconds -ge $sweepBudgets.launch) {
        Confirm-LogWorthKeeping
        $overheadWhat = if ($decideSeconds -ge $sweepBudgets.launch) { 'decide overhead exceeds launch budget' }
                        else { 'pre-loop overhead exceeds launch budget' }
        Write-Log (("WARN $overheadWhat (pre-loop={0:N1}s decide={1:N1}s launch budget={2}s) — nothing will be " +
                    "launched this tick; fix the budget or the slow phase") -f $preLoopSeconds, $decideSeconds, $sweepBudgets.launch)
    }
    # D-4: do not stay silent while ticks launch nothing (v1.5 state machine, deploy/lib/PreLoopBudget.ps1).
    # Reader: the operator, through the notification webhook (Send-NotificationIfChanged) — not a
    # chatroom thread. The machine state and the dedup record are saved here, together, so a throw
    # later in the tick cannot leave one ahead of the other (as in the dirty-clone block below).
    $preLoopNowEpoch = Get-PreLoopEpochSeconds -Utc $loopStartUtc
    $preLoopLevel = Get-PreLoopBudgetLevel -PreLoopSeconds $preLoopSeconds -BudgetSeconds $sweepBudgets.launch
    $preLoopBudgetState = ConvertTo-PreLoopBudgetState -Raw (Get-JsonState -Path $preLoopBudgetStatePath)
    Add-PreLoopBudgetSample -State $preLoopBudgetState -NowEpoch $preLoopNowEpoch -PreLoopSeconds $preLoopSeconds -Level $preLoopLevel
    $preLoopAlert = Step-PreLoopBudgetState -State $preLoopBudgetState -Level $preLoopLevel -NowEpoch $preLoopNowEpoch
    # PR-2b: what this sweep holds back, for the stall-ledger. Saved once, after the candidate loop.
    $launchDeferred = ConvertTo-LaunchDeferred -State (Get-JsonState -Path $launchDeferredStatePath)
    $deferralDetail = @{}   # candidate key -> the held-back cause's detail
    $deferralSince = @{}    # candidate key -> the cause's own start, where it has one
    $preLoopActive = $preLoopBudgetState.notified_level -in @('near', 'over')
    $preLoopSince = if ($preLoopActive -and $null -ne $preLoopBudgetState.streak_started_at) {
        [DateTimeOffset]::FromUnixTimeSeconds([long]$preLoopBudgetState.streak_started_at).UtcDateTime.ToString('o') } else { '' }
    Update-LaunchDeferredHost -State $launchDeferred -Cause 'pre_loop_budget' -Active $preLoopActive `
        -NowIso $loopStartUtc.ToString('o') -Since $preLoopSince `
        -Detail ("{0}: pre-loop={1:N1}s launch budget={2}s" -f $preLoopBudgetState.notified_level, $preLoopSeconds, $sweepBudgets.launch)
    if ($null -ne $preLoopAlert) {
        Confirm-LogWorthKeeping
        Write-Log "pre-loop budget alert: $($preLoopAlert.kind) (level=$preLoopLevel, signature=$($preLoopAlert.signature))"
        Send-StopNotificationIfChanged -State $notifyState -Key $script:PreLoopNotifyKey -Signature $preLoopAlert.signature `
            -Message (Format-PreLoopBudgetMessage -Alert $preLoopAlert -PreLoopSeconds $preLoopSeconds `
                -BudgetSeconds $sweepBudgets.launch -PhasesLine $preLoopPhasesLine)
    }
    Save-JsonState -Path $preLoopBudgetStatePath -State (ConvertTo-PreLoopBudgetStateFile -State $preLoopBudgetState)
    if ($null -ne $preLoopAlert) { Save-JsonState -Path $notifyStatePath -State $notifyState }

    $inner = Join-Path $PSScriptRoot "run-conductor.ps1"
    $didWork = $false
    $attempt = 0
    $launched = 0
    $skipped = 0
    $held = 0
    $quarantineSkipped = 0     # candidates dropped because already quarantined
    $newlyQuarantined = 0      # failed retries quarantined this tick
    # T-retry-once-before-quarantine D-5: K counts FAILURES (first failures + failed retries), not
    # quarantines — a first failure no longer quarantines, but it is still a failure in this sweep.
    $sweepFailures = 0
    $retryScheduled = 0        # first failures put on retry-pending this tick
    $retryRecovered = 0        # retries that exited 0 this tick
    $retryLaunched = 0         # launches this tick that were a retry
    $quarantineErrorCodes = @()  # error_code per failure this tick ('' if none) — K alert only
    $notReached = 0            # candidates the sweep never got to (K-cap, worked-and-broke)
    $sweepSignature = @()
    $dispositions = @{}        # key -> "worked" | "no-work" | "head-skipped" | "quarantined-skipped" | "held" | "not-reached"
    $breakReason = $null       # human-readable reason for a mid-sweep break, or $null if it ran to end
    $systemicHit = ''          # PR-2b: the K-budget hit of this sweep, in words ('' = not hit)
    # repo keys (ConvertTo-DirtyCloneRepoKey) whose clone the daemon refused this tick (exit
    # $DirtyCloneExitCode). Per tick only; the persistent record is $dirtyClonesParked below.
    $dirtyRepoDirs = @{}
    # repo keys whose preflight was deferred (exit $PreflightDeferredExitCode) this tick: the rest of
    # that repo_dir's candidates are skipped this tick only (design v1 D-5); nothing is persisted.
    $preflightDeferredRepoDirs = @{}
    $preflightDeferredEpisodes = ConvertTo-PreflightDeferredEpisodes -State (Get-JsonState -Path $preflightDeferredStatePath)
    $spawnRefusedState = ConvertTo-SpawnRefusedState -State (Get-JsonState -Path $spawnRefusedStatePath)
    $spawnRefusedPruned = Remove-SpawnRefusedNotCandidates -State $spawnRefusedState -CandidateKeys @($candidates | ForEach-Object { $_.key })
    if ($spawnRefusedPruned.Count -gt 0) {
        Save-JsonState -Path $spawnRefusedStatePath -State $spawnRefusedState
        Write-Log "spawn-refused: dropped $($spawnRefusedPruned.Count) entr(ies) no longer in the sweep: $($spawnRefusedPruned -join ', ')"
    }
    # D-3b: an episode ends when its thread leaves the sweep or is quarantined (an episode never
    # outlives a quarantine record, so a Clear-Quarantine always starts the thread afresh).
    $naysayerHoldState = ConvertTo-NaysayerHoldState -State (Get-JsonState -Path $naysayerHoldStatePath)
    $naysayerHoldPruned = Remove-NaysayerHoldNotCandidates -State $naysayerHoldState -CandidateKeys @(
        $candidates | Where-Object { -not $quarantineState.ContainsKey($_.key) } | ForEach-Object { $_.key })
    if ($naysayerHoldPruned.Count -gt 0) {
        Save-JsonState -Path $naysayerHoldStatePath -State $naysayerHoldState
        Write-Log "naysayer-hold: ended $($naysayerHoldPruned.Count) episode(s) whose thread left the sweep or is quarantined: $($naysayerHoldPruned -join ', ')"
    }
    # PR-B: projects whose unacknowledged HOLD met a parked clone this tick, and the projects a launch
    # Projects whose HOLD is not (freshly) acknowledged, each mapped to the `--why` the sweep's own
    # acknowledgement will carry, and the projects a launch was attempted for this tick. Both are per
    # tick; Invoke-HoldAckViaPark reads them after the loop. F1 (T-hold-observed-freshness-and-
    # unlaunched-tick-ack): EVERY such project starts as `no-launch`, not only a parked one (PR-B) —
    # a held project with nothing to launch otherwise never gets its acknowledgement (the deadlock
    # msg-3268 named). The parked skip below narrows the reason to `dirty-clone-parked`. The verdict
    # is Test-HoldAckStale, the same one the warning line and Test-HoldObserved use. The projects come
    # from the candidate-derived $controlByProject AND from $offCandidateControl (`clones` / declared
    # projects no candidate names): a held project with zero candidates has nothing to launch by
    # definition, and is exactly the case F1 exists for (PR #571 gate round 1).
    $holdAckViaPark = @{}
    foreach ($ackProj in @($controlByProject.Keys | Sort-Object)) {
        if ($null -ne (Test-HoldAckStale -Control $controlByProject[$ackProj])) { $holdAckViaPark[$ackProj] = 'no-launch' }
    }
    foreach ($ackProj in @($offCandidateControl.Keys | Where-Object { -not $controlByProject.ContainsKey($_) } | Sort-Object)) {
        $ackVerdictOff = Test-HoldAckStale -Control $offCandidateControl[$ackProj]
        if ($null -ne $ackVerdictOff) {
            Confirm-LogWorthKeeping
            Write-Log "HOLD NOT ACKNOWLEDGED [$ackProj]: no candidate — $($ackVerdictOff.Reason); the sweep acknowledges it after the candidate loop"
            $holdAckViaPark[$ackProj] = 'no-launch'
        }
    }
    $launchedProjects = @{}
    # PR-B (PR-gate #560 obj 1): a missing ledger is created holding the `*` (absent) sentinel here,
    # before any candidate, so a tick where every candidate is parked still creates it.
    $inflightInit = Initialize-InflightLedger -Path $inflightStatePath -NowIso ((Get-Date).ToUniversalTime().ToString('o'))
    foreach ($ev in $inflightInit.events) { Write-Log "inflight: $ev" }
    if (-not $inflightInit.ok) { Write-Log "WARN inflight: could not create $inflightStatePath ($($inflightInit.error)) — hold-ack via park stays withheld; launches unaffected" }
    # D-3b/c (T-clone-guard-pin-ignored-only-in-mindwire v2.1): repos parked by an earlier exit 8.
    # Each gets exactly one `mindwire clone-check` here, before any candidate is looked at: exit 0
    # releases it (its candidates launch this tick, launches_same_head starting at 1 because the
    # refused launches were reverted), anything else keeps it parked.
    $dirtyClonesParked = ConvertTo-DirtyCloneParking -State (Get-JsonState -Path $dirtyClonesStatePath)
    # PR-2 (D-2): per-repo candidate counts for the dirty-clone alert's "parked candidates" line.
    $candidateCountsByRepo = Get-CandidateCountsByRepo -Candidates $candidates
    # PR-3: the exit-8 path's per-tick retreat-record table, read lazily (see the exit-8 branch).
    $recordsByRepoTick = $null
    if ($dirtyClonesParked.Count -gt 0) {
        $nowIsoPark = (Get-Date).ToUniversalTime().ToString('o')
        $null = Update-DirtyCloneParking -Parked $dirtyClonesParked -NotifyState $notifyState `
            -Probe { param($d) Invoke-CloneCheck -RepoDir $d } -NowIso $nowIsoPark `
            -Recover { param($d) Invoke-CloneRecover -RepoDir $d } `
            -ParkedCounts $candidateCountsByRepo -RecordsPath $cloneRetreatRecordsPath
        Save-JsonState -Path $dirtyClonesStatePath -State $dirtyClonesParked
        # Persist the notification state in the same breath as the parking state (PR #435 gate,
        # round 1): a release removes the repo's alert signature from $notifyState, and the only
        # other save of it is at the end of the sweep — a throw anywhere in between would leave
        # dirty-clones.json saying "released" while notified.json still holds the old signature,
        # so the SAME fault coming back would be silently deduped. The two files move together.
        Save-JsonState -Path $notifyStatePath -State $notifyState
    }

    # Stop reasons that need Takahito. Mirrors StopReason in conductor/core.py — `human` plus every
    # `*_to_human` fallback are all "the loop parked on a human", and round_cap / empty_thread are
    # anomalies he would otherwise never hear about. Only `none` (settled) is silent, because that is
    # the normal end of a thread and the sweep just moves on.
    #
    # Do NOT narrow this to `reason -eq 'human'`: measured 2026-08-02, the first live sweep produced
    # `no_progress_to_human`, which such a check silently drops.
    #
    # The map (both the KEY SET, used below as the notification predicate, and the VALUES, used in
    # the raw-ping fallback body a few lines down) is the SOT in deploy/lib/StopReason.ps1. The
    # header of the ENRICHED notification (Format-DecisionMessage's $header) reads through the same
    # SOT via New-NotificationHeader — see T-park-alert-says-judgement-when-it-is-a-fault msg-1465.
    $needsHuman = Get-StopReasonPhraseMap

    # T-ephemeral-impl-clone-slot-per-thread A3: the slot pool is used only when [loop].slots_root
    # is set (refused by the Python config until A4). $null keeps the shared-clone path unchanged.
    $slotMode = Get-SlotModeConfig -ConfigPath $configPath
    if ($null -ne $slotMode) {
        Write-Log "slot mode: slots_root=$($slotMode.slots_root) slots_per_repo=$($slotMode.slots_per_repo)"
    }
    $slotStateDir = Join-Path $dataDir 'state'
    $script:slotOpen = $null
    if ($null -ne $slotMode) { Invoke-QuarantineGc -SlotsRoot $slotMode.slots_root -StateDir $slotStateDir }
    Invoke-PrecedentsHealth -StateDir $slotStateDir

    # ADR-23 4c-3b: with [executor_pool].executor_recover on, `mindwire executor-recover` runs once
    # per tick and any non-zero exit launches nothing this tick (the candidate loop below skips every
    # candidate; each candidate's own checks still apply when it is allowed).
    # Off (the default) the CLI is not run at all (INV-0). Pinned by tests/Test-ExecutorRecoverGate.ps1.
    $executorRecover = Invoke-ExecutorRecoverGate -ConfigPath $configPath -StateDir $slotStateDir `
        -TimeoutSeconds $PrEventAdvanceProbeTimeoutSeconds `
        -Invoke { param($a, $t, $l) Invoke-BoundedUvProbe -Arguments $a -TimeoutSeconds $t -Label $l }
    $executorRecoverAllowed = [bool]$executorRecover.Allowed
    if (-not $executorRecoverAllowed) { Write-Log "$($executorRecover.LogLine) (no launch this tick)" }

    foreach ($cand in $candidates) {
        if (-not $executorRecoverAllowed) { continue }
        $attempt++
        $thread = $cand.thread_id

        # HOLD is per project, so it takes every one of that project's candidates out at once — but
        # only once the loop has acknowledged the hold (Test-HoldObserved). Until then the candidate
        # falls through and launches, which is what lands the acknowledgement.
        #
        # Not counted as "skipped" (that word means "head unchanged, nothing to do"); a held project
        # has work and is being deliberately withheld, and reporting the two the same way would make
        # an operator's HOLD look like an idle loop in the log and the summary.
        $control = $controlByProject[$cand.project]
        if (Test-HoldObserved -Control $control) {
            $held++
            $dispositions[$cand.key] = 'held'
            Write-Log "candidate $attempt/$($candidates.Count): $($cand.key) — project HELD (desired=hold, loop observed hold), not launching"
            continue
        }

        # Resource-axis HOLD (T-loop-control-keyed-by-project-resource-is-the-repo §5a v2):
        # if the candidate writes to a repo that some OTHER project's HOLD covers, HOLD this
        # one too — this is what the operator meant when they set a HOLD on the repo's owning
        # project. Additive over the per-project check above: false-positives here become a
        # diagnosable stall (the derivation chain is logged), false-negatives degrade to today.
        # Fail-open on every arm; see Test-HoldForCandidate and Invoke-PredictedResourceProbe.
        if (Test-HoldForCandidate -Candidate $cand `
                -PredictedResourceByRepoDir $predictedResourceByRepoDir `
                -OwnerMap $sweepOwnerMap -ControlByProject $controlByProject) {
            $held++
            $dispositions[$cand.key] = 'held'
            $predicted = $predictedResourceByRepoDir[$cand.repo_dir].predicted_resource
            $ownerProject = $sweepOwnerMap[$predicted]
            Write-Log ("candidate $attempt/$($candidates.Count): $($cand.key) — resource HELD via " +
                       "repo_dir=$($cand.repo_dir) -> predicted_resource=$predicted -> owning_project=$ownerProject " +
                       "(that project's desired=hold, loop observed hold), not launching")
            continue
        }

        # Quarantine check — before the head-skip cache. A quarantined thread is not launched by
        # this wrapper until a human runs Clear-Quarantine. It IS counted toward starvation (the
        # design's Q4 honesty rule: hiding a suppressed area on the "how long since I actually
        # evaluated?" metric is exactly the silent-degradation this file exists to end).
        if ($quarantineState.ContainsKey($cand.key)) {
            $rec = $quarantineState[$cand.key]
            $stateLabel = if ($rec.state) { $rec.state } else { 'quarantined' }
            $ageStr = ""
            if ($rec.first_failure_at) {
                try {
                    $firstAt = ConvertTo-UtcInstant $rec.first_failure_at
                    $ageStr = " age=$(Format-DurationDigest -Span ($nowUtc - $firstAt))"
                } catch { }
            }
            $quarantineSkipped++
            $dispositions[$cand.key] = 'quarantined-skipped'
            Write-Log "candidate $attempt/$($candidates.Count): $($cand.key) — [$stateLabel]$ageStr, not launching (Clear-Quarantine to release)"
            continue
        }

        # Naysayer backend hold (T-transient-naysayer-502-should-not-quarantine D-3/D-4). The cap is
        # judged here on every tick, before every other candidate-level wait (dirty clone, preflight
        # deferred, spawn refused) that can coexist with an open episode (Obj-1-1, PR-gate r1 #2): past the deadline or at 30 holds the
        # thread is quarantined WITHOUT launching (no Lexora call); inside its wait it is skipped.
        $nhDisposition = Get-NaysayerHoldDisposition -State $naysayerHoldState -Key $cand.key -NowUtc $nowUtc
        if ($nhDisposition -eq 'cap') {
            $nhRec = $naysayerHoldState[$cand.key]
            $dispositions[$cand.key] = 'naysayer-hold-cap'
            $nhNowIso = $nowUtc.ToString('o')
            $quarantineState[$cand.key] = New-QuarantineRecord `
                -FirstFailureAt "$($nhRec.first_at)" -ExitCode $NaysayerBackendHeldExitCode `
                -StopReason 'naysayer_backend_held' -FailureHead $null -FailureControl $null `
                -SessionLogPath '' -SessionLogTail @("naysayer hold cap: lexora_reason=$($nhRec.last_reason) attempts=$($nhRec.attempts) deadline=$($nhRec.deadline)") `
                -FailureClass (Get-NaysayerHoldFailureClass -Record $nhRec) `
                -LastFailureAt "$($nhRec.last_at)" -ConsecutiveFailures ([int]$nhRec.attempts)
            $newlyQuarantined++
            [void]$naysayerHoldState.Remove($cand.key)
            # The cap is the quarantine (no retry-once: the holds were the retries, D-4); a stale
            # pending retry must not shorten the thread's next run after Clear-Quarantine.
            [void]$retryState.pending.Remove($cand.key)
            Save-JsonState -Path $naysayerHoldStatePath -State $naysayerHoldState
            # Same key as every quarantine notice; built apart so it reads as this site's own call.
            $nhQuarantineKey = '__quarantine__/' + $cand.key
            Send-StopNotificationIfChanged -State $notifyState -Key $nhQuarantineKey `
                -Signature "${nhNowIso}:$($NaysayerBackendHeldExitCode):naysayer_backend_held" `
                -Message (Get-NaysayerHoldCapMessage -Key $cand.key -Record $nhRec -NowUtc $nowUtc)
            Save-JsonState -Path $notifyStatePath -State $notifyState
            Write-Log "naysayer-hold-cap→quarantined $($cand.key): lexora_reason=$($nhRec.last_reason) attempts=$($nhRec.attempts) first_at=$($nhRec.first_at) deadline=$($nhRec.deadline) — not launched"
            continue
        }
        # Dirty shared clone (design v4 D-2): an earlier candidate this tick was refused on this
        # same repo_dir. Launching would only be refused again. Not quarantined, not retry-pending.
        if (Test-DirtyCloneSkip -RepoDir $cand.repo_dir -DirtyRepoDirs $dirtyRepoDirs) {
            $dispositions[$cand.key] = 'dirty-clone-skip'
            Write-Log "dirty-clone-skip $($cand.key): repo_dir=$($cand.repo_dir) was refused as dirty earlier this tick, not launching"
            continue
        }
        # Parked by an earlier tick and still not clean after this tick's clone-check (D-3c): no
        # LAUNCH commit, no daemon. Nothing about the thread is recorded — it is not its fault.
        if (Test-DirtyCloneSkip -RepoDir $cand.repo_dir -DirtyRepoDirs $dirtyClonesParked) {
            $dispositions[$cand.key] = 'dirty-clone-parked'
            Write-Log "dirty-clone-parked $($cand.key): repo_dir=$($cand.repo_dir) is parked (clone not clean), not launching"
            # PR-B: no launch will land this hold's acknowledgement; the sweep reports it after the loop.
            # The project is already pending (`no-launch`) if its hold is not freshly acknowledged;
            # this only names the reason more precisely.
            if ($holdAckViaPark.ContainsKey($cand.project)) { $holdAckViaPark[$cand.project] = 'dirty-clone-parked' }
            continue
        }
        # Preflight deferred earlier this tick on this same repo_dir (GitHub transiently unreachable):
        # no LAUNCH commit, no daemon. Its retry-pending record, if any, is not touched (D-5a).
        if (Test-DirtyCloneSkip -RepoDir $cand.repo_dir -DirtyRepoDirs $preflightDeferredRepoDirs) {
            $dispositions[$cand.key] = 'preflight-deferred-skipped'
            Write-Log "preflight-deferred-skipped $($cand.key): repo_dir=$($cand.repo_dir) had its preflight deferred earlier this tick, not launching"
            continue
        }
        # Spawn refused before start on an earlier tick, still inside its backoff (Takahito 2026-12-02):
        # no LAUNCH commit, no daemon, so no backend call either. Retry-pending is not touched.
        if (Test-SpawnRefusedWaiting -State $spawnRefusedState -Key $cand.key -NowUtc $nowUtc) {
            $srRec = $spawnRefusedState[$cand.key]
            $dispositions[$cand.key] = 'spawn-refused-wait'
            Write-Log "spawn-refused-wait $($cand.key): $($srRec.attempts) refusal(s) before start since $($srRec.first_at); next attempt at $($srRec.next_at), not launching"
            continue
        }
        if ($nhDisposition -eq 'wait') {
            $nhRec = $naysayerHoldState[$cand.key]
            $dispositions[$cand.key] = 'naysayer-hold-wait'
            Write-Log "naysayer-hold-wait $($cand.key): $($nhRec.attempts) hold(s) since $($nhRec.first_at), lexora_reason=$($nhRec.last_reason); next attempt at $($nhRec.next_at) (deadline $($nhRec.deadline)), not launching"
            continue
        }

        $heads = $headsByProject[$cand.project]
        $probeHead = if ($null -ne $heads -and $heads.ContainsKey($thread)) { $heads[$thread] } else { $null }
        # $null when the control probe could not read the state — unknown, so nothing is skipped.
        $currentControl = if ($null -ne $control) { $control.desired_state } else { $null }

        # --- head-skip nomination-predicate verdict lookup (Bohr msg-1430 §W-2) ------------------
        # The batch decide call above populated $decideVerdicts for every non-held, non-quarantined
        # candidate. Its verdict per key is the sole authority for LAUNCH / DEFER / SKIP; the
        # old Test-CanSkip is gone. See head_skip.py for the two-stage judgment (Stage 1 =
        # stop tokens {none, human} → SKIP; Stage 2 = LAUNCH or DEFER, never SKIP).
        $v = if ($decideVerdicts.ContainsKey($cand.key)) { $decideVerdicts[$cand.key] } else { $null }
        if ($null -eq $v) {
            # No verdict for a candidate that was not held / quarantined is a wiring bug —
            # decide's contract is: every eligible candidate we sent, we receive a verdict for.
            # Fail closed rather than silently launch (which would bypass backoff on subsequent
            # ticks: no verdict this tick means no commit-launch, so the record is missing for
            # the next).
            throw "head_skip decide returned no verdict for $($cand.key) — sweep aborted (contract violation)"
        }
        $decision = "$($v.decision)"

        if ($decision -eq 'skip') {
            $skipped++
            $dispositions[$cand.key] = 'head-skipped'
            $sweepSignature += "$($cand.key)=$probeHead"
            # No Update-EvaluatedTimestamp here — the batch pass above (W-2c) already refreshed
            # every decide-visited candidate's clock. Repeating it would be a no-op but the
            # duplication would be a lie: it would suggest the refresh depends on the disposition,
            # which is the exact confusion the batch refresh exists to end.
            # reason names WHICH stage skipped (stop-token / terminal-stop:* / thread-<status>);
            # the token alone is empty on a status skip and would say nothing.
            Write-Log "candidate $attempt/$($candidates.Count): $($cand.key) — head_skip SKIP (reason=$($v.reason), token=$($v.token), head $probeHead), not launching"
            # Stage 0 (T-sweep-admission-ignores-thread-status): a finished thread still listed in
            # sweep.json is an operator bookkeeping slip. Log only — no notification, because it
            # would fire every tick until the entry is removed. Grep for STALE SWEEP ENTRY.
            if ("$($v.reason)" -like 'thread-*') {
                $staleStatus = if ($v.PSObject.Properties.Name -contains 'thread_status') { "$($v.thread_status)" } else { '' }
                Write-Log "STALE SWEEP ENTRY [$($cand.key)]: status=$staleStatus — sweep.json から外すこと"
            }
            continue
        }
        if ($decision -eq 'defer') {
            $skipped++     # counted as "skipped" for the summary — same operator meaning: "not launching this tick"
            $dispositions[$cand.key] = 'head-deferred'
            # No Update-EvaluatedTimestamp for the same reason as SKIP above (W-2c batch refresh).
            $delaySec = if ($v.PSObject.Properties.Name -contains 'delay_seconds') { [int]$v.delay_seconds } else { 0 }
            $eligibleAt = if ($v.PSObject.Properties.Name -contains 'eligible_at') { $v.eligible_at } else { '' }
            Write-Log "candidate $attempt/$($candidates.Count): $($cand.key) — head_skip DEFER (attempts=$($v.attempts_before), delay=${delaySec}s, eligible_at=$eligibleAt), not launching"
            continue
        }
        # decision must be 'launch' — anything else is a contract violation.
        if ($decision -ne 'launch') {
            throw "head_skip decide returned unexpected decision '$decision' for $($cand.key)"
        }
        # Summon (v1.6 §2). After HOLD and quarantine (HOLD -> quarantine -> Summon): a LAUNCH that a
        # Summon holds is not launched, and keeps its launch_wait_since, so it rejoins its lane at its
        # old place once the Summon is gone. Path (b) of the summon_yield record (I-SY1 / I-SY2): the
        # one Update-SummonYield, with -Delivered $false. Report mode writes nothing.
        $summonDisp = $summonByKey[$cand.key]
        if ($null -ne $summonDisp -and $summonDisp.kind -eq 'malformed') {
            $held++
            $dispositions[$cand.key] = 'held'
            Write-Log "candidate $attempt/$($candidates.Count): $($cand.key) — Summon read malformed for project $($summonDisp.malformed_project), HELD (fail-safe), not launching (launch_wait_since kept)"
            continue
        }
        if ($null -ne $summonDisp -and $summonDisp.kind -eq 'yield') {
            $held++
            $dispositions[$cand.key] = "held-by-summon:$($summonDisp.yield_to)"
            Write-Log "candidate $attempt/$($candidates.Count): $($cand.key) — held-by-summon:$($summonDisp.yield_to), not launching (launch_wait_since kept)"
            if ($headSkipMode -ne 'report') {
                $syEntry = Get-SummonYieldEntry -EvaluatedState $evaluatedState -Key $cand.key
                $sySha = if (Test-SummonYieldNeedsSha -Entry $syEntry -Delivered $false -YieldTo $summonDisp.yield_to) {
                    Get-SummonMainSha -RepoDir $cand.repo_dir } else { $null }
                Set-SummonYieldEntry -EvaluatedState $evaluatedState -Key $cand.key -Entry (
                    Update-SummonYield -Entry $syEntry -Delivered $false -YieldTo $summonDisp.yield_to -MainSha $sySha -Now $nowUtc)
            }
            continue
        }
        # Report mode: dry-run. The CLI touched no state, so we must not commit-launch or spawn.
        # This is how an operator measures "what would come out of a wire commit" per msg-1430 §W-5.
        if ($headSkipMode -eq 'report') {
            $dispositions[$cand.key] = 'report-launch'
            Write-Log "candidate $attempt/$($candidates.Count): $($cand.key) — head_skip LAUNCH (report mode: not spawning, token=$($v.token))"
            continue
        }

        # Admission (T-sweep-starves-deep-candidates, msg-5596): checked immediately before each
        # launch, against the two clocks. Every decision is recorded in $launchScheduler.attempts.
        $lane = Get-SweepLane -Verdict $v
        $admitNow = Get-SweepNowUtc
        $admission = Request-LaunchAdmission -Scheduler $launchScheduler -Lane $lane -Key $cand.key `
            -TickElapsed (Get-SweepElapsedSeconds -Since $tickStartUtc -Now $admitNow) `
            -LoopElapsed (Get-SweepElapsedSeconds -Since $loopStartUtc -Now $admitNow)
        if (-not $admission.admit) {
            if ($admission.scope -eq 'break') {
                Confirm-LogWorthKeeping
                Write-Log "candidate $attempt/$($candidates.Count): $($cand.key) — launch budget spent (lane=$lane), not launching it or anything after it (launch_wait_since kept)"
                $breakReason = 'time-budget'
                break
            }
            Write-Log "candidate $attempt/$($candidates.Count): $($cand.key) — gate lane closed ($($admission.reason)), not launching (launch_wait_since kept)"
            continue
        }

        Confirm-LogWorthKeeping
        Write-Log "--- candidate $attempt/$($candidates.Count): $($cand.key) (head_skip LAUNCH, lane=$lane, admission=$($admission.reason), reason=$($v.reason), token=$($v.token)) ---"
        # A3 (msg-9386 D-1 改訂 2/4/7, msg-9754 §1-§4): in slot mode, borrow a slot before anything
        # about this launch is recorded. A gate-lane launch stops before the implementer turn
        # (Get-ConductorLaneArgs), so it borrows nothing. No free slot: not launched, not parked. A park
        # stops this thread only, through the per-thread quarantine record.
        $slotLease = $null
        if ($null -ne $slotMode -and $lane -ne 'gate') {
            $slotRepo = Get-SlotRepoName -RepoDir $cand.repo_dir
            $slotTurnId = New-SlotTurnId -NowUtc ((Get-Date).ToUniversalTime())
            $originUrl = Get-SlotOriginUrl -RepoDir $cand.repo_dir
            $hooksPath = Get-SlotHooksPath -RepoDir $cand.repo_dir
            $prepRun = Invoke-SlotPrep -SlotsRoot $slotMode.slots_root -Repo $slotRepo -OriginUrl $originUrl -HooksPath $hooksPath `
                -StateDir $slotStateDir -SlotsPerRepo $slotMode.slots_per_repo -ThreadId $thread -TurnId $slotTurnId
            $prepRow = Get-SlotRow -Stdout $prepRun.stdout -Prefix 'MINDWIRE_SLOT_PREP '
            $slotDecision = Get-SlotPrepDecision -Code $prepRun.code -Row $prepRow -Repo $slotRepo `
                -CandidateKey $cand.key -Stderr $prepRun.stderr
            Send-SlotNotices -NotifyState $notifyState -Notices $slotDecision.notices
            if ($slotDecision.action -eq 'wait') {
                Complete-LaunchAttempt -Scheduler $launchScheduler -Lane $lane -Outcome 'slot-waiting'
                $dispositions[$cand.key] = 'slot-waiting'
                $deferralDetail[$cand.key] = "$($slotDecision.detail)"
                if ($null -ne $prepRow -and $prepRow.waiting_since) { $deferralSince[$cand.key] = $prepRow.waiting_since }
                Write-Log "slot-waiting $($cand.key): $($slotDecision.detail) — not launched, not parked (launch_wait_since kept)"
                continue
            }
            if ($slotDecision.action -eq 'park') {
                Complete-LaunchAttempt -Scheduler $launchScheduler -Lane $lane -Outcome 'slot-parked'
                $dispositions[$cand.key] = "slot-parked:$($slotDecision.park_code)"
                $quarantineState[$cand.key] = New-QuarantineRecord `
                    -FirstFailureAt ((Get-Date).ToUniversalTime().ToString('o')) -ExitCode $prepRun.code `
                    -StopReason $slotDecision.park_code -FailureHead $probeHead -FailureControl $currentControl `
                    -SessionLogPath $logPath -SessionLogTail @("$($slotDecision.detail)") -FailureClass 'clone_slot'
                $newlyQuarantined++
                Write-Log "slot-parked $($cand.key): $($slotDecision.park_code) — $($slotDecision.detail) (this thread only)"
                continue
            }
            $slotLease = @{ repo = $slotRepo; slot = $slotDecision.slot; slot_name = $slotDecision.slot_name; turn_id = $slotDecision.turn_id }
            Write-Log "slot-borrowed $($cand.key): $($slotLease.slot) turn=$($slotLease.turn_id)"
            # Until slot-finish or a release has run, the lease is open. If anything throws out of
            # this iteration (the not-launched catch rethrows; the conductor run can throw), the wrapper's
            # top-level finally closes it (Close-OpenSlot): kept if spawned, released if not.
            $script:slotOpen = @{ lease = $slotLease; spawned = $false; key = $cand.key; thread = $thread
                                  project = $cand.project; slots_root = $slotMode.slots_root; state_dir = $slotStateDir }
        }
        # commit-launch BEFORE spawn: the "session-start-before write" contract that survives a
        # forced kill (head_skip.py docstring, test #10). The record is written with
        # attempts_after=v.attempts_after so the backoff floor applies to any retry, even one after
        # a mid-flight OS-level kill.
        $commitPayload = if ($v.PSObject.Properties.Name -contains 'commit_launch_payload') { $v.commit_launch_payload } else { $null }
        if ($null -eq $commitPayload) {
            throw "head_skip decide returned a LAUNCH verdict without a commit_launch_payload for $($cand.key)"
        }
        # PR-B: persist the in-flight mark before anything about this launch is recorded or spawned.
        # Placed ahead of commit-launch (not only ahead of the spawn) so a refused mark leaves no
        # LAUNCH record behind. If it cannot be written nothing launches, and since the data
        # directory is what failed, nothing after it would either: stop the tick's launches.
        $launchedProjects[$cand.project] = $true
        $mark = Add-InflightMark -Path $inflightStatePath -Project $cand.project `
            -Key $cand.key -NowIso ((Get-Date).ToUniversalTime().ToString('o'))
        $inflightLaunchId = $mark.launch_id
        foreach ($ev in $mark.events) { Write-Log "inflight $($cand.key): $ev" }
        if (-not $mark.ok) {
            Undo-SlotBorrow -Lease $slotLease -StateDir $slotStateDir -CandidateKey $cand.key
            $script:slotOpen = $null
            Write-Log "inflight-mark-unwritable $($cand.key): $($mark.error) — not launching it or anything after it"
            $breakReason = 'inflight-mark-unwritable'
            break
        }
        # PR-B addendum (Bohr msg-8857, go Einstein): from here to the conductor spawn nothing has
        # been started, and every way this span ends without launching is a terminating error (a
        # failed commit-launch throws; so can the config writes and summon helpers). The catch drops
        # only this launch's own row and rethrows, so a launch that never ran leaves no row. The
        # spawn stays OUTSIDE the try: once it is called the child may have started, and the row
        # then follows the exit-code rule below (kept on exit 7 or a throw).
        try {
            $commitResult = Invoke-HeadSkipCommitLaunch -Payload $commitPayload -StateFilePath $headSkipStatePath
            if (-not $commitResult.ok) {
                # Systemic failure of the same class as decide fail-close: if commit-launch is broken
                # then decide is broken too, so we must abort the tick rather than spawn a conductor
                # that will not be recorded.
                Write-Log "head_skip commit-launch FAILED for $($cand.key) — $($commitResult.error)"
                throw ("head_skip commit-launch systemic failure on $($cand.key): $($commitResult.error). " +
                       "The tick is aborted (fail-closed per Bohr msg-1430 §W-3).")
            }
            if ($commitResult.warning) {
                Write-Log "WARN T42 stall watchdog disabled for $($cand.key) this launch — $($commitResult.warning)"
            }

            # All three must move together: the daemon reads the thread from [conductor] but the project
            # and the implementer's clone from [loop], so a stale [loop] would drive the right thread
            # against the wrong repo.
            Set-TomlValue -Path $configPath -Section 'loop'      -Key 'project'        -Value $cand.project
            # A3: in slot mode the implementer's clone is the borrowed slot, so reap_orphans (whose
            # targets are sessions with cwd == repo_dir) reaches the borrowed slot only (Obj-36-3).
            $turnRepoDir = if ($null -ne $slotLease) { $slotLease.slot } else { $cand.repo_dir }
            Set-TomlValue -Path $configPath -Section 'loop'      -Key 'repo_dir'       -Value $turnRepoDir
            Set-TomlValue -Path $configPath -Section 'conductor' -Key 'task_thread_id' -Value $thread

            $launched++
            # Past commit-launch, so this IS a launch: G counts it, and the wait clock clears.
            Complete-LaunchAttempt -Scheduler $launchScheduler -Lane $lane -Outcome 'launched'
            Clear-LaunchWait -EvaluatedState $evaluatedState -Key $cand.key
            # Role-lane alternation: this run's class, and when it started (short_duration_gt_600s).
            $turnClass = Get-SweepTurnClass -Verdict $v
            $runStartedUtc = Get-SweepNowUtc
            if ($lane -eq 'role' -and $turnClass -eq 'short') { $shortLaunched++ }
            # T42 stall watchdog: hand the conductor the same-head launch count the commit above just
            # recorded, pinned to the head it was counted on. The conductor stands down (posts STALLED,
            # `NEXT: human`, exit 0) at the threshold; the sweep only counts (it never posts).
            $stallArgs = @('--launches-same-head', "$($commitResult.launches_same_head)")
            if ($commitResult.head_msg_id) { $stallArgs += @('--launch-head-msg-id', "$($commitResult.head_msg_id)") }
            # T-retry-once-before-quarantine D-4: a launch of a retry-pending thread IS its one retry.
            # --retry-of lets the conductor warn roles in RETRY_NOTICE_ROLES (the implementer) that the
            # failed launch may already have pushed / opened a PR / commented on this same head. It is
            # passed only when the head IS that same head (Test-RetryNoticeHeadMatches): on a moved head
            # the notice would claim a failed attempt at a message nobody has attempted yet.
            if ($retryState.pending.ContainsKey($cand.key)) {
                $retryLaunched++
                $pendingForLaunch = $retryState.pending[$cand.key]
                $retryOf = Get-RetryOfArgument -Record $pendingForLaunch
                if (Test-RetryNoticeHeadMatches -Record $pendingForLaunch -ProbeHead "$probeHead") {
                    $stallArgs += @('--retry-of', $retryOf)
                    Write-Log "retry-launch $($cand.key): --retry-of $retryOf (same head $probeHead, launches_same_head=$($commitResult.launches_same_head))"
                }
                else {
                    $failedHead = $pendingForLaunch.failure_fingerprint.head
                    Write-Log "retry-launch $($cand.key): head moved ($failedHead -> $probeHead) — no --retry-of notice; still the one retry of $retryOf"
                }
            }
            # Gate-only slice (T-sweep-starves-deep-candidates PR-B, msg-6313 §1′): a gate-lane launch
            # stops before the implementer's turn; that turn is launched later from the role lane. Kept
            # apart from $stallArgs (the T42 / retry arguments) and re-assigned on every candidate, so
            # nothing can accumulate across iterations (PR #458 gate advisory).
            $laneArgs = @(Get-ConductorLaneArgs -Lane $lane)
            # Summon (v1.6 §4 / v1.4): the owning project whose Summon is also in scope, and — whenever
            # this thread has a summon_yield record — the resume notice, with origin/main read now.
            # Re-assigned on every candidate like $laneArgs.
            $summonArgs = @(Get-SummonOwnerArgs -Disposition $summonDisp)
            $resumeEntry = Get-SummonYieldEntry -EvaluatedState $evaluatedState -Key $cand.key
            if ($null -ne $resumeEntry) {
                $summonArgs += @(Get-ResumeNoticeArgs -Entry $resumeEntry -MainSha (Get-SummonMainSha -RepoDir $cand.repo_dir -Refresh))
                Write-Log "resume-notice $($cand.key): $($summonArgs -join ' ')"
            }
        }
        catch {
            $undo = Remove-InflightMark -Path $inflightStatePath -LaunchId $inflightLaunchId `
                -NowIso ((Get-Date).ToUniversalTime().ToString('o'))
            foreach ($ev in $undo.events) { Write-Log "inflight $($cand.key): $ev" }
            if ($undo.ok) { Write-Log "inflight $($cand.key): not launched — row $inflightLaunchId removed" }
            else { Write-Log "WARN inflight $($cand.key): not launched, row $inflightLaunchId not removed ($($undo.error)) — kept" }
            throw
        }
        # A3 (msg-9391 Obj-33-1): the spawning marker goes up right before the child starts. The
        # conductor runs in this process (the inner script), so there is no child pid to record as
        # `running`; the lease keeps this wrapper's pid, and a wrapper that dies without its
        # finally leaves the lease kept (job_containment_unverified, msg-9395 Obj-35-1 §2).
        if ($null -ne $slotLease) {
            $rc = Invoke-SlotLease -Action 'spawning' -StateDir $slotStateDir -Repo $slotLease.repo `
                -SlotName $slotLease.slot_name -TurnId $slotLease.turn_id
            if ($rc -ne 0) { Write-Log "WARN slot $($cand.key): spawning mark not written (exit=$rc) — launching anyway" }
        }
        # The slot's turn id reaches the conductor, which writes it into its session-board claim
        # record so `mindwire slot-recover` can close that turn's row (T-session-board-row-orphaned-
        # by-host-crash v2 Obj-1-3). Every launch sets or clears it right here, so a value left by
        # an earlier launch that threw is never seen by this one (no try here: the `& $inner` span
        # is pinned outside any try by tests/Test-HoldAckViaPark.ps1).
        if ($null -ne $slotLease) { $env:MINDWIRE_SLOT_TURN_ID = "$($slotLease.turn_id)" }
        else { Remove-Item Env:MINDWIRE_SLOT_TURN_ID -ErrorAction SilentlyContinue }
        $slotFinished = $false
        if ($null -ne $script:slotOpen) { $script:slotOpen.spawned = $true }
        $output = (& $inner @stallArgs @laneArgs @summonArgs *>&1) | ForEach-Object { "$_" }
        $code = if ($null -ne $LASTEXITCODE) { $LASTEXITCODE } else { 0 }
        Remove-Item Env:MINDWIRE_SLOT_TURN_ID -ErrorAction SilentlyContinue
        # Duplicate holders, and (D-2, T-session-board-rows-leak-without-host-crash) rows the run left
        # open. Sent here, before anything branches on the exit code, so a raised run (exit 1) still
        # notifies. One notice per send (deploy/lib/SessionBoardHolder.ps1 Send-SessionBoardRunNotices).
        $null = Send-SessionBoardRunNotices -Output $output -Send {
            param([string]$Key, [string]$Signature, [string]$Message)
            Send-NotificationIfChanged -State $notifyState -Key $Key -Signature $Signature -Message $Message
        }
        # A3 (msg-8047 D-4, msg-9400 §1-§2, msg-9402 Obj-36-4): once the run's end is confirmed —
        # including the hard budget's confirmed kill (exit 6) — the slot is checked, recorded, and
        # only then released or quarantined. Exit 7 is a kill that could not be confirmed: a session
        # may still be writing in the slot, so slot-finish does not run and the lease stays held
        # (PR #594 gate Obj-1-1; the same rule as the inflight row below). A throw out of the run
        # skips this and is handled by the top-level finally (Close-OpenSlot), the same way.
        if ($null -ne $slotLease) {
            $slotAfter = Complete-SlotAfterRun -Lease $slotLease -Code $code -SlotsRoot $slotMode.slots_root `
                -Project $cand.project -StateDir $slotStateDir -ThreadId $thread -CandidateKey $cand.key `
                -Output ($output -join "`n")
            if ($slotAfter.park_code) {
                $quarantineState[$cand.key] = New-QuarantineRecord `
                    -FirstFailureAt ((Get-Date).ToUniversalTime().ToString('o')) -ExitCode $code `
                    -StopReason $slotAfter.park_code -FailureHead $probeHead -FailureControl $currentControl `
                    -SessionLogPath $logPath -SessionLogTail @("slot $($slotLease.slot) quarantine failed") -FailureClass 'clone_slot'
                $newlyQuarantined++
                Write-Log "slot-parked $($cand.key): $($slotAfter.park_code) (this thread only)"
            }
            $slotFinished = $true
        }
        # PR-B: the run's exit is confirmed on every code but 7, so drop this launch's own row. On
        # exit 7 the row stays (an orphan may be alive); a failed removal leaves it too. Either way
        # the project is kept out of the sweep's hold acknowledgement until an operator clears it.
        if ($code -ne $ConductorKillUnconfirmedExitCode) {
            $unmark = Remove-InflightMark -Path $inflightStatePath -LaunchId $inflightLaunchId `
                -NowIso ((Get-Date).ToUniversalTime().ToString('o'))
            foreach ($ev in $unmark.events) { Write-Log "inflight $($cand.key): $ev" }
            if (-not $unmark.ok) { Write-Log "WARN inflight $($cand.key): row $inflightLaunchId not removed ($($unmark.error)) — kept; project excluded from hold-ack via park" }
        }
        else { Write-Log "inflight $($cand.key): exit=$code — row $inflightLaunchId kept (exit not confirmed)" }
        # A launch that did not defer got past git-sync: end this candidate's deferral episode so
        # its next outage alerts again (see Get-GitSyncDeferredNotice). An exit-$PreflightDeferredExitCode
        # run stopped before git-sync was reached, so it proves nothing about git-sync either way;
        # neither does an exit-$RefSnapshotUnrecordedExitCode run (the snapshot precedes git-sync).
        if ($code -ne $PreflightRefusedExitCode -and $code -ne $RefSnapshotUnrecordedExitCode -and
            $code -ne $PreflightDeferredExitCode -and $code -ne $GitSyncDeferredExitCode -and
            (Clear-GitSyncDeferredNotice -State $notifyState -RepoDir $cand.repo_dir -CandidateKey $cand.key)) {
            Save-JsonState -Path $notifyStatePath -State $notifyState
            Write-Log "git-sync-deferred $($cand.key): episode over (exit=$code) — notice key cleared"
        }
        # A run that got past the spawn ends this candidate's spawn-refused episode (its thread drops
        # out of the watchdog's per-cause notice; the last one out is the recovery notice).
        if ($spawnRefusedState.ContainsKey($cand.key)) {
            $srRounds = (Get-ConductorVerdict -Output $output).rounds
            if (Test-SpawnRefusedEpisodeOver -ExitCode $code -Rounds $srRounds) {
                [void]$spawnRefusedState.Remove($cand.key)
                Save-JsonState -Path $spawnRefusedStatePath -State $spawnRefusedState
                Write-Log "spawn-refused $($cand.key): episode over (exit=$code rounds=$srRounds) — a role was spawned"
            }
            elseif ($code -ne $SpawnRefusedBeforeStartExitCode) {
                Write-Log "spawn-refused $($cand.key): episode kept (exit=$code rounds=$srRounds) — no proof that a role was spawned"
            }
        }
        # D-3b: exit 0 / 2 of this candidate ends its naysayer-hold episode; any other exit keeps it.
        if ($naysayerHoldState.ContainsKey($cand.key) -and (Test-NaysayerHoldEpisodeOver -ExitCode $code)) {
            [void]$naysayerHoldState.Remove($cand.key)
            Save-JsonState -Path $naysayerHoldStatePath -State $naysayerHoldState
            Write-Log "naysayer-hold $($cand.key): episode over (exit=$code)"
        }
        # Same for the ref-snapshot episode (see Test-RefSnapshotEpisodeOver).
        if ((Test-RefSnapshotEpisodeOver -ExitCode $code) -and
            (Clear-RefSnapshotNotice -State $notifyState -RepoDir $cand.repo_dir -CandidateKey $cand.key)) {
            Save-JsonState -Path $notifyStatePath -State $notifyState
            Write-Log "ref-snapshot-unrecorded $($cand.key): episode over (exit=$code) — notice key cleared"
        }
        # A run whose preflight passed (MINDWIRE_PREFLIGHT_OK, any exit code) ends that repo's
        # preflight-deferral episode, so its next outage alerts from 'open' again (D-5b).
        $preflightOk = Get-PreflightOkRepos -Output $output
        # T-preflight-failure-counts-toward-stall D-1'': the same OK row ends THIS candidate's
        # refusal notice (and only this candidate's — another clone of the same repo proves nothing
        # about this one), so the next refusal is heard again. A run that printed OK and still exited
        # $PreflightRefusedExitCode (a check=config refusal raised after the preflight) is NOT a
        # recovery: clearing there would re-alert the same standing refusal every tick (PR #596 gate
        # round 1, objection 1).
        if ($preflightOk.seen -and $code -ne $PreflightRefusedExitCode -and (Clear-PreflightRefusedNotice -State $notifyState -CandidateKey $cand.key)) {
            Save-JsonState -Path $notifyStatePath -State $notifyState
            Write-Log "preflight-refused $($cand.key): episode over (preflight passed, exit=$code) — notice key cleared"
        }
        if ($preflightOk.seen -and $preflightDeferredEpisodes.Count -gt 0) {
            $endedEpisodes = Clear-PreflightDeferredEpisodes -Episodes $preflightDeferredEpisodes -NotifyState $notifyState `
                -Repos $preflightOk.repos -RepoDir $cand.repo_dir
            if ($endedEpisodes.Count -gt 0) {
                Save-JsonState -Path $preflightDeferredStatePath -State $preflightDeferredEpisodes
                Save-JsonState -Path $notifyStatePath -State $notifyState
                Write-Log "preflight-deferred $($cand.key): episode over for $($endedEpisodes -join ', ') (preflight passed, exit=$code) — record and notice key cleared"
            }
        }
        $verdict = Get-ConductorVerdict -Output $output
        # Summon, path (a) of the summon_yield record (I-SY3 / I-SY5): the stop line converted to
        # -Delivered / -YieldTo (Get-SummonStopFields, StopReason.ps1) and the one Update-SummonYield.
        # Before any exit-code branch, so every way a run can end is covered; no stop line = neither,
        # which keeps the record and re-delivers on the next launch (at least once).
        $summonStop = Get-SummonStopFields -Output $output
        if ($summonStop.delivered -or $summonStop.yield_to) {
            $syBefore = Get-SummonYieldEntry -EvaluatedState $evaluatedState -Key $cand.key
            $sySha = if (Test-SummonYieldNeedsSha -Entry $syBefore -Delivered $summonStop.delivered -YieldTo $summonStop.yield_to) {
                Get-SummonMainSha -RepoDir $cand.repo_dir -Refresh } else { $null }
            $syAfter = Update-SummonYield -Entry $syBefore -Delivered $summonStop.delivered -YieldTo $summonStop.yield_to `
                -MainSha $sySha -Now $nowUtc
            Set-SummonYieldEntry -EvaluatedState $evaluatedState -Key $cand.key -Entry $syAfter
            $syDesc = if ($null -eq $syAfter) { 'removed' } else { "$($syAfter.main_sha_at_yield) [$($syAfter.summon_threads -join ',')]" }
            Write-Log "summon-yield $($cand.key): delivered=$($summonStop.delivered) yield_to=$($summonStop.yield_to) -> record $syDesc"
        }
        # Keep the daemon's raw output only when the run was eventful; a plain `rounds=0` stop is
        # fully described by the summary line below.
        #
        # F4a (Bohr msg-2789 §3): but ALSO keep the raw output when the run carries a
        # ``loop control:`` diagnostic (see ``conductor/control.py`` — both the ``read()``
        # fail-safe warning and the ``report_observed()`` swallow-and-warn use that prefix)
        # OR when the daemon reported ``reason=hold``. On 2026-09-09 05:45 (msg-2733 §4) two
        # ``code=0 && reason=hold && rounds=0`` runs left ZERO stdout lines in the log because
        # this filter drops the whole ``$output`` bucket on eventless runs; that made the split
        # between "control-plane transport failed" (H1) and "report_observed failed" (H2)
        # invisible from the log alone. This clause makes both hypotheses' evidence survive.
        #
        # ``Select-String -Quiet -SimpleMatch`` is used deliberately in place of a bare
        # ``$output -match 'loop control:'``. The naive form has an array-vs-scalar hazard:
        # when ``$output`` collapses to a single string that DOES NOT contain the pattern,
        # ``-match`` returns ``$false``; wrapping that in ``@(...).Count -gt 0`` gives 1 (the
        # boolean is a single-element array), so the guard fails OPEN and the filter unloads
        # every eventless run into the log (Einstein msg-2787 blocking-objection). ``-Quiet``
        # returns a plain ``[bool]`` for both scalar and array inputs; ``-SimpleMatch`` avoids
        # any accidental regex-escape drift on the fixed prefix.
        $isControlBearing = ($verdict.reason -eq 'hold') -or `
                            [bool]($output | Select-String -Pattern 'loop control:' -SimpleMatch -Quiet)
        if ($code -ne 0 -or $null -eq $verdict.rounds -or $verdict.rounds -gt 0 -or $isControlBearing) {
            Add-Content -LiteralPath $logPath -Value $output -Encoding utf8
        }
        Write-Log "$($cand.key) -> exit=$code reason=$($verdict.reason) rounds=$($verdict.rounds) last_msg=$($verdict.last_msg)"
        # PR-1a: the launch is over, so leave the shared clone clean for the next one (see
        # Invoke-LaunchEndRetreat). Before every exit-code branch, so every way a run ends is covered.
        # A3: a slot-mode launch ran in its slot and slot-finish has already handled it; this turn
        # did not use the shared clone, so the PR-1a retreat does not run against it.
        if ($slotFinished) { $retreatOutcome = 'skipped' }
        else {
        $retreatOutcome = Invoke-LaunchEndRetreat -RepoDir $cand.repo_dir -ThreadId $thread -CandidateKey $cand.key `
            -HeadMsg "$probeHead" -StopReason "$($verdict.reason)" -ExitCode $code `
            -StateDir (Join-Path $dataDir 'state') `
            -Retreat { param($d, $t, $h, $r, $s) Invoke-CloneRetreat -RepoDir $d -ThreadId $t -HeadMsg $h -StopReason $r -StateDir $s } `
            -Recover { param($d, $t, $s) Invoke-CloneRecover -RepoDir $d -Preserve -ThreadId $t -StateDir $s }
        }
        # PR-3: a retreat that may have appended a record invalidates the per-tick table, so the
        # exit-8 alert below never shows a record older than the file. Only no-op outcomes keep it.
        if ("$retreatOutcome" -notin @('skipped', 'clean', 'not_eligible')) { $recordsByRepoTick = $null }
        $n3Count = Get-N3UnresolvedCount -Output $output
        if ($n3Count -gt 0) {
            Confirm-LogWorthKeeping
            Write-Log "$($cand.key): $N3UnresolvedToken x$n3Count in $($cand.repo_dir) — routed to Gemini (fail-safe)"
            $n3State = Get-JsonState -Path $n3UnresolvedStatePath
            if ($null -eq $n3State) { $n3State = @{} }
            Add-N3UnresolvedCount -State $n3State -Repo "$($cand.repo_dir)" -Count $n3Count
            Save-JsonState -Path $n3UnresolvedStatePath -State $n3State
        }

        # Note: the batch W-2c refresh above already advanced the starvation clock for every
        # decide-visited candidate (including this one), so there is no per-launch refresh here.
        # first_seen_at is preserved by Update-EvaluatedTimestamp.

        # EXIT CODE 2 — environment-scoped terminal (T-gate-review-submit-failure-handling
        # DESIGN v3 §3). The Python daemon signals this when a GitHub write failed with a
        # scope-probed environment fault (dead PAT / repo the credential has no access to);
        # it is NOT this thread's fault, so do NOT quarantine — notify and continue.
        #
        # The daemon prints one JSON payload row to stdout right before exiting 2, prefixed
        # with ``MINDWIRE_ENV_TERMINAL_PAYLOAD `` (see :func:`_emit_environment_terminal_payload`
        # in loop_runner.py). We parse that row here to build the dedup key that matches the
        # fault CLASS (Einstein v3 §condition 1 / Bohr msg-1987 §Q2-B):
        #
        #   scope=environment/credential          -> __github_credential__ (single, global)
        #   scope=environment/permission          -> __github_permission__/<owner>/<repo>
        #
        # If the parse fails or a required field is missing, we FALL BACK to the global
        # ``__github_credential__`` key and fire the notification anyway. A malformed payload
        # must NEVER swallow a critical environment alert (Einstein v3 condition 1, msg-1988).
        # The control-flow decision (do-not-quarantine) rides on the EXIT CODE, not on the
        # parse — the parse only shapes the dedup key.
        if ($code -eq 2) {
            $dispositions[$cand.key] = 'env-terminal'
            $nowIso = $nowUtc.ToString("o")
            $envPayload = $null
            $envKey = "__github_credential__"
            # Signature is STATE-DERIVED (scope + repo + status_code), not time-derived. A
            # persistent env-terminal fault (revoked PAT, org-disabled repo) produces the same
            # signature on every sweep, so ``Send-NotificationIfChanged`` fires ONCE per state
            # change instead of every tick. An earlier revision embedded ``$nowIso`` in
            # the signature, which made every tick a "new" signature and defeated the whole
            # dedup — pr-review caught it on #280 @ 64bc63f. Restoring the state-derived form
            # is what makes the map-shape dedup work at all (:func:`Test-NotificationSuppressed`
            # compares $State[$Key] to $Signature by equality; equal signatures suppress).
            $envSig = "env-terminal:parse-failed"
            foreach ($line in $output) {
                if ($line -match '^MINDWIRE_ENV_TERMINAL_PAYLOAD\s+(.*)$') {
                    try {
                        $envPayload = $Matches[1] | ConvertFrom-Json -ErrorAction Stop
                    } catch {
                        Write-Log "env-terminal payload parse FAILED (falling back to global key): $($_.Exception.Message)"
                        $envPayload = $null
                    }
                    break
                }
            }
            if ($null -ne $envPayload -and $envPayload.PSObject.Properties.Name -contains 'scope') {
                $scope = "$($envPayload.scope)"
                if ($scope -eq 'environment/permission' -and
                    $envPayload.PSObject.Properties.Name -contains 'owner' -and
                    $envPayload.PSObject.Properties.Name -contains 'repo') {
                    $envKey = "__github_permission__/$($envPayload.owner)/$($envPayload.repo)"
                    $envSig = "${scope}:$($envPayload.owner)/$($envPayload.repo):$($envPayload.status_code)"
                } elseif ($scope -eq 'environment/credential') {
                    $envKey = "__github_credential__"
                    $envSig = "${scope}:$($envPayload.status_code)"
                }
                # Unknown / unexpected scope value stays on the global fallback — the alert
                # still fires, on the safe side of "notify, do not swallow".
            }
            $envBody = ("MindWire: GitHub credential / permission fault — **$($cand.key)** exit=2. " +
                        "スレッドは無傷（quarantine 書かず）。PAT/権限を確認してください。")
            if ($null -ne $envPayload) {
                $envBody += "`n(scope=$($envPayload.scope), status=$($envPayload.status_code))"
            } else {
                $envBody += "`n(payload parse failed; alerting on global credential key)"
            }
            $deferralDetail[$cand.key] = "$envSig"
            Send-StopNotificationIfChanged -State $notifyState -Key $envKey `
                -Signature $envSig `
                -Message $envBody
            Write-Log "env-terminal $($cand.key): exit=2 key=$envKey — sweep CONTINUES, no quarantine"
            continue
        }

        # EXIT CODE $SlotContinueRefusedExitCode — slot mode refused a CONTINUE (A4, msg-9400 §3): the
        # thread's last turn end recorded rescue_failed / quarantine_failed, recorded nothing, or its
        # lease is still held. No role ran, so Complete-SlotAfterRun already returned the borrow
        # unused, with no slot_turn_result row (PR #598 gate Obj-1-1): the refusing turn stays the
        # thread's last recorded one. This thread only is parked, naming where the work is;
        # the other threads of the repo keep launching. MUST stay above the generic non-zero branch
        # (which would retry and then quarantine as an error).
        if ($code -eq $SlotContinueRefusedExitCode) {
            $dispositions[$cand.key] = 'slot-continue-refused'
            $refused = Get-SlotContinueRefusedDecision -Output ($output -join "`n") -CandidateKey $cand.key
            $revert = Invoke-HeadSkipRevertLaunch -CommitOutput $commitResult.commit_output -StateFilePath $headSkipStatePath
            if (-not $revert.ok) { Write-Log "WARN slot-continue-refused $($cand.key): LAUNCH commit NOT reverted — $($revert.error)" }
            $quarantineState[$cand.key] = New-QuarantineRecord `
                -FirstFailureAt ((Get-Date).ToUniversalTime().ToString('o')) -ExitCode $code `
                -StopReason $refused.park_code -FailureHead $probeHead -FailureControl $currentControl `
                -SessionLogPath $logPath -SessionLogTail @("$($refused.detail)") -FailureClass 'clone_slot'
            $newlyQuarantined++
            Send-SlotNotices -NotifyState $notifyState -Notices @($refused.notice)
            Save-JsonState -Path $notifyStatePath -State $notifyState
            Write-Log "slot-continue-refused $($cand.key): $($refused.park_code) path=$($refused.path) — $($refused.detail) (this thread only)"
            continue
        }

        # EXIT CODE $DirtyCloneExitCode — dirty shared clone (T-timed-out-implementer-turn-leaves-
        # dirty-shared-clone, design v4 D-2). The daemon's pre-dispatch guard refused to start a
        # role on this repo_dir. MUST stay above the generic non-zero branch below: falling into it
        # would retry and then quarantine a thread that did nothing wrong.
        # A5 D-5 (Bohr msg-9899 §1): in slot mode the guard judged the borrowed slot only, and
        # Complete-SlotAfterRun has already quarantined it (or, when every rename failed, parked
        # this thread with clone_slot_unrecoverable). Nothing is written to dirty-clones.json and
        # the repo's other threads keep launching. Like the shared-clone branch, the launch is
        # reverted (not counted toward backoff / launches_same_head). A gate-lane launch borrows no
        # slot, so its exit 8 is about the shared clone and takes the branch below unchanged.
        if ($code -eq $DirtyCloneExitCode -and $null -ne $slotLease) {
            $dispositions[$cand.key] = 'slot-dirty'
            $revert = Invoke-HeadSkipRevertLaunch -CommitOutput $commitResult.commit_output -StateFilePath $headSkipStatePath
            if (-not $revert.ok) { Write-Log "WARN slot-dirty $($cand.key): LAUNCH commit NOT reverted — $($revert.error)" }
            $parkNote = if ($slotAfter.park_code) { "thread parked $($slotAfter.park_code)" } else { 'slot quarantined, retried next tick' }
            Write-Log "slot-dirty $($cand.key): exit=$code guard refused $($slotLease.slot) — $parkNote; repo NOT parked, other threads CONTINUE"
            continue
        }
        if ($code -eq $DirtyCloneExitCode) {
            $dispositions[$cand.key] = 'dirty-clone'
            $notice = Get-DirtyCloneNotice -RepoDir $cand.repo_dir -CandidateKey $cand.key -Output $output -ExitCode $code
            $dirtyRepoDirs[$notice.repo_key] = $true
            # D-3a: no session ran, so this launch must not count — not in head_skip's backoff, not
            # in T42's launches_same_head (three refused runs used to become a STALLED `NEXT: human`
            # in a blameless thread). A failed revert is logged and the sweep goes on: the repo is
            # parked below, so no further launch can stack on top of the unreverted one.
            $revert = Invoke-HeadSkipRevertLaunch -CommitOutput $commitResult.commit_output -StateFilePath $headSkipStatePath
            if ($revert.ok) { Write-Log "dirty-clone $($cand.key): LAUNCH commit reverted (not counted toward backoff / launches_same_head)" }
            else { Write-Log "WARN dirty-clone $($cand.key): LAUNCH commit NOT reverted — $($revert.error)" }
            # D-3b: park the repo until a clone-check says it is clean.
            $nowDirty = (Get-Date).ToUniversalTime()
            Set-DirtyCloneParked -Parked $dirtyClonesParked -RepoDir $cand.repo_dir -Notice $notice `
                -NowIso $nowDirty.ToString('o')
            Save-JsonState -Path $dirtyClonesStatePath -State $dirtyClonesParked
            # PR-2 (D-2): the same staged signature and context lines as the re-judge path.
            # PR-3 (msg-8104 advisory): read the records into the per-tick table at most once, not
            # once per exit-8 candidate; a launch that wrote a record clears it (above).
            if ($null -eq $recordsByRepoTick) { $recordsByRepoTick = Read-LatestRetreatRecordsByRepo -RecordsPath $cloneRetreatRecordsPath }
            $stagedDirty = Get-DirtyCloneStagedAlert -Signature $notice.signature -Message $notice.message `
                -RepoDir $cand.repo_dir -SinceIso "$($dirtyClonesParked[$notice.repo_key].since)" -Now $nowDirty `
                -ParkedCount ([int]$candidateCountsByRepo[$notice.repo_key]) -RecordsPath $cloneRetreatRecordsPath -RecordsByRepo $recordsByRepoTick
            Send-StopNotificationIfChanged -State $notifyState -Key $notice.key `
                -Signature $stagedDirty.signature -Message $stagedDirty.message
            # Same pairing as the re-judge block above: parking and its alert signature persist together.
            Save-JsonState -Path $notifyStatePath -State $notifyState
            Write-Log "dirty-clone $($cand.key): exit=$code key=$($notice.key) sig=$($notice.signature) — no quarantine; repo parked; other candidates on this repo_dir are skipped until clone-check passes, other repos CONTINUE"
            continue
        }

        # EXIT CODE $GitSyncDeferredExitCode — git-sync deferral (ADR-2026-10-09-23 unit 1, design
        # v1.2 B-2). A transient GitHub API failure, not this thread's fault: MUST stay above the
        # generic non-zero branch below (which would retry and then quarantine). The launch is
        # reverted so it counts toward neither backoff nor STALLED; the repo is NOT parked (the
        # clone is fine) and the sweep continues.
        if ($code -eq $GitSyncDeferredExitCode) {
            $dispositions[$cand.key] = 'git-sync-deferred'
            $notice = Get-GitSyncDeferredNotice -RepoDir $cand.repo_dir -CandidateKey $cand.key -Output $output -ExitCode $code
            $revert = Invoke-HeadSkipRevertLaunch -CommitOutput $commitResult.commit_output -StateFilePath $headSkipStatePath
            if ($revert.ok) { Write-Log "git-sync-deferred $($cand.key): LAUNCH commit reverted (not counted toward backoff / launches_same_head)" }
            else { Write-Log "WARN git-sync-deferred $($cand.key): LAUNCH commit NOT reverted — $($revert.error)" }
            $deferralDetail[$cand.key] = "$($notice.signature)"
            Send-StopNotificationIfChanged -State $notifyState -Key $notice.key `
                -Signature $notice.signature -Message $notice.message
            Save-JsonState -Path $notifyStatePath -State $notifyState
            Write-Log "git-sync-deferred $($cand.key): exit=$code key=$($notice.key) sig=$($notice.signature) — no quarantine, no park; sweep CONTINUES"
            continue
        }

        # EXIT CODE $RefSnapshotUnrecordedExitCode — the implementer launch's ref snapshot could not
        # be read, recovered or written (T-ref-snapshot-unreadable-file-blocks-thread-forever, design
        # v2 D-2). The implementer never started. One thread's state file, not the clone: MUST stay
        # above the generic non-zero branch below (which would retry and then quarantine), and MUST
        # NOT park the repo (the other candidates on this repo_dir keep launching). Like exit 9: the
        # launch is reverted (no backoff, no launches_same_head), per-candidate notice, retried next tick.
        if ($code -eq $RefSnapshotUnrecordedExitCode) {
            $dispositions[$cand.key] = 'ref-snapshot-unrecorded'
            $notice = Get-RefSnapshotNotice -RepoDir $cand.repo_dir -CandidateKey $cand.key -Output $output -ExitCode $code
            $revert = Invoke-HeadSkipRevertLaunch -CommitOutput $commitResult.commit_output -StateFilePath $headSkipStatePath
            if ($revert.ok) { Write-Log "ref-snapshot-unrecorded $($cand.key): LAUNCH commit reverted (not counted toward backoff / launches_same_head)" }
            else { Write-Log "WARN ref-snapshot-unrecorded $($cand.key): LAUNCH commit NOT reverted — $($revert.error)" }
            $deferralDetail[$cand.key] = "$($notice.signature)"
            Send-StopNotificationIfChanged -State $notifyState -Key $notice.key `
                -Signature $notice.signature -Message $notice.message
            Save-JsonState -Path $notifyStatePath -State $notifyState
            Write-Log "ref-snapshot-unrecorded $($cand.key): exit=$code key=$($notice.key) sig=$($notice.signature) — no quarantine, no park; sweep CONTINUES"
            continue
}

        # EXIT CODE $TurnIsolationStopExitCode — turn-isolation stop (ADR-2026-10-09-23 unit 2a
        # wiring). The host's isolation refused the launch before any turn started. MUST stay above
        # the generic non-zero branch below (which would retry and then quarantine). The launch is
        # reverted, any retry-pending is left as is (not consumed), and the tick stops launching:
        # the stop is host-wide, so every later candidate would hit it too. They end 'not-reached'.
        if ($code -eq $TurnIsolationStopExitCode) {
            $dispositions[$cand.key] = 'turn-isolation-stop'
            $revert = Invoke-HeadSkipRevertLaunch -CommitOutput $commitResult.commit_output -StateFilePath $headSkipStatePath
            if ($revert.ok) { Write-Log "turn-isolation-stop $($cand.key): LAUNCH commit reverted (not counted toward backoff / launches_same_head)" }
            else { Write-Log "WARN turn-isolation-stop $($cand.key): LAUNCH commit NOT reverted — $($revert.error)" }
            if ($retryState.pending.ContainsKey($cand.key)) {
                $retryLaunched--
                Write-Log "retry-launch $($cand.key): turn-isolation stop (exit $code) — retry-pending kept, retry not consumed"
            }
            $tiNotice = Get-TurnIsolationStopNotice -CandidateKey $cand.key -Output $output -ExitCode $code
            Send-NotificationIfChanged -State $notifyState -Key $tiNotice.key -Signature $tiNotice.signature -Message $tiNotice.message
            Save-JsonState -Path $notifyStatePath -State $notifyState
            Write-Log "turn-isolation-stop $($cand.key): exit=$code sig=$($tiNotice.signature) — no quarantine; tick STOPS launching"
            break
        }

        # EXIT CODE $PreflightDeferredExitCode — preflight deferral (T-preflight-transient-gh-failure-
        # quarantines-threads, design v3.2). P1 could not confirm protection because GitHub was
        # transiently unreachable; the role never started. MUST stay above the generic non-zero
        # branch below (which would retry and then quarantine). Like exit 9: the launch is reverted
        # (no backoff, no launches_same_head), no quarantine, not counted toward K. D-5a: an existing
        # retry-pending record is neither read nor written here — its one retry is not consumed, and
        # the next launch's outcome is the outcome of that retry.
        if ($code -eq $PreflightDeferredExitCode) {
            $dispositions[$cand.key] = 'preflight-deferred'
            $preflightDeferredRepoDirs[(ConvertTo-DirtyCloneRepoKey -RepoDir $cand.repo_dir)] = $true
            $revert = Invoke-HeadSkipRevertLaunch -CommitOutput $commitResult.commit_output -StateFilePath $headSkipStatePath
            if ($revert.ok) { Write-Log "preflight-deferred $($cand.key): LAUNCH commit reverted (not counted toward backoff / launches_same_head)" }
            else { Write-Log "WARN preflight-deferred $($cand.key): LAUNCH commit NOT reverted — $($revert.error)" }
            if ($retryState.pending.ContainsKey($cand.key)) {
                $retryLaunched--
                Write-Log "retry-launch $($cand.key): deferred (exit $code) — retry-pending kept, retry not consumed"
            }
            $pfPayload = Get-PreflightDeferredPayload -Output $output
            $pfRepoKey = Get-PreflightDeferredRepoKey -Payload $pfPayload -RepoDir $cand.repo_dir
            $pfTransition = Update-PreflightDeferredEpisode -Episodes $preflightDeferredEpisodes -RepoKey $pfRepoKey `
                -RepoDir $cand.repo_dir -NowUtc ((Get-Date).ToUniversalTime())
            Save-JsonState -Path $preflightDeferredStatePath -State $preflightDeferredEpisodes
            $deferralDetail[$cand.key] = "$pfRepoKey"
            if ($pfTransition.action -ne 'quiet') {
                $pfNotice = Get-PreflightDeferredNotice -RepoKey $pfRepoKey -Transition $pfTransition -CandidateKey $cand.key `
                    -RepoDir $cand.repo_dir -Payload $pfPayload -ExitCode $code
                Send-StopNotificationIfChanged -State $notifyState -Key $pfNotice.key -Signature $pfNotice.signature -Message $pfNotice.message
                Save-JsonState -Path $notifyStatePath -State $notifyState
            }
            Write-Log "preflight-deferred $($cand.key): exit=$code repo=$pfRepoKey episode=$($pfTransition.action) count=$($pfTransition.record.count) — no quarantine, retry-pending untouched; other candidates on this repo_dir skipped this tick, other repos CONTINUE"
            continue
        }

        # EXIT CODE $PreflightRefusedExitCode — the preflight refused the run (T-preflight-failure-
        # counts-toward-stall, design v3 D-1''). The role was never spawned. MUST stay above the
        # generic non-zero branch below: there it counted toward launches_same_head (three refusals
        # became a STALLED "the role posted nothing", msg-9782) and toward retry -> quarantine.
        # Like exit 11 for the launch and retry-pending (reverted / untouched), but NOT repo-scoped:
        # no other candidate is skipped (Obj-1-2), and the notice is this candidate's own (Obj-2-1).
        if ($code -eq $PreflightRefusedExitCode) {
            $dispositions[$cand.key] = 'preflight-refused'
            $revert = Invoke-HeadSkipRevertLaunch -CommitOutput $commitResult.commit_output -StateFilePath $headSkipStatePath
            if ($revert.ok) { Write-Log "preflight-refused $($cand.key): LAUNCH commit reverted (not counted toward backoff / launches_same_head)" }
            else { Write-Log "WARN preflight-refused $($cand.key): LAUNCH commit NOT reverted — $($revert.error)" }
            if ($retryState.pending.ContainsKey($cand.key)) {
                $retryLaunched--
                Write-Log "retry-launch $($cand.key): preflight refused (exit $code) — retry-pending kept, retry not consumed"
            }
            $prNotice = Get-PreflightRefusedNotice -CandidateKey $cand.key -RepoDir $cand.repo_dir -Output $output -ExitCode $code
            $deferralDetail[$cand.key] = "$($prNotice.check)"
            Send-StopNotificationIfChanged -State $notifyState -Key $prNotice.key -Signature $prNotice.signature -Message $prNotice.message
            Save-JsonState -Path $notifyStatePath -State $notifyState
            Write-Log "preflight-refused $($cand.key): exit=$code check=$($prNotice.check) sig=$($prNotice.signature) — role NOT started; no quarantine, retry-pending untouched, no repo skip; sweep CONTINUES"
            continue
        }

        # EXIT CODE $SpawnRefusedBeforeStartExitCode — the first spawn of the run was refused before
        # anything started (T-naysayer-attestation-preflight-counts-toward-stall, design v2.1 D-3';
        # Takahito ruling 2026-12-02). MUST stay above the generic non-zero branch. A launch deferral,
        # like exits 11 / 13: the LAUNCH is reverted (no backoff, no launches_same_head — msg-9782 "the
        # role went silent"), retry-pending is untouched, NO quarantine and no per-thread notice; the
        # next attempt waits out a growing delay (Update-SpawnRefusedDeferral). The stall-ledger
        # notifies once per cause after an hour (msg-970 §2: loud, but no longer through quarantine).
        # Only when the revert FAILED is "not counted" unestablished: then the run keeps the generic
        # exit-1 path below (retry, then quarantine + Discord), and its notice says it WAS counted.
        $spawnRefusedNote = ''
        if ($code -eq $SpawnRefusedBeforeStartExitCode) {
            $revert = Invoke-HeadSkipRevertLaunch -CommitOutput $commitResult.commit_output -StateFilePath $headSkipStatePath
            if ($revert.ok) {
                $dispositions[$cand.key] = 'spawn-refused'
                if ($retryState.pending.ContainsKey($cand.key)) {
                    $retryLaunched--
                    Write-Log "retry-launch $($cand.key): spawn refused before start (exit $code) — retry-pending kept, retry not consumed"
                }
                $srRec = Update-SpawnRefusedDeferral -State $spawnRefusedState -Key $cand.key -Project $cand.project `
                    -ThreadId $cand.thread_id -Payload (Get-SpawnRefusedPayload -Output $output) -NowUtc ((Get-Date).ToUniversalTime())
                Save-JsonState -Path $spawnRefusedStatePath -State $spawnRefusedState
                Write-Log "spawn-refused-before-start $($cand.key): exit=$code role=$($srRec.role) exc_type=$($srRec.exc_type) — LAUNCH reverted (not counted), no quarantine, retry-pending untouched; refusal $($srRec.attempts) since $($srRec.first_at), next attempt at $($srRec.next_at); sweep CONTINUES"
                continue
            }
            Write-Log "WARN spawn-refused-before-start $($cand.key): LAUNCH commit NOT reverted — $($revert.error); the run WAS counted, so it takes the generic exit-1 path (retry, then quarantine)"
            if ($spawnRefusedState.ContainsKey($cand.key)) {
                [void]$spawnRefusedState.Remove($cand.key)
                Save-JsonState -Path $spawnRefusedStatePath -State $spawnRefusedState
            }
            $spawnRefusedNote = Get-SpawnRefusedBeforeStartNote -Output $output -RevertError "$($revert.error)"
        }

        # EXIT CODE $NaysayerBackendHeldExitCode — the naysayer's Lexora backend answered a transient
        # hold before the held naysayer call posted anything (T-transient-naysayer-502-should-not-quarantine D-3a).
        # MUST stay above the generic non-zero branch. The LAUNCH is reverted (so holds never build
        # launches_same_head up to STALLED), retry-pending is untouched, NO quarantine: the thread
        # waits in its episode (Update-NaysayerHoldEpisode). The cap (6 h / 30 holds) quarantines it
        # with failure_class=lexora_<reason> (D-4). The episode survives any exit but 0 / 2 (D-3b).
        # Only when the revert FAILED does the run keep the generic exit-1 path below.
        if ($code -eq $NaysayerBackendHeldExitCode) {
            $revert = Invoke-HeadSkipRevertLaunch -CommitOutput $commitResult.commit_output -StateFilePath $headSkipStatePath
            # The state transition itself lives in Invoke-NaysayerHeldTransition (deploy/lib/
            # NaysayerHold.ps1), exercised by tests/Test-NaysayerHold.ps1; only the sweep-owned side
            # effects (counters, quarantine record, notices, logs) stay here.
            $nhNow = (Get-Date).ToUniversalTime()
            $nhT = Invoke-NaysayerHeldTransition -RevertOk ([bool]$revert.ok) -HoldState $naysayerHoldState `
                -PendingRetries $retryState.pending -Key $cand.key -Project $cand.project -ThreadId $cand.thread_id `
                -Payload (Get-NaysayerHeldPayload -Output $output) -NowUtc $nhNow `
                -EndedKeys @($quarantineState.Keys)
            if ($nhT.handled) {
                $dispositions[$cand.key] = 'naysayer-held'
                if ($nhT.retry_was_pending) {
                    $retryLaunched--
                    if ($nhT.retry_kept) {
                        Write-Log "retry-launch $($cand.key): naysayer backend held (exit $code) — retry-pending kept, retry not consumed"
                    }
                    else {
                        Write-Log "retry-launch $($cand.key): naysayer backend held (exit $code) — launch not counted; retry-pending dropped by the hold cap"
                    }
                }
                $nhRec = $nhT.record
                if ($nhT.cap) {
                    # The hold that used up the cap: quarantine now (D-4); the helper already ended
                    # the episode and dropped the pending retry.
                    $dispositions[$cand.key] = 'naysayer-hold-cap'
                    $nhNowIso = $nhNow.ToString('o')
                    $quarantineState[$cand.key] = New-QuarantineRecord `
                        -FirstFailureAt "$($nhRec.first_at)" -ExitCode $code -StopReason 'naysayer_backend_held' `
                        -FailureHead $probeHead -FailureControl $currentControl -SessionLogPath $logPath `
                        -SessionLogTail @($output | Select-Object -Last $SessionLogTailLines) `
                        -FailureClass (Get-NaysayerHoldFailureClass -Record $nhRec) `
                        -LastFailureAt $nhNowIso -ConsecutiveFailures ([int]$nhRec.attempts)
                    $newlyQuarantined++
                    $nhQuarantineKey = '__quarantine__/' + $cand.key
                    Send-StopNotificationIfChanged -State $notifyState -Key $nhQuarantineKey `
                        -Signature "${nhNowIso}:${code}:naysayer_backend_held" `
                        -Message (Get-NaysayerHoldCapMessage -Key $cand.key -Record $nhRec -NowUtc $nhNow)
                    Save-JsonState -Path $notifyStatePath -State $notifyState
                    Write-Log "naysayer-hold-cap→quarantined $($cand.key): exit=$code lexora_reason=$($nhRec.last_reason) attempts=$($nhRec.attempts) first_at=$($nhRec.first_at)"
                }
                else {
                    Write-Log "naysayer-held $($cand.key): exit=$code role=$($nhRec.role) lexora_reason=$($nhRec.last_reason) — LAUNCH reverted (not counted), no quarantine, retry-pending untouched; hold $($nhRec.attempts) since $($nhRec.first_at), next attempt at $($nhRec.next_at), deadline $($nhRec.deadline); sweep CONTINUES"
                }
                Save-JsonState -Path $naysayerHoldStatePath -State $naysayerHoldState
                continue
            }
            Write-Log "WARN naysayer-held $($cand.key): LAUNCH commit NOT reverted — $($revert.error); the run WAS counted, so it takes the generic exit-1 path (retry, then quarantine)"
        }

        # NON-ZERO EXIT — retry once, then quarantine; notify; keep going. (T-retry-once-before-
        # quarantine, msg-5424: the FIRST failure goes to retry-pending and is relaunched on a later
        # tick; only a failed retry reaches the quarantine below.) The old wrapper broke the sweep here
        # (silent), which was the exact failure mode of the 2026-08-11 5h starvation on threads
        # BEHIND the broken candidate. The direct cause of that starvation is fixed elsewhere
        # (#136 / OBL-MERGE-MECHANISM); this branch exists to keep the NEXT unknown breakage from
        # dying in the same silent way — quarantine declares it, and the sweep continues.
        # Bohr msg-1987 §Q2-A condition 3: PS treats every non-zero code we do not explicitly
        # handle (i.e. anything other than the 0/2/$DirtyCloneExitCode/$GitSyncDeferredExitCode/$RefSnapshotUnrecordedExitCode/$PreflightDeferredExitCode above) as a thread-scoped failure. Future
        # exit codes MUST land here as "quarantine" until this branch is extended for them —
        # the front-compat direction is "unknown → quarantine", never "unknown → alert-only".
        if ($code -ne 0) {
            $dispositions[$cand.key] = 'failed'
            $tail = @()
            if ($output.Count -gt 0) {
                $take = [Math]::Min($SessionLogTailLines, $output.Count)
                $tail = $output[($output.Count - $take)..($output.Count - 1)]
            }
            $nowIso = $nowUtc.ToString("o")
            # T-stalled-pr-has-no-detector Deliverable 6: extract failure_class from the
            # tail BEFORE constructing the record so it lands as a first-class field.
            # Get-FailureClass never raises — a broken subprocess still yields 'unknown'
            # — so this call cannot be the reason a quarantine is silently skipped.
            #
            # ``-RepoRoot $repoRoot`` is passed explicitly (the function's default already
            # resolves to the same value via ``Split-Path -Parent $PSScriptRoot``) so the
            # call site names the CWD contract instead of relying on lexical implication —
            # msg-2601 §2 counts a "receiver exists but no one supplies it" as the same
            # bug family the ledger was built to catch (row 6: ``$RepoRoot`` — 受け口はあるが誰も読まない).
            $failureClass = Get-FailureClass -SessionLogTail $tail -RepoRoot $repoRoot
            $quarantineReason = Get-QuarantineStopReason -Verdict $verdict
            $errorCode = if ($verdict.error_code) { "$($verdict.error_code)" } else { '' }
            $quarantineErrorCodes += $errorCode
            $sweepFailures++
            $pendingRec = New-RetryPendingRecord `
                -FirstFailureAt $nowIso -ExitCode $code -StopReason $quarantineReason `
                -ErrorCode $errorCode -FailureClass $failureClass `
                -FailureHead $probeHead -FailureControl $currentControl -SessionLogPath $logPath
            $transition = Register-CandidateFailure -RetryState $retryState -Key $cand.key `
                -Record $pendingRec -Now $nowUtc
        }
        if ($code -ne 0 -and $transition.action -eq 'retry-scheduled') {
            # First failure: no quarantine and no Discord alert. The log line is the immediate
            # record; the digest's summary counts and [retry-pending] section are the daily one.
            $retryScheduled++
            Write-Log "retry-scheduled $($cand.key): exit=$code reason=$quarantineReason error_code=$errorCode rounds=$($verdict.rounds) last_msg=$($verdict.last_msg) — retried once on a later tick, not quarantined"
        }
        elseif ($code -ne 0) {
            # The retry failed too — quarantine, carrying the first failure over (D-3).
            $first = $transition.first
            $firstIso = ConvertTo-RetryIso $first.first_failure_at
            if (-not $firstIso) { $firstIso = $nowIso }
            $rec = New-QuarantineRecord `
                -FirstFailureAt $firstIso -ExitCode $code -StopReason $quarantineReason `
                -FailureHead $probeHead -FailureControl $currentControl `
                -SessionLogPath $logPath -SessionLogTail $tail `
                -FailureClass $failureClass `
                -LastFailureAt $nowIso -ConsecutiveFailures 2 `
                -FirstAttempt (Get-RetryFirstAttempt -Pending $first)
            $quarantineState[$cand.key] = $rec
            $newlyQuarantined++
            $firstCode = if ($first.error_code) { "$($first.error_code)" } else { "exit=$($first.exit_code)" }
            Write-Log "retry-failed→quarantined $($cand.key): exit=$code reason=$quarantineReason error_code=$errorCode rounds=$($verdict.rounds) last_msg=$($verdict.last_msg) (first failure: $firstCode at $firstIso) — sweep CONTINUES (signal is the notification, not the stop)"

            # Initial-quarantine notification. Fires once per newly-recorded quarantine. Signature
            # is the failure fingerprint so a re-quarantine after Clear-Quarantine (which drops the
            # signature) re-alerts, but a same-tick duplicate is impossible (candidate is skipped
            # once quarantined, above).
            $reproHint = Get-QuarantineReproHint -Fingerprint $rec.failure_fingerprint `
                                                 -SessionLogPath $rec.session_log_path `
                                                 -Key $cand.key
            $notificationBody = "MindWire: **$($cand.key)** は再試行でも失敗したため隔離しました (exit=$code, reason=$quarantineReason; 1 回目: $firstCode)。" +
                                "以後この tick からは skip されます。復帰するには " +
                                "``pwsh deploy/Clear-Quarantine.ps1 -Thread '$($cand.key)' -Reason '...'``。" +
                                "ダイジェストにも別掲されます。"
            if ($verdict.reason -eq 'adapter_error') {
                # msg-4436 D-3: the failing turn's reply never reached the thread (both adapter
                # paths raise before on_reply, msg-4435), but the rounds before it did.
                $notificationBody += "`n前のラウンドまで $($verdict.rounds) 件は投稿済み (last_msg=$($verdict.last_msg))。" +
                                     "失敗したターンの reply は失われています。session_log を確認してください。"
            }
            if ($spawnRefusedNote) { $notificationBody += "`n$spawnRefusedNote" }
            if ($reproHint) { $notificationBody += "`n$reproHint" }
            Send-StopNotificationIfChanged -State $notifyState -Key "__quarantine__/$($cand.key)" `
                -Signature "${nowIso}:${code}:${quarantineReason}:${probeHead}" `
                -Message $notificationBody
        }
        if ($code -ne 0) {
            # Exit 7 — the hard wall-clock budget killed the run but could not confirm the process
            # tree is gone (deploy/lib/ConductorBudget.ps1; T-agmsg-transport-lessons-readiness-
            # session-claim-board msg-5498 W-3). An orphan may still be running against this
            # project, so launching anything else this tick could break the "one subprocess per
            # project per tick" Concurrency profile without anyone seeing it. The failure itself has
            # already gone down the ordinary retry/quarantine path above; this only stops the tick.
            # Exits 5 and 6 get no branch: the log tail names them (design §18.5).
            if ($code -eq $ConductorKillUnconfirmedExitCode) {
                Write-Log "kill-unconfirmed $($cand.key): exit=$code — an orphaned conductor tree may still be running; stopping the rest of this tick's sweep"
                Send-NotificationIfChanged -State $notifyState -Key "__conductor_kill_unconfirmed__/$($cand.key)" `
                    -Signature "${nowIso}:${code}:${probeHead}" `
                    -Message ("MindWire: **$($cand.key)** の conductor を時間上限で止めましたが、" +
                              "プロセスツリーが終了したことを確認できませんでした (exit=$code)。" +
                              "孤児プロセスが残っている可能性があるため、この tick の残りの sweep を止めました。" +
                              "ループ host で mindwire-loop / claude のプロセスを確認してください。")
                $breakReason = 'kill-unconfirmed'
                break
            }
            # K-budget short-circuit. Two failures in one sweep suggest a shared cause; keep
            # spending inferences past the second is the exact "keep bleeding" failure mode this
            # design refuses. The sweep breaks and fires a systemic-cause notification.
            # T-retry-once-before-quarantine D-5: counted on FAILURES (first failures included),
            # and a K hit does NOT promote the pending ones to quarantine — after a systemic wave
            # clears, the next tick's retries recover them instead of leaving two for a human.
            if ($sweepFailures -ge $QuarantineFailureBudget) {
                Write-Log "failure budget K=$QuarantineFailureBudget hit in one sweep ($newlyQuarantined quarantined, $retryScheduled retry-scheduled) — stopping (systemic cause suspected)"
                # Day-bucketed signature (see Get-SystemicAlertSignature): one alert per UTC day of
                # an ongoing systemic wave, then silence. A tick-level timestamp here spammed on
                # every tick — exactly the "retraining the channel into noise" mode this file avoids
                # elsewhere.
                $systemicHit = "failures=$sweepFailures quarantined=$newlyQuarantined retry=$retryScheduled"
                Send-StopNotificationIfChanged -State $notifyState -Key "__quarantine_systemic__" `
                    -Signature (Get-SystemicAlertSignature -Now $nowUtc -Count $sweepFailures) `
                    -Message ("MindWire: 同一 sweep で K=$QuarantineFailureBudget 件の失敗が発生しました " +
                              "(隔離 $newlyQuarantined / 再試行待ち $retryScheduled)。" +
                              "systemic な原因の可能性が高いため、この tick を打ち切ります。" +
                              "再試行待ちは隔離に格上げせず、次の tick 以降で再試行します。" +
                              "残候補はスキップ (`not-reached`) 扱いで飢餓計測に載ります。" +
                              (Get-SystemicCauseHint -Codes $quarantineErrorCodes))
                $breakReason = 'k-budget-hit'
                break
            }
            continue
        }
        # Exit 0 — the ONLY thing that clears a pending retry (D-3). Exit 2 already `continue`d
        # above without touching retry-pending, so it neither consumes nor clears a retry.
        if (Register-CandidateSuccess -RetryState $retryState -Key $cand.key -Now $nowUtc -StopReason $verdict.reason) {
            $retryRecovered++
            Write-Log "retry-recovered $($cand.key): exit=0 reason=$($verdict.reason) rounds=$($verdict.rounds) last_msg=$($verdict.last_msg) — retry-pending cleared"
        }
        # Fail-safe: no parseable verdict on a zero-exit means we do not actually know whether work
        # happened. That is a declaration failure — the whole point of the record-on-fail path above
        # is that we CAN write a declaration. Without a declaration, the old rule still holds:
        # break, so a genuine "no signal" tick cannot be laundered into a healthy sweep.
        if ($null -eq $verdict.rounds) {
            $dispositions[$cand.key] = 'undeclared'
            Write-Log "no parseable 'conductor stopped:' line — stopping the sweep (unknown state, not idle)"
            $breakReason = 'undeclared-verdict'
            break
        }

        # The head-skip state file (state\head_skip.json) is written exclusively by the CLI's
        # `--mode commit-launch` call above — the wrapper does NOT double-write it here. Under the
        # new predicate a candidate's launch record is committed BEFORE spawn (and only for
        # candidates the wrapper actually chose to spawn); a "phantom-launched" record for a
        # candidate we did not act on would reproduce the exponential-starvation loop #140 was
        # written to fix. See head_skip_decide.py's docstring for the two-phase protocol.
        $sweepSignature += "$($cand.key)=$($verdict.last_msg)"
        # D-3: a material-missing record describes one stop; once this thread's signature moves,
        # that stop is over.
        Clear-MaterialMissingIfAdvanced -State $materialMissingState -Key $cand.key `
            -Signature "$($verdict.reason):$($verdict.last_msg)"

        # Design §6.2: record (or clear) this thread's terminal stop. A `no_progress_to_human`,
        # `self_handoff_to_human` or `stalled_to_human` (T42) run parks the thread until its head moves — head_skip's
        # Stage 1b then SKIPs it instead of DEFERring, which is what ends the 72-retry spin
        # measured on T-human-outage-degrade-close-only. Every other reason clears the state.
        $terminalResult = Invoke-HeadSkipCommitTerminal -ThreadId $thread `
            -StopReason $verdict.reason -HeadMsgId $verdict.last_msg `
            -StateFilePath $headSkipStatePath `
            -ClaimVerdict "$($verdict.claim_verdict)" -ClaimHolders "$($verdict.claim_holders)"
        if (-not $terminalResult.ok) {
            Write-Log "head_skip commit-terminal FAILED for $($cand.key) — $($terminalResult.error) (sweep CONTINUES: the thread stays on the ordinary backoff)"
        }

        if ($verdict.reason -and $needsHuman.ContainsKey($verdict.reason)) {
            # Signature carries the reason too, so a thread that changes *how* it is stuck re-alerts
            # even when last_msg has not moved (and a claim_refused stop its verdict).
            $sig = Get-StopNotificationSignature -Verdict $verdict
            $phraseDetail = Get-StopPhraseDetail -Verdict $verdict

            # T-decision-request-composer S2 + T-decision-material-push (msg-1445 §W-3): the whole
            # "the loop is parked on a human decision" sequence is one call. Send-HumanParkAlert
            # owns the order (material PUT → notification) and the fail-open guarantees; keeping
            # the sequence a named function is what makes the two invariants testable in isolation
            # (the AST-lift harness in Test-DecisionComposerWiring.ps1 cannot reach code inlined
            # inside the sweep body).
            # The phrase goes through Get-StopReasonPhrase, not $needsHuman[...] directly, so the
            # one template phrase gets its {0} filled (T-next-names-unspawnable-identity D2). For
            # every other reason the two are the same string.
            $rawFallback = ("MindWire: **$thread** ($($cand.project)) — " +
                            (Get-StopReasonPhrase -StopReason $verdict.reason `
                                -BlockedTarget $phraseDetail) +
                            " (reason=$($verdict.reason), rounds=$($verdict.rounds), $($verdict.last_msg))。" +
                            "chatroom を確認してください。")
            Send-HumanParkAlert -PendingDecisionsState $pendingDecisionsState `
                -MaterialMissingState $materialMissingState `
                -NotifyState $notifyState -Key $cand.key `
                -Project $cand.project -ThreadId $thread `
                -Signature $sig -LastMsgId $verdict.last_msg `
                -StopReason $verdict.reason -Rounds $verdict.rounds `
                -RawFallback $rawFallback -BlockedTarget $phraseDetail -StopDetail $verdict.detail
        }

        if (Test-ShortDurationOver -Lane $lane -TurnClass $turnClass `
                -ElapsedSeconds (Get-SweepElapsedSeconds -Since $runStartedUtc -Now (Get-SweepNowUtc))) { $shortOver600++ }
        # Role-lane alternation: the lib decides the transition for every launched run (a worked role
        # run, or a zero-round run of the class that went first this tick, which then yields).
        $roleClassStep = Get-RoleClassTransition -Current $roleClassCurrent -TickStart $roleClassState `
            -Lane $lane -Rounds ([int]$verdict.rounds) -TurnClass $turnClass
        if ($roleClassStep.Save) {
            $roleClassSaved = Save-RoleClassState -Value $roleClassStep.Value `
                -Write { param($st) Save-JsonState -Path $roleClassStatePath -State $st } `
                -Log { param($m) Confirm-LogWorthKeeping; Write-Log "WARN $m" }
            if ($roleClassSaved) { $roleClassCurrent = $roleClassStep.Value }
        }
        if ($verdict.rounds -gt 0) {
            $dispositions[$cand.key] = 'worked'
            $didWork = $true
            if ($lane -eq 'role') { $roleClassWorked = $turnClass }
            # Gate lane: work does not end the sweep (msg-5586 §2). Role lane: it does, as before.
            if ((Get-PostRunAction -Lane $lane -Rounds $verdict.rounds) -eq 'break') {
                Write-Log "thread did work (rounds=$($verdict.rounds), reason=$($verdict.reason)) — sweep done"
                break
            }
            Write-Log "gate did work (rounds=$($verdict.rounds), reason=$($verdict.reason)) — gate lane continues"
            continue
        }
        $dispositions[$cand.key] = 'no-work'
        Write-Log "no work (rounds=0, reason=$($verdict.reason)) — advancing to the next candidate"
    }

    # Acknowledge the HOLD of every pending project (F1; PR-B for the parked case), since no launch
    # did. Only for a project that launched nothing this tick and whose in-flight ledger is clear (no
    # row, no `*`) — see deploy/lib/InflightLedger.ps1. Observability only: a failed report is a WARN,
    # never a stop.
    if ($holdAckViaPark.Count -gt 0) {
        Confirm-LogWorthKeeping
        $holdAckProbe = Join-Path $repoRoot "scripts\loop_control.py"
        $null = Invoke-HoldAckViaPark -Pending $holdAckViaPark -LaunchedProjects $launchedProjects `
            -InflightPath $inflightStatePath -Report {
                param($proj, $why)
                Invoke-BoundedUvProbe -Label "hold-ack-$proj" -TimeoutSeconds $ControlProbeTimeoutSeconds `
                    -Arguments @($holdAckProbe, '--report-observed-hold', '--project', $proj, '--why', $why)
            }
    }

    # Everything the sweep never touched is 'not-reached'. Deliberately NOT rolled into
    # 'head-skipped': head-skipped means "we asked and the answer was no change"; not-reached means
    # "we did not ask." Different failure modes, different fixes (candidate order vs. probe gap vs.
    # sweep break). Not-reached does NOT reset the evaluation timestamp — that is how a permanently
    # backed-up sweep shows up as starvation instead of "healthy and idle."
    $candidates = $sweepOrderCandidates
    foreach ($cand in $candidates) {
        if (-not $dispositions.ContainsKey($cand.key)) {
            $dispositions[$cand.key] = 'not-reached'
            $notReached++
        }
    }

    # Role-lane alternation observation (design v3 §3): one line per tick. Grep-stable keys.
    $fmtAge = { param($a) if ($null -eq $a) { '-' } else { '{0:N0}s' -f $a.TotalSeconds } }
    Write-Log ("role-class: state={0} worked={1} short_launched={2} short_duration_gt_600s={3} oldest_wait short={4} normal={5}" -f `
        $(if ($roleClassState) { $roleClassState } else { 'missing' }), $roleClassWorked, $shortLaunched, $shortOver600,
        (& $fmtAge $roleClassOldest.short), (& $fmtAge $roleClassOldest.normal))
    # Tick timing (msg-5590): one line every tick, so the budgets can be tuned against measurements.
    $tickEndUtc = Get-SweepNowUtc
    $tickSeconds = Get-SweepElapsedSeconds -Since $tickStartUtc -Now $tickEndUtc
    $loopSeconds = Get-SweepElapsedSeconds -Since $loopStartUtc -Now $tickEndUtc
    $gateClosedNote = if ($launchScheduler.gate_closed_reason) { ", gate lane closed: $($launchScheduler.gate_closed_reason)" } else { '' }
    Write-Log ("tick elapsed={0:N1}s decide={1:N1}s loop={2:N1}s budget=gate {3}/launch {4}s (gate launched {5}/{6} of {7} candidate(s){8})" -f `
        $tickSeconds, $decideSeconds, $loopSeconds, $sweepBudgets.gate, $sweepBudgets.launch,
        $launchScheduler.gate_launched, $launchScheduler.gate_max, $gateCandidateCount, $gateClosedNote)
    if ($tickSeconds -gt $sweepBudgets.launch) {
        # Admission bounds when a launch may START, not how long it runs, so a launch admitted near
        # the budget can take the tick past it. Said loudly so the numbers get revisited.
        Confirm-LogWorthKeeping
        Write-Log ("WARN tick exceeded launch budget (elapsed={0:N1}s > launch {1}s)" -f $tickSeconds, $sweepBudgets.launch)
    }
    $invariantViolation = Test-GateAdmissionInvariant -Scheduler $launchScheduler -GateCandidateCount $gateCandidateCount
    if ($invariantViolation) {
        Confirm-LogWorthKeeping
        Write-Log "WARN gate admission invariant violated: $invariantViolation"
    }
    Write-Log ("dispositions: " + (($dispositions.Keys | Sort-Object | ForEach-Object { "$($_)=$($dispositions[$_])" }) -join ', '))

    # Naysayer hold, once per sweep after the candidate loop (PR-gate r1 #3/#4). (1) Every quarantine
    # record this sweep holds — the generic exit-1 path and a failed revert included, not only the
    # cap — ends that thread's episode here, before quarantine.json is flushed, so a Clear-Quarantine
    # run between two sweeps never meets the old deadline (D-3b). (2) The host-wide one-hour notice is
    # evaluated here, whatever each candidate's disposition was (D-4).
    $nhQuarantined = @($naysayerHoldState.Keys | Where-Object { $quarantineState.ContainsKey($_) })
    foreach ($k in $nhQuarantined) { [void]$naysayerHoldState.Remove($k) }
    if ($nhQuarantined.Count -gt 0) {
        Save-JsonState -Path $naysayerHoldStatePath -State $naysayerHoldState
        Write-Log "naysayer-hold: ended $($nhQuarantined.Count) episode(s) on quarantine: $($nhQuarantined -join ', ')"
    }
    $nhNotice = Get-NaysayerHoldNotice -State $naysayerHoldState -NowUtc ((Get-Date).ToUniversalTime())
    if ($null -ne $nhNotice) {
        Send-NotificationIfChanged -State $notifyState -Key $nhNotice.key -Signature $nhNotice.signature -Message $nhNotice.message
        Save-JsonState -Path $notifyStatePath -State $notifyState
    }

    # Merge-on-write for quarantine.json — the one state file an operator may edit concurrently
    # with the sweep (via Clear-Quarantine). The merge re-reads disk right before writing, so a
    # mid-sweep Clear-Quarantine survives the sweep's end-of-tick flush. See Merge-StateForWrite's
    # header. evaluated.json is written directly — it has no external writer, and the sweep prunes
    # ex-live keys on it every tick (merge-on-write would resurrect those pruned keys from disk).
    # head_skip.json is not written here at all — its only writer is scripts/head_skip_decide.py
    # (owned atomicity per msg-1430 §W-2), so any concurrency question is answered on the CLI side.
    $mergedQuarantine = Merge-StateForWrite -Memory $quarantineState `
        -OriginalKeys $quarantineOriginalKeys -DiskPath $quarantineStatePath
    Save-JsonState -Path $quarantineStatePath -State $mergedQuarantine
    Save-JsonState -Path $evaluatedStatePath -State $evaluatedState
    # retry-pending.json: single writer (this sweep), so a plain write. Report mode launches
    # nothing and therefore changed nothing here; it writes nothing either (msg-5434 test list).
    if ($headSkipMode -ne 'report') {
        Save-JsonState -Path $retryPendingStatePath -State $retryState
    }

    # D-3: the bounded material retry — keys in material-missing.json whose last attempt is at least
    # $MaterialMissingRetryInterval old get one more composer + PUT, with no notification. Not in
    # report mode, which promises to launch nothing (a composer run is a launch of its own).
    if ($headSkipMode -ne 'report' -and $materialMissingState.Count -gt 0) {
        $null = Invoke-MaterialMissingRetry -MissingState $materialMissingState `
            -PendingDecisionsState $pendingDecisionsState -LiveKeys $liveKeys -Now $nowUtc
    }
    if ($materialMissingState.Count -gt 0) {
        # Buffered, not committed: a standing record must not defeat the idle-tick collapse. The
        # notification's ⚠ line and the digest are the channels a person reads.
        Write-Log ("material missing (no decision card on the board): " +
                   (($materialMissingState.Keys | Sort-Object | ForEach-Object { "$_ ($($materialMissingState[$_].reason))" }) -join ', '))
    }

    # Starvation report. Included in the log every tick that logs anything (an idle tick still
    # collapses to one line), so the metric is visible without waiting for the digest. The digest is
    # the "someone WILL see this" channel; the log line is "someone COULD see this in context."
    # Pivoted on $liveKeys — see New-DailyDigest's header for the two failure modes this closes.
    $starved = Get-StarvedKeys -EvaluatedState $evaluatedState -Now $nowUtc -LiveKeys $liveKeys
    if ($starved.Count -gt 0) {
        Confirm-LogWorthKeeping
        Write-Log "starved threads (>=$(Format-DurationDigest -Span $StarvedThreshold) since last evaluation): $($starved -join ', ')"
    }
    # Launch-wait starvation (msg-5586 §5): evaluated, LAUNCH, and still not launched. A separate
    # line from the one above, because it is a separate failure.
    $launchWaitStarved = Get-LaunchWaitStarved -EvaluatedState $evaluatedState -LiveKeys $liveKeys `
        -Now $nowUtc -Threshold $LaunchWaitStarvedThreshold
    if ($launchWaitStarved.Count -gt 0) {
        Confirm-LogWorthKeeping
        Write-Log ("launch-wait starved threads (>=$(Format-DurationDigest -Span $LaunchWaitStarvedThreshold) LAUNCH without a launch): " +
                   (($launchWaitStarved | ForEach-Object { "$($_.key) ($(Format-DurationDigest -Span $_.age))" }) -join ', '))
    }
    # PR-2 (D-2, v2.1 requirement 3): the same list as an alert on one key, staged 6h / 24h, cleared
    # when the list is empty. Saved with the rest of $notifyState at the end of the sweep.
    $repoDirByKey = @{}
    foreach ($c in @($candidates)) { if ($null -ne $c -and $c.key) { $repoDirByKey["$($c.key)"] = "$($c.repo_dir)" } }
    $null = Update-LaunchWaitStarvedAlert -NotifyState $notifyState -Starved $launchWaitStarved `
        -Parked $dirtyClonesParked -RepoDirByKey $repoDirByKey
    # PR-2b: this sweep's held-back launches, for the stall-ledger. A throw here must not sink the
    # rest of the sweep; the next tick writes the file again.
    try {
        $deferralHeads = @{}
        foreach ($c in @($candidates)) {
            if ($null -eq $c) { continue }
            $h = $headsByProject[$c.project]
            if ($null -ne $h -and $h.ContainsKey($c.thread_id)) { $deferralHeads["$($c.key)"] = "$($h[$c.thread_id])" }
        }
        Save-LaunchDeferred -State $launchDeferred -Path $launchDeferredStatePath -NowUtc $nowUtc `
            -Dispositions $dispositions -Candidates $candidates -Details $deferralDetail -Since $deferralSince `
            -Starved $launchWaitStarved -SystemicHit $systemicHit -Heads $deferralHeads
    }
    catch { Write-Log "WARN launch-deferred: not written this tick — $($_.Exception.Message)" }
    # PR-3 (msg-7863 §1): alert the discards the launches above (or earlier ticks) recorded. After
    # the candidate loop so this tick's discards go out this tick. A throw here must not sink the
    # rest of the sweep; the cursor has not moved past anything undelivered, so the next tick retries.
    try {
        $null = Update-CloneDiscardAlerts -RecordsPath $cloneRetreatRecordsPath -StatePath $cloneDiscardNotifyStatePath `
            -NowIso ((Get-Date).ToUniversalTime().ToString('o')) -WebhookConfigured ([bool]$notifyWebhook) `
            -WebhookFingerprint (Get-CloneDiscardSha256 -Text "$notifyWebhook") `
            -Send { param($m) Send-Notification -Message $m } -Budget $DecisionMessageDiscordBudget
    } catch {
        Write-Log "WARN discard-alert failed (non-fatal, retried next tick): $($_.Exception.Message)"
    }

    # wip_gc (T-unified-stop-watchdog, msg-10652): WIP leftovers in the impl clones (wip/* branches,
    # stashes, discarded patches), at most once per day. After the candidate loop, so its bounded
    # 60 s never counts against the pre-loop launch budget, and no role session is running in the
    # clones while it works. MINDWIRE_WIP_GC (off / shadow / on, default shadow) is read by the
    # script from this process's environment. Never throws; see deploy/lib/WipGc.ps1.
    $wipGcScript = Join-Path $repoRoot "scripts\wip_gc.py"
    $wipGcStateDir = Join-Path $dataDir 'state'
    $null = Invoke-WipGcDaily -StatePath $wipGcStatePath -NowUtc ((Get-Date).ToUniversalTime()) `
        -TimeoutSeconds $WipGcTimeoutSeconds `
        -Invoke { param($t) Invoke-BoundedUvProbe -Label 'wip-gc' -TimeoutSeconds $t `
                    -Arguments @($wipGcScript, '--sweep-config', $sweepConfigPath, '--state-dir', $wipGcStateDir) } `
        -Send { param($m) Send-Notification -Message $m }

    # session-board-audit (T-session-board-rows-leak-without-host-crash D-3): loop rows still open
    # past any run's budget, at most once an hour, after the candidate loop for the same reason as
    # wip_gc. One notice attempt per row per UTC day through Send-NotificationIfChanged. Read only,
    # never throws; see deploy/lib/SessionBoardAudit.ps1.
    $auditProjectArgs = @(@((Get-SweepDeclaredProjects -Path $sweepConfigPath).projects) |
        Where-Object { $_ } | Sort-Object -Unique | ForEach-Object { '--project'; [string]$_ })
    if ($auditProjectArgs.Count -gt 0) {
        $null = Invoke-SessionBoardAuditHourly -StatePath $sessionBoardAuditStatePath `
            -NowUtc ((Get-Date).ToUniversalTime()) -TimeoutSeconds $SessionBoardAuditTimeoutSeconds `
            -Invoke { param($t) Invoke-BoundedUvProbe -Label 'session-board-audit' -TimeoutSeconds $t `
                        -Arguments (@('-m', 'spirrow_mindwire.cli', 'session-board-audit', '--state-dir', $wipGcStateDir) + $auditProjectArgs) } `
            -Send { param($k, $sig, $m) Send-NotificationIfChanged -State $notifyState -Key $k -Signature $sig -Message $m }
        Save-JsonState -Path $notifyStatePath -State $notifyState
    }

    # ownership-push (T-conductor-pushes-ownership-evidence B4): the full PR-ownership pass (snapshot
    # to magickit), at most one attempt per $OwnershipPushInterval timed from the last attempt's
    # START, failed attempts included. After the candidate loop, so its bound never counts against
    # the pre-loop launch budget. Does nothing when MINDWIRE_DECISION_DASHBOARD_URL is blank. Never
    # throws; see deploy/lib/OwnershipPush.ps1.
    # B7: off unless this loop's sweep.json sets ownership_push.enabled (one writer, main's); the
    # CLI reads its project list from magickit's GET /v1/ownership/projects, not from sweep.json.
    $null = Invoke-OwnershipPushTick -StatePath $ownershipPushStatePath `
        -NowUtc ((Get-Date).ToUniversalTime()) -DashboardUrl "$env:MINDWIRE_DECISION_DASHBOARD_URL" `
        -Enabled (Test-OwnershipPushEnabled -SweepConfigPath $sweepConfigPath) `
        -TimeoutSeconds $OwnershipPushTimeoutSeconds -Interval $OwnershipPushInterval `
        -Invoke { param($t) Invoke-BoundedUvProbe -Label 'ownership-push' -TimeoutSeconds $t `
                    -Arguments @('-m', 'spirrow_mindwire.cli', 'ownership-push') }

    # T-decision-request-composer S4 (D-32). Poll for threads currently parked on a human
    # decision, once per distinct project, and aggregate. Same order as the sweep candidate list
    # (per-project runs preserve order internally). The result feeds BOTH the log line below and
    # the digest section, so the two never disagree.
    #
    # The parking answer comes from scripts/parked_humans.py, which re-uses the conductor's own
    # ``NEXT:`` parser (:mod:`spirrow_mindwire.conductor.handoff`) — the wrapper does NOT
    # re-spell that grammar. See Invoke-ParkedHumansProbe's header for the D-32 rationale.
    $humanParked = @()
    $parkedPollErrors = @()
    $parkedPolled = 0
    $parkedExtra = @($unregisteredIntake.refused)
    # msg-10170 r2: the same probe result, per project, replaces that project's set on the board
    # (lib/BoardParkedSync.ps1). Every tick, complete reads only, fail-open.
    $boardParkedSyncState = Get-JsonState -Path $boardParkedSyncPath
    # The configured projects (sweep.json `projects` and `clones`), so a project with zero candidates
    # still gets its empty set and its heartbeat. A malformed `projects` key reads as none here; the
    # declared-projects scan above already names it in the digest.
    $boardConfiguredProjects = @(@((Get-SweepDeclaredProjects -Path $sweepConfigPath).projects) +
        @($sweepIntakeConfig.clones.Keys | ForEach-Object { [string]$_ }) | Sort-Object -Unique)
    $parkedPoll = Invoke-ParkedHumansPollAndSync -Candidates $candidates -HeadsByProject $headsByProject `
        -ExtraThreads $parkedExtra -ConfiguredProjects $boardConfiguredProjects -SyncState $boardParkedSyncState `
        -BaseUrl $DecisionDashboardBaseUrl
    $humanParked      = @($parkedPoll.parked)
    $parkedPollErrors = @($parkedPoll.errors)
    $parkedPolled     = [int]$parkedPoll.polled
    Save-JsonState -Path $boardParkedSyncPath -State $boardParkedSyncState
    # One log line every tick — msg-1370 §I-4 ("何件にしたか記録すること"). Includes the
    # per-project fetch error count so an outage is visible in the wrapper's log without
    # waiting for the digest.
    if ($humanParked.Count -gt 0 -or $parkedPollErrors.Count -gt 0) {
        Confirm-LogWorthKeeping
        $summary = if ($humanParked.Count -gt 0) {
            ($humanParked | ForEach-Object { "$($_.key)" }) -join ', '
        } else { '(none)' }
        Write-Log "human-parked ($($humanParked.Count) of $parkedPolled candidates polled, $($parkedPollErrors.Count) fetch error(s)): $summary"
    }
    else {
        # 0 件 still gets one line so the poll's own liveness is visible in the log (same idea
        # as the 0 件 digest section — silent-day-is-the-point).
        Write-Log "human-parked (0 of $parkedPolled candidates polled)"
    }

    # Daily digest. Sent even when both quarantine and starvation lists are empty (spec/msg-814 §5).
    # A silent day IS the point: "no alert" then still means "the channel is alive," which is what
    # the 5h failure specifically lacked.
    #
    # T-digest-exceeds-discord-limit-and-is-dropped (msg-2099 through msg-2106): cadence is
    # PERIOD-gated, not interval-gated. Two predicates must both hold:
    #   (a) $currentPeriod ≠ $digestState['last_sent_period'] — the digest has not landed today yet
    #   (b) local wall clock ≥ $DailyDigestDeliveryTime — the operator's delivery time has arrived
    #
    # Why period + delivery-time instead of "24h since last send" (msg-2106 §4):
    #   * "24h since last send" drifts forward a few minutes per day (any tick jitter, any run-time
    #     variance). Weeks later the send has walked into 3am, defeating the point of a phone
    #     notification.
    #   * "24h since last send" also double-sends around a period boundary: 23:58 send → 00:03 tick
    #     is still <24h from delivery time, but "period ≠ last_sent_period AND local ≥ delivery"
    #     correctly refuses to re-send.
    # Period + delivery-time drops both by CONSTRUCTION — no jitter constant, no drift math.
    #
    # Webhook-less runs (msg-2106 D-3 preservation of #138 R5): still advance last_sent_period so
    # the loop does not re-enter this branch on every tick. But `last_full_success_period` is NOT
    # advanced — a channel that does not exist has not been informed, and the ⚠ predicate is
    # deliberately blind to whether the reason is "no webhook" or "webhook 400s" (both mean the
    # human has not gotten the digest).
    $currentPeriod = Get-DigestPeriod -Now $nowUtc
    $lastSentPeriod = $null
    if ($digestState.ContainsKey('last_sent_period') -and $digestState['last_sent_period']) {
        $lastSentPeriod = [string]$digestState['last_sent_period']
    }
    $digestDue = Test-DailyDigestDue -DigestState $digestState -Now $nowUtc -DeliveryTime $DailyDigestDeliveryTime
    if ($digestDue) {
        # Load notify-health for ⚠ derivation (D-6). Missing file = empty hashtable (state files
        # are corrupt-tolerant per Get-JsonState). Never fails the sweep on health-file trouble.
        $notifyHealth = Get-JsonState -Path $notifyHealthPath
        if ($null -eq $notifyHealth) { $notifyHealth = @{} }
        if (-not $notifyWebhook) {
            # No point building or logging a digest for a channel that does not exist. Advance the
            # sent-period so we do not re-enter this branch until tomorrow, but leave
            # last_full_success_period alone: a webhook-less day is not a healthy day for the
            # human-consumer perspective. When the operator eventually wires a webhook, the ⚠ shows
            # correctly how many days went unreported.
            $digestState['last_sent_period'] = $currentPeriod
            Save-JsonState -Path $digestStatePath -State $digestState
        }
        else {
            $healthWarning = Get-DigestHealthWarning -Health $notifyHealth -CurrentPeriod $currentPeriod
            # Project liveness (T-digest-lacks-project-liveness-view, msg-8380 / R-10..R-12). The facts
            # are joined ONCE here, and the log line, the digest section, the follow-ups and the
            # snapshot all read them — never a second derivation. Inputs: this tick's thread listing
            # (the intake's own walk, run with --liveness), the open-PR probe (digest tick only),
            # the loop's reach this tick, and head_skip.json's nominations.
            #
            # Reader and fallback surface (OBL-CHATROOM-PRODUCER-READER-SURFACE does not apply: this
            # posts to the Discord webhook, not to a chatroom thread). The reader is the digest's human
            # reader; the cut rows reach that reader in the numbered follow-ups below, and the
            # snapshot file is never linked from Discord text (R-12).
            #
            # A failure anywhere in the view is ONE visible line in the digest, never a dropped digest
            # and never a silently absent section.
            $livenessLines = @()
            $livenessChunks = @()
            try {
                $prProbe = Invoke-OpenPrsByProjectProbe -SweepConfigPath $sweepConfigPath
                $livIn = ConvertFrom-LivenessProbeReports -ListingReport $unregProbe.report -ListingError $unregProbe.error `
                    -PrReport $prProbe.report -PrError $prProbe.error -SweepEntries $livenessSweepEntries `
                    -HeadSkip (Get-JsonState -Path $headSkipStatePath)
                $livFacts = Get-ProjectLivenessFacts -Threads $livIn.Threads -SweepEntries $livIn.SweepEntries `
                    -Nominations $livIn.Nominations -OpenPrs $livIn.OpenPrs -Projects $livIn.Projects `
                    -ThreadsUnmeasured $livIn.ThreadsUnmeasured -PrsUnmeasured $livIn.PrsUnmeasured -Now $nowUtc
                $liv = Get-ProjectLivenessDigestLines -Facts $livFacts -GeneratedAt $nowUtc
                $livenessLines = @($liv.L0) + @($liv.L1)
                $livenessChunks = @(Get-ProjectLivenessContinuationChunks -Omitted $liv.Omitted -GeneratedAt $nowUtc -Budget $DigestBudget)
                Write-Log "project liveness: $($liv.L0) (omitted $(@($liv.Omitted).Count), follow-ups $($livenessChunks.Count))"
                foreach ($u in $livIn.Unmeasured.Keys) { Write-Log "project liveness: unmeasured $u — $($livIn.Unmeasured[$u])" }
                if (@($livIn.NoPrSource).Count -gt 0) {
                    Write-Log "project liveness: no clones entry, open PRs unmeasured for $(@($livIn.NoPrSource) -join ', ')"
                }
                try {
                    $snap = ConvertTo-ProjectLivenessSnapshot -Rows $liv.Rows -GeneratedAt $nowUtc
                    Save-JsonState -Path $projectLivenessSnapshotPath -State @{ generated_at = $snap.generated_at; rows = $snap.rows }
                }
                catch { Write-Log "project liveness: snapshot write failed ($($_.Exception.Message)) — digest unaffected" }
            }
            catch {
                Write-Log "project liveness: view failed ($($_.Exception.Message)) — digest carries a ? line"
                $livenessLines = @("プロジェクト liveness: ? — 描画失敗 ($($_.Exception.Message))")
                $livenessChunks = @()
            }
            # T-daily-digest-over-discord-limit-drops-body (msg-10539 D-1 / msg-10541 §1): the
            # arguments are evaluated ONCE (some of them run probes), then the digest is rendered
            # against the whole-body budget and cut into <= $DigestMaxParts messages of
            # <= $DigestBudget chars by New-DailyDigestParts. A split that breaks its own bounds
            # throws; that is routed to the degraded fallback below as a deterministic-payload
            # failure, without a POST.
            # Scheduled PR-review sweep: one run just before the digest (msg-11654 §4). Off by default.
            # The settings are read once for both calls, and this run's outcome is passed to the
            # digest lines so a run that left no record is a row of its own (msg-12171 #7 / adv. 10).
            $prReviewSweepSettings = Get-PrReviewSweepScheduledSettings -SweepConfigPath $sweepConfigPath
            $prReviewSweepOutcome = Invoke-PrReviewSweepScheduledRun -Settings $prReviewSweepSettings `
                -PrReviewSweepConfigPath (Join-Path $dataDir 'config\pr_review_sweep.json') `
                -Invoke { param($a, $t, $l) Invoke-BoundedUvProbe -Arguments $a -TimeoutSeconds $t -Label $l }
            $prReviewSweepDigestLines = @(Get-PrReviewSweepDigestLines -Settings $prReviewSweepSettings `
                -RunOutcome $prReviewSweepOutcome `
                -TimeoutSeconds $PrEventAdvanceProbeTimeoutSeconds `
                -Invoke { param($a, $t, $l) Invoke-BoundedUvProbe -Arguments $a -TimeoutSeconds $t -Label $l } | ForEach-Object { $_ })
            $digestArgs = @{
                QuarantineState       = $quarantineState
                EvaluatedState        = $evaluatedState
                HeadsByProject        = $headsByProject
                ControlByProject      = $controlByProject
                Now                   = $nowUtc
                LiveKeys              = $liveKeys
                HumanParked           = $humanParked
                PendingDecisionsState = $pendingDecisionsState
                ParkedPollErrors      = $parkedPollErrors
                HealthWarning         = $healthWarning
                RetryState            = $retryState
                LaunchWaitStarved     = $launchWaitStarved
                LaunchWaitThreshold   = $LaunchWaitStarvedThreshold
                StaleHumanThreshold   = $StaleHumanThreshold
                ParkedCloneLines      = (Get-DirtyCloneDigestLines -Parked $dirtyClonesParked)
                StopClassLines        = (@(Get-StopClassDigestLines -ByProject $stopClassByProject -Failed $stopClassFailed | ForEach-Object { $_ }) + $autoGateDigestLines + $threadRefsDigestLines + $prReviewSweepDigestLines +
                    @(Get-PreLoopBudgetDigestLines -State $preLoopBudgetState -NowEpoch $preLoopNowEpoch))
                N3UnresolvedLines     = (Get-N3UnresolvedDigestLines -Counts (Get-JsonState -Path $n3UnresolvedStatePath))
                LedgerDriftLines      = (Get-LedgerDriftDigestLines -SweepConfigPath $sweepConfigPath `
                    -TimeoutSeconds $PrEventAdvanceProbeTimeoutSeconds `
                    -Invoke { param($a, $t, $l) Invoke-BoundedUvProbe -Arguments $a -TimeoutSeconds $t -Label $l })
                MaterialMissingLines  = (@(Get-MaterialMissingDigestLines -State $materialMissingState -Now $nowUtc) +
                    @(Get-BoardParkedSyncDigestLines -State $boardParkedSyncState))
                UnregisteredIntake    = $unregisteredIntake
                SummonLines           = (Get-SummonDigestLines -ControlByProject $controlByProject -SummonByKey $summonByKey `
                    -Dispositions $dispositions -EvaluatedState $evaluatedState -Now $nowUtc)
                ProjectLivenessLines  = $livenessLines
            }
            $digestRender = { param([int]$b) New-DailyDigest @digestArgs -Budget $b }
            $splitFailure = $null
            $digestParts = @()
            $digest = ''
            try {
                $dp = New-DailyDigestParts -Render $digestRender -PartBudget $DigestBudget -MaxParts $DigestMaxParts
                $digest = $dp.Text
                $digestParts = @($dp.Split.Parts)
                if ($digest.Length -gt $dp.RenderBudget) {
                    # The ladder only bounds rows, so this is the always-emitted lines' doing; the
                    # fixed cost is what the renderer emits with every row cut.
                    $fixedLen = ([string](& $digestRender 1)).Length
                    Write-Log "digest over budget by $($digest.Length - $dp.RenderBudget) (fixed $fixedLen chars, render budget $($dp.RenderBudget))"
                }
                if ($dp.Split.Dropped -gt 0) {
                    Write-Log "digest capped: dropped $($dp.Split.Dropped) lines ($($dp.Split.DroppedChars) chars) at the $DigestMaxParts-message cap after $($dp.Renders) render(s)"
                }
                if ($dp.Split.Truncated -gt 0) { Write-Log "digest: $($dp.Split.Truncated) line(s) over $($dp.Split.LineMax) chars cut with …" }
            }
            catch {
                $splitFailure = @{ status = 'failed'; class = 'deterministic-payload'; http_status = 0; error = "digest split failed: $($_.Exception.Message)" }
                $digestParts = @('')
            }
            $degradedMessage = New-DegradedDigestMessage `
                -WaitingCount ($humanParked.Count + $quarantineState.Count) `
                -CurrentPeriod $currentPeriod
            Confirm-LogWorthKeeping
            $partLens = (@($digestParts) | ForEach-Object { $_.Length }) -join '/'
            Write-Log "sending daily digest ($($quarantineState.Count) quarantined, $($starved.Count) starved, $($humanParked.Count) human-parked, payload=$($digest.Length) chars, parts=$(@($digestParts).Count) ($partLens))"
            if ($null -ne $splitFailure) { Write-Log $splitFailure['error'] }
            # Part 1, the degraded fallback on its deterministic-payload failure, then parts 2..m and
            # the liveness follow-ups (R-12: the rows the liveness section cut, `続報 @HH:mmZ (k/n)`)
            # only when the ORIGINAL part 1 landed. See Invoke-DigestDelivery.
            #
            # T-digest-exceeds-discord-limit-and-is-dropped D-2 (msg-2099), unchanged: on a
            # deterministic-payload rejection, immediately try a fixed-length degraded message.
            # NOT on deterministic-permanent (401/403/404 → the webhook is dead, a second POST
            # will fail the same way — Test-DigestDelivered still advances cadence, no spam) and
            # NOT on transient (429/5xx/network → the retry belongs to the next tick). Whatever the
            # degraded attempt returns, its ACTUAL outcome drives the cadence decision (PR-gate
            # review round 2, 2026-08-30) — see Resolve-DigestSendResult.
            $delivery = Invoke-DigestDelivery -Parts $digestParts -LivenessFollowUps $livenessChunks `
                -DegradedMessage $degradedMessage -PreSendFailure $splitFailure `
                -Send { param($m) Send-Notification -Message $m }
            $result = $delivery.Result

            # The lower bound the ⚠ predicate needs in order to distinguish "never succeeded" from
            # "first run" (Einstein msg-2396 E-4 / Bohr msg-2401 §5). Period-typed, so D-6's
            # predicate discipline still holds on the read side; write-once, so it records the FIRST
            # attempt and not the latest. Unconditional: evaluated on every attempt whatever the
            # outcome turned out to be — unlike last_full_success_period below, which is gated on a
            # full success. What carries that is NOT statement order, so the durability boundary is
            # stated here rather than implied: this field and the rest of the record reach disk
            # through the single Save-JsonState at the end of this branch, and Send-Notification
            # does not rethrow — its catch converts the failure into a result hashtable ("NEVER
            # fail the sweep because the notifier failed"), and all it runs before that try is a
            # webhook-presence test plus Confirm-LogWorthKeeping, which the Write-Log above has
            # already committed so it returns immediately. So a failing attempt still runs this
            # block down to that save. Moving the assignment above the send would change nothing
            # about what survives a crash, while implying a crash-ordering guarantee the single
            # save does not give; PR #215 gate round 1 asked for that move, Bohr msg-2418 §2
            # refuted it on those two facts.
            if (-not $notifyHealth.ContainsKey('first_attempt_period') -or -not $notifyHealth['first_attempt_period']) {
                $notifyHealth['first_attempt_period'] = $currentPeriod
            }
            # Diagnostic fields (D-6 predicate discipline: recorded but NEVER consulted by the ⚠
            # predicate). Written on every attempt regardless of outcome.
            $notifyHealth['last_attempt_at'] = $nowUtc.ToString("o")
            if ($delivery.FullResult -is [hashtable]) {
                $notifyHealth['last_error'] = $delivery.FullResult['error']
                $notifyHealth['last_error_class'] = $delivery.FullResult['class']
            }

            # Follow-ups (body parts 2..m, then liveness): a follow-up that did not land turns the
            # result into degraded/ok (cadence advances, ⚠ stays lit); no resend this period.
            if (@($delivery.FollowUpResults).Count -gt 0) {
                Write-Log "digest follow-ups: $((@(0..(@($delivery.FollowUpResults).Count - 1)) | ForEach-Object { "$($delivery.FollowUpLabels[$_])=$($delivery.FollowUpResults[$_]['status'])" }) -join ', ')"
                if ($result['status'] -eq 'degraded') {
                    $notifyHealth['last_error'] = $result['error']
                    $notifyHealth['last_error_class'] = $result['class']
                }
            }

            # Cadence advance: any DELIVERED outcome (sent full, sent degraded, skipped-no-webhook)
            # OR any non-retryable failure (deterministic-permanent when the webhook is dead;
            # deterministic-payload when even the degraded fallback failed) closes the period.
            # ONLY a transient failure holds the clock so the NEXT tick retries. See
            # Test-DigestDelivered's docstring for the full table.
            if (Test-DigestDelivered -Result $result) {
                $digestState['last_sent_period'] = $currentPeriod
                Save-JsonState -Path $digestStatePath -State $digestState
            }
            # ⚠ advance: only a FULL success (status=sent, class=ok) clears the ⚠. A degraded
            # delivery satisfies cadence but not health — the operator was NOT told the queue
            # contents, so ⚠ must stay lit until a full digest lands.
            if (Test-DigestFullSuccess -Result $result) {
                $notifyHealth['last_full_success_period'] = $currentPeriod
                # T-retry-once-before-quarantine D-6: the summary counts are "since the last digest
                # the human actually read", so events[] is pruned only on a FULL delivery — a
                # degraded one did not show them.
                if ($headSkipMode -ne 'report' -and @($retryState.events).Count -gt 0) {
                    $retryState.events = @()
                    Save-JsonState -Path $retryPendingStatePath -State $retryState
                }
                # Same rule for the N-3 counts: "since the last digest the human actually read".
                if (Test-Path -LiteralPath $n3UnresolvedStatePath) {
                    Save-JsonState -Path $n3UnresolvedStatePath -State @{}
                }
            }
            Save-JsonState -Path $notifyHealthPath -State $notifyHealth
        }
    }

    # Summary line categories, ranked so the most-informative wording wins. Order matters:
    # quarantine and K-hit are louder than a plain idle sweep.
    if ($newlyQuarantined -gt 0 -or $retryScheduled -gt 0 -or $retryRecovered -gt 0) {
        Confirm-LogWorthKeeping
        Write-Log "sweep summary: $newlyQuarantined newly quarantined, $retryScheduled retry-scheduled, $retryRecovered retry-recovered, $retryLaunched retry-launched, $($retryState.pending.Count) retry-pending, $quarantineSkipped skipped-as-quarantined, $held held, $skipped head-skipped, $launched launched, $notReached not-reached"
    }
    elseif ($held -gt 0 -and ($held + $skipped + $quarantineSkipped) -eq $candidates.Count) {
        # Nothing ran, and at least part of the reason was a deliberate HOLD. Said separately from
        # the line below so the log never describes a withheld loop as an idle one — those need
        # opposite responses from a reader, and only one of them is a problem.
        Write-QuietSummary "nothing to run ($held/$($candidates.Count) held by loop control, $skipped heads unchanged, $quarantineSkipped quarantined)"
    }
    elseif ($skipped -eq $candidates.Count) {
        # The steady state at a short sweep interval. One line, no notification: by definition nothing
        # changed, so there is nothing new to tell anyone.
        Write-QuietSummary "no thread moved ($skipped/$($candidates.Count) heads unchanged) — nothing to do"
    }
    elseif (($skipped + $quarantineSkipped) -eq $candidates.Count -and $quarantineSkipped -gt 0) {
        # Every live candidate was quarantined; the digest carries the escalation state.
        Write-QuietSummary "nothing to run ($quarantineSkipped/$($candidates.Count) quarantined, $skipped heads unchanged) — see digest"
    }
    elseif (-not $didWork -and $exitCode -eq 0 -and $attempt -eq $candidates.Count -and $launched -gt 0 -and $held -eq 0 -and $quarantineSkipped -eq 0) {
        # Every candidate was settled or blocked on the human: the loop has run out of work and only
        # Takahito can give it more. Keyed on the whole sweep's head set, so a list that is still idle
        # for the same reason stays quiet and only a genuine change re-alerts.
        Write-Log "ALL CANDIDATES IDLE — no thread in the priority list had work; the loop needs a human"
        Send-NotificationIfChanged -State $notifyState -Key "__all_idle__" `
            -Signature ($sweepSignature -join '|') `
            -Message "MindWire: sweep 対象の $($candidates.Count) スレッド全てに仕事がありません。ループは停止したままです — 次に取り組む対象の指定が要ります。"
    }

    Save-JsonState -Path $notifyStatePath -State $notifyState
    Save-JsonState -Path $pendingDecisionsPath -State $pendingDecisionsState
    Save-JsonState -Path $materialMissingPath -State $materialMissingState
    # PR-C: the refer-back tick, once per sweep, after the composer step and the saves (see
    # Invoke-ReferBackTickStep; it never throws).
    Invoke-ReferBackTickStep -StateDir (Join-Path $dataDir 'state')
    # PR 1c: the attach tick record and report notice (see Invoke-AttachTickStep; it never throws).
    Invoke-AttachTickStep
}
catch {
    $exitCode = 1
    Confirm-LogWorthKeeping
    Write-Log "FAILED: $($_.Exception.Message)"
    Write-Log ($_.ScriptStackTrace | Out-String)
}
finally {
    # A3: a slot lease the tick left open by a throw is kept (spawned) or released here (Close-OpenSlot).
    if ($null -ne $script:slotOpen) {
        Close-OpenSlot -Open $script:slotOpen
        $script:slotOpen = $null
        if ($null -ne $notifyState -and $notifyStatePath) { Save-JsonState -Path $notifyStatePath -State $notifyState }
    }
    if ($script:logCommitted) { Write-Log "=== scheduled conductor run finished (exit $exitCode) ===" }
    else { Write-QuietSummary "sweep finished with nothing to do (exit $exitCode)" }
}

exit $exitCode
