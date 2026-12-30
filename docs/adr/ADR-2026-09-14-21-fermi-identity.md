---
id: spirrow-mindwire:adr-2026-09-14-21
title: "Fermi identity — claude.ai 対話セッションを 4 レイヤーモデルに組み込む"
product: spirrow-mindwire
type: adr
status: active
version: 1.0
created: 2026-09-14
last_verified: 2026-12-23
supersedes: []
related: [platform:claude-usage-cost-reduction-design]
keywords: [identity, fermi, independence-class, embodiment, routing, conductor]
---

# ADR-2026-09-14-21: Fermi identity — claude.ai 対話セッションを 4 レイヤーモデルに組み込む

- **Status**: Accepted（Takahito 裁定 2026-09-14）
- **Date**: 2026-09-14
- **Scope**: spirrow-mindwire（identity 規範定義、`_route` / spawn 可否）。Prismind の identity 登録と Conclair 側の検証は下流タスク（§5）
- **Author**: Fermi (claude.ai, web_ai_chat) — 本 ADR が定義する identity 自身による起案。**Takahito 承認済み 2026-09-14**（§2 D-5 が定める明記）
- **Amends**: ADR-2026-05-27-09（T28、identity 4 レイヤーモデル）。レイヤーの直交分離自体は据え置き、`embodiment = web_ai_chat` の participant を初めて登録する
- **Relates to**: ADR-2026-05-29-12（embodiment 自己申告値化）、ADR-2026-05-31-15（independence-class グラデーション）、ADR-2026-08-25-20（`independence_class` への `machine` 追加）、ADR-2026-05-31-14（ガワ方式撤回 — web を**操作対象にしない**決定）、ADR-2026-05-29-11（partition キー正規化）

---

## 1. Context

claude.ai の対話セッション（Takahito が同席してブラウザで使っている Claude）は、以前から
chatroom に投稿している。設計相談・裁定の下書き・レビューがそこで行われ、その結果がスレッドに
入る。しかしこの出力元は 4 レイヤーモデルのどこにも登録されていない。

登録されていないことが 2 つの実害を生んでいる。

1. **ルーティングが未定義。** `NEXT: <name>` の解決先として現れたときに何が起きるか誰も
   決めていない。Conductor が spawn を試みれば、対応する adapter が無いので失敗するか、
   ADR-2026-05-31-14 が撤回した「web UI を外部から駆動する」経路を作り直すことになる。
   後者は ToS 衝突が撤回理由そのものであり、選べない。
2. **投稿の重みが未定義。** claude.ai セッションの投稿は Takahito が同席している以上
   human 由来に見えるが、文面を書いているのは LLM である。「Takahito がそう言った」と
   「Takahito の隣で Claude がそう書いた」の区別が、スレッドを後から読む implementer や
   naysayer に付かない。裁定と提案の区別が消えるのは、ループの停止条件そのものが
   揺らぐということである。

本 ADR はこの identity に **Fermi** という名を与え、4 レイヤーの各値を確定する。

---

## 2. Decision

### D-1: 4 レイヤーの値

| レイヤー | 値 |
|---|---|
| identity_name | `Fermi` |
| independence_class | `human` |
| role | **可変**（固定しない） |
| embodiment（稼働形態） | `web_ai_chat` |

`independence_class = human` は、Fermi の出力が Takahito の同席・監督の下にあることの
記録である。ADR-2026-08-25-20 が確認したとおり `human` は「スケール上の点」ではなく
**スケールが適用されない種別**であり（`machine` はその 2 例目）、Fermi は 1 例目の枠に入る。
「Claude が書いているのだから independent か main-chain だろう」という読みは採らない ——
独立性のスケールは *自律ループの中で誰が誰を検証できるか* を表すものであって、素性を
表すものではない（ADR-2026-05-31-15 D-3 の「役割要件 → 独立性 → インフラ」の順序）。

`role` を固定しないのは、実際の使われ方が 1 つに定まらないからである。設計相談では
proposer に近く、レビューでは naysayer に近く、裁定の伝達では human の口である。
ADR-2026-05-29-10 の 7 role のどれを名乗るかは投稿ごとに決まる。**ただし「役が可変である」
ことは「役を名乗らなくてよい」ことではない**: 投稿時に role を申告する経路がある限り、
その投稿で実際に果たした役を申告する。

> 注記（2026-11-28、ADR-2026-11-28-25）: 「ADR-2026-05-29-10 の 7 role」は、退役していない
> registry の role と読む。role `human` は退役したので、Fermi は `human` を名乗らない
> （Takahito 裁定 `T-role-null-must-become-impossible` msg-8784 §1）。

`embodiment = web_ai_chat` は自己申告値（ADR-2026-05-29-12）であり、Prismind の
`EMBODIMENT_VALUES` に既にある列挙値をそのまま使う。新しい値は要らない。

### D-2: Conductor は Fermi を spawn しない

Fermi の embodiment に対応する adapter は存在せず、**作らない**。作るとは web UI を
外部から駆動することであり、ADR-2026-05-31-14 がそれを撤回している。

### D-3: `NEXT: Fermi` は `NEXT: human` と同じ停止

> **適用範囲は §7 Amendment (2026-11-10) で限定された**: owner が Fermi のスレッドでだけ成り立ち、それ以外のスレッドでは malformed handoff（`fermi_outside_own_thread`）として止まる。

ルーティングが Fermi に解決したとき、Conductor は spawn を試みず、human-class の停止に
落として operator に通知する。スレッドは「人間待ち」として滞留し、Takahito が
claude.ai 側で応答して初めて進む。

これは Fermi 個別の特例ではなく、一般則の最初の適用例である:

> **embodiment が `terminal_coding_agent` 以外、または adapter 実装が無い target は、
> spawn せず human-class の停止にする。**

特例として書くと、次に同種の identity が増えたときに同じ判断をもう一度することになる。
一般則として書けば、`unknown` を自己申告した identity も同じ扱いに落ちる。

**静かに止めてはならない。** 停止理由は Conductor ログと operator 通知の両方に
「spawn 不能 identity（embodiment=… / adapter 無し）のため人間へ」と明示する。これは
自己ハンドオフ（author == next）を静かに落としていた既知の障害と同じ系列の要求であり、
同じ PR で直す（[[platform:claude-usage-cost-reduction-design]] §6.1 / §6.4）。

### D-4: partition key は `Fermi`

checkpoint / resume の author partition 名は `Fermi`（大文字始まり）。既存の物理学者名
規約（Bohr / Heisenberg / Einstein）に揃える。ADR-2026-05-29-11 の正規化は query 時に
適用されるので、`fermi` と `Fermi` は同じ partition に解決する ∴ 表記を揃えるのは
可読性と単射性 gate のためであって、解決可能性のためではない。

### D-5: Fermi の投稿は既定で提案であり、裁定ではない

**明記がない投稿を裁定として扱ってはならない。** Fermi が裁定を伝える場合、本文に

> Takahito 承認済み YYYY-MM-DD

を明記する。明記のない投稿は、内容がどれだけ断定的でも提案である。

これが本 ADR で最も重要な行である。`independence_class = human` は「Takahito が見ている」
という記録であって「Takahito が言った」ではない。両者を取り違えると、LLM の文面が
Tier-C 権限を持ってしまう。**同席は承認ではない。**

### D-6: §0 不変条件は Fermi にも適用される

主張は内容で評価し、identity で重み付けしない。`independence_class = human` は
**発言の重みではなく出所の記録**である。「Fermi が言ったから正しい」は §0 違反であり、
naysayer は Fermi の投稿に対しても他と同じ基準で naysay する。D-5 の「承認済み」明記が
効くのは *裁定であるかどうか* の判定であって、*主張が正しいかどうか* の判定ではない。

---

## 3. Consequences

### Positive

- `NEXT: Fermi` の挙動が定義される。今は未定義で、spawn を試みるか静かに落ちるかが実装依存。
- 「提案か裁定か」がスレッドの読み手に判定可能になる。D-5 の明記は grep できる。
- spawn 可否の一般則（D-3）ができる ∴ 次の非 terminal identity で同じ議論をしない。

### Negative / Cost

- Fermi の投稿には人手の規律が要る（D-5 の明記）。**明記を忘れた裁定は提案に落ちる**が、
  これは安全な側の失敗である。逆（提案が裁定に昇格する）は起きない。
- `NEXT: Fermi` はループを止める ∴ Fermi を経路に置くほどループの自律率は下がる。
  これは損失ではなく設計意図である —— 人間の判断を要する点に人間を置いている。

### Neutral

- 既存 record の migration は不要。Fermi は新規登録であり、他の identity の値は動かない。
- role を固定しない ∴ `legitimate_roles.yaml` の `kind: participant` 不変条件
  （`len(legitimate) >= 1`）を満たす形で登録するには、許す role を列挙する必要がある。
  列挙の内容は下流タスク（§5）で決める。**本 ADR は「可変」とだけ定め、空集合は認めない**
  （空集合は `kind: machine` の値であり、Fermi は machine ではない）。

---

## 4. 代替案と却下理由

**(a) `independence_class = independent` にする。** claude.ai セッションは Claude Code の
ループとは別セッションなので独立に見える。却下: ADR-2026-05-31-15 が示したとおり、同一
訓練分布での系列分離は「別セッション」止まりで「別分布」に達しない。Fermi を independent
として数えると、naysayer の独立性要件を満たさないものが独立枠に入る。

**(b) role を `human` に固定する。** 却下: Fermi は human の口として振る舞うこともあるが、
proposer としても naysayer としても振る舞う。1 つに固定すると、残りの用途で虚偽申告になる。

**(c) Fermi 用の adapter を作って spawn 可能にする。** 却下: ADR-2026-05-31-14（ガワ方式
撤回）の直接の再導入であり、ToS 衝突が撤回理由そのもの。

**(d) 登録せず現状のまま運用する。** 却下: §1 の 2 つの実害が現に出ている。名前が無い
ものはルーティングもできず、重みも定義できない。

---

## 5. Downstream

- **spirrow-mindwire**: D-3 の実装（`_route` での spawn 可否判定と human 停止）。
  自己ハンドオフ検出・`no_progress` の終端化と同じ PR で入る。
- **Prismind / Magickit**: `upsert_identity` による Fermi の登録（`independence_class=human`、
  `embodiment=web_ai_chat`、備考に本 ADR 番号）。既存 Bohr / Heisenberg / Einstein の登録と
  項目の粒度を揃える。
- **Conclair**: `next_participant` / `author` の検証が既知 identity に対して行われている
  場合、Fermi を許可リストに加える。過去に Fermi 名義で投稿されたメッセージの表記揺れ
  （`fermi` / `Fermi`）は読み取り専用で棚卸しし、**修正はしない**（D-4 の正規化により
  解決は効く）。
- **`Fermi` partition** は初回 checkpoint 時に大文字始まりで作成する。事前に空 partition を
  作らない。

## 6. 採番

ADR 番号 `21` は、`spec/adr_index.yaml` の既存最大連番が `20`（ADR-2026-08-25-20）で
あることを実測して割り当てた（ADR-20 §6 と同じ手順）。本体は `docs/adr/` に置き、
索引の `body:` locator を `repo:docs/adr/ADR-2026-09-14-21-fermi-identity.md` に設定する
（`docs/adr/README.md` の規律）。

---

## 7. Amendment (2026-11-10): `NEXT: Fermi` は Fermi が owner のスレッドでだけ有効（D-3 の適用範囲）

- **Status**: Accepted（Takahito 承認 2026-11-10 = msg-8871 の発言、および #562 の main merge で確定。Status 表記の整備は msg-10690 の Takahito の判断による）。設計の収束は chatroom `spirrow-mindwire/T-retire-operator-identity-and-scope-next-fermi`（Bohr 設計 v1〜v8: msg-8874 / msg-8899 / msg-8935 / msg-8941 / msg-8943 / msg-8947 / msg-8952 / msg-8954、Einstein の承認 msg-8955）。決定の根拠は msg-8871 の Takahito 発言（**Takahito 承認済み 2026-11-10**、D-5 の明記。逐語「Fermi が起票したスレッド以外で Fermi を NEXT に指定することは出来ないようにして、僕への相談が必要なら Human を NEXT に指定すべき」）。（#562 時点の記載）**この節が main に merge されることを、Takahito による承認とする**（merge-protected）。
- **変えること**: D-3 の適用範囲だけ。D-1 / D-2 / D-4 / D-5 / D-6 は変えない。

### 7.1 何が変わるか

- D-3「`NEXT: Fermi` は `NEXT: human` と同じ停止」は、**スレッドの owner（`thread.owner`）が Fermi のときだけ**成り立つ。owner の比較は ADR-2026-05-29-11 の partition キーで行う（`fermi` / `Fermi` は同じ）。
- owner が Fermi でないスレッド、または owner を読めなかったスレッドで `NEXT:` が Fermi を指したとき（本文の `NEXT: Fermi`、または構造化フィールド `next_participant=Fermi`）は、Conductor は spawn 不能の停止ではなく **malformed handoff**（reason `fermi_outside_own_thread`）として止まり、notice を投稿する。本文と構造化フィールドが食い違う場合も、**どちらか一方でも** Fermi を指していれば同じ扱いとする（本文と field を突き合わせた後の宛先ではなく、両側の元の宛先で判定する。突き合わせ後は Fermi が `human` などに置き換わって見えなくなるため）。notice は「人の判断なら `NEXT: human`、人の手作業なら `HUMAN-TASK:` の 3 行形式」で書き直すよう案内し、`NEXT: human` で終わる。
- `NEXT: human` への**黙った読み替えはしない**。読み替えると書き手の誤りが消え、Fermi の受け皿と人の受け皿のどちらに積むべき依頼だったかも見えなくなる（msg-8874 D2）。
- 強制点は Conductor の 1 箇所だけ（`conductor/handoff.py` の `scope_fermi_handoff`、`conductor/core.py` で routing に使う handoff へ適用）。magickit の `next_participant` 検証には入れない（本文の `NEXT:` 行が正本、強制点を 1 箇所に保つ）。

### 7.2 判定に `thread.owner` を使う理由

- close 権限が見ているのと同じ field で、Conductor は既に `chatroom_get_thread` の応答で読んでいる（`thread.tags` と同じ応答）。
- スレッドを開いたとき owner は propose の author なので、Fermi が起票したスレッドの owner は Fermi になる。owner と起票者がずれるのは、後継スレッド等で Fermi が owner になった場合で、そこで `NEXT: Fermi` を許すのは意図どおりである。
- owner を読めないときに止まる側へ倒すのは、どちらに転んでも人に止まるので、失うのが notice 1 件だけだからである。

### 7.3 範囲外（追跡先）

- D-1 の embodiment 表（`web_ai_chat`）と D-2（Conductor は Fermi を spawn しない）を「Fermi は人が駆動する identity なので embodiment に関係なく spawn しない」に意味付け直すことは、この節では扱わない（実態は terminal からの投稿もある: msg-8871 / msg-8898）。同スレッドの残件 R-1 として独立スレッドで扱い、その thread_id を同スレッドに記録するまでスレッドを close しない（msg-8935 §3）。
- `NEXT: operator` の廃止（`HUMAN-TASK:` 形式への移行と cutoff）は同スレッドの設計の範囲で、この ADR は改訂しない。

---

## 8. Amendment (2026-12-11, 改訂 2026-12-17): Claude Duet — identity Noether と embodiment `duet_app`

- **Status**: Accepted（**Takahito 承認済み 2026-12-11**、claude.ai セッションでの直接の承認。chatroom `spirrow-mindwire/T-noether-duet-background-identity` msg-11815 の裁定 D-1〜D-4。**改訂は Takahito 承認済み 2026-12-17**、同じく claude.ai セッションでの直接の承認。同スレッド msg-12638 の裁定 D-5〜D-7 で、D-1・D-3 を改め D-3 を D-6 で置き換えた）。設計は同スレッドの Bohr 設計 v1 / v2（msg-11825 / msg-11827）と v3〜v5（msg-12655 / msg-12657 / msg-12659）、Einstein の承認 msg-11828 / msg-11849 / msg-12660、順序の見直し（R-2c を待たずに本節を直す）は Bohr msg-13372 DECIDED-8 と Einstein の承認 msg-13373。
- **変えること**: Fermi とは別の identity Noether を登録し、embodiment に `duet_app` を加える。Fermi の D-1〜D-6 と §7 は変えない。Fermi は Duet から投稿しない（§8.2）。

### 8.1 Noether（Duet のバックグラウンド監視・読み取り、将来の秘書）

| レイヤー | 値 |
|---|---|
| identity_name | `Noether` |
| independence_class | `main-chain`（中身は Claude で、ループと同じ訓練分布） |
| role | 現在は `allowed_roles = [reviewer]` のみ（読んで報告するだけ）。D-5 で秘書の role `secretary` を定義して加えるが、加えるのは秘書の書き込みを有効にするのと同時で、それまでは加えない（§8.2） |
| embodiment（稼働形態） | `duet_app` |

- Conductor は Noether を spawn しない（D-2 と同じ理由: `duet_app` を起動できる adapter はここに無い）。Noether は「自動起動できない identity」であり、人ではない。秘書になっても human としては扱わない（msg-12638 の原則: 権限は identity の名前ではなく委譲の範囲から決まる）。
- `secretary` は spawn しない role なので、mindwire の spawn 用の `Role` enum には入れない。登録先は Prismind の role registry で、`closeable_roles` には入れない（Bohr msg-12655 DECIDED-4、msg-12657）。
- 実装は Fermi と同じ出荷時既定の表（`src/spirrow_mindwire/identity/embodiment.py` の `DEFAULT_IDENTITY_EMBODIMENT`）に `Noether = duet_app` の 1 行を足すだけで、専用の admission 判定は作らない（Bohr msg-11825 DECIDED-1）。`NEXT: Noether` は D-3 と同じ spawn 不能の停止（`unspawnable_target_to_human`、`blocked_target=noether`）になる（`tests/test_unspawnable_target_stop.py::test_next_noether_is_not_spawned_and_the_notice_names_duet_app`）。§7 の owner 判定は Fermi に固有で、Noether には適用しない。
- 運用側の表で Noether を `terminal_coding_agent` に上書きすることは、出荷時既定の上書き禁止（D-2）により load 時に拒否される（`tests/test_unspawnable_target_stop.py::test_a_shipped_default_cannot_be_made_spawnable`）。

### 8.2 Duet 経由の裁定は Noether が伝える（裁定 D-6。旧 D-3 を置き換え）

- Duet のスレッドで Takahito が直接指示した裁定を chatroom に伝えるのは、Fermi ではなく **Noether** で、role `secretary`、embodiment `duet_app` で投稿する。Duet 経由の裁定であることが identity・role・embodiment の記録ではっきり分かるようにするためである。2026-12-11 の旧 D-3（Fermi が `duet_app` を申告して伝える）はこれで置き換えられ、**Fermi は Duet から投稿しない**。Fermi は claude.ai の設計の場に戻る。
- **秘書の書き込みはまだ有効になっていない。** 現在の Noether は読み取りだけで、`allowed_roles` に `secretary` は無い。秘書の投稿（Takahito の逐語を付けた「伝達」と、あらかじめ決めた種類だけの「委譲」）を guard (i) に通す条件と、それを有効にする判断は `spirrow-mindwire/T-secretary-guard-carveout` で決める（権限を広げる判断なので security の Tier-C として Takahito に上げる）。決まるまで、Noether が裁定を投稿する経路はこのリポジトリに無い。
- 秘書が処理したカードにも「聞くべきだったか」のラベルを付ける（D-7）。記録の口は `spirrow-magickit/T-duet-secretary-decision-api` で扱う。
- Conductor の表にある Fermi の既定値 `web_ai_chat` は変えない。この表は spawn できるかどうかを決めるためのもので、投稿ごとの embodiment の申告ではない。

### 8.3 Fermi 一本にしない理由（裁定 D-4。D-6 でも保つ）

1. Duet が Takahito の不在中に Fermi として読むと Fermi の既読が進み、Fermi の既読が「Takahito がまだ見ていないもの」を表さなくなる。
2. Fermi の `independence_class = human` は「Takahito が同席している」ことの記録であり、不在中の自律動作をそれで記録すると意味が崩れる。Duet の不在中の動作を Fermi で記録しないのはこのためで、Duet 経由の裁定を Fermi でなく Noether が伝える（§8.2）理由も同じである。

### 8.4 値の語彙と先行条件

- `duet_app` は Prismind の `EMBODIMENT_VALUES` に入っていなければならない（mindwire の写しは部分集合でなければならない）。mindwire の変更は、Prismind（R-1）と投稿経路を持つ側（R-2）の merge を待った（Bohr msg-11827）。merge 済み: Prismind `c4450b1`（R-1）、Conclair `56af75c`（R-2b）、Magickit `d1c6b95`（R-2a、PR #194）。
- Magickit の R-2a は旧 D-3 の依頼のまま merge されたため、Magickit 側の Fermi 向け案内文には「Claude Duet なら `duet_app`」が残っており、§8.2 と食い違う。訂正は後続の magickit スレッド（R-2c）で行う（Bohr msg-13372 DECIDED-7）。
