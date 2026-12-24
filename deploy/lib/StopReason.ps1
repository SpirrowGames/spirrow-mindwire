# deploy/lib/StopReason.ps1 — human-readable phrasing for the conductor's StopReason values,
# plus the Discord notification header builder that uses them.
#
# Why this file exists (T-park-alert-says-judgement-when-it-is-a-fault, msg-1465):
# The Discord push notification's ONE-LINE header used to say a fixed literal "判断待ち"
# regardless of why the conductor actually stopped. Half of the reasons that fire this
# notification are NOT "judgement pending" — they are failures (no_progress_to_human,
# no_handoff_to_human), a runaway backstop (round_cap), or a config mistake (empty_thread) —
# and mis-labelling them as "判断待ち" trained the operator to distrust the notification.
#
# The phrase MAP (Get-StopReasonPhraseMap) is the ONE source of truth for the human wording
# of each reason. Two consumers read from it: the header (New-NotificationHeader) and the
# raw-ping fallback in the sweep body (deploy/run-conductor-scheduled.ps1 §2451). Do NOT
# duplicate the wording anywhere else — the point of centralising it here is that a future
# rewrite of one line updates both call sites at once, and the tests pin ONLY the pointer,
# not the wording (Test-StopReasonPhrase.ps1).
#
# The KEY SET of the map is doubly load-bearing:
#   1. In the sweep body it is the NOTIFICATION PREDICATE — a reason IS in the map iff the
#      operator must hear about it. §4 of the design (msg-1465) is explicit that this set
#      must NOT be narrowed. See also the comment above the $needsHuman assignment in
#      deploy/run-conductor-scheduled.ps1 (the 2026-08-02 first-live-sweep incident).
#   2. Here it is the KNOWN-REASON SET the header uses to pick a phrase.
# Get-StopReasonPhrase's fail-open default (unknown → warning phrase, no throw) is what makes
# adding a new StopReason to conductor/core.py without updating this map a LOUD failure at
# the notification surface instead of a silent regression back to "判断待ち" — the whole
# problem this file exists to end.
#
# The DELIBERATELY-SILENT set (absent from the map on purpose, so no notification fires):
#   'none'    — the thread settled; the normal end, the sweep just moves on.
#   'hold'    — the operator asked for the stop; telling them about it is not news.
#   'ci_wait' — pre-gate CI-wait admission DEFERred (design v0.3.1 §5.2A, R1a/R2): CI on the PR
#               head has not concluded and the wait budget has not run out. Waking a person to
#               say "CI is still running" is precisely the class of stop §5.2A exists to remove
#               (its own table counts three such stops on #222 and targets zero), and the wait
#               is bounded by CAP_CHECK / CAP_NOCLOCK — past the cap admission returns
#               'human' via R3, which IS in the map above.
# This set is not a narrowing of the notification predicate (note 1): every reason that means
# "the loop parked and needs a person" is still in the map. Do not add 'ci_wait' to it.
#   'merge_wait' — the PR-gate APPROVEd a PR whose merge is the human's (base=main). Opening the
#               PR already asked for the merge and the merge-wait PR list (/dashboard/prs)
#               carries it (Takahito, msg-4361: "main へのマージは判断点から外す"), so a Discord
#               ping and a decision card would be a second copy of the same request. 1b
#               (pr_event_advance) resumes the thread when the PR is merged or closed.
#   'pr_settled' — a `NEXT: pr-review` named a PR that GitHub already reports merged or closed
#               (T-merged-pr-fact-never-reaches-design-thread, Bohr msg-7560 v0.4). The conductor
#               posted that fact under pr-event-relay instead of re-gating, and the post's own
#               control line (STOP: done / NEXT: <proposer> / the 3-line operator form) is the
#               hand-off. A person who must act is reached through that NEXT, not through this stop.
#   'resume_retry' — the conductor found a PR-gate post at the head that would resume the
#               implementer, but could not read GitHub or the PR head had moved past it
#               (T-sweep-starves-deep-candidates, Bohr msg-6318). Nothing is posted; the next tick
#               retries, and the stall watchdog stands the third same-head launch down with a
#               STALLED notice ('stalled_to_human', which IS in the map).
#   'slice_end' — a gate-lane run (--gate-only) posted its REQUEST_CHANGES relay or R4 ci-route and
#               stopped before spawning the implementer (T-sweep-starves-deep-candidates PR-B,
#               Bohr msg-6313 §1′). The post stays the head; the next tick launches it in the role
#               lane and the gate resume picks it up. Routine hand-off, not a stop anyone waits on.
#   'budget_yield' / 'budget_cut' — the run's wall-clock budget (T-run-budget-exhausted-by-chain-
#               dispatches-new-turn, Bohr msg-9835 / msg-9837). budget_yield: the next turn was not
#               started because the remaining budget was below its reserve. budget_cut: the budget
#               ran out in a phase that wrote nothing outside and had no post in flight. Both post
#               nothing and leave the head as it was; the next tick re-runs it, and a head that keeps
#               stopping this way is stood down by the stall watchdog ('stalled_to_human', in the
#               map). A cut-off that may have written outside is still 'human' with its notice.
#   'ledger_yield' — the stage S turn ledger could not save the role turn's launch_attempt row, so
#               the turn was not started (T-secretary-guard-carveout, Bohr msg-13435 §1). Like
#               budget_yield: posts nothing, head unchanged, the next tick re-runs it, and a head
#               that keeps yielding is stood down by the stall watchdog ('stalled_to_human').
#   'summon_yield' — the thread yielded to an active Summon (T-human-call-priority-interrupt, Bohr
#               msg-6743 §3 / msg-6755 v1.6): a person called the loop to another thread on purpose,
#               so each bystander's stop is not news. Where a forgotten Summon is heard is the
#               Summon line at the top of the digest (no automatic release, msg-6742) — PR-3 of the
#               same thread; this PR (PR-2) only makes the stop itself.
# 'adapter_error' is silent here too. Its exit is non-zero, so it takes the quarantine path,
# where the K alert sounds. That is not this map's notification.
# Exhaustiveness is checked in CI: the $unnotified ledger in tests/Test-StopReasonPhrase.ps1
# (D-4-6) must cover, together with this map's keys, every conductor StopReason value, with
# no reason in both (T-stop-reason-map-drift-pin).
#
# 2026-09-14 (design §6.1): 'self_handoff_to_human' joined the MAP, not this set. A thread
# whose head hands to its own author cannot move until a person edits that head, which is
# exactly the class of stop note 1 says must stay audible.
#
# 2026-09-30 (T42): 'stalled_to_human' joined the MAP for the same reason. The stall watchdog
# posts STALLED and exits 0, so this notification is how the operator hears about it.
#
# 2026-10-03 (T-next-operator-is-silent, Bohr msg-5930 D3 / msg-5934): 'operator_work_to_human'
# joined the MAP. A valid `NEXT: operator` is work a person has to do by hand, so it must be
# heard (note 1) — but it is not a decision, so its phrase does not say 判断待ち, and
# Send-HumanParkAlert does not ask the decision composer to write a question for it (D4').
#
# 2026-11-08 (T-done-disposition-auto-close, design v2.4 msg-8185): 'malformed_handoff' joined the
# MAP. A refused terminal form (STOP: done / BLOCKED-ON:) stops with a notice ending NEXT: human;
# the design requires that a refused stop is never silent (msg-8172 §1), so it is heard (note 1).
#
# 2026-11-10 (T-next-names-unspawnable-identity, Bohr msg-8709 PR-1 / D2): 'unspawnable_target_to_human'
# joined the MAP. `NEXT:` named an identity no adapter can run (ADR-2026-09-14-21; Fermi), so the
# request was never delivered and a person has to pass it on (note 1). Its phrase is the one
# TEMPLATE in the map: `{0}` is the target's name, read from the stop line's `blocked_target=`
# field and filled in by Get-StopReasonPhrase (never by the caller), with 不明 when the field is
# missing, so the sentence still reads (msg-8707 v0.4 item 3). It does not say 判断待ち.
#
# 2026-11-20 (T-preflight-failure-counts-toward-stall, Bohr msg-9812 D-1''): 'preflight_refused'
# joined the MAP. The sweep names an exit-13 run (the preflight refused it; no role was spawned)
# with it, so the operator hears "the role was not started" — not STALLED's "launched and posted
# nothing", which is what three refusals used to become (msg-9782 §1). It does not say 判断待ち.
#
# 2026-12-09 (T-session-board-recover-without-claim-store, Bohr msg-11737 D-1 / msg-11739
# Obj-1-6): 'claim_refused' joined the MAP. The session board claim did not clear, so no role was
# started; until then this stop read as 'no_progress_to_human'. Its phrase is a TEMPLATE like
# 'unspawnable_target_to_human': `{0}` is the claim detail the sweep builds from the stop line's
# `claim_verdict=` / `claim_holder=` fields (Get-ClaimRefusedDetail in the runner), passed in the
# -BlockedTarget slot, with 不明 when the line has none. The verdict covers duplicate, stale read
# and board faults alike, so the phrase does not say another row is open. The runner keys its
# signature on the verdict too, so a change of cause on the same head is heard again.
#
# NO TOP-LEVEL SIDE EFFECTS: this file is dot-sourced by both the runner and the tests, so
# any assignment at script scope here would mutate the caller's scope. Do NOT set
# $ErrorActionPreference here (PR-gate finding on #172): the runner already declares its own
# preference at deploy/run-conductor-scheduled.ps1 L58, tests declare theirs at the top of
# each test file, and the functions below use only hashtable lookups and string concatenation
# — operations whose failure modes are already terminating regardless of the preference.
# If a future function here ever adds a non-terminating call that MUST hard-fail, wrap that
# call in its own `try / catch { throw }` scoped to the function body, do not lift the
# preference into script scope.

function Get-StopReasonPhraseMap {
    # KEY SET = the sweep's notification predicate (see file header note 1).
    # VALUES  = human-readable phrasing shown in the Discord header AND in the raw-ping fallback.
    # Returns a FRESH hashtable on every call, so mutation by one caller cannot leak into another.
    # The map's contents mirror the $needsHuman literal that used to live in
    # deploy/run-conductor-scheduled.ps1 verbatim; the migration must not change any wording.
    # That was a migration-time rule. The wording is human-facing display only; the machine-read key
    # is `reason=` (file header L11-16 contract). 'no_handoff_to_human' gained its resume hint on
    # 2026-10-03 (T-no-field-no-next-handoff-silent-park).
    return @{
        'human'                 = "あなたの判断待ちで停止しました"
        'no_handoff_to_human'   = "NEXT: が読めず human に fallback して停止しました。再開は NEXT: 行付きの新しいコメントで（編集だと反映に最大 60 分）"
        'no_progress_to_human'  = "dispatch した role が何も投稿せず停止しました"
        'self_handoff_to_human' = "自己ハンドオフ（author == next）のため人間の介入が必要です"
        'stalled_to_human'      = "同じ head で起動を繰り返しても進捗がないため停止しました（stall watchdog）"
        'preflight_refused'     = "preflight が起動を拒否したため、role は起動していません"
        'claim_refused'         = "session board の claim を取得できなかったため、role は起動していません（{0}）。原因が解ければ次の backoff で自動的に再開します"
        'go_gate_to_human'      = "設計の go が人の承認待ちで停止しました"
        'operator_work_to_human' = "operator の手作業待ちで停止しました"
        'malformed_handoff'     = "決着・待ちの書き方（STOP: done / BLOCKED-ON:）が受け付けられず停止しました"
        'unspawnable_target_to_human' = "指名先（{0}）は spawn できない identity のため、依頼は届いていません。本人に直接渡してください"
        'round_cap'             = "ラウンド上限で停止しました（暴走バックストップ発動）"
        'empty_thread'          = "スレッドにメッセージがありません（優先リストの指定ミスの可能性）"
    }
}

function Get-StopReasonPhrase {
    # Look up the human-readable phrase for a StopReason value.
    #
    # Fail-open by design (Bohr msg-1466 D-2, Einstein msg-1467 §1): an UNKNOWN reason must
    # not throw and must not silently fall back to "判断待ち". Throwing here would swallow the
    # notification and reproduce the "silently nothing happens" mode this whole subsystem
    # exists to end; falling back to "判断待ち" would re-introduce the label the operator
    # learned to distrust. Instead, DEGRADE LOUDLY to a phrase that names the drift itself —
    # the operator sees a strange-looking header, the raw reason is still present in
    # `reason=…`, and the mismatch is unmissable in Discord's push preview.
    #
    # The default phrase MUST NOT contain the substring "判断待ち" (pinned in
    # Test-StopReasonPhrase.ps1). Empty / $null $StopReason takes the same default path.
    #
    # -BlockedTarget fills the `{0}` of a template phrase ('unspawnable_target_to_human' and
    # 'claim_refused', see the file header): the stop line's `blocked_target=` value, or 不明 when it is empty / $null. A
    # phrase without `{0}` is returned verbatim whatever -BlockedTarget says. Replace, not -f, so
    # a target holding `{` cannot throw.
    param([string]$StopReason, [string]$BlockedTarget = '')

    $map = Get-StopReasonPhraseMap
    if (-not [string]::IsNullOrEmpty($StopReason) -and $map.ContainsKey($StopReason)) {
        $phrase = $map[$StopReason]
        if ($phrase.Contains('{0}')) {
            $name = if ([string]::IsNullOrEmpty($BlockedTarget)) { '不明' } else { $BlockedTarget }
            $phrase = $phrase.Replace('{0}', $name)
        }
        return $phrase
    }
    return "未知の停止理由で停止しました（通知側がこの reason を知りません）"
}

function New-NotificationHeader {
    # Build the one-line notification header the operator reads in Discord's push preview.
    # Format:
    #   MindWire: **<ThreadId>** (<Project>) — <phrase> (reason=<StopReason>, rounds=<Rounds>, <LastMsgId>)
    #
    # Preserved BYTE-FOR-BYTE from the pre-change header (which used the literal "判断待ち"
    # instead of <phrase>) so the rest of the message-building pipeline — the dashboard link
    # appended right after, the D-9 truncation ladder, the D-29 header-and-link-always-survive
    # invariant — sees a shape identical to before. The ONLY difference is the label between
    # the em-dash and the opening parenthesis. Do NOT reorder these fields without checking
    # what depends on the order (`reason=` before `rounds=` is what one grep in the daily
    # digest keys on).
    #
    # Signature is deliberately verbose (five named params) rather than accepting a bag of
    # fields — the pin tests want to be able to vary each one independently.
    #
    # -BlockedTarget (T-next-names-unspawnable-identity D2) only feeds the phrase's `{0}`; it adds no
    # field to the line, so the shape above is unchanged for every reason.
    param(
        [string]$ThreadId,
        [string]$Project,
        [string]$StopReason,
        [int]$Rounds,
        [string]$LastMsgId,
        [string]$BlockedTarget = ''
    )

    $phrase = Get-StopReasonPhrase -StopReason $StopReason -BlockedTarget $BlockedTarget
    return "MindWire: **$ThreadId** ($Project) — $phrase (reason=$StopReason, rounds=$Rounds, $LastMsgId)"
}

function Get-SummonStopFields {
    # The Summon fields of the conductor's LAST `conductor stopped:` line (T-human-call-priority-
    # interrupt, Bohr msg-6749 v1.3: "停止行の解析は StopReason.ps1 に追加します"; v1.6 converts
    # them to Update-SummonYield's -Delivered / -YieldTo, and this is the only place that reads
    # them off the line). Returns @{ delivered = [bool]; yield_to = <thread id or $null> }.
    #   resume_notice=delivered — the run sent the first role turn carrying (or, for an empty
    #                             range, standing in for) the resume notice;
    #   yield_to=<S>            — only on reason=summon_yield: the Summon the run yielded to.
    # Both may be on one line (delivered, then yielded later in the same run — I-SY5). No stop line
    # (the run died before printing one) reads as neither, which keeps the record (at least once).
    param([string[]]$Output)

    $fields = @{ delivered = $false; yield_to = $null }
    $line = @($Output | Where-Object { "$_" -match 'conductor stopped:' }) | Select-Object -Last 1
    if (-not $line) { return $fields }
    if ("$line" -match '(^|\s)resume_notice=delivered(\s|$)') { $fields.delivered = $true }
    if ("$line" -match 'reason=summon_yield(\s|$)' -and "$line" -match '(^|\s)yield_to=(\S+)') {
        $fields.yield_to = $Matches[2]
    }
    return $fields
}
