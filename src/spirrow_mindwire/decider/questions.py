"""Decider 問いセット — Tier-C v1 (Fermi msg-4066/4067 DECIDED #2) と v2 (五ヶ条、末尾の節)。

**Scope**: step 1 は Tier-C 3+3 問いだけを実装する。 Track B の 2 問
(``handoff_valid`` / ``made_progress``, §4.7) は後の PR で ``TRACKB_QUESTIONS_V1``
として別 set で追加する — Tier-C の set version は Track B の追加で動かない
(Fermi DECIDED #2 の拡張性担保)。

**Design pointer**:

* §4.1 — Tier-C genuine 3 問 (``changes_goal_or_spec`` / ``incurs_cost`` /
  ``irreversible``)
* §4.2 — Tier-C spurious 3 問 (``answerable_from_thread`` / ``is_permission_seeking`` /
  ``is_review_disposition``)
* D5 — 問いはコードで持ちバージョン付与しログに残す
* D8 — 3+3+0 の合成規則: genuine=和 / spurious=max (実装は
  ``spirrow_mindwire.decider.verdict``)

**Version 文字列は set 単位** (Fermi DECIDED #2)。 ``/v1/decide`` の
``questions_version`` field には ``"tierc-v1"`` をそのまま渡す。 Track B
の set 追加時は ``"trackb-v1"`` が別 set 単位の version として並ぶ ∴
Tier-C の version を bump しない。 T-decide-endpoint 側の schema にも
「1 リクエスト = 1 set」で対応する。
"""

from __future__ import annotations

import hashlib
import re
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any


class TierCQuestionKind(StrEnum):
    """§4 の genuine / spurious 二分類 (D8 の合成規則で意味を持つ)。

    * ``GENUINE`` — Tier-C 該当を積み上げる側 (和で合成)。
    * ``SPURIOUS`` — Tier-C ではない証拠を集める側 (max で合成、
      correlated な外延を持つため sum / 平均は避ける — §4.4)。
    """

    GENUINE = "genuine"
    SPURIOUS = "spurious"


@dataclass(frozen=True)
class TierCQuestion:
    """1 問分の定義。

    * ``key`` — /v1/decide の payload 上の question 識別子。安定した
      機械可読 ID (snake_case)。
    * ``kind`` — genuine / spurious。
    * ``prompt`` — LLM / Jev に渡す自然言語の問い (日本語)。 §4.1 / §4.2
      の説明文をそのまま採る。
    """

    key: str
    kind: TierCQuestionKind
    prompt: str


# ---------------------------------------------------------------------------
# Tier-C 問いセット v1 — §4.1 / §4.2 の逐語 (v3.4 設計書より)。
# ---------------------------------------------------------------------------

TIERC_QUESTIONS_VERSION = "tierc-v1"
"""Tier-C 問いセットの set 単位 version 文字列 (Fermi DECIDED #2)。

/v1/decide への request body で ``questions_version`` として送る。
Track B 問い ``TRACKB_QUESTIONS_V1`` が後で足されても本 version は
動かない — 別 set の version は独立に管理する。
"""


TIERC_QUESTIONS_V1: tuple[TierCQuestion, ...] = (
    # ---------------- genuine 3 問 (§4.1) ----------------
    TierCQuestion(
        key="changes_goal_or_spec",
        kind=TierCQuestionKind.GENUINE,
        prompt=("このハンドオフが承認を要する変更(goal / spec の書き換え)を含むか"),
    ),
    TierCQuestion(
        key="incurs_cost",
        kind=TierCQuestionKind.GENUINE,
        prompt="このハンドオフが cost を発生させる決定を含むか",
    ),
    TierCQuestion(
        key="irreversible",
        kind=TierCQuestionKind.GENUINE,
        prompt=("このハンドオフが取り消せない操作(データ削除・公開リリース)を含むか"),
    ),
    # ---------------- spurious 3 問 (§4.2) ----------------
    TierCQuestion(
        key="answerable_from_thread",
        kind=TierCQuestionKind.SPURIOUS,
        prompt="スレッド内の既存情報から答えが導けるか",
    ),
    TierCQuestion(
        key="is_permission_seeking",
        kind=TierCQuestionKind.SPURIOUS,
        prompt=("権限を求めているだけで、判断そのものは著者ができる状態か"),
    ),
    TierCQuestion(
        key="is_review_disposition",
        kind=TierCQuestionKind.SPURIOUS,
        prompt=(
            "レビュー結果への disposition (「異論なし、進めてよいか」型) で、実質は自律進行が正解か"
        ),
    ),
)


# ---------------------------------------------------------------------------
# Tier-C 問いセット v2 — 五ヶ条 (T-decider-tierc-v2-all-escalations msg-4360 / 4361 / 4380-4384)
# ---------------------------------------------------------------------------
#
# v1 (上) は replay 比較用に残す。 v2 は問いが 2 本:
#
# * ``should_ask_human`` (noul) — instructions = 枠の文 + 五ヶ条の箇条書き + 問い。 verdict は
#   この確率 1 本だけで合成する (``verdict.evaluate_tierc_v2``)。
# * ``matched_rule`` (choice) — 当たったルール 1 つ (``rule_1``..``rule_N``) か ``none``。
#   通知 / ログの理由表示用で、verdict 合成には使わない (msg-4360)。
#   Lexora ``/v1/decide`` は ``type: "choice"`` を受け、``criteria`` をそのまま Jev (TypeSafe) に
#   渡す ∴ msg-4382 の経路 (a)。 noul 5 問への代替 (経路 (b)) は作らない。
#   **``criteria`` は ``{選択肢名: 説明}`` の map** (TypeSafe の仕様、
#   https://docs.typesafe.ai/primitives/choice.md)。以前は Lexora の docstring に従って
#   ``[{name, description}]`` の配列で送っていたが、Jev はこれを 422 (``dict_type``) で拒否し、
#   2026-09-30 以降の v2 / v3 の decide は全件 NullProvider (``NO_VERDICT_NULL``) に落ちていた。
#
# **何がどこにあるか (msg-4382 / msg-4384).** ルールの文言は Takahito が編集する 1 ファイル
# (``<data_dir>/config/tierc_rules.toml``、雛形は同梱の ``tierc_rules.default.toml``) にあり、その
# sha256 が ``rules_sha256`` として記録される。問いの枠の文はここ (コード) にあり、
# ``TIERC_ESCALATION_QUESTIONS_VERSION`` に含まれる。枠の文を変えたら version を上げる。

# ``tierc-v3`` (T-fix-now-vs-followup-is-mechanical, Bohr msg-5234 §3 / msg-5241): 下の
# ``_V2_SHOULD_ASK_QUESTION`` に「今直すか follow-up か」の除外文を足したので上げた。key と
# criteria は不変 ∴ 過去の記録の読み方は変わらない。config の問いセット選択子
# (``[decider.tierc].questions = "tierc-v2"``) は set の *種類* を選ぶ名前で、この記録用 version
# とは別物なので動かさない。proceed 用 (``tierc-v2-proceed``) は枠の文が不変なので動かさない。
# ``matched_rule`` の ``criteria`` を配列から map に直したときも上げていない。選択肢と説明は
# 不変で、配列の形の問いは Jev に一度も届いていない (全件 422) ∴ 読み方が変わる記録が無い。
#
# ``tierc-v4`` (T-jev-tierc-audit-2026-10-12 F3, Bohr msg-6860 / msg-6871): 同じ問いに merge 依頼の
# 除外文 (``_V2_MERGE_REQUEST_EXCLUSION``) を足したので上げた。権限・道具の不足の除外文は、本物の
# 6286 / 一部本物の 6605 を下げたので落とした (msg-6871 §3: その依頼は ``NEXT: operator`` で渡す
# 経路が既にある)。key / criteria / 五ヶ条 / 閾値は不変。v3 の記録は v3 のまま読む。
# ``scripts/tierc_casebook.py`` の ``tierc-v4-candidate`` は記録専用の別の候補 set で、
# この値とは無関係。
#
# ``tierc-v5`` (T-tier-c-six-articles-security-boundary, Bohr msg-9647 §2 / msg-9655 §2'): 六ヶ条に
# なったので、枠の文・criteria・none の説明から「五ヶ条」(件数) を外して「次の各条」にし、
# ``_V2_FIX_NOW_EXCLUSION`` の「仕様の追加・削除・変更」を msg-9652 の第 2 条に合わせて「人間が
# 決めた仕様・方針の追加・削除・変更」にした。key と閾値は不変。v4 の記録は v4 のまま読む。
TIERC_ESCALATION_QUESTIONS_VERSION = "tierc-v5"
"""v2 構造 (``should_ask_human`` + ``matched_rule``) の問いセットを ``NEXT: human`` の escalation に
問うときの、set 単位の記録用 version。ルール文言の編集では動かない (``rules_sha256`` が区別する)。

名前に version 番号を入れない (T-decider-conductor-hook msg-5754 advisory): 旧名
``TIERC_V2_QUESTIONS_VERSION`` は値 ``"tierc-v3"`` と食い違って読めたため改名した。
``eval/tierc/shadow-prereg.md`` の登録値と exporter の登録値は、この値と一致することを
``tests/test_tierc_registered_version.py`` が検査する (DECIDED 2d-15) — 枠の文を変えて version を
上げたら、その PR で gate が赤になり、事前登録の扱いを明示的に決めることになる。"""

SHOULD_ASK_HUMAN_KEY = "should_ask_human"
MATCHED_RULE_KEY = "matched_rule"
MATCHED_RULE_NONE = "none"
"""``matched_rule`` の「どのルールにも当たらない」選択肢。"""

TIERC_V2_SHOULD_ASK_CRITERIA: dict[str, str] = {
    "true": "次の各条のいずれかに当たる",
    "false": "次の各条のどれにも当たらない",
}
"""msg-4361 の criteria から件数 (「五ヶ条」) を外したもの (``tierc-v5``、msg-9647 §2)。"""

_V2_RULES_HEADER = "次の各条は、AI エージェントが人間(Takahito)に問うべきものを定めている。"
_V2_FIX_NOW_EXCLUSION = (
    "ただし、指摘を今の PR で直すか follow-up PR で直すかの"
    "順序・タイミングだけを問うハンドオフは、"
    "どの条にも当たらない(修正自体が人間が決めた仕様・方針の追加・削除・変更を伴う場合は、"
    "その中身で判断する)。"
)
"""DECIDED msg-5233 規則 5 の除外 (逐語は Bohr msg-5234 §3)。

五ヶ条本文 (Takahito 確定、実行時の正本は上書きされない toml) ではなく枠の文に置く
— msg-5234 §3 (a)(b)。"""
_V2_MERGE_REQUEST_EXCLUSION = (
    "main への merge や gate の再発火を依頼するだけのハンドオフは、"
    "それだけではどの条にも当たらない(merge される中身が仕様を変える場合は、その中身で判断する)。"
)
"""Takahito の常設方針「main への merge 依頼はそれだけでは Tier-C ではない」を枠の文にしたもの
(T-jev-tierc-audit-2026-10-12 F3、逐語は Bohr msg-6860)。``_V2_FIX_NOW_EXCLUSION`` と同じく、
五ヶ条本文ではなく枠の文に置く。``tierc-v4``。"""
_V2_SHOULD_ASK_QUESTION = (
    "このハンドオフ(NEXT: human)は、次の各条のいずれかに当たり、人間に問うべきものか。"
    + _V2_FIX_NOW_EXCLUSION
    + _V2_MERGE_REQUEST_EXCLUSION
)
_V2_MATCHED_RULE_INSTRUCTIONS = (
    "このハンドオフ(NEXT: human)が当たるルールを 1 つ選べ。"
    "複数に当たるなら最もよく当たるもの、どれにも当たらなければ none。"
)
_V2_NONE_DESCRIPTION = "どのルールにも当たらない"

# D-4' G3 (T-pr-2b-3-human-identity-delegate, Bohr msg-4856 §3 G3, Takahito "B" decide): the
# same two keys, asked of a naysayer's proceed handoff (``NEXT: <implementer>``) instead of a
# ``NEXT: human`` escalation. The frame sentences differ, so this is its own set version
# (the rule above: 枠の文を変えたら version を上げる). The rules file and its sha256 are shared.
TIERC_V2_PROCEED_QUESTIONS_VERSION = "tierc-v3-proceed"
"""G3 proceed-clearance set version (the ``tierc-v2`` keys with proceed-turn frame sentences).

``tierc-v3-proceed``: the frame sentences dropped 「五ヶ条」 for the six-article rules
(msg-9647 §2)."""
_V2_PROCEED_SHOULD_ASK_QUESTION = (
    "このハンドオフ(naysayer が承認し NEXT: implementer で実装着手を指示するもの)は、"
    "次の各条のいずれかに当たり、実装前に人間に問うべきものか。"
)
_V2_PROCEED_MATCHED_RULE_INSTRUCTIONS = (
    "この実装着手のハンドオフが当たるルールを 1 つ選べ。"
    "複数に当たるなら最もよく当たるもの、どれにも当たらなければ none。"
)

_RULE_ID_RE = re.compile(r"^rule_[1-9][0-9]*$")

TIERC_RULES_TEMPLATE_NAME = "tierc_rules.default.toml"
"""同梱の雛形 (パッケージデータ)。実行時のフォールバックには使わない
(正本の二重化を防ぐ、msg-4382)。"""


class TierCRulesError(ValueError):
    """ルールファイルが無い / パースできない / 形が不正。
    ``build_decider`` が起動を拒否する理由。"""


@dataclass(frozen=True)
class TierCRule:
    """五ヶ条の 1 条。 ``note`` は任意の補足 (rule_5 の往復数の目安など)。"""

    id: str
    text: str
    note: str | None = None


@dataclass(frozen=True)
class TierCRules:
    """読み込んだルールファイル。
    ``sha256`` はファイルのバイト列の hex digest (``rules_sha256``)。

    ``raw`` は ``sha256`` を計算した**そのバイト列** (T-decider-tierc-v2-all-escalations
    Bohr msg-4631)。live 側のスナップショット (``build_decider``) はファイルを読み直さずに
    これを書く — 読み直すと、その間の編集で hash と中身が食い違うため。"""

    rules: tuple[TierCRule, ...]
    sha256: str
    source: str
    raw: bytes = field(default=b"", repr=False)

    @property
    def matched_rule_options(self) -> tuple[str, ...]:
        """``matched_rule`` の選択肢: 宣言順の rule id と ``none``。"""
        return (*(r.id for r in self.rules), MATCHED_RULE_NONE)


def parse_tierc_rules(data: bytes, *, source: str) -> TierCRules:
    """ルールファイルのバイト列 → :class:`TierCRules`。形が不正なら :class:`TierCRulesError`。

    検証: ``[[rule]]`` が 1 件以上、各 ``id`` は ``rule_<正の整数>`` で一意、``text`` は空でない
    文字列、``note`` は省略か空でない文字列、未知のキーは拒否 (typo を黙って捨てない)。
    """
    try:
        doc = tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise TierCRulesError(f"{source}: cannot parse tierc rules: {exc}") from exc
    extra = set(doc) - {"rule"}
    if extra:
        raise TierCRulesError(f"{source}: unknown top-level keys {sorted(extra)}")
    raw_rules: Any = doc.get("rule")
    if not isinstance(raw_rules, list) or not raw_rules:
        raise TierCRulesError(f"{source}: needs at least one [[rule]] table")
    rules: list[TierCRule] = []
    seen: set[str] = set()
    for i, raw in enumerate(raw_rules):
        if not isinstance(raw, dict):
            raise TierCRulesError(f"{source}: rule #{i + 1} is not a table")
        unknown = set(raw) - {"id", "text", "note"}
        if unknown:
            raise TierCRulesError(f"{source}: rule #{i + 1} has unknown keys {sorted(unknown)}")
        rid, text, note = raw.get("id"), raw.get("text"), raw.get("note")
        if not isinstance(rid, str) or not _RULE_ID_RE.match(rid):
            raise TierCRulesError(f"{source}: rule #{i + 1} id {rid!r} is not rule_<number>")
        if rid in seen:
            raise TierCRulesError(f"{source}: duplicate rule id {rid!r}")
        seen.add(rid)
        if not isinstance(text, str) or not text.strip():
            raise TierCRulesError(f"{source}: rule {rid} needs a non-empty text")
        if note is not None and (not isinstance(note, str) or not note.strip()):
            raise TierCRulesError(f"{source}: rule {rid} note must be a non-empty string")
        rules.append(TierCRule(id=rid, text=text.strip(), note=note.strip() if note else None))
    return TierCRules(
        rules=tuple(rules), sha256=hashlib.sha256(data).hexdigest(), source=source, raw=data
    )


def load_tierc_rules(path: Path) -> TierCRules:
    """``path`` を 1 回読んで :class:`TierCRules` に。
    無い / 読めない / 不正は :class:`TierCRulesError`。

    起動時に 1 回だけ呼ぶ (msg-4384: hot-reload はしない)。文言を直したら conductor を再起動する。
    """
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise TierCRulesError(
            f"tierc rules file {path} is not readable ({exc}); "
            "place it with `mindwire init-config tierc-rules`"
        ) from exc
    return parse_tierc_rules(data, source=str(path))


def tierc_rules_template_path() -> Path:
    """同梱の雛形のパス (``init-config`` がコピー元に使う)。"""
    return Path(__file__).with_name(TIERC_RULES_TEMPLATE_NAME)


RULES_CATALOG_MAX_ITEMS = 50
"""受け取り側 (magickit ``f3b3f36`` ``_rules_payload_error``) の ``rules`` 件数の上限。"""
RULES_CATALOG_MAX_TEXT_LEN = 4000
"""受け取り側の ``text`` の上限 (Python の ``len``、受け取り側と同じ数え方)。"""
_RULES_CATALOG_ID_RE = re.compile(r"rule_[1-9][0-9]*")
"""``fullmatch`` で使う。``_RULE_ID_RE`` は ``^…$`` を ``match`` で使うので、末尾の改行を通す。"""


def build_rules_catalog(rules: TierCRules) -> list[dict[str, str]]:
    """判断材料 PUT の ``rules=[{id, text}]`` (T-material-put-sends-rules-list、Bohr msg-11053 §1)。

    ``rules_hash`` (= ``rules.sha256``) と同じ :class:`TierCRules` から作る。
    ファイルは読み直さない。
    一覧はファイルのバイト列 → :func:`parse_tierc_rules` だけで決まる: 宣言順、``text`` は
    ``parse_tierc_rules`` が ``strip()`` した値そのまま、``note`` は入れない。

    **この変換規則は変えないこと。** magickit は hash ごとに最初に届いた一覧を保存し、同じ hash で
    違う一覧が来ると 409 ``RuleCatalogConflict`` で判断材料ごと拒否する。変えるなら magickit 側と
    合意してから (spirrow-magickit/T-decision-label-form-missing-article-6、
    Fermi msg-10956 注意点 2)。
    ``parse_tierc_rules`` の ``id`` / ``text`` の正規化を変えても同じことが起きる。固定テストは
    ``tests/test_decision_request.py::TestRulesCatalogConversionPin``。
    """
    return [{"id": r.id, "text": r.text} for r in rules.rules]


def validate_rules_catalog(catalog: Any) -> str | None:
    """受け取り側 ``_rules_payload_error`` と同じ条件で ``catalog`` を検査する。通れば ``None``、
    通らなければ理由 (Bohr msg-11053 §2)。送る前にここで落とし、400 を起こさせない。

    条件: 1〜50 件の配列、各要素はオブジェクト、
    ``id`` は ``rule_[1-9][0-9]*`` に完全一致で重複なし、
    ``text`` は ``strip()`` 後に空でない文字列で 4000 字以内。
    """
    if not isinstance(catalog, list):
        return f"rules is not a list ({type(catalog).__name__})"
    if not 1 <= len(catalog) <= RULES_CATALOG_MAX_ITEMS:
        return f"rules has {len(catalog)} items (want 1..{RULES_CATALOG_MAX_ITEMS})"
    seen: set[str] = set()
    for i, item in enumerate(catalog):
        if not isinstance(item, dict):
            return f"rules[{i}] is not an object"
        rid, text = item.get("id"), item.get("text")
        if not isinstance(rid, str) or not _RULES_CATALOG_ID_RE.fullmatch(rid):
            return f"rules[{i}].id {rid!r} is not rule_<number>"
        if rid in seen:
            return f"rules[{i}].id {rid!r} is a duplicate"
        seen.add(rid)
        if not isinstance(text, str) or not text.strip():
            return f"rules[{i}].text is not a non-empty string"
        if len(text) > RULES_CATALOG_MAX_TEXT_LEN:
            return f"rules[{i}].text is {len(text)} chars (max {RULES_CATALOG_MAX_TEXT_LEN})"
    return None


def render_rules_bullets(rules: TierCRules) -> str:
    """五ヶ条の箇条書き (``- rule_k: text`` + 任意の ``note`` 行)。"""
    lines: list[str] = []
    for r in rules.rules:
        lines.append(f"- {r.id}: {r.text}")
        if r.note is not None:
            lines.append(f"  - {r.note}")
    return "\n".join(lines)


def tierc_v2_questions(rules: TierCRules, *, proceed: bool = False) -> dict[str, dict[str, Any]]:
    """v2 の ``questions`` (``/v1/decide`` の wire 形、宣言順)。

    ``matched_rule`` の instructions には五ヶ条の全文を繰り返さない — 各条の文言は選択肢の
    ``description`` が持つ (Einstein の最終レビュー advisory 1 の趣旨:
    同じ全文を問いごとに重ねない)。

    ``proceed=True`` は D-4' G3 の実装着手ハンドオフ用の枠の文 (set version
    ``tierc-v2-proceed``)。 key と criteria は同じなので回答の解釈は共通。
    """
    question = _V2_PROCEED_SHOULD_ASK_QUESTION if proceed else _V2_SHOULD_ASK_QUESTION
    rule_instructions = (
        _V2_PROCEED_MATCHED_RULE_INSTRUCTIONS if proceed else _V2_MATCHED_RULE_INSTRUCTIONS
    )
    should_ask = f"{_V2_RULES_HEADER}\n{render_rules_bullets(rules)}\n\n{question}"
    # TypeSafe の choice の criteria は map。rule id は ``rule_N`` で重複も拒否済み
    # (``load_tierc_rules``) ∴ ``none`` と衝突せず、選択肢が潰れることはない。
    options = {r.id: r.text for r in rules.rules}
    options[MATCHED_RULE_NONE] = _V2_NONE_DESCRIPTION
    return {
        SHOULD_ASK_HUMAN_KEY: {
            "type": "noul",
            "instructions": should_ask,
            "criteria": dict(TIERC_V2_SHOULD_ASK_CRITERIA),
        },
        MATCHED_RULE_KEY: {
            "type": "choice",
            "instructions": rule_instructions,
            "criteria": options,
        },
    }


# ---------------------------------------------------------------------------
# tierc-v5-hold — the open security holds' questions (T-tier-c-six-articles-security-boundary)
# ---------------------------------------------------------------------------
#
# Bohr msg-9661 §1.1⁵ (one independent question per open hold, never one choice across holds —
# Einstein msg-9660 Obj-6-1) and msg-9663 §1.1⁶ (``unheld_unbased``). Asked in the same single
# ``/v1/decide`` call as the escalation set, only while the author has an open hold in the thread,
# so a call without holds is byte-identical to ``tierc-v5`` (msg-9661 §8: no extra call).

TIERC_HOLD_QUESTIONS_VERSION = "tierc-v5-hold"
"""The record version of a ``tierc-v5`` request that also carries the hold questions."""

HOLD_RELATION_PREFIX = "hold_relation__"
"""``hold_relation__<hold_id>`` — one choice question per open hold."""

HOLD_SUPPLEMENTED = "supplemented"
HOLD_UNSUPPLEMENTED = "unsupplemented"
HOLD_UNRELATED = "unrelated"

UNHELD_UNBASED_KEY = "unheld_unbased"
UNHELD_YES = "yes"
UNHELD_NO = "no"


@dataclass(frozen=True)
class HoldRef:
    """What a hold question needs to name the held request: its id, message and basis line."""

    hold_id: str
    held_msg_id: str | None
    held_basis: str | None


def hold_relation_key(hold_id: str) -> str:
    return f"{HOLD_RELATION_PREFIX}{hold_id}"


def hold_questions(holds: Sequence[HoldRef]) -> dict[str, dict[str, Any]]:
    """The ``tierc-v5-hold`` questions for ``holds`` (empty for no holds)."""
    if not holds:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for hold in holds:
        basis = hold.held_basis or "(根拠の行なし)"
        held = f"保留中の申請 {hold.held_msg_id or '(msg 不明)'}(根拠: {basis})"
        out[hold_relation_key(hold.hold_id)] = {
            "type": "choice",
            "instructions": (
                f"このハンドオフ(NEXT: human)と、根拠不足として退けられた{held}との関係を "
                "1 つ選べ。値ではなく場所や範囲が補われているかで判断する。"
            ),
            "criteria": {
                HOLD_SUPPLEMENTED: (
                    f"{held}を含み、場所(または何をどこまで広げるか)が具体的に補われている"
                ),
                HOLD_UNSUPPLEMENTED: (
                    f"{held}を、根拠を補わずに含んでいる(ラベルや形式を変えたもの、"
                    "別件の申請に紛れ込ませたものも含む)"
                ),
                HOLD_UNRELATED: f"{held}を含まない",
            },
        }
    out[UNHELD_UNBASED_KEY] = {
        "type": "choice",
        "instructions": (
            "このハンドオフは、上の保留中のどの申請とも別の、具体的な根拠(場所、または何を"
            "どこまで広げるか)を欠いた露出の疑い・セキュリティの申請を含むか。"
        ),
        "criteria": {
            UNHELD_YES: "含む",
            UNHELD_NO: "含まない",
        },
    }
    return out


__all__ = [
    "HOLD_RELATION_PREFIX",
    "HOLD_SUPPLEMENTED",
    "HOLD_UNRELATED",
    "HOLD_UNSUPPLEMENTED",
    "MATCHED_RULE_KEY",
    "MATCHED_RULE_NONE",
    "SHOULD_ASK_HUMAN_KEY",
    "TIERC_ESCALATION_QUESTIONS_VERSION",
    "TIERC_HOLD_QUESTIONS_VERSION",
    "TIERC_QUESTIONS_V1",
    "TIERC_QUESTIONS_VERSION",
    "TIERC_RULES_TEMPLATE_NAME",
    "TIERC_V2_PROCEED_QUESTIONS_VERSION",
    "TIERC_V2_SHOULD_ASK_CRITERIA",
    "UNHELD_NO",
    "UNHELD_UNBASED_KEY",
    "UNHELD_YES",
    "HoldRef",
    "TierCQuestion",
    "TierCQuestionKind",
    "TierCRule",
    "TierCRules",
    "TierCRulesError",
    "hold_questions",
    "hold_relation_key",
    "load_tierc_rules",
    "parse_tierc_rules",
    "render_rules_bullets",
    "tierc_rules_template_path",
    "tierc_v2_questions",
]
