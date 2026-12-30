---
spec_id: SPEC-2026-09-20-pin-hardening-and-id-audit
thread: T-spec-pin-hardening-and-id-audit
target_repo: spirrow-mindwire
base_branch: main
status: active
canary: required
supersedes:
  - SPEC-2026-08-11-design-spec-delivery
obligations:
  - OBL-SPEC-PIN
  - OBL-SPEC-RECEIPT
  - OBL-SPEC-SCOPE-CLOSURE
verify_exempt_ids: ["U-1"]
items:
  - id: I-1
    title: "本 manifest を spec/design に設置し spec PR を開く"
    paths: ["spec/design/T-spec-pin-hardening-and-id-audit.md"]
  - id: I-2
    title: "spec/design/verify.py に BOOTSTRAP / PROHIBITED_FIELD 認識・V-13 の 13 code 化・V-14 新設・_OPTIONAL_MANIFEST_KEYS を実装"
    paths: ["spec/design/verify.py"]
  - id: I-3
    title: "atomic cutover — dispatcher が全 dispatch で pin を書く ＋ OBL-SPEC-PIN / OBL-SPEC-RECEIPT body の cutover を単一 PR で"
    paths:
      - "src/spirrow_mindwire/watcher/dispatcher.py"
      - "src/spirrow_mindwire/dispatcher/core.py"
      - "docs/mindwire-turn.md"
      - "spec/process/obligations.yaml"
---

# pin 硬化 ＋ 内部 id 監査 — 窓外 `ABSENT` を halt に、id 参照を機械検査に

## §0 この文書の読み方

**本 spec は自己完結していない — 差分 spec である。** 旧 spec **SPEC-2026-08-11-design-spec-delivery** の後継であり（`supersedes`）、その全条項を**継承**したうえで以下だけを差し替える。旧 spec ファイルは main 上に immutable として残存する（D-19 / D-20）∴ 読者は両文書を並列に参照すること。

**継承するもの:** 旧 §0（読み方）・§1（実測値 E-*）・§1.1（規範根拠）・§2 の D-1〜D-31（本 spec で override するものを除く — §2.0 参照）・§2.1（検査されていないもの）・§4-3（OBL-SPEC-SCOPE-CLOSURE）・§6（items 継承規則）。

**差し替えるもの:**
- 旧 §3（pin schema と解決手順）に `mode` フィールドと step 3.5、reason code `BOOTSTRAP` / `PROHIBITED_FIELD` を追加（§3 本節）。
- 旧 §4-1（`OBL-SPEC-PIN` body）を**新 body 全文**に置き換え（§4-1 本節、逐語）。
- 旧 §4-2（`OBL-SPEC-RECEIPT` body）を**新 body 全文**に置き換え（§4-2 本節、逐語）。
- 旧 §5（`verify.py` 検査）に V-14 新設、V-13 enumeration を 13 code に拡張、`_OPTIONAL_MANIFEST_KEYS` を追加（§5 本節）。
- 旧 D-* に D-32〜D-39 を追加（§2.1）。
- 旧 A-* に A-30〜A-41 を追加（§7）。

**id namespace は旧 spec と共有する**（D-30 継承 — 一度振った id は再利用も再割当もしない）∴ 本 spec は未使用番号のみを採る（D-32 以降・A-30 以降・V-14）。`D-25′` の `′` は id の一部（旧 §0 継承）— 本 spec 内でも同様。**inherited id の V-14 解決は `supersedes` chain を辿る**（D-37 — 詳細は §5-D）。

**本 spec は分量規律（D-1 継承）に従う** — 論拠は thread `T-spec-pin-hardening-and-id-audit` に残す。

## §1 前提

旧 spec §1 の実測値（E-1〜E-12）および §1.1 の ADR-2026-05-23-07 引用を継承する。本 spec は新規機構を導入せず、既存 pin 機構の硬化 ＋ 診断追加であり、追加の実測値を要しない。

**未検証（前提に使ってはならない項目）: 現在 0 件。**

## §2 決定

### §2.0 継承と override

旧 D-1〜D-31 のうち、本 spec が上書きするものは以下のみ:

- **D-24 override**: 「`ABSENT` は 2 事態の bytewise 同一痕跡」は D-33 の物証導入で無効化される。`NO-PIN` の 2 クラス分割は D-34 で再定義（新: BOOTSTRAP / FAULT）。「新 code は既定 FAULT」規則および分割が §3 の全 code を覆う要件は継続する。
- **D-12 継続と拡張**: 旧 D-12 が語る bootstrap 窓は依然として存在するが、その表現は `NO-PIN(ABSENT)` から `NO-PIN(BOOTSTRAP)` に移る（D-33）。窓の中の receipt は §4-2 の BOOTSTRAP 形で書く。
- **D-31 継続**: body は §3 手順の逐語を含む — 手順が 13 code に拡張された分だけ body が伸びる。
- **D-19 継続**: 本 spec も merge 後 immutable ∴ 訂正は次世代 spec を起こす。

他の旧 D-* はすべて継承する（D-1〜D-11 / D-13〜D-23 / D-25′ / D-26〜D-31）。

### §2.1 新規決定（D-32〜D-39）

- **D-32（`.mindwire/pin` は dispatcher が常に書く）** dispatcher（コード側の `src/spirrow_mindwire/…` と `/mindwire-turn` による手動ディスパッチの双方）は、**すべての** implementer / naysayer dispatch の直前に `.mindwire/pin` を書く。対象 thread がその dispatch 時点で有効な spec-pin を持たない場合は §3-B の bootstrap 形を書く。書かない選択肢は存在しない — 「書き忘れ」だけが `ABSENT` を作る唯一経路になる。
- **D-33（bootstrap 形は物証を持つ）** bootstrap 形の pin は untracked ファイルとして作業ツリーに存在し、その content（`mode: bootstrap`）が「spec が原理的に載っていない turn である」ことを明示的に宣言する。∴ agent は「pin ファイルが在って中身が bootstrap を宣言している」ことを作業ツリーの内側から検証できる — 旧 D-24 の根「untracked ファイルの不在は反証不能」は content の記載を反証対象にすることで迂回される。
- **D-34（`NO-PIN` 分割の再定義 — D-24 override）** `NO-PIN` の 2 クラスは以下:
  - **BOOTSTRAP** — 1 code (`BOOTSTRAP`)。pin present ＋ `mode: bootstrap`。**message body 続行が sanctioned な唯一の code。**
  - **FAULT** — 12 code (`ABSENT` / `PARSE_ERROR` / `SCHEMA_VERSION` / `MISSING_FIELD` / `PROHIBITED_FIELD` / `DETACHED_HEAD` / `BRANCH_MISMATCH` / `REPO_MISMATCH` / `FETCH_UNAVAILABLE` / `COMMIT_UNREACHABLE` / `BLOB_UNREADABLE` / `SHA_MISMATCH`)。すべて halt。`ABSENT` は本 spec で FAULT 側に移った。
  - 分割は §3 の全 13 code を覆う。§3 に新 code が追加された場合、既定は FAULT に属する（旧 D-24 継承）。BOOTSTRAP に新 code を足すには本決定を改訂しなければならない（fail-closed — D-6 継承）。
- **D-35（pin schema は `schema_version: 1` を維持し `mode` を追加、BOOTSTRAP 判定は schema_version 検査の後）** `mode: {resolved, bootstrap}`、省略時 default = `resolved`（旧 pin と後方互換）。`mode: resolved` は旧 §3 の全必須フィールドを要求（現行通り）。`mode: bootstrap` は §3-A の限定 field 集合のみ許す。`mode` が `resolved` / `bootstrap` / 省略のいずれでもない値の場合は `NO-PIN(MISSING_FIELD)`（§3-B step 3.5 の第 3 枝 — §4-1 body に追加された explicit `mode` unknown-value sentence "A pin whose `mode` field carries any value other than `resolved` or `bootstrap` is also MISSING_FIELD ..." が body-side でこの halt を justification する）。**BOOTSTRAP 判定は `schema_version` 検査を通過した後にのみ行う** — 未来 v2 pin を旧 agent が bootstrap 経路で素通しさせないため。`schema_version` を上げない理由は、旧 verify.py が bootstrap 形を旧 step 4 で `MISSING_FIELD` として halt する fail-closed 挙動を保つため（正しい fail-closed）。
- **D-36（`verify.py` は本 spec でも gate ではない — 旧 D-10 継承）** V-14 の新設と pin BOOTSTRAP / PROHIBITED_FIELD 認識は診断であり、CI gate にしない。`verify.py` の exit code は script 実行そのものの成否（YAML 読み込み・argparse・IO の成否）のみを反映し、`errors` / `warnings` 配列の要素数には依存しない — V-1〜V-13 の error / warning がすでにこの性質下で運用されている（旧 §5 と旧 D-10）∴ V-14 error も同じ扱いで、`errors` 配列に流れても exit code は 0 のまま。main 上の常態は warning 0 / error 0（旧 A-12 継承、本 spec A-34 で自己適用を追加）。
- **D-37（V-14 は「明示定義」を要求し、`supersedes` chain を辿る）** V-14 は id 参照側と定義子側を次のとおり扱う:
  - **id パターン（境界あり ＋ prefix / digit bound）**: `(?<![A-Z0-9-])[A-Z]{1,2}-\d{1,3}′?(?![A-Z0-9-])`。直前 / 直後が `[A-Z0-9-]` の場合はマッチしない（`SPEC-2026-08-11-design-spec-delivery` や `ADR-2026-05-23-07` からの部分抽出を防ぐ）。末尾 prime を id の一部として保つ（`D-25′` を切らない — D-30 継承）。**prefix は `[A-Z]{1,2}` に bound する** — `[A-Z]+` は末尾に `-` を伴わない 3 文字以上の acronym（`SHA-256` / `UTF-8` 等、pr-gate ADVISORY r6 の資産）を substring 抽出しうる ∴ prefix 長を 1-2 に絞り、SHA / UTF / ADR / SPEC / HTTP / JSON / XML / HTML / CSS / TCP / DNS / JWT / ISO / ASCII 等 3 文字以上 acronym を構造的に排除する。**digit は `\d{1,3}` に bound する** — `ES-2015` 型（2 letter prefix ＋ 4 digit）を副次的に排除する（負の lookahead は `ES-2015` を末尾数字境界で退けるが、`ES-999-x` のような 3-digit + `-` 続き構造で保険を残す）。両 spec の既存内部 id はいずれも 1 letter prefix ＋ 1-2 digit で本境界内（親 spec: `D-*` / `A-*` / `V-*` / `I-*` / `E-*` / `U-*` / `G-4`；本 spec: 加えて `A-30..41` / `D-32..39` / `V-14`）。将来の spec が bound を越える必要が出た場合は本 D-37 を supersede する後続 spec が要る（D-19 に沿う）。2-letter prefix の false-positive 残余（`IL-6` 型 biology 用語や `S-1` 型製品コード等）は `verify_exempt_ids`（D-38）が escape hatch として担う — bound は「大多数の 3 文字以上 acronym を機械で排除する」ことに責を負い、`verify_exempt_ids` は「bound を潜り抜けた稀な 2-letter false-positive を manifest 側で名指しで免除する」ことに責を負う（責の分割 — Principle 2 に整合）。
  - **定義子（明示 3 形）**: `**X-nn**` bold および `**X-nn（…` 形（decision list 見出し）、表行頭 `| X-nn |`、front-matter `items[].id`。
  - **`supersedes` chain walking**: current manifest の定義子集合と `verify_exempt_ids` は、`supersedes` に列挙された各 `SPEC-*` id を `spec/design/*.md` 中で front-matter `spec_id` 一致検索により file 解決し、その本文から定義子を再帰的に抽出、front-matter の `verify_exempt_ids` があれば current の集合に union する。先祖 file を発見できない / 開けない場合は V-14 error として報告（診断のみ — exit code は D-36 により 0 のまま）。
  - PIN reason code（`ABSENT` 等の全大文字語）は id パターンにマッチしない ∴ V-14 対象外（V-13 が別に照合）。
- **D-38（narrative 定義は front-matter で明示的に免除する）** `**X-nn**` bold でも表行頭でも定義子を持たない id は、front-matter の `verify_exempt_ids` に列挙する。V-14 はこのリストに載る id を照合対象から外す。免除する id にはその根拠を manifest 本文で示すことを規律とする（機械検査ではない — 旧 A-15 と同種の人手条件）。免除経路を持たないと旧 D-21 により V-14 は出荷できない（旧 `T-design-spec-delivery.md` の `U-1` は定義子を持たない ∴ 無差別に効かせれば main が恒久 error になる — 旧 A-9 で `U-1` は narrative に解消と説明されているため）。narrative-only inherited id（parent の `U-1` のように chain walking でも解決しないもの）は current の `verify_exempt_ids` に明示すること。exemption entry が実際に本文の reference を捕捉するには、当該 id の本文言及が少なくとも 1 箇所は inline-code / code-block の外に置かれること（§5-D の inline-code 除外規則の帰結 — A-34 の記載規律で担保する）。
- **D-39（cutover は atomic である）** dispatcher の pin 常時書きと obligation body の `ABSENT`-halt cutover は**同一 PR で land する**（I-3 が両者を運ぶ）。理由: 逐次 merge はいずれの順でも loop 中間状態を破断する — dispatcher land 先行 → old body が bootstrap 形 pin を `MISSING_FIELD` として halt、body land 先行 → 未 pin 状態を `ABSENT` として halt。中間状態そのものを消すのが唯一の fail-safe な形であり、間に soft-cutover 版 body を挟む案は正本の版数を増やす代償を払う（Principle 2 に触れる）— 本 spec は payload の cutover コストを atomic PR の広さに集約する。順序制御機構（依存グラフ・DAG）は導入しない（旧 D-15 継承）。

## §3 `.mindwire/pin` schema（差分）

旧 §3 の schema 表・解決手順・reason code enumeration を継承したうえで、以下を追加する。

### §3-A schema フィールド追加

旧 §3 の表に 1 行追加:

| field | type | required | 意味 |
|---|---|---|---|
| `mode` | str | ✗ | `resolved` \| `bootstrap`。省略時 default = `resolved` |

`mode: resolved` は旧 §3 の全必須フィールド（`schema_version` / `spec_id` / `thread` / `repo` / `branch` / `path` / `blob_sha` / `commit` / `pinned_at` / `pinned_by`）を要求する（現行と同じ）。

**`mode: bootstrap` の制約:**
- 必須: `schema_version` (=1), `mode` (=`bootstrap`), `pinned_at`, `pinned_by`
- 任意: `reason` (str, 自由記述)
- **禁止（7 field）: `spec_id` / `thread` / `repo` / `branch` / `path` / `blob_sha` / `commit`** — いずれかが present なら `NO-PIN(PROHIBITED_FIELD)`

**`mode` が `resolved` / `bootstrap` 以外の値**（例: `mode: future_feature`）: `NO-PIN(MISSING_FIELD)`（§3-B step 3.5 第 3 枝で halt — §4-1 body の explicit `mode` unknown-value sentence が body-side で justification する）。fail-closed により旧 agent は未来 v2 の未知 mode 値を `resolved` として素通ししない。

未知フィールドは無視してよい（旧 §3 継承の前方互換）— **未知 "field" と未知 "mode 値" は別**である点に注意（前者は前方互換、後者は fail-closed halt）。

### §3-B 解決手順（step 順の差分）

旧 §3 の 11 step を継承。step 3（`schema_version != 1` → `SCHEMA_VERSION`）と step 4（必須フィールド／型／hex40）の**間**に新 step 3.5 を挿入する。step 3.5 は `pin.get("mode")` の値で **3 分岐**する:

- **枝 1 — `mode == "bootstrap"`**:
  - `pinned_at` / `pinned_by` の存在と型（非空 str）を確認 — 欠落は `NO-PIN(MISSING_FIELD)`
  - §3-A の 7 個の禁止 field が pin dict に**在らない**ことを確認 — いずれかが present なら `NO-PIN(PROHIBITED_FIELD)`
  - すべて OK → `NO-PIN(BOOTSTRAP)`（sanctioned proceed on message body）
- **枝 2 — `mode` が省略（`None`）または `"resolved"`**:
  - step 4 以降を実行（旧 §3 のまま）。
- **枝 3 — 上記いずれでもない値**（`mode` フィールドが present だが `"bootstrap"` / `"resolved"` のいずれでもない任意の string、例: `mode: future_feature`、`mode: ""`、`mode: 42` 等）:
  - `NO-PIN(MISSING_FIELD)` として halt する。§4-1 body に追加された explicit sentence "A pin whose `mode` field carries any value other than `resolved` or `bootstrap` is also MISSING_FIELD: those two are the whole set, and inferring which of them the dispatcher meant is the class of guess this obligation forbids." が body-side でこの halt を justification する — enum 値集合 (`resolved` / `bootstrap`) と halt code (MISSING_FIELD) の両方を body 内で明示する ∴ A-32 の "body だけを読んで一意判定" が本枝についても成立する。
  - fail-closed により `resolved` 経路（枝 2）への fall-through は**禁止** — 未来 v2 の新 mode 値を旧 agent が resolved として誤処理する事故を防ぐ。BOOTSTRAP 経路への fall-through も禁止（未知値を bootstrap と解釈する権限は agent に無い — dispatcher が明示的に `mode: bootstrap` を書いた場合のみ）。

**BOOTSTRAP 判定は step 3（`schema_version`）を通過した後にのみ行う** — 未来 v2 の bootstrap 形 pin を旧 v1 agent が素通しさせない（D-35）。**枝 3 の MISSING_FIELD も step 3 の後**（`schema_version != 1` の場合は先に `SCHEMA_VERSION` で halt する ∴ そちらが優先）。

### §3-C 例

**resolved 形**（現行と同じ、`mode: resolved` は任意で書ける）:

```yaml
schema_version: 1
mode: resolved  # optional; default
spec_id: SPEC-2026-08-11-design-spec-delivery
thread: T-design-spec-delivery
repo: spirrow-mindwire
branch: feature/spec-delivery-i3
path: spec/design/T-design-spec-delivery.md
blob_sha: 4b825dc642cb6eb9a060e54bf8d69288fbee4904
commit: 1f0a3c9e5b7d2a4f6c8e0b1d3f5a7c9e1b3d5f70
pinned_at: 2026-08-11T09:30:00Z
pinned_by: human
```

**bootstrap 形**:

```yaml
schema_version: 1
mode: bootstrap
pinned_at: 2026-09-20T00:00:00Z
pinned_by: dispatcher
reason: "no spec-pin mapping for thread T-spec-pin-hardening-and-id-audit at dispatch time"
```

**未知 mode の例（halt）**:

```yaml
schema_version: 1
mode: future_feature   # → NO-PIN(MISSING_FIELD)
pinned_at: 2026-12-01T00:00:00Z
pinned_by: dispatcher
```

### §3-D reason code 総表

**13 code、2 クラス:**

- **BOOTSTRAP** (1): `BOOTSTRAP` — sanctioned proceed on message body、唯一の proceed side code。
- **FAULT** (12): `ABSENT`, `PARSE_ERROR`, `SCHEMA_VERSION`, `MISSING_FIELD`, `PROHIBITED_FIELD`, `DETACHED_HEAD`, `BRANCH_MISMATCH`, `REPO_MISMATCH`, `FETCH_UNAVAILABLE`, `COMMIT_UNREACHABLE`, `BLOB_UNREADABLE`, `SHA_MISMATCH` — すべて halt。

receipt（§4-2）はこの code をそのまま書く。§3 に新しい reason code が追加された場合、それは既定で FAULT に属する（D-34）。

**pin 解決は他の manifest を読まない**（旧 §3 継承）。対象 spec が withdrawn / superseded であるかは解決経路に含めない。その検出は `verify.py` の V-10 が warning として担う。

## §4 obligation 本文（差分）

`spec/process/obligations.yaml` の以下 2 entry の body を**新 body 全文に置き換える**（`origin` ブロックは無いまま、in-place edit）。§4-3（OBL-SPEC-SCOPE-CLOSURE）は変更しない。

### §4-1 `OBL-SPEC-PIN`（新 body — 全文、逐語）

```yaml
- id: OBL-SPEC-PIN
  role: implementer
  body: |
    Before you do anything else on a turn, look for `.mindwire/pin` at the
    repository root and resolve it exactly as the spec delivery manifest
    specifies. That manifest is SPEC-2026-09-20-pin-hardening-and-id-audit,
    on thread T-spec-pin-hardening-and-id-audit, and where the repository
    you are working in carries it you may read the full procedure there.
    You are not required to: this obligation on its own decides what you
    do with every outcome, and a repository that does not carry that
    document changes none of your duties here. Resolution is fail-closed,
    and every way it can end has one reason code, spelled exactly as
    written here.

    No `.mindwire/pin` file at all is ABSENT. That is an upstream fault:
    the dispatcher is required to write a pin on every dispatch, either
    resolved or bootstrap, so a missing file means the dispatcher did not
    do its part. Stop and report ABSENT; do not proceed on the message
    body. A YAML parse failure is PARSE_ERROR. A schema_version other
    than 1 is SCHEMA_VERSION. A required field that is missing or
    malformed is MISSING_FIELD. A pin whose `mode` field carries any
    value other than `resolved` or `bootstrap` is also MISSING_FIELD:
    those two are the whole set, and inferring which of them the
    dispatcher meant is the class of guess this obligation forbids. A
    pin with no `mode` field at all is a resolved pin: the specification
    makes `resolved` the default, so reading it that way is not a guess,
    and you check it exactly as you would a pin whose `mode` is
    `resolved`. A
    pin whose `mode` field is `bootstrap` is BOOTSTRAP: the dispatcher
    has explicitly declared that no specification is in force for this
    turn, and this is the only code under which you may proceed on the
    message body. A pin that declares `mode: bootstrap` yet also carries
    any of `spec_id`, `thread`, `repo`, `branch`, `path`, `blob_sha`, or
    `commit` is PROHIBITED_FIELD: a bootstrap pin must carry none of
    the resolved-form fields, and a mixed pin is neither one nor the
    other. Stop and report; inferring which side the dispatcher meant
    is the class of guess this obligation forbids. A `git rev-parse
    --abbrev-ref HEAD` that answers `HEAD`, fails, or comes back empty
    is DETACHED_HEAD. A current branch that does not equal the pin's
    `branch` is BRANCH_MISMATCH. A repo name that does not match is
    REPO_MISMATCH. A fetch you could not run is FETCH_UNAVAILABLE. A
    pinned commit you cannot confirm is reachable from `origin/main` is
    COMMIT_UNREACHABLE. A blob you cannot read is BLOB_UNREADABLE. A
    blob whose sha is not `blob_sha` is SHA_MISMATCH. Those thirteen are
    the whole list. Report the code with that spelling; do not invent
    one, do not abbreviate one, and do not translate one. Do not raise,
    do not retry with a guess, and do not repair the pin.

    Reachability has one network rule. Judge it with
    `git merge-base --is-ancestor <commit> origin/main` and read the exit
    status: 0 means the pinned commit is on `main`. If the first judgement
    gives 0, accept the pin and fetch nothing. On any other status —
    including when you have no `origin/main` ref at all — run
    `git fetch origin +refs/heads/main:refs/remotes/origin/main` exactly
    once and judge again. If that fetch fails or is unavailable to you,
    the verdict is NO-PIN/FETCH_UNAVAILABLE: you could not determine the
    answer. If the fetch succeeds and the second judgement gives 0, accept
    the pin. If it gives any other status, run
    `git rev-parse --is-shallow-repository` before deciding. If it prints
    `false`, the verdict is NO-PIN/COMMIT_UNREACHABLE: a full clone that
    has just fetched `main` holds every commit on `main`, so a pinned
    commit it does not know (exit 128) or knows but cannot reach (exit 1)
    is not on `main`, which usually means the specification was never
    merged. If it prints `true`, prints anything else, or fails, the
    verdict is NO-PIN/FETCH_UNAVAILABLE: a shallow clone lacks the history
    needed to rule the commit out, so a negative judgement there means you
    could not determine the answer. Do not deepen or unshallow the clone,
    and do not fetch a second time. Report whichever code you got; they
    have different causes and different fixes, and collapsing them costs
    the reader the diagnosis.

    NO-PIN is a state to report, not an obstacle to route around. Say
    NO-PIN in your reply with its reason code. What you may do after
    that depends on the code, and there are exactly two classes.
    BOOTSTRAP is the only code under which you may proceed on the
    message body: the dispatcher wrote a pin whose sole content is "no
    specification applies to this turn", so no authorised specification
    was ever named for you to lose. Every other code — including ABSENT
    — means either a pin was issued and did not resolve, or none was
    issued when one was required. Either is an upstream fault, not a
    degraded mode you may run in: stop, report the code, and do not
    carry out the turn's work from the message body. Do not reconstruct,
    infer, or recall specification content you cannot read in this turn:
    a remembered spec and a read spec are indistinguishable in your own
    output and distinguishable to no one else. When you are proceeding
    under BOOTSTRAP and the message body alone does not contain enough
    to act on, stop and say what is missing.

    Never delete `.mindwire/pin`. Do not delete, rename, move, truncate,
    or rewrite it, and do not include it in any cleanup, tidying, or
    formatting change. Keeping `.mindwire/` out of version control is
    not covered by that prohibition: when an item of the governing
    specification declares the change, adding `.mindwire/` to
    `.gitignore` is required work, and it leaves the pin file itself
    untouched on disk. What this paragraph forbids is making the pin go
    away or changing what it says — not making it untracked. If it
    looks stale, wrong, or inconsistent with the work you were asked to
    do, report that and stop; the pin is written by the dispatcher and
    is not yours to correct.

    When the pin resolves, the pinned document is the specification for
    the turn. The message body may narrow what you are asked to do
    within that document, but it may not silently contradict it. If it
    does, stop and report the contradiction, naming both sides; do not
    choose one and proceed.

    Four faults mean you could not read the pinned document at all —
    BLOB_UNREADABLE, COMMIT_UNREACHABLE, FETCH_UNAVAILABLE, and
    SHA_MISMATCH. For those, your report must also declare the document
    unreadable in the same form OBL-DECLARE-UNREADABLE requires for the
    sources it names, and reading that entry for the declaration form is
    part of this obligation. This is the list of codes that need the
    extra declaration. It is not the list of codes that make you stop:
    you stop on every code except BOOTSTRAP.
```

本 body の `Never delete ...` 段落は、本 spec が定める負の制約そのものである。**§4-1 の本文が唯一の正本であり**、本 spec の他節に原文があるわけではない。実装時に改稿してはならず、`obligations.yaml` には逐語で載せること（A-2 継承、A-32 の body 一意判定条件がこの逐語一致に依存する）。末尾段落は D-9 継承の帰結であり、`OBL-DECLARE-UNREADABLE` の body には**一切触れない**ことでその entry の `origin.original_length`（E-9）を保つ。

r5 → r6 の body 差分は 1 sentence の純増のみ（"A pin whose `mode` field carries any value other than `resolved` or `bootstrap` is also MISSING_FIELD: ..." を 2 段落目の MISSING_FIELD generic 節と BOOTSTRAP 節の間に挿入）— 既存 sentence は 1 byte も動かさない。この挿入により、未知 `mode` 値（§3-B 枝 3）に対する halt code (MISSING_FIELD) が body-side で明示され、body だけを読む実装者が §3-A で optional と定義された `mode` の未知値についても一意に MISSING_FIELD を導ける ∴ A-32 が 13 code すべてについて body だけで成立する。

r6 → r7 の body 差分は **無い**（§4-1 と §4-2 の逐語 body は 1 byte も動かさない）。r7 の変更範囲は §2.1 D-37 の id pattern 記述と §5-D 実装規則の pattern 記述に localize されており、pin schema shape も obligation semantics も変わらない（V-14 の抽出 pattern を `[A-Z]+-\d+` から `[A-Z]{1,2}-\d{1,3}` に bound する ＋ §9 rejected-alternatives に bound 選択の理由を追記 ＋ A-42 で bound の回帰防止 test を宣言 — pr-gate ADVISORY r6 の資産）。既存 id はいずれも bound 内にあり本 spec 自身の V-14 通過（A-38）は保存される。

r7 → r8 の body 差分は 1 sentence の純増のみ（"A pin with no `mode` field at all is a resolved pin: the specification makes `resolved` the default, so reading it that way is not a guess, and you check it exactly as you would a pin whose `mode` is `resolved`." を 2 段落目の未知 `mode` 値 sentence と BOOTSTRAP 節の間に挿入）— 既存 sentence の語は 1 語も動かさず、挿入箇所の改行のみが変わる。理由: §3-A（`mode` 省略時 default = `resolved`）と §3-B 枝 2 が既に定める扱いが body に書かれておらず、`mode` を省いた正当な resolved pin が body だけでは一意に判定できなかった（A-32 違反。spirrow-lexora/T-syntax-units-api msg-1497 で役が halt、spirrow-mindwire/T-resolved-spec-pin-without-mode-is-rejected で修正）。pin schema・検査手順・13 の reason code はいずれも変わらない。`mode: ""` のように field が存在して値が未知の場合は従来どおり MISSING_FIELD である。

### §4-2 `OBL-SPEC-RECEIPT`（新 body — 全文、逐語）

```yaml
- id: OBL-SPEC-RECEIPT
  role: implementer
  body: |
    Open every reply in which you performed, or attempted, implementation
    work with a receipt naming what you actually read this turn, on one
    line. A turn you stopped on because the pin did not resolve is an
    attempted turn and needs one too:

      SPEC <spec_id> <blob_sha first 12> <path> (pin: RESOLVED)

    or, when the pin resolved as BOOTSTRAP and OBL-SPEC-PIN let you go on:

      SPEC (pin: NO-PIN/BOOTSTRAP) — worked from message body only

    or, when the pin did not resolve and OBL-SPEC-PIN made you stop:

      SPEC (pin: NO-PIN/<reason code>) — halted, no work from message body

    OBL-SPEC-PIN decides which of those you are in, and this obligation
    asks only that the line you print match what you actually did. The
    worked-from-message-body form is only for BOOTSTRAP; ABSENT is not
    BOOTSTRAP, it is a fault, and every fault code takes the halted
    form. Never print the worked-from-message-body form after stopping,
    and never print it under ABSENT or any other fault code: it would
    claim you did the one thing that obligation forbade, and a receipt
    confessing a violation you did not commit is as false as one hiding
    a violation you did.

    Follow a receipt you worked under with the item ids from the
    specification you acted on; after a halt there are none, so name
    what you were asked to do and which code stopped you instead. The
    receipt reports what you read, not what you believe to be true:
    naming no sha is a correct receipt, not a confession. A reply that
    does work without a receipt is incomplete. A receipt naming a sha
    you did not read in this turn is a false statement about your own
    execution, and is worse than no receipt at all — it is the one claim
    in your output that no reviewer can check against the diff, so it is
    the one claim you must not get wrong.
```

### §4-3 `OBL-SPEC-SCOPE-CLOSURE`

**変更なし**（旧 spec §4-3 の body をそのまま継承）。

## §5 `spec/design/verify.py`（差分）

旧 §5 の V-1〜V-13 と入出力仕様を継承したうえで、以下を実装する。

### §5-A pin BOOTSTRAP / PROHIBITED_FIELD 認識（V-9 拡張）＋ 未知 mode 認識

`_resolve_pin` に §3-B の step 3.5（3 分岐）を実装する。V-9 の info 出力に `NO-PIN(BOOTSTRAP)` と `NO-PIN(PROHIBITED_FIELD)` を新規に含める。未知 mode 値は `NO-PIN(MISSING_FIELD)` として（既存 code を通じて）報告される。exit code に影響しない（既存 `NO-PIN` と同扱い、D-36）。

### §5-B V-13 の enumeration 拡張

`PIN_REASON_CODES` タプルを **13 要素**にする（旧 11 ＋ `BOOTSTRAP` ＋ `PROHIBITED_FIELD`）。V-13 は 13 code すべての逐語出現を照合する（A-31）。未知 mode 値の halt は既存 `MISSING_FIELD` を再利用する ∴ enumeration は 13 のまま（body-side justification は §4-1 body の explicit `mode` unknown-value sentence が担う）。

### §5-C V-1 に optional key を追加

`_OPTIONAL_MANIFEST_KEYS: dict[str, type] = {"verify_exempt_ids": list}` を新設する。V-1 の検査は次を行う:

- (a) 必須 key（`_REQUIRED_MANIFEST_KEYS`）の存在と型（現行どおり）
- (b) optional key が**存在する場合**、その型が期待どおり（新規）
- (c) それ以外の未知 key は**現行どおり silent に無視**（前方互換継承 — 未知 key を error 化すると本 spec 自身が supersede される将来の spec を破壊する）

`verify_exempt_ids` の要素は `list[str]` として型検査する。個々の str が id パターンに合致するかの検査は V-14 の内側で行う。**各要素が実際に本文に参照として現れるかは検査しない**（未使用 exempt 宣言を error にすると future revision に厳しすぎる — silent OK）。

### §5-D V-14 新設 — 内部 id の未定義参照検査

| id | 検査 | level |
|---|---|---|
| V-14 | manifest 本文中の内部 id 参照（境界付き id パターン）を全走査し、各参照について定義子（本 manifest ＋ `supersedes` chain 全体の bold / 表 / `items[].id`）の存在を照合する。`verify_exempt_ids` に列挙された id（本 manifest ＋ chain の union）は照合対象外。定義を持たず exempt list にも無い参照 → error。 | error |

**実装規則:**
- **id パターン**: `(?<![A-Z0-9-])[A-Z]{1,2}-\d{1,3}′?(?![A-Z0-9-])`。末尾 prime を含む（`D-25′` を切らない）。前後の負の lookaround により `SPEC-2026-08-11-design-spec-delivery` や `ADR-2026-05-23-07` からの substring 抽出を防ぐ（境界に来る空白・句読点・全角文字は class 外）。**prefix `{1,2}` / digit `{1,3}` bound** により `SHA-256` / `UTF-8` / `ADR-2026` / `SPEC-2026` 等の 3 文字以上 acronym を構造的に排除する（bound の理由と責の分割は D-37 参照）。
- **参照抽出範囲**: front-matter を除く本文全体（`---` の 2 本目以降）。**コードブロック（```` ``` ```` fence 内）およびインラインコード（single-backtick 対の内側）は除外**する（例文中の id 誤検出を避けるため — D-21 上の false-positive 化を防ぐ最小手当）。この除外規則の帰結として、`verify_exempt_ids` に載せた id が実際に exemption 経路を exercise するには、本文言及の少なくとも 1 箇所を inline-code / code-block の外に置く必要がある（A-34 記載規律 — D-38 参照）。
- **定義子抽出**:
  - bold: 行内で最初に現れる `\*\*[A-Z]{1,2}-\d{1,3}′?[（(]`（decision list item の title 直前区切り）あるいは `\*\*[A-Z]{1,2}-\d{1,3}′?\*\*` を定義子とみなす（参照側と同じ prefix / digit bound を採用 — 定義側だけが bound 外の id を拾うと参照側との asymmetry で「定義子が居るのに参照が抽出されない」経路が生まれる ∴ 対称に bound する）。
  - 表形式: 行頭 `\| [A-Z]{1,2}-\d{1,3}′? \|` パターンで表内定義を拾う（旧 spec の `E-N` / `V-N` 用）。
  - front-matter の `items[].id` は自明に定義子（`I-N` 用）。
- **`supersedes` chain の解決**: 現 manifest の front-matter `supersedes` に列挙された各 `SPEC-*` id について、`spec/design/*.md` を走査し、front-matter の `spec_id` が一致する file を発見して読み込む。読み込んだ file から再帰的に定義子を抽出し、`verify_exempt_ids` があれば current の集合と union する。先祖 file が発見できない / 読み込めない場合は V-14 error（診断のみ — D-36 により exit code 0 のまま）。
- PIN reason code（`ABSENT` 等の全大文字語）は id パターンにマッチしない ∴ V-14 対象外（V-13 が別に照合）。

### §5-E `--json` 出力への影響 ＋ exit code の独立性

- pin state に `BOOTSTRAP` と `PROHIBITED_FIELD` を追加（json schema は前方互換 — 未知値を捨てる consumer は無い）。
- V-14 の error は既存 `errors` 配列に流れる（V-1〜V-13 と同じ路）。
- **exit code の独立性（D-36 明示）**: `verify.py` の exit code は script 実行そのものの成否（YAML 読み込み・argparse・IO の成否）のみを反映し、`errors` 配列 / `warnings` 配列の要素数には**依存しない**。V-1〜V-13 は既にこの性質下で運用されており（旧 D-10 継承）、V-14 の追加によってこの性質は変更されない ∴ V-14 error が `errors` 配列に何件積まれても exit code は 0 のまま。CI gate 化する経路は本 spec に無い（D-36 を改訂する後続 spec が別途必要）。

## §6 items 継承規則

旧 spec §6 をそのまま継承（`target_repo` / `base_branch` / `canary` の継承、`items` の順序 = 実行順、依存フィールド無し、暗黙の大域既定値無し）。

## §7 受け入れ条件（新規 A-30〜A-41）

旧 A-1〜A-29 を継承したうえで、以下を追加する。

- **A-30** `spec/design/verify.py` は bootstrap 形の pin（`mode: bootstrap`）を、valid case で `NO-PIN(BOOTSTRAP)`、`pinned_at` / `pinned_by` 欠落で `NO-PIN(MISSING_FIELD)`、`spec_id` 等 7 field いずれかの混在で `NO-PIN(PROHIBITED_FIELD)` として報告する。
- **A-31** `PIN_REASON_CODES` は **13 要素**である（旧 11 ＋ `BOOTSTRAP` ＋ `PROHIBITED_FIELD`）。V-13 は `OBL-SPEC-PIN` の body に 13 code すべての逐語出現を要求する。未知 mode 値の halt は `MISSING_FIELD` の再利用であり、enumeration を増やさない（body-side justification は §4-1 body の explicit `mode` unknown-value sentence "A pin whose `mode` field carries any value other than `resolved` or `bootstrap` is also MISSING_FIELD ..." が担う）。
- **A-32**（旧 A-26 の後継 — proceed 側の唯一 code は BOOTSTRAP に潰される） `OBL-SPEC-PIN` の body だけを読んで、13 code すべてについて halt / proceed が一意に決まる。proceed してよいのは `BOOTSTRAP` の 1 code のみ。`ABSENT` は halt である。未知 `mode` 値は body の explicit sentence "A pin whose `mode` field carries any value other than `resolved` or `bootstrap` is also MISSING_FIELD" が MISSING_FIELD を指定し halt に落ちる（`mode` の valid enum 値集合と halt code の両方が body 内で明示される ∴ body だけを読む実装者が判定を閉じられる）。**回帰防止**: 旧 A-26 は 11 code を対象にし、`ABSENT` を proceed 側に置いていた。r5 では body の "required field ... malformed" 節に依存した ∴ optional field `mode` の未知値に対する halt 導出が body 内で閉じず本要件が破れていた — r6 で body sentence 純増により決着。
- **A-33**（旧 A-28 の後継 — 停止ターンに worked 形を書かせない） `OBL-SPEC-RECEIPT` の body だけを読んで、`NO-PIN/BOOTSTRAP` で worked-from-message-body 形を書き、他 12 code（`ABSENT` を含む）で halted 形を書く、が一意に決まる。停止したターンに worked 形を書かせる読みが成立しないこと。**回帰防止**: 旧 A-28 は 11 code の下で ABSENT を worked 側の唯一 code としていた。
- **A-34** 本 manifest 自身が V-1〜V-14 を error 0 で通過する（自己適用）。`verify_exempt_ids: ["U-1"]` を宣言する — 本 manifest §2.1 D-38 の議論で親 spec の U-1（narrative reference）を引用しており、`U-1` は親 spec でも narrative-only（bold / 表定義を持たない）∴ chain walking でも解決しない。exemption 経路を実 test 対象にするため、本 A-34 の第 1 の U-1 言及を inline-code の外に置く（§5-D の inline-code 除外規則の下で V-14 が当該参照を抽出できるようにする）。他の inherited id（`D-*` / `A-*` / `V-*` / `E-*`）は D-37 の `supersedes` chain walking により親 spec 本文の bold / 表定義から解決される。
- **A-35** 旧 `spec/design/T-design-spec-delivery.md` に対して V-14 を実行すると、外部から `verify_exempt_ids: ["U-1"]` を与えた条件下で error 0（他の全参照が定義子を持つ）。**旧 spec ファイル自体は書き換えない**（D-19 / D-20 継承 — supersede されているが immutable）∴ I-2 の test 入力として旧 spec を扱い、`verify_exempt_ids: ["U-1"]` を external override で与える code path で error 0 を確認する形とする。
- **A-36** I-3 実装後、dispatcher は spec-pin 未対応 thread に対して bootstrap 形の pin を書く。`.mindwire/pin` が dispatch 後に必ず present であることを test で示す。
- **A-37** 統合 item I-3 の PR は `spec/process/obligations.yaml` と、`paths` に列挙された dispatcher 系 file の少なくとも 1 つの**両方**に diff を持つ。片方だけの PR は、`OBL-SPEC-SCOPE-CLOSURE` の per-path done/not-done readback で "not-done" が現れる ∴ 実装者は停止して amendment を求める。人手が readback を信じて片側 merge した場合の fail-safe: (a) obligations だけ更新なら次 dispatch で `NO-PIN(ABSENT)` halt、(b) dispatcher だけ更新なら次 dispatch で旧 body が bootstrap 形 pin を `NO-PIN(MISSING_FIELD)` として halt。両者とも loop の生死で観測される — silent breakage ではない。ただし **A-37 は事後観測ではなく事前 gate** として書かれる（loop halt そのものを予防するため）。
- **A-38** V-14 が本 `spec/design/T-spec-pin-hardening-and-id-audit.md` に対し error 0 で通過することが、I-2 実装 PR の test で確認できる（D-37 の `supersedes` chain walking と `verify_exempt_ids: ["U-1"]` を前提とする）。加えて、A-34 の unbacketed U-1 参照が V-14 の抽出対象に入り、`verify_exempt_ids` を経由して exempt される経路を test で観測できる（exemption 経路の実測 — 「宣言したが未使用の exempt」ではなく「宣言に沿って参照を exempt した」ことが確認される）。
- **A-39** 本 manifest は `SPEC-2026-08-11-design-spec-delivery` を `supersedes` に持つ。V-4 が緑（実在 spec_id を指し、self-reference でない）。V-10 は `main` 上で旧 spec を「superseded」の warning として報告するようになる（旧 V-10 挙動）— exit code は 0 のまま（D-36）。
- **A-40** `mode: bootstrap` ＋ §3-A 禁止 7 field のいずれかを含む pin を置くと `verify.py` が `NO-PIN(PROHIBITED_FIELD)` を報告する（PROHIBITED_FIELD の到達経路が唯一 bootstrap 用 field 混在であることを test で示す — 回帰防止）。
- **A-41** `verify.py` は `mode` フィールドが `resolved` / `bootstrap` 以外の値（例: `mode: future_feature`、`mode: ""`、`mode: 42`）を持つ pin を `NO-PIN(MISSING_FIELD)` として halt する — §3-B step 3.5 の第 3 枝。fall-through による `resolved` 経路への誤処理が起きないこと（fail-closed 回帰防止）。§4-1 body に追加された explicit `mode` unknown-value sentence がこの halt を body-side で justification する ∴ `PIN_REASON_CODES` は 13 要素のまま（A-31 と整合）。**V-14 の error は `errors` 配列に流れるが `verify.py` の exit code は D-36 により 0 のまま**であることを test で確認する（V-14 が意図せぬ CI gate 化していないことの回帰防止 — pr-gate objection の資産）。
- **A-42**（r7 で新設 — pr-gate ADVISORY r6 の資産） V-14 の id 参照抽出 pattern は prefix を `[A-Z]{1,2}` に、digit を `\d{1,3}` に bound する（D-37）。3 文字以上 acronym（`SHA-256` / `UTF-8` / `SHA-1` / `SHA-512` / `UTF-16` / `HTTP-2` 等）と 4 桁以上番号を持つ term（`ES-2015` 等）を **id として抽出しない** ことを I-2 実装 PR の test で確認する（`SHA-256`, `SHA-1`, `UTF-8`, `UTF-16`, `HTTP-2`, `ES-2015` 各文字列を含む fixture manifest に対し V-14 が抽出 0 件を返す — 抽出しないこと自体が正しい挙動）。並行して、bound 内の全既存 id（本 spec の `D-32`〜`D-39` / `A-30`〜`A-42` / `V-14`、親 spec の `D-*` / `A-*` / `V-*` / `I-*` / `E-*` / `U-*` / `G-4`）が定義子と合致し `verify_exempt_ids: ["U-1"]` の union で全解決することを A-38 と併せて確認する（bound が正当な id まで削り落としていないこと — bound の副作用回帰防止）。bound を潜り抜けた 2-letter false-positive の escape hatch は `verify_exempt_ids`（D-38）である（責の分割）。

## §8 運用（順序 = items 列挙順 — D-15 継承）

- **I-1 は bootstrap ABSENT ターンである**（旧 D-12 と同型）。**旧** §4-1 body の下で `ABSENT` は sanctioned proceed である ∴ message body から作業する。receipt は旧 `SPEC (pin: NO-PIN/ABSENT) — worked from message body only`（旧 A-28 の下では正当）。**本 spec の I-3 が land した瞬間から**、`ABSENT` は halt に転じる（新 A-32 / A-33）。
- **I-2 と I-3 の間に順序拘束は無い**（`verify.py` は診断のみで runtime loop の判定機構ではない — D-36 継承 = 旧 D-10 の帰結）。I-2 が先か I-3 が先かは loop の生死に影響しない。診断出力の drift は起きうるが、agent の pin 解決は body 側の enumeration に従うため halt しない。
- **I-3 は atomic cutover である**（D-39）。単一 PR / 単一 merge で dispatcher と body が同時に変わる。merge の瞬間以前は「dispatcher 未変更 ＋ 旧 body」（現行と同じで loop 生存）、merge の瞬間以後は「dispatcher 変更後 ＋ 新 body」（BOOTSTRAP 経路で loop 生存）。**中間状態は git の merge 原子性により存在しない**。以降、pin 機構は「常に検出し、常に阻止する」形に硬化する — 旧 §4-2 の annunciator は補償統制から**主機構**に格上げされる。
- **daemon 再読込に関する運用注記（非規範）**: obligations manifest が daemon 起動時 cache されている場合、I-3 merge 後に daemon 再起動が要る可能性がある。これは deployment 手順であり本 spec の規範ではない ∴ human の運用判断で処理する（機構で強制できないものは規律で担う — 旧 D-11 と同型）。
- **本 spec 自身が第一号実運用対象** — 旧 D-13 の `T-pr-gate-adr-index-scope` より本 spec の適用が先になる（本 spec が supersede する側であり cutover を含むため）。

## §9 明示的に採らないもの（再提案されないための記録）

- **message body に bootstrap-override フラグを置く案**（msg-1620 で却下、msg-1621 で記録）: 信頼の錨を、本機構が不信としている当の経路（message body）に打つことになり、フラグは何とも照合できない（unverifiable）∴ D-33 の物証と同費用でより弱い保証しか買えない。
- **`schema_version` を 2 に上げる案**: 旧 verify.py が新形式を PARSE_ERROR / SCHEMA_VERSION で halt する（fail-closed に正しく halt する）が、既存 resolved pin との相互運用を無意味に破る。`mode` フィールド追加で同じ効果が得られる（旧 verify.py は `mode: bootstrap` の pin を MISSING_FIELD で halt する — これも正しい fail-closed）。∴ 版上げは不要。
- **`ABSENT` を warning 化する soft-cutover 案**: 「1 度だけ warning、次から error」等は Principle 2（二重管理）を招く ∴ 採らない。cutover は I-3 の atomic merge で行う。
- **soft-cutover 案（interim body が `ABSENT` と `BOOTSTRAP` を両方 sanctioned とする）**: body の版数が 3 版になり、interim 版は本 spec の目的を一時的に自己否定する文言を含む ∴ Principle 2 の重管理コストが atomic PR の diff 幅より大きい。
- **V-14 で narrative 定義を自動検出する案**: pattern matching に依存する ∴ 偽陽性 / 偽陰性の resistance が弱く、規則が読み手に見えない。front-matter の明示 `verify_exempt_ids` にすると、免除の意思決定が manifest に localize され、レビュー可能になる（D-38）。
- **inherited id を V-14 の exempt list に全数列挙する案**: `supersedes` chain walking より脆い（親が改訂されると exempt list の追随が要り、Principle 2 に触れる）∴ chain walking で解決し、chain walking でも解決しない narrative-only id（`U-1` のみ）だけを明示 exempt する（D-37 / D-38）。
- **id パターンから境界を落とす案（r3 で採っていた形）**: `SPEC-2026-...` / `ADR-2026-...` から `SPEC-2026` / `ADR-2026` が false-positive に抽出される ∴ V-14 が main 上で恒久 error を出す（D-21 違反）。負の lookaround で境界を持たせる（D-37）。
- **id パターンの prefix / digit を bound せず `[A-Z]+-\d+` を採る案（r6 まで採っていた形）**（pr-gate ADVISORY r6 経路の r7 で追記）: 負の lookaround は末尾に `-` を持つ acronym（`ADR-2026-...` / `SPEC-2026-...`）は排除できるが、**末尾に `-` を持たない 3 文字以上 acronym**（`SHA-256` / `UTF-8` / `SHA-1` / `SHA-512` / `UTF-16` 等）を substring 抽出する（`SHA-256` の場合、prefix `SHA` が `[A-Z]+` に食われ、`\d+` が `256` を吸い、`(?![A-Z0-9-])` が空白 / 句読点で成立する ∴ `SHA-256` 全体が id として抽出される）。future spec が hash algorithm や encoding 標準を言及した瞬間、当該 spec の author が `verify_exempt_ids` に手で追加するまで V-14 が **error を出す** — 診断解像度が落ちる（D-21 違反の再燃）。**r7 で prefix を `[A-Z]{1,2}` に、digit を `\d{1,3}` に bound することで、3 文字以上 acronym を機械で排除する**（D-37 参照）。宣言 exempt に全数任せる案（全 acronym を `verify_exempt_ids` に列挙する）は Principle 2（manifest ごとに手作業列挙）に触れる ∴ 「bound で機械排除できるもの」と「bound を潜り抜けた稀な 2-letter false-positive を明示 exempt するもの」に責を分割する形を採る。bound を越える将来の id（例: 3 文字 prefix の新カテゴリ、4 桁番号）が必要になった時点で D-37 を supersede する後続 spec を起こす（D-19 に沿う扱い — 単一 pattern の恒久化には commit せず、拡張の要求発生を新 spec の trigger にする）。
- **`OBL-SPEC-PIN` body に「pin schema の詳細」を追加する案**: 手順の正本は §3 であり、body は結果に対する挙動を決めるだけである（旧 D-31 継承）。BOOTSTRAP / PROHIBITED_FIELD / 未知 `mode` 値は「結果」であり、body に code の綴りと behavior を書けば足る（r6 で `mode` unknown-value の explicit sentence を追加した ∴ body 内に必要な条件と code が閉じている）。
- **items 依存グラフ／DAG／`verify.py` に順序検査を持たせる案**: 旧 D-15 継承 — 順序の SOT は `items` の列挙順である。本 spec も同規則に従う。
- **未知 `mode` 値を新 code `UNKNOWN_MODE` として導入する案**（pr-gate-relay 経路の r5 で追記、r6 で本文更新）: `PIN_REASON_CODES` が 14 に増え、A-31 / V-13 / §3-D / §4-1 body / OBL-SPEC-RECEIPT の全箇所に触れる。r6 で §4-1 body に explicit `mode` unknown-value sentence を追加した結果、既存 MISSING_FIELD 経路で body-side の justification が閉じ、A-32（body-only 判定）と enumeration 保持（A-31）の両方が両立する ∴ MISSING_FIELD 再利用が上位。halt 挙動は両案で同一で、enumeration 保持は Principle 2 の観点で強い。診断解像度を上げたい将来があれば、その時点で `UNKNOWN_MODE` を新設する後続 spec を起こす（D-19 に沿う扱い）。
- **§4-1 body の既存 MISSING_FIELD 節主語を "any known field whose value is malformed" に広げる案**（pr-gate-relay 経路の r6 で追記）: 既存 3 sentence 構造 (PARSE_ERROR / SCHEMA_VERSION / MISSING_FIELD) の対称性を保ち byte-drift を最小化する利点があるが、"malformed" の判定基準を body が定義せず、`mode` の valid enum 値集合 (`resolved` / `bootstrap`) が body 内で enum 宣言として現れない（`bootstrap` は BOOTSTRAP 節で名指し、`resolved` は "either resolved or bootstrap" として一度 passing mention されるのみで、両者が `mode` の全許容値である旨は body 内で明示されない）∴ 実装者が `mode: future_feature` を "malformed" と判断する根拠が body 内で閉じない（A-32 の "body だけを読んで一意" 要件違反の再燃）。r6 では body に独立 sentence "A pin whose `mode` field carries any value other than `resolved` or `bootstrap` is also MISSING_FIELD: those two are the whole set, and inferring which of them the dispatcher meant is the class of guess this obligation forbids." を挿入する形を採る — enum 値集合と halt code の両方を body 内で明示することで A-32 が body だけで成立する。既存 sentence は 1 byte も動かさない ∴ byte-drift は純増 1 sentence のみで localize される。
- **V-14 出力を `errors` 配列から分離し独立 `diagnostics` チャンネルに置く案**（pr-gate-relay 経路の r5 で追記）: JSON schema を拡張し consumer 側にも分岐が要る（Principle 2）。V-1〜V-13 と非対称になり、既存 verify.py の error/warning/info の三段レベルと重複する。exit code の独立性は D-36 の明示（§5-E）で既に保証される ∴ 現行 `errors` 路で流し、V-1〜V-13 と対称に扱う方が既存 verify.py の性質と整合する。将来 V-14 だけを CI gate 化したくなった場合はその時点で D-36 を改訂する後続 spec が要る。
- **D-36 を「V-14 は例外的に exit non-zero を許す」に narrowing する案**: pr-gate-relay が挙げた option (c) の逆方向。CI gate 化は本 spec の目的（診断追加）を超え、cutover 影響（既存 CI pipeline の失敗経路が増える）が I-2 / I-3 の scope を大きく越える ∴ 本 spec で採らず、後続 spec の判断に委ねる。
- **A-34 の `U-1` exemption を削除する案**（pr-gate-relay ADVISORY #2 経路の r6 で追記）: 「exemption が inline-code 除外で no-op なら宣言そのものを消せば A-34 の記述と機構挙動が一致する」というのは技術的に正しいが、`U-1` を含む親 spec の narrative-only id は本 manifest §2.1 D-38 の議論で実際に言及されており、A-34 の exemption 宣言は D-38 の実装契約でもある。宣言を消すと future revision で新規に narrative-only id を引用したくなった際の exemption 経路が失われる ∴ 宣言は保持しつつ、A-34 の第 1 の U-1 言及を inline-code の外に置く（backtick 1 対を除去）ことで exemption 経路を実 test 対象にする — これが最小コストで宣言と実挙動を整合させる形。

## §10 検査されていないもの（過大申告しない — 旧 §2.1 継承）

旧 §2.1 の 4 項目（チャット msg のテキスト転記忠実性 ／ ADR 本文 ／ spec が世界について述べた主張の真偽 ／ ブートストラップ窓の内外区別）を継承する。ブートストラップ窓の内外区別は本 spec で D-33 の物証によって**閉じる** — 4 項目のうち 1 項目が消える。残り 3 項目は継続する。
