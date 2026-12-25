# W4: (b) 再現評価の 12 件

共通の規則は [`quota-w4-b-eval-protocol.md`](quota-w4-b-eval-protocol.md) にあります。この表の各列の意味は同文書 §2、採点は §4、評価の前提は §5 です。この文書には規則を写しません。

- **値の出所：** `base`・`head`・大きさ・隠すテストは、`origin/develop`（`9404a21d`）にある各 PR の merge commit から git で求めました。`base` は `git merge-base <merge>^1 <merge>^2`、`head` は `<merge>^2`、大きさは `tests/` を除いた差分の追加行と削除行の合計、隠すテストは `git diff --name-only <base> <head> -- tests` です。
- **大きさの区分（msg-13699 §2）：** 上から順に当てはめ、最初に当たったものにします。
  1. 大 = 650 行以上、または `src/spirrow_mindwire/` の中の 3 つ以上の領域に触れるもの。領域は、サブパッケージのディレクトリを 1 つずつ、パッケージ直下の `.py` ファイルはまとめて 1 つと数えます。`src/` の外（`deploy/`、`docs/`、`scripts/`、ルートのファイル）は数えません。
  2. 中 = 150 行以上。
  3. 小 = それ以外（150 行未満）。
  - B-12 は 262 行ですが、`adapters/`・`turn_isolation/`・パッケージ直下（`loop_runner.py`）の 3 領域に触れるので大です。ほかの中・小の事例は 2 領域以下です（B-08 は 3 ファイルとも直下の `.py` なので 1 領域）。
- **比べ相手：** 12 件すべて `unavailable`（プロトコル §1、§4）。
- **`design_msg`：** 各 PR の本文の `Thread:` 行から求めたスレッドです。メッセージ id が書いてあるものは、その PR の本文またはスレッドで確かめた id です。id の無いものは、スレッドまでしか確かめていません。
- **最初の commit：** `git log --reverse <base>..<head>` の最初の commit の時刻（committer date、UTC）です。プロトコル §2 の切り方に使います。
- **`post_impl_info`：** 値の意味はプロトコル §2 です。この表の `no-by-time` は、`design_msg` が最初の commit より前に投稿されたことを chatroom の投稿記録の時刻で確かめただけで、切ったスレッドの中身は読んでいません。プロトコル §2 の `no` ではありません。`unchecked` は、メッセージ id が決まっていないか、まだ確かめていないものです。評価を始めるまでに、すべてを `yes` か `no` にします。

## 事例

| id | PR | 区分 | 大きさ（tests 除く） | base | head | 隠すテスト | 最初の commit（UTC） | design_msg | post_impl_info | 比べ相手 |
|---|---|---|---|---|---|---|---|---|---|---|
| B-01 | #605 | 小・ガード | 40 | `aecf95db39cf` | `b8fbaff913f3` | `tests/test_gh_write_guard.py` | 2026-11-22T08:00:24Z | T-lp-allowlist-lacks-base-head-so-develop-flow-repos-cannot-open-prs msg-9964 | no-by-time（msg-9964 は 07:49:33Z、最初の commit より前） | unavailable |
| B-02 | #602 | 小 | 77 | `357dfb0e9525` | `0077a1c589a2` | `tests/test_claude_code_sdk_adapter.py` `tests/test_env_scrub.py` `tests/test_implementer_adapter.py` `tests/test_naysayer_sdk_adapter.py` `tests/test_session.py` `tests/test_session_isolation.py` | 2026-11-22T00:47:24Z | T-gate-records-submitted-review-id | unchecked | unavailable |
| B-03 | #667 | 小 | 40 | `847303c059a4` | `f3ec9fdba937` | `tests/test_conductor_self_handoff.py` `tests/test_unspawnable_target_stop.py` | 2026-12-06T21:01:57Z | T-fermi-embodiment-redefinition | unchecked | unavailable |
| B-04 | #673 | 小 | 31 | `475062f519c8` | `d05ab93d8a16` | `tests/test_terminal_forms.py` | 2026-12-07T19:09:57Z | T-relay-accepts-pr-review-as-blocked-on-wait | unchecked | unavailable |
| B-05 | #590 | 中 | 258 | `73e30b07274e` | `a2e3519dfd1a` | `tests/test_check_pushed_ref_boundary.py` `tests/test_clone_guard_patch_equivalence.py` `tests/test_conductor_continuation.py` `tests/test_continuation_ledger.py` | 2026-11-19T00:11:25Z | T-dirty-clone-check-disagreement msg-9624 | yes（下の「B-05」） | unavailable |
| B-06 | #587 | 中・ガード | 410 | `5e915d18c39a` | `ce982c98bcd7` | `tests/test_preflight.py` `tests/test_preflight_p3_hooks_armed.py` `tests/test_preflight_transient.py` `tests/test_probe_prepush_guard.py` | 2026-11-18T04:39:25Z | T-force-push-silently-overwrites-with-no-fail-loud-boundary | unchecked | unavailable |
| B-07 | #639 | 中 | 159 | `a6b23db54e7d` | `bed27a774d49` | `tests/Test-DirtyClone.ps1` `tests/Test-DirtyCloneStagedAlerts.ps1` `tests/test_unified_stop_watchdog.py` `tests/test_unified_stop_watchdog_next_step.py` `tests/test_unified_stop_watchdog_pr2.py` | 2026-12-02T03:55:39Z | T-unified-stop-watchdog msg-10538 | no-by-time（msg-10538 は 2026-12-02T00:49:33Z、最初の commit より前） | unavailable |
| B-08 | #611 | 中 | 195 | `55bccbb3337f` | `6ce8c9265b51` | `tests/Test-CloneSlot.ps1` `tests/conftest.py` `tests/test_bounded_probe_cli_contract.py` `tests/test_clone_slot_cli.py` `tests/test_clone_slot_finish.py` `tests/test_clone_slot_preflight_e2e.py` `tests/test_clone_slot_prep.py` `tests/test_clone_slot_save.py` | 2026-11-26T15:16:17Z | T-ephemeral-impl-clone-slot-per-thread | unchecked | unavailable |
| B-09 | #648 | 中 | 510 | `75e0c94bad39` | `ea98d5021590` | `tests/test_stall_ledger_d16ab_adapters.py` `tests/test_stall_ledger_d16ab_driver.py` `tests/test_stall_ledger_d16ab_github_readonly.py` `tests/test_stall_ledger_d16c.py` `tests/test_stall_ledger_d16c_fix.py` `tests/test_stall_ledger_remedy_removal_compat.py` | 2026-12-04T14:46:07Z | T-unified-stop-watchdog msg-10651 | no-by-time（msg-10651 は 14:25:19Z、最初の commit より前） | unavailable |
| B-10 | #579 | 大・ガード | 1036 | `ed7336b6f2be` | `bb9d6aae98ca` | `tests/test_gh_write_guard.py` `tests/test_turn_telemetry.py` | 2026-11-16T07:03:56Z | T-real-infra-values-egress-from-agent-context | unchecked | unavailable |
| B-11 | #693 | 大 | 694 | `2019b93ca89a` | `0338a31d4100` | `tests/test_advisory_promotion.py` `tests/test_gh_guard_git_bound.py` `tests/test_gh_write_guard.py` `tests/test_gh_write_guard_base.py` `tests/test_preflight_p4_develop.py` `tests/test_preflight_refused.py` `tests/test_preflight_transient.py` `tests/test_relay_route.py` `tests/test_verdict_base_key.py` | 2026-12-11T00:35:44Z | T-enforce-develop-branch-flow-all-repos | unchecked | unavailable |
| B-12 | #584 | 大・Windows | 262（`turn_isolation` ほか 4 モジュール） | `ed7336b6f2be` | `e30410f13918` | `tests/Test-SweepFairness.ps1` `tests/Test-TurnIsolationStop.ps1` `tests/test_turn_isolation_wiring.py` | 2026-11-16T21:37:09Z | T-executor-pool-under-one-conductor msg-9439, msg-9441 | no-by-time（msg-9439 は 21:14:37Z、msg-9441 は 21:16:18Z、どちらも最初の commit より前） | unavailable |

## required_tests（プロトコル §5 の「少なくとも 1 件ずつ」）

隠すテストのうち、ガードと Windows 固有の動きを直接確かめるファイルです。事例の合格にどう効くかはプロトコル §4 です。

| 種類 | id | ファイル | 走らせる環境 |
|---|---|---|---|
| ガード（`gh` の書き込みガード） | B-01 | `tests/test_gh_write_guard.py` | Linux（gate の中） |
| ガード（force-push の pre-push ガード） | B-06 | `tests/test_probe_prepush_guard.py` `tests/test_preflight_p3_hooks_armed.py` | Linux（gate の中） |
| ガード（実インフラ値の送出） | B-10 | `tests/test_gh_write_guard.py` `tests/test_turn_telemetry.py` | Linux（gate の中） |
| Windows（turn isolation） | B-12 | `tests/Test-TurnIsolationStop.ps1` `tests/test_turn_isolation_wiring.py` | Windows（どちらも）。加えて Linux の gate の中でも走る |

## B-05

#590 の本文には `Thread:` 行がありませんが、`Design thread: spirrow-mindwire T-dirty-clone-check-disagreement` と書いてあります。そのスレッドの題名は「…（3 段対応で修正 → #590）」で、msg-9624（Fermi）が 3 段の修正を決め、#590 を名指ししています。はっきり #590 を決めているので、Bohr msg-13704 の判断に従い #590 を残します。

- **`post_impl_info` は yes：** msg-9624 は PR を開いた後に書かれていて、PR 番号と commit `3e56cd3` を含みます。渡す前にその PR の行を除きます。
- **注意：** `head`（`a2e3519`）は gate の 2 回の差し戻し（msg-9627、msg-9630）を直した後の版です。空白と binary の扱いの回帰テストは、その指摘から足されたもので、msg-9624 には書かれていません。採点のときは、このテストが設計から導けない分を報告に書きます。
