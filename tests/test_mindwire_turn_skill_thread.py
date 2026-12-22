"""The repo copy of the manual-lane ``mindwire-turn`` skill passes the thread on every call.

T-conductor-passes-thread-to-session-tools: Bohr msg-12044 D1-D5, msg-12046 Obj-1-1/1-2/1-5/1-7,
msg-12050 Obj-2-1/2-2/2-5, msg-12053 Obj-3-1/3-2. A textual check of the instructions a model
follows: the order of steps, the call sites and their common thread binding, the exits, the
identity and echo rules, and the eligibility contract with ``mindwire turn-eligible``. The live
save/resume round trip is separate behavioural evidence and is not claimed here.
"""

# ruff: noqa: RUF001 -- the skill is Japanese; its fullwidth parentheses are matched verbatim.
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
TURN = (ROOT / "skills" / "mindwire-turn" / "SKILL.md").read_text(encoding="utf-8")
OPERATOR = (ROOT / "skills" / "mindwire-operator" / "SKILL.md").read_text(encoding="utf-8")


def _step_parts() -> list[tuple[int, str]]:
    """The numbered steps of the ``## 手順`` section, in document order, duplicates kept."""
    section = TURN.split("## 手順", 1)[1].split("\n## ", 1)[0]
    parts = re.split(r"(?m)^(\d+)\. ", section)
    return [(int(n), text) for n, text in zip(parts[1::2], parts[2::2], strict=True)]


STEP_PARTS = _step_parts()
STEPS = dict(STEP_PARTS)


def test_steps_are_one_sequence_one_to_seven() -> None:
    """The raw sequence, before any dict: a duplicate or a reordered step fails here."""
    assert [n for n, _ in STEP_PARTS] == [1, 2, 3, 4, 5, 6, 7]


def test_completion_checkpoint_follows_the_work_and_the_handoff() -> None:
    work = TURN.index("5. **role の仕事をする。**")
    handoff = TURN.index("6. **次の対応者を指名する。**")
    done = TURN.index("7. **完了 checkpoint を打つ。**")
    assert work < handoff < done


@pytest.mark.parametrize("text", [TURN, OPERATOR], ids=["turn", "operator"])
def test_frontmatter_parses_as_yaml(text: str) -> None:
    """A YAML-based skill loader must be able to register both skills (PR #728 gate obj 1)."""
    assert text.startswith("---\n")
    front = text.split("---\n", 2)[1]
    meta = yaml.safe_load(front)
    assert isinstance(meta, dict)
    assert isinstance(meta["name"], str) and isinstance(meta["description"], str)
    assert meta["description"].strip()


def test_operator_establishes_a_handoff_before_launching() -> None:
    """Every recovery launch goes through a posted handoff and ``eligible == true``."""
    section = OPERATOR.split("## 起こす前に handoff を立てる", 1)[1].split("\n## ", 1)[0]
    assert "最終行に `NEXT: <persona>`" in section
    assert "mindwire turn-eligible" in section and "`eligible == true`" in section
    assert "`last_msg_id` が 1. の post" in section
    assert "eligibility の判定を飛ばして起こす経路は無い" in section
    # gate round 2 #1: the recovery post is bound to the head it was decided on
    steps = re.findall(r"(?m)^(\d+)\. ", section)
    assert steps == ["0", "1", "2", "3", "4"]
    order = [
        section.index("を `P` として控える"),
        section.index("1. **handoff を post する。**"),
        section.index("2. **直前の msg が `P`"),
        section.index("4. 確かめてから subagent を起こす"),
    ]
    assert order == sorted(order)
    assert "最後の msg が `P` のままであることを確かめる。違っていたら post しない" in section
    assert "**すぐ前**の msg の `msg_id` が `P`" in section
    assert "起こさずに止まり" in section
    stops = OPERATOR.split("## 停止条件", 1)[1].split("\n## ", 1)[0]
    assert "中継 post が誰かの msg を上書きした" in stops
    for anchor in ("駐機の再起動", "着手条件が満たされたなら", "merge 後は proposer のターン"):
        line = next(ln for ln in OPERATOR.splitlines() if anchor in ln)
        assert "起こす前に handoff を立てる" in line, anchor
    assert "operator が `<wake>` を起こしてよい" not in OPERATOR


def test_operator_merge_checks_gate_approval_base_and_ancestry() -> None:
    merge = OPERATOR.split("## merge の仕方", 1)[1].split("\n## ", 1)[0]
    steps = re.findall(r"(?m)^(\d+)\. ", merge)
    assert steps == ["0", "1", "2", "3", "4", "5"]
    guard, gate, ancestry, base, command = (
        merge.index("0. **前提: operator の credential が `main` に merge できない"),
        merge.index("1. **gate 承認の検証**"),
        merge.index("2. **merge の前に"),
        merge.index("3. **merge 直前に base を読み直す**"),
        merge.index("4. `gh pr merge"),
    )
    assert guard < gate < ancestry < base < command
    for needle in (
        "`user.login` が naysayer gate の review identity",
        "`commit_id` が現 head と一致",
        "`CHANGES_REQUESTED`",
        "`VERDICT: APPROVE`",
        "mindwire:verdict head_sha=<現 head> event=APPROVE",
        '`baseRefName == "develop"`',
        # gate round 2 #2: ancestry is checked against the live base sha, not a stale ref
        "`git fetch origin develop`",
        "`baseRefOid == B`",
        "`git merge-base --is-ancestor <B> <承認head>`",
        "`baseRefOid` が動いていたら 2. からやり直す",
        "照合の前に `git fetch origin --prune`",
        # gate round 2 #3: every review page is read; an incomplete read is no approval
        "`gh api --paginate --slurp repos/<owner>/<repo>/pulls/<n>/reviews`",
        "承認は**無い**ものとして扱う",
        "取れなければ台帳も閉じない",
        # gate round 2 #4: verified repository-side denial is a prerequisite, fail-closed
        "**自動 merge をしない**",
        "0. が確かめられていないときは実行しない",
    ):
        assert needle in merge, needle
    assert "git merge-base --is-ancestor origin/develop" not in OPERATOR
    assert re.search(r"(?m)^`?gh api repos/<owner>/<repo>/pulls/<n>/reviews", merge) is None
    assert "`gh api repos/<owner>/<repo>/pulls/<n>/reviews`" not in OPERATOR
    # the ledger check reuses the same definition
    assert "merge の手順 1 の「gate 承認」" in OPERATOR


def test_operator_checks_base_name_before_sha_retry() -> None:
    """Gate round 3 #1: a PR retargeted to main must stop, not loop on SHA retry."""
    merge = OPERATOR.split("## merge の仕方", 1)[1].split("\n## ", 1)[0]
    step2 = merge.split("2. **merge の前に", 1)[1].split("\n3. ", 1)[0]
    step3 = merge.split("3. **merge 直前に base を読み直す**", 1)[1].split("\n4. ", 1)[0]
    for step, retry in (
        (step2, "違えば fetch からやり直す"),
        (step3, "`baseRefOid` が動いていたら 2. からやり直す"),
    ):
        name = step.index('`baseRefName == "develop"`')
        sha = step.index("`baseRefOid == B`")
        assert name < sha < step.index(retry)
        assert "merge せず止まる" in step[:sha] or "merge せず止まり" in step[:sha]
        assert "base が `develop`" in step[name:sha]


def test_operator_credential_guard_does_not_claim_merge_ready() -> None:
    """Gate round 3 #2 (advisory): a failed guard reports prerequisites as unverified."""
    merge = OPERATOR.split("## merge の仕方", 1)[1].split("\n## ", 1)[0]
    guard = merge.split("0. ", 1)[1].split("\n1. ", 1)[0]
    assert "merge 可能な状態として" not in guard
    assert "残りの merge 前提は未確認" in guard


def test_operator_recreates_develop_from_the_verified_release_merge() -> None:
    assert "git push origin origin/main:refs/heads/develop" not in OPERATOR
    assert "`git push origin <M>:refs/heads/develop`" in OPERATOR
    assert "`git rev-parse origin/main` が `M` と一致" in OPERATOR
    assert "`git rev-parse origin/develop` が `M`" in OPERATOR


def test_implementer_branches_from_the_integration_base() -> None:
    assert "`origin/main` から新規ブランチを切る" not in TURN
    assert "PR の merge 先（integration base" in STEPS[5]
    assert "gate を撃ち直してもらう" in STEPS[5]


def test_call_form_takes_persona_and_optional_thread() -> None:
    assert "`/mindwire-turn <project> <persona> [<thread_id>]`" in TURN
    # ``<role>`` survives only in the protocol's ``queue-empty <project>:<role>`` arm.
    assert "<role>" not in TURN.split("## 手順", 1)[0]
    assert "NEXT: <role>" not in TURN and "author=<role>" not in TURN


def test_order_select_then_resume_then_first_checkpoint() -> None:
    assert "thread を 1 本に決める" in STEPS[1]
    assert "session tool はまだ呼ばない" in STEPS[1]
    assert "magickit resume" not in STEPS[1] and "checkpoint" not in STEPS[1]
    assert "magickit resume" in STEPS[2]
    assert "着手前 checkpoint" in STEPS[3]
    assert "完了 checkpoint" in STEPS[7]
    first_resume = TURN.index("magickit resume")
    assert TURN.index("thread を 1 本に決める") < first_resume < TURN.index("着手前 checkpoint")


def test_resume_carries_the_bound_thread() -> None:
    assert re.search(
        r"magickit resume` を `project=<project>` / `author=<persona>` / "
        r"`user=\{\{USER_SERVICES\}\}` / `thread=T`",
        STEPS[2],
    )


def test_all_three_checkpoint_sites_carry_thread_t() -> None:
    # 着手前 and push 直前 (step 3), 完了 (step 7): each names thread=T.
    assert re.search(r"着手前 checkpoint を打つ。.*`thread=T`", STEPS[3])
    assert re.search(r"\*\*push 直前にもう 1 回\*\*（同じく `thread=T`）", STEPS[3])
    assert "3 段とも `thread=T`" in STEPS[3]
    assert re.search(r"magickit checkpoint`（[^）]*`thread=T`）", STEPS[7])


def test_one_thread_variable_throughout() -> None:
    """Every ``thread=`` binding in the skill is ``T``; nothing binds another value."""
    bindings = re.findall(r"thread=([^`\s/）)]+)", TURN)
    assert bindings and set(bindings) == {"T"}
    assert "1 ターン = 1 thread" in TURN
    assert "ターン中に変えない" in TURN


def test_the_other_three_tools_must_pass_thread_too() -> None:
    para = next(p for p in TURN.split("\n\n") if "他の session tool も" in p)
    for tool in ("begin_task", "update_progress", "handoff"):
        assert f"`{tool}`" in para
    assert "`thread=T`" in para and "`author=<persona>`" in para


def test_canonical_persona_rule() -> None:
    head = TURN.split("## 手順", 1)[0]
    assert "canonical な persona 名そのもの" in head
    for role in ("proposer", "implementer", "naysayer"):
        assert f"`{role}`" in head
    assert "どの session tool も呼ばずにここで止まる" in head


def test_resume_echo_rule_is_unconditional() -> None:
    assert "`partition.author == <persona>` かつ `partition.thread == T`" in STEPS[2]
    assert "chatroom には post せず" in STEPS[2]
    # Step 0 (magickit 4827379): a successful thread resume always echoes the partition, so the
    # empty-partition exception (branch b) was dropped.
    assert 'thread_state: "none"' in STEPS[2]
    assert "空の場合の例外は設けない" in STEPS[2]


def test_checkpoint_echo_rule() -> None:
    assert "checkpoint の echo 照合（3 段とも）" in STEPS[3]
    assert "`persisted` が `true`" in STEPS[3]
    assert "`partition.author == <persona>` かつ `partition.thread == T`" in STEPS[3]
    assert "`actual_partition` も `error` も無い" in STEPS[3]
    assert "step 3 の echo 照合" in STEPS[7]


def test_eligibility_goes_through_turn_eligible() -> None:
    assert re.search(
        r"mindwire turn-eligible --project <project> --thread <thread_id> --persona <persona>",
        STEPS[1],
    )
    assert "制御行（`NEXT:` / `BLOCKED-ON:` / `STOP:`）を skill 側で解釈しない" in STEPS[1]


def test_both_paths_require_eligible_true() -> None:
    explicit = next(
        line for line in STEPS[1].splitlines() if "明示の `<thread_id>` がある場合" in line
    )
    discovery = next(
        line for line in STEPS[1].splitlines() if "明示の `<thread_id>` が無い場合" in line
    )
    assert "上のコマンドを 1 回だけ実行し、`eligible == true` なら" in explicit
    assert "候補ごとに**上のコマンドを実行する。`eligible == true` のもの" in discovery
    assert "JSON の `eligible` が真偽値の `true` であるときだけ" in STEPS[1]


def test_exits_without_session_calls() -> None:
    explicit = next(
        line for line in STEPS[1].splitlines() if "明示の `<thread_id>` がある場合" in line
    )
    discovery = next(
        line for line in STEPS[1].splitlines() if "明示の `<thread_id>` が無い場合" in line
    )
    assert "session tool を呼ばず post もせずにターンを終える" in explicit
    assert "未読の別 thread に乗り換えない" in explicit
    assert "1 つも無ければ、**session tool を呼ばず post もせずにターンを終える" in discovery
    assert "最新 msg が最も古いもの" in discovery


def test_stop_rule_on_command_or_decode_failure() -> None:
    rule = next(line for line in STEPS[1].splitlines() if "**停止規則**" in line)
    for cause in (
        "exit 0 以外で終わった",
        "JSON として decode できない",
        "`eligible` キーが無い",
        "`eligible` が真偽値でない",
    ):
        assert cause in rule
    assert "session tool は 1 つも呼ばず、chatroom にも post しない" in rule


@pytest.mark.parametrize(
    "permissive",
    [
        r"exit (?:code )?0 (?:なら|で)(?:進|着手)",
        r"成功(?:したら|すれば)(?:進|着手)",
        r"終了コードが 0 なら",
    ],
)
def test_no_wording_treats_exit_success_as_permission(permissive: str) -> None:
    assert not re.search(permissive, TURN)
    assert "exit code 0 は「判定できた」という意味でしかなく、着手の許可ではない" in TURN


def test_operator_delegates_with_persona_and_thread() -> None:
    assert "`/mindwire-turn <project> <persona> <thread_id>`" in OPERATOR
    assert "/mindwire-turn <project> <role>" not in OPERATOR
    assert "thread_id は常に第 3 引数で渡す" in OPERATOR
