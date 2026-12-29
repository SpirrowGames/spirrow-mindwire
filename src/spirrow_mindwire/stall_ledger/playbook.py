"""The one table of stop causes: the words for each, and the next step that clears it.

T-unified-stop-watchdog, design addendum (Takahito confirmed, 2026-12-01): every stop notice and
every board row carries one "次の一手" line -- who (Takahito / the direct session on tomtebo /
the loop) does what to clear it, with the command or the screen when the step is fixed. When the
cause is unknown the line says "不明" and adds the facts that are known (last launch, last message,
the state files to look at).

**This table is the only place a cause's words and its next step are written.** The reasons
module and the standing stops only pick a code and fill its parameters; nothing else spells out a
cause. It is meant to become the base of automatic remedies later: a row whose step is a fixed
command is the candidate. Keep it a plain literal so it can be read, diffed, and printed
(:func:`markdown_table`) as is.

Templates use ``str.format`` fields; a field the caller did not supply renders as ``?``. A step
names the unit itself only where the board row and the notice line do not already show it next to
the step: a step that differs per unit splits one notice group into one group per unit.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum


class Who(StrEnum):
    TAKAHITO = "Takahito"
    DIRECT = "tomtebo の直接セッション"
    LOOP = "ループ"

    @property
    def wire(self) -> str:
        """The fixed token the board PUT carries; the display value above may change freely."""
        return _WIRE[self]


_WIRE: dict[Who, str] = {Who.TAKAHITO: "takahito", Who.DIRECT: "direct_session", Who.LOOP: "loop"}


@dataclass(frozen=True)
class Play:
    reason: str
    #: ``None`` = the next step is not known (the line then says 不明 and lists facts).
    who: Who | None
    action: str


UNKNOWN_REASON = "理由不明"
UNKNOWN_STEP = "不明"

_LOG = "logs/conductor-<日付>.log"
_RELAUNCH = "直してから NEXT の role を起こす"

#: code -> the cause in words and the step that clears it. Grouped by the unit it applies to.
#: The code of an intended ``Gate: hold`` (item 2, msg-14051): written by ``adapters.pr_note``,
#: bundled per repo by ``board.board_rows``; one spelling so producer and aggregator cannot drift.
PR_HELD = "pr_held"

PLAYBOOK: dict[str, Play] = {
    # ── thread: the head's control lines ──────────────────────────────────────────────
    "blocked_on_expired": Play(
        "BLOCKED-ON: {trigger} の待ちが期限 (72h) を超えた",
        Who.DIRECT,
        "待ち先 {trigger} を確かめる。成り立っていれば NEXT の role を起こす。"
        "成り立つ見込みが無ければ、待ちの見直しをスレッドに書いて NEXT: human で Takahito に渡す",
    ),
    "blocked_on_unwoken": Play(
        "BLOCKED-ON: {trigger} の条件は成り立っている ({fact}、{held_since} から) のに、"
        "待ちを終える NEXT: {wake} が投稿されていない",
        Who.DIRECT,
        "park-wake が止まっている理由を " + _LOG + " の park-wake 行で確かめる。"
        "直してから NEXT: {wake} の msg を投稿してターンを起こす",
    ),
    "head_no_next": Play(
        "head に NEXT: 行が無い",
        Who.DIRECT,
        "スレッドを読み、NEXT: <role> / STOP: done / BLOCKED-ON: のどれかを書いた msg を投稿する",
    ),
    "head_field_body_mismatch": Play(
        "next_participant 欄と本文の NEXT: が食い違っている",
        Who.DIRECT,
        "本文の NEXT: を正として、制御行だけの訂正 msg を投稿する",
    ),
    "head_refused_terminal_form": Play(
        "STOP:/BLOCKED-ON: の書き方が受け付けられていない",
        Who.DIRECT,
        "STOP: done、または BLOCKED-ON: <arm> <ref> + NEXT: <wake> の形で投稿し直す",
    ),
    "head_legacy_none": Play(
        "廃止済みの NEXT: none で止まっている",
        Who.DIRECT,
        "終わったスレッドなら STOP: done、待ちなら BLOCKED-ON: + NEXT: で投稿し直す",
    ),
    "head_operator_retired": Play(
        "廃止された operator を指名している (誰も起こせない)",
        Who.DIRECT,
        "Fermi か担当の role を NEXT: に書いて投稿し直す",
    ),
    "head_missing": Play(
        "head のメッセージが読めない",
        Who.DIRECT,
        "magickit でスレッドを開き、最後の msg が読めるか確かめる。読めなければ制御行を投稿し直す",
    ),
    "head_malformed": Play(
        "head のメッセージが壊れている",
        Who.DIRECT,
        "magickit でスレッドを開き、制御行を正しい形で投稿し直す",
    ),
    "head_none_without_stop": Play(
        "NEXT: none だけで、上に STOP: 行が無い (決着か待ちかが書かれていない)",
        Who.DIRECT,
        "終わったスレッドなら STOP: done、待ちなら BLOCKED-ON: <arm> <ref> + NEXT: <wake> で"
        "投稿し直す",
    ),
    "head_none_stop_unreadable": Play(
        "NEXT: none の上の STOP: 行が読めない: {detail}",
        Who.DIRECT,
        "終わったスレッドなら STOP: done、待ちなら BLOCKED-ON: <arm> <ref> + NEXT: <wake> で"
        "投稿し直す",
    ),
    "head_blocked_on_malformed": Play(
        "BLOCKED-ON: 行が読めない: {detail}",
        Who.DIRECT,
        "BLOCKED-ON: <arm> <ref> の次の行に NEXT: <起こす role> を置いた形で投稿し直す",
    ),
    "head_unreadable": Play(
        "head の制御行が読めない: {detail}",
        Who.DIRECT,
        "スレッドの最後の msg の制御行を直して投稿し直す",
    ),
    # ── thread: the conductor's state files ───────────────────────────────────────────
    "quarantined": Play(
        "隔離 (quarantine) 中: {words}",
        Who.TAKAHITO,
        # The key is the row's own project/thread; leaving it out keeps one notice per reason.
        '続けるなら `pwsh deploy/Clear-Quarantine.ps1 -Thread <project/thread> -Reason "<理由>"`。'
        "やめるならスレッドを close する",
    ),
    "retry_pending": Play(
        "異常終了して再試行待ち: {error}",
        Who.LOOP,
        "次の tick で自動で再試行される。1h を過ぎても再試行されなければ、"
        "tomtebo の直接セッションが state/retry-pending.json と " + _LOG + " を確かめる",
    ),
    "clone_dirty_for_thread": Play(
        "共有 clone が汚れていて起動できない ({why}、{since} から)",
        Who.DIRECT,
        "clone の WIP を退避して、デフォルトブランチの clean な状態に戻す (clone の行を参照)。"
        "戻れば次の tick から自動で再開する",
    ),
    "park_no_progress": Play(
        "起動した role が何も投稿せずに終わり、conductor が駐機した",
        Who.DIRECT,
        _LOG + " でその run の終わり方 (timeout・例外・予算切れ) を確かめ、" + _RELAUNCH,
    ),
    # T-stall-ledger-shows-symptoms-not-roots (Bohr msg-12955 item 3, msg-12957 Obj-2-5): the last
    # launch on this head spawned nothing because the session board claim did not clear. The
    # holders are listed sorted by uuid; one step for the whole stop, the safe side first: any
    # live holder → do not close; any unknown or no holder → check liveness; all dead → the
    # recovery steps, row by row, with Takahito's ruling. The ledger never decides a row is an
    # orphan (ADR-2026-12-08-27 keeps liveness and recovery out of it).
    "park_claim_dup_alive": Play(
        "前の起動の session board 行が残っていて、起動が duplicate で止められた"
        " (起動を拒否された時点で holder は動いていた: {holders})",
        Who.DIRECT,
        "行を閉じない。今も動いているかを含め、state/conductor-inflight.json と"
        "その holder のプロセスが固まっていないかを確かめる。"
        "終われば次の backoff で自動的に再開する",
    ),
    "park_claim_dup_unknown": Play(
        "前の起動の session board 行が残っていて、起動が duplicate で止められた"
        " (起動を拒否された時点で holder の生死が分からなかった: {holders})",
        Who.DIRECT,
        "holder の生存を確かめる (T-close-orphan-board-rows-2026-12-20b msg-12948 の"
        "条件 2・3: プロセスが無いこと、1800s を過ぎたこと。mindwire session-board-audit で"
        "行の一覧と分類を見る)。そのうえで msg-12948 の 3 条件をすべて 1 行ずつ確かめ、"
        "満たした行だけ、Takahito の裁定を得て (msg-12108) その手順で閉じる",
    ),
    "park_claim_dup_dead": Play(
        "前の起動の session board 行が残っていて、起動が duplicate で止められた"
        " (起動を拒否された時点で holder のプロセスは無かった: {holders})",
        Who.TAKAHITO,
        "表示した各行について T-close-orphan-board-rows-2026-12-20b msg-12948 の 3 条件を"
        "1 行ずつ確かめる。満たした行だけ、Takahito の裁定を得て (msg-12108) その手順で閉じる。"
        "閉じれば次の backoff で自動的に再開する",
    ),
    "park_claim_other": Play(
        "session board の claim が通らず、起動できなかった (verdict: {verdict})",
        Who.DIRECT,
        _LOG + " の session_board.claim の行を確かめる。原因が解ければ次の backoff で"
        "自動的に再開する",
    ),
    "park_stalled": Play(
        "同じ head で起動を繰り返したため conductor が駐機した",
        Who.DIRECT,
        _LOG + " で role が投稿できない理由を確かめ、" + _RELAUNCH,
    ),
    "park_no_handoff": Play(
        "head の指名を conductor が読めず駐機した",
        Who.DIRECT,
        "head の NEXT: 行を読める形 (太字・字下げなし) で投稿し直す",
    ),
    "park_self_handoff": Play(
        "自分自身への指名で conductor が駐機した",
        Who.DIRECT,
        "次の担当を別の role にして投稿し直す",
    ),
    "park_malformed": Play(
        "制御行の書き方が誤っていて conductor が駐機した",
        Who.DIRECT,
        "制御行を正しい形で投稿し直す",
    ),
    "park_other": Play(
        "conductor が駐機した: {terminal}",
        Who.DIRECT,
        "state/head_skip.json の {terminal} と " + _LOG + " で駐機の理由を確かめる",
    ),
    "spawn_refused_thread": Play(
        "起動前チェックの拒否で起動を見送っている ({role}、{since} から。次の試行 {next_at})",
        Who.LOOP,
        "原因が直れば自動で起動する (5〜15 分おきに再試行)。原因は spawn-refused の行を見る",
    ),
    # The sweep holds the launch back (state/launch-deferred.json, T-unified-stop-watchdog PR-2b).
    "deferred_git_sync": Play(
        "GitHub との同期 (git-sync) が一時的に失敗し、起動を見送っている ({detail}、{since} から)",
        Who.LOOP,
        "次の tick で自動で再試行される。続くなら GitHub の応答と " + _LOG + " を確かめる",
    ),
    "deferred_ref_snapshot": Play(
        "implementer の ref snapshot を記録できず、起動を見送っている ({detail}、{since} から)",
        Who.DIRECT,
        _LOG + " の ref-snapshot-unrecorded の行で、読めない・書けないファイルを確かめて直す",
    ),
    "deferred_preflight_deferred": Play(
        "起動前の GitHub 確認 (preflight) が一時的に失敗し、起動を見送っている "
        "(repo {detail}、{since} から)",
        Who.LOOP,
        "次の tick で自動で再試行される。続くなら state/preflight-deferred.json と "
        "GitHub の応答を確かめる",
    ),
    "deferred_preflight_refused": Play(
        "起動前チェック (preflight) が起動を拒否している ({detail}、{since} から)",
        Who.DIRECT,
        _LOG + " の preflight-refused の行で拒否の理由を確かめて直す",
    ),
    "deferred_credential": Play(
        "GitHub の認証または権限の失敗で起動できない ({detail}、{since} から)",
        Who.TAKAHITO,
        "PAT の期限と、その repo への権限を確かめる",
    ),
    "deferred_slot_wait": Play(
        "空いた clone slot を待っていて起動できない ({detail}、{since} から)",
        Who.DIRECT,
        "slot-leases.json で slot が返却されない理由を確かめる",
    ),
    "deferred_other": Play(
        "起動を見送っている: {cause} ({detail}、{since} から)",
        Who.DIRECT,
        "state/launch-deferred.json と " + _LOG + " で見送りの理由を確かめる",
    ),
    "run_unfinished": Play(
        "role の実行が終わっていない ({started} 開始)",
        Who.DIRECT,
        "state/conductor-inflight.json の run のプロセスが生きているか確かめ、固まっていれば止める",
    ),
    "not_in_sweep": Play(
        "sweep.json に登録されておらず、ループが起動しない (intake の対象外の可能性)",
        Who.DIRECT,
        "続けるなら <data_dir>/config/sweep.json に登録する (CRLF を保つ)。"
        "終わったスレッドなら close する",
    ),
    # ── pr ────────────────────────────────────────────────────────────────────────────
    "pr_draft": Play(
        "draft のまま",
        Who.LOOP,
        "スレッドの implementer が draft を外す。要らない PR なら close する",
    ),
    "pr_no_verdict": Play(
        "今の head に gate の verdict が無い (撃ち直し待ちのまま)",
        Who.DIRECT,
        "gate を撃つ: `/naysayer-review {ref} <設計スレッド>`",
    ),
    PR_HELD: Play(
        "設計で決めた hold (`Gate: hold`) により gate を撃たずに止めている",
        Who.DIRECT,
        "hold を決めた設計スレッドで解除を決め、本文の `Gate: hold` 行を消す。"
        "消した後、auto gate の再評価の結果を確かめる",
    ),
    "pr_request_changes": Play(
        "REQUEST_CHANGES の後に修正が push されていない",
        Who.LOOP,
        "スレッドの implementer が指摘を直して push し、gate を撃ち直す。"
        "スレッドの NEXT が implementer でなければ、tomtebo の直接セッションが指名し直す",
    ),
    "pr_comment_verdict": Play(
        "gate の verdict が COMMENT (ci 不定) のまま",
        Who.LOOP,
        "CI が終わると pr-event-advance が NEXT: pr-review を投稿して gate が撃たれる。"
        "来なければ tomtebo の直接セッションが `/naysayer-review {ref} <設計スレッド>` を撃つ",
    ),
    "pr_unmergeable": Play(
        "APPROVE 済みだが merge できない状態 (mergeable_state={state})",
        Who.LOOP,
        "スレッドの implementer が conflict または落ちた CI を直して push し、gate を撃ち直す",
    ),
    # ── the other units ───────────────────────────────────────────────────────────────
    "deferred_launch_wait_starved": Play(
        "LAUNCH と判定されたのに起動されていないスレッドがある ({since} から): {detail}",
        Who.DIRECT,
        _LOG + " の candidate の行で、起動されない理由 (予算・slot・lane) を確かめる",
    ),
    "deferred_pre_loop_budget": Play(
        "起動前の処理の時間が launch 予算に近づいている (near) か超えている (over): "
        "{detail}、{since} から。超えた tick は何も起動できない",
        Who.DIRECT,
        _LOG + " の pre-loop の行で遅い段を確かめて直す。"
        "予算の見直しなら MINDWIRE_SWEEP_LAUNCH_BUDGET_SEC",
    ),
    "deferred_systemic": Play(
        "同じ sweep で失敗が K 件に達し、tick を打ち切っている ({detail}、{since} から)",
        Who.DIRECT,
        "state/retry-pending.json と state/quarantine.json の失敗に共通する原因を "
        + _LOG
        + " で確かめる",
    ),
    "conductor_silent": Play(
        "conductor の tick が完了していない (タスクの停止・tick 中の例外・ホストの停止など)"
        "{running}",
        Who.DIRECT,
        "タスク スケジューラで mindwire-conductor の状態と最終結果を見て、"
        + _LOG
        + " の最後の行を確かめる。"
        "再起動が要るなら手順を Takahito に示してから行う",
    ),
    "clone_dirty": Play(
        "共有 clone が汚れていて、この repo の role を起動できない ({why}{detail})。clone: {where}",
        Who.DIRECT,
        "`git -C {where} status` で中身を見て、要る WIP は退避してから、"
        "デフォルトブランチの clean な状態に戻す。"
        "tree が clean な wrong_head なら次の tick に自動で戻る",
    ),
    "spawn_refused": Play(
        "{role} の起動前チェックが拒否を続けている ({exc_type})。起動を見送っているスレッド "
        "{count} 本: {threads}",
        Who.DIRECT,
        "state/spawn-refused.json の detail で拒否の理由を確かめる。naysayer なら Lexora の "
        "naysayer 窓口 (codex) と sg-ai-server-01 の Lexora ログを確かめる。窓口が戻れば、"
        "見送り中のスレッドは 15 分以内に自動で起動する (隔離はしていない)",
    ),
    "hold": Play(
        "loop_control が hold のまま (このプロジェクトのスレッドは監視の対象外。"
        "{notify_after} 日を超えると通知)",
        Who.TAKAHITO,
        "手動 lane で回しているなら、そのままでよい。"
        "解除し忘れなら loop_control_set で {project} を run に戻す",
    ),
    # ── the watchdog's own inputs (blind sources) ─────────────────────────────────────
    "blind_github": Play(
        "GitHub の PR 一覧を読めていない",
        Who.DIRECT,
        "stall-ledger の token (MINDWIRE_STALL_LEDGER_GITHUB_TOKEN) と GitHub の応答を確かめる",
    ),
    "blind_chatroom": Play(
        "chatroom を読めていない",
        Who.DIRECT,
        "magickit (MCP) が応答しているか確かめる",
    ),
    "blind_conductor": Play(
        "conductor のログを読めていない",
        Who.DIRECT,
        "conductor ログのディレクトリに今日の " + _LOG + " があるか確かめる",
    ),
    "blind_scope": Play(
        "sweep.json を読めていない",
        Who.DIRECT,
        "<data_dir>/config/sweep.json の書式を直す",
    ),
    "blind_ledger": Play(
        "stall-ledger の tick が評価まで進んでいない",
        Who.DIRECT,
        "logs/stall-ledger-<日付>.jsonl の heartbeat 行で中断の理由を確かめる",
    ),
    "blind_board": Play(
        "Operator ボードに停止の一覧を送れていない",
        Who.DIRECT,
        "MINDWIRE_DECISION_DASHBOARD_URL の設定と magickit の稼働を確かめる",
    ),
    "blind_parked": Play(
        "人待ちの一覧をボードへ送れていない",
        Who.DIRECT,
        "state/board-parked-sync.json の reason を見て、"
        "magickit が人待ちの一覧を受け付けているか確かめる",
    ),
}


#: Raw machine values that reach a reason's fields (``{detail}`` / ``{error}`` / ``{words}`` /
#: ``{terminal}`` / ``{why}``) -> the same thing in words. The value stays after the words (in
#: backticks) so the reader can still search the logs for it. A value missing here is shown as it
#: is.
DETAIL_WORDS: dict[str, str] = {
    # The line above a legacy ``NEXT: none`` (heads: ``none_stop_<status>``).
    "none_stop_malformed": "NEXT: none の上の STOP: 行の書式が誤っている",
    # No longer produced: the legacy ``STOP: blocked-on`` line reads MALFORMED. Kept because
    # tests/test_unified_stop_watchdog_next_step.py requires a word for every StopStatus.
    "none_stop_blocked_on": "NEXT: none の上に旧形式の STOP: blocked-on がある",
    # The conductor's refusals of a terminal form (``conductor.handoff.MalformedHandoff``).
    "new_form_not_accepted": "新しい制御行の形がまだ受け付けられていない",
    "stop_not_done": "最後の制御行が STOP: done 以外の STOP: 行",
    "stop_above_next": "STOP: 行の直下に人を指名する NEXT: がある (決着と指名が矛盾)",
    "blocked_on_malformed": "BLOCKED-ON: 行が BLOCKED-ON: <arm> <ref> の形になっていない",
    "blocked_on_self_unsupported": "BLOCKED-ON: self は監視する仕組みが無い",
    "blocked_on_bad_wake": "BLOCKED-ON: の下の NEXT: が起こせる role ではない",
    "blocked_on_pr_review_wake": (
        "BLOCKED-ON: の下に NEXT: pr-review (gate は単独の NEXT: pr-review で起動する)"
    ),
    "field_conflict": "next_participant 欄が制御行と食い違う",
    "indented_terminal_form": "制御行が字下げされている",
    "legacy_none_after_cutoff": "受け付け終了後に書かれた旧形式の NEXT: none",
    "operator_retired": "廃止された operator を指名している",
    "fermi_outside_own_thread": "Fermi が起票したのではないスレッドで NEXT: Fermi",
    "unexpected_terminal_form": "想定外の終端の形",
    # The error of a failed run (``retry-pending.json`` ``error_code``).
    "adapter.turn_timeout": "1 ターンの時間切れ",
    "adapter.timeout": "時間切れ",
    "adapter.delivery_failed": "role への送信に失敗",
    "adapter.auth_failed": "認証に失敗",
    "adapter.bg_session_lost": "バックグラウンドのセッションが失われた",
    "adapter.halt_failed": "role の停止に失敗",
    "adapter.on_reply_failed": "返信の処理に失敗",
    "adapter.sdk_is_error": "SDK がエラーを返した",
    "adapter.shutdown_failed": "終了処理に失敗",
    # A quarantine's ``failure_class`` (``stall_ledger.failure_class``).
    "thread-resolved-on-post": "投稿時にスレッドが close 済みだった",
    "sdk-error-during-execution": "実行中に SDK のエラー",
    "sdk-is-error-generic": "SDK がエラーを返した",
    "conductor-timeout": "conductor の時間切れ",
    "preflight-attestation-failed": "起動前の証明 (attestation) の確認に失敗",
    "lease-conflict": "lease の競合",
    # The conductor's stop reasons (``conductor.core.StopReason``).
    "no_handoff_to_human": "指名が読めず人に渡した",
    "no_progress_to_human": "role が何も投稿せず人に渡した",
    "self_handoff_to_human": "自分自身を指名したため人に渡した",
    "stalled_to_human": "同じ head で起動を繰り返したため人に渡した",
    "preflight_refused": "起動前チェックで拒否",
    "round_cap": "1 回の実行のラウンド上限に達した",
    "empty_thread": "スレッドに msg が無い",
    "ci_wait": "CI 待ち",
    # A session board claim verdict other than ``duplicate`` (``session_board.ClaimVerdict``).
    "stale_read": "board の一覧が書き込みに追いついていない",
    "undeclared": "開始の行が board に入ったか確かめられない",
    "unreadable": "board の一覧を読めなかった",
    # Why a shared clone is parked (``clone_guard.DirtyCloneReason``).
    "dirty_tree": "未 commit の変更がある",
    "op_in_progress": "merge / rebase などの途中",
    "clone_busy": "別のプロセスが使用中",
    "wrong_head": "デフォルトブランチ以外を checkout している",
    "git_unavailable": "git を実行できない",
    "pin_not_ignored": ".mindwire/pin が ignore されていない",
    "unpushed": "push されていない commit がある",
    "parse-failed": "clone-check の結果を読めなかった",
}


def detail_words(raw: object) -> str:
    """``raw`` in words, keeping the value itself in backticks; unknown values as they are."""
    text = "" if raw is None else str(raw)
    words = DETAIL_WORDS.get(text)
    return f"{words} (`{text}`)" if words else (text or "?")


@dataclass(frozen=True)
class Finding:
    """One cause that holds for a stop: a :data:`PLAYBOOK` code and its template fields."""

    code: str
    params: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class Diagnosis:
    """A stop's reason and next step, and the codes behind them (kept for the resolution log)."""

    reason: str
    next_action: str
    causes: tuple[str, ...]
    #: Who moves next, when every cause names the same one; ``None`` = unknown or mixed.
    next_who: Who | None = None


class _Fields(dict[str, object]):
    def __missing__(self, key: str) -> object:
        return "?"


def _fill(template: str, params: Mapping[str, object]) -> str:
    return template.format_map(_Fields(params))


def step_line(play: Play, params: Mapping[str, object]) -> str:
    if play.who is None:
        return UNKNOWN_STEP
    return f"{play.who.value}: {_fill(play.action, params)}"


def unknown_step(facts: Iterable[str]) -> str:
    """``不明`` and what is known, so the reader still has somewhere to start."""
    known = [f for f in facts if f]
    return UNKNOWN_STEP + (" (分かっていること: " + " / ".join(known) + ")" if known else "")


def diagnose(findings: Sequence[Finding], *, unknown_facts: Iterable[str] = ()) -> Diagnosis:
    """Join every cause that holds. No cause -> 理由不明 and 次の一手: 不明 with the facts."""
    if not findings:
        return Diagnosis(UNKNOWN_REASON, unknown_step(unknown_facts), ())
    reasons: list[str] = []
    steps: list[str] = []
    whos: set[Who | None] = set()
    for finding in findings:
        play = PLAYBOOK[finding.code]
        reasons.append(_fill(play.reason, finding.params))
        steps.append(step_line(play, finding.params))
        whos.add(play.who)
    # Mixed or unknown -> None: the receiver counts such a row as undecidable (msg-3854); the
    # sender does not invent a precedence between who's.
    sole = next(iter(whos)) if len(whos) == 1 else None
    return Diagnosis(
        " / ".join(dict.fromkeys(reasons)),
        " / ".join(dict.fromkeys(steps)),
        tuple(dict.fromkeys(f.code for f in findings)),
        next_who=sole,
    )


def one(code: str, **params: object) -> Diagnosis:
    return diagnose([Finding(code, params)])


def blind_code(source: str) -> str | None:
    """The playbook code of a blind source name, ``None`` when the source is not one we know."""
    if source.startswith("github:"):
        return "blind_github"
    if source.startswith("chatroom:"):
        return "blind_chatroom"
    if source.startswith("conductor"):
        return "blind_conductor"
    if source.startswith("scope#"):
        return "blind_scope"
    if source == "stall-ledger":
        return "blind_ledger"
    if source == "board":
        return "blind_board"
    if source.startswith("board-parked:"):
        return "blind_parked"
    return None


def blind_step(source: str) -> str:
    code = blind_code(source)
    if code is None:
        return unknown_step(
            [f"入力 {source} が読めない", "logs/stall-ledger-<日付>.jsonl の heartbeat 行"]
        )
    return step_line(PLAYBOOK[code], {})


def markdown_table() -> str:
    """The whole table, for docs and reports."""
    rows = ["| code | 理由 | 誰が | 次の一手 |", "|---|---|---|---|"]
    for code, play in PLAYBOOK.items():
        who = play.who.value if play.who else UNKNOWN_STEP
        cells = [code, play.reason, who, play.action]
        rows.append("| " + " | ".join(c.replace("|", "\\|") for c in cells) + " |")
    return "\n".join(rows)


__all__ = [
    "DETAIL_WORDS",
    "PLAYBOOK",
    "PR_HELD",
    "UNKNOWN_REASON",
    "UNKNOWN_STEP",
    "Diagnosis",
    "Finding",
    "Play",
    "Who",
    "blind_code",
    "blind_step",
    "detail_words",
    "diagnose",
    "markdown_table",
    "one",
    "step_line",
    "unknown_step",
]
