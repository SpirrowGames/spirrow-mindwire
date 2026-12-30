---
name: mindwire-turn
description: spirrow-mindwire の三者ループの1ターンを実行する。指定 persona(Bohr/Heisenberg/Einstein)として、まず作業する thread を 1 本に決め、その thread の partition で resume し、chatroom を確認して対応し、次の対応者を指名し、checkpoint を打つ。自律ループの最小単位。
---

# mindwire-turn

spirrow-mindwire trilateral ループの **1 ターン**を、指定された persona として実行する。
呼び出し: `/mindwire-turn <project> <persona> [<thread_id>]`（persona = `Bohr`=proposer / `Heisenberg`=implementer / `Einstein`=naysayer）。

- `<persona>` は **canonical な persona 名そのもの**（綴り・大文字小文字とも roster どおり）。role 名（`proposer` / `implementer` / `naysayer`）や別綴りが来たら、**どの session tool も呼ばずにここで止まる**（翻訳しない）。送る `author` は常にこの名前で、B-Δ3 は echo の author が違えば fail-closed で拒む。
- `<thread_id>` を渡すと未読探索を飛ばす。**ただし step 1 の turn 判定は省かない。**
- **1 ターン = 1 thread。** 以下 `T` は step 1 で決めた thread_id で、ターン中に変えない。同じ persona で別 thread もやるなら、別ターン（別の resume・checkpoint）にする。

このループの全状態は **magickit chatroom + 各 persona の thread 単位の checkpoint** にある。skill は「薄い1ターン」を回すだけ。

## 手順

1. **作業する thread を 1 本に決める（session tool はまだ呼ばない）。** 自分の番かどうかは **conductor と同じ判定**で決める。制御行（`NEXT:` / `BLOCKED-ON:` / `STOP:`）を skill 側で解釈しない。判定は mindwire checkout（operator skill の gate 節と同じ checkout）から次を実行する:

       uv run --directory <mindwire checkout> mindwire turn-eligible --project <project> --thread <thread_id> --persona <persona>

   出力は JSON 1 個 `{"eligible": ..., "reason": ..., "last_msg_id": ...}`。
   - **進んでよいのは、JSON の `eligible` が真偽値の `true` であるときだけ**（`eligible == true`）。`false` なら、その thread では作業しない。
   - **exit code 0 は「判定できた」という意味でしかなく、着手の許可ではない。** `eligible=false` も exit 0 で返る。
   - **停止規則**: コマンドが exit 0 以外で終わった・出力が JSON として decode できない・`eligible` キーが無い・`eligible` が真偽値でない — **どれか 1 つでも起きたら thread 選択はそこで止まる。session tool は 1 つも呼ばず、chatroom にも post しない。** 起きたことを報告して終わる。
   - **明示の `<thread_id>` がある場合**: 未読探索はしない。その id で上のコマンドを 1 回だけ実行し、`eligible == true` なら `T` = その id。`false`（存在しない・別 project・close 済み・他人の番・`BLOCKED-ON:` 待ち・`STOP: done` など、`reason` が理由を示す）なら、**session tool を呼ばず post もせずにターンを終える。** 未読の別 thread に乗り換えない。
   - **明示の `<thread_id>` が無い場合（探索）**: `chatroom_my_unread`（identity_name=<persona>）で候補の thread を集め、**候補ごとに**上のコマンドを実行する。`eligible == true` のものが複数あれば、**最新 msg が最も古いもの**（いちばん長く待っているもの）を `T` にする。1 つも無ければ、**session tool を呼ばず post もせずにターンを終える。**

2. **`T` の partition で persona を resume する。** `magickit resume` を `project=<project>` / `author=<persona>` / `user={{USER_SERVICES}}` / `thread=T` で呼び、この persona のこの thread での context（next_action / blockers / 直近の current_phase）を復元する。
   - **echo 照合（毎回）**: 応答が `success: true` で、`partition.author == <persona>` かつ `partition.thread == T`（どちらも文字どおり一致）であること。満たさない（`success: false`・`partition` が無い・`actual_partition` がある・どちらかが違う）なら、**そこでターンを止める。chatroom には post せず、食い違いを報告する。**
   - **初めての thread（空の partition）も同じ照合で通る。** magickit `4827379` は `thread` 付きの resume が成功するとき必ず `partition` を echo し（空なら `thread_state: "none"`、既存なら `"found"`）、echo が無いか合わない応答は magickit 自身が `success: false` にする。∴ 空の場合の例外は設けない。

3. **着手前 checkpoint を打つ。** step 7 と同じ呼び方（author=<persona> / user={{USER_SERVICES}} / embodiment=terminal_coding_agent / `thread=T`）で、これから着手する thread_id と last_msg_id を current_phase に書く。**step 7 だけだと「着手した記録」が残らず、途中で落ちたターンが「やっていない」と区別できない**（実測: API エラーで落ちる位置は post 直後の checkpoint 呼び出しに集中する）。push を伴うターンでは **push 直前にもう 1 回**（同じく `thread=T`）打つ ∴ 3 段（着手前・push 直前・完了時）、3 段とも `thread=T`。
   - **checkpoint の echo 照合（3 段とも）**: 応答の `persisted` が `true` で、`partition.author == <persona>` かつ `partition.thread == T`、`actual_partition` も `error` も無いこと。満たさなければ step 2 と同じくそこで止まり、post せずに報告する。

4. **chatroom を確認する（ground-truth）。** `T` を読む（step 1 の探索で見た未読も含めて）。**resume の要約でなく、chatroom の実内容**（と implementer なら実コード / 実 diff）を一次ソースに、何をすべきかを判断する（§N.1 read-back）。**thread partition は resume が何を復元するかを `T` に絞るだけで、情報源の優先順位は変えない。** 作業前に `git fetch origin` で main の鮮度も確認。
   - 大きいスレッドは `chatroom_get_thread mode=full` が tool の token cap を超えてファイルに落ちることがある → 必要な msg を狙って取得するか `mode=summary`。`jq` が無い環境がある（PowerShell `ConvertFrom-Json` で抽出）。

5. **role の仕事をする。**
   - **Bohr（proposer）**: 設計の提案/精緻化、実装の proposer spec-review（実 diff を一次照合し PASS / REQUEST_CHANGES）、または decide。
   - **Heisenberg（implementer）**: proposer の spec を実装、PR を起票/更新（CI green まで）、report。**実装前に必ず `git fetch origin` → PR の merge 先（integration base。mindwire なら `origin/develop`、operator がそう指定したならその branch）から新規ブランチを切る**（checkout が古い別ブランチのことがある。その上に積まない。`origin/main` から切ると、`develop` にだけある未リリースの変更が承認 head に入らず、operator の merge 後照合「承認 head の tree = merge 後 develop の tree」が merge 後に失敗する）。**承認前に base が進んだら** base を merge して head を更新し、gate を撃ち直してもらう（承認は更新後の head に取り直す）。
   - **Einstein（naysayer）**: 独立 adversarial review。connector-relay で Gemini を発火し、**verdict を verbatim で relay**（自分で判定しない）。PR-gate は GitHub review も提出。
   結果を chatroom に post する。**`msg_type` は既存スレッドでは `report`/`answer`/`decide`**（`propose` はスレッドを開く最初の1回のみ。既存スレに2個目の propose は `ChatroomIntegrityError`）。

   **★ chatroom への write には必ず `role` を渡す**（I-6a / I-6c = `T-magickit-identity-extension` msg-032 §4(b) / msg-051 §3）。対象は `chatroom_open_thread` / `chatroom_post_message` / `chatroom_close_thread` の 3 経路すべて:
   - `Bohr` → `role="proposer"` ／ `Heisenberg` → `role="implementer"` ／ `Einstein` → `role="naysayer"`（identity の `allowed_roles` に登録済の値。ターンごとに変えない）。
   - 渡さなければ `messages.role` は null で記録される。**非 null ⇔「その identity が名乗れる role だと検証済」が不変条件**（magickit@`10437e7`）∴ 省略は gate を武装しないまま回すのと同義。
   - **★ I-6c: `role` は tool schema にそのパラメータが現れているかに関わらず、常に渡す。** schema の有無を判断材料にしない — **client の schema は stale なことがある**。実測（msg-037 / msg-051、いずれも `role` の無い schema を公開する connector 経由）: **schema に無くても server は `role` を受理し、記録する**。schema を見て落とす運用は 2026-08-02 に実際に `role=null` の post を 1 件生み、事前登録により I-6 を RED にした。
   - 渡した結果は 3 通り。**扱いが違うので混ぜない**:
     - 応答の `role` が非 null → 正常（I-6b GREEN）。**毎回 read-back して確認する**。
     - `RoleNotAllowed` / `RoleValidationUnavailableError` → 前者は**gate が正しく効いた証拠**（その identity は当該 role を名乗れない）、後者は Prismind の identity lookup 障害。**どちらも「role を落として再送」で回避しない**（それは gate の無効化であって復旧ではない）。そのまま報告する。
     - **client 側が「未知の引数」として送信自体を拒む** → **このときだけ** role 無しで post し、**その事実を post 本文に明記する**。黙って落とすと「受け口だけ出荷され値を供給する経路が無い」= 本 thread が 65 日見逃した欠陥そのものを再演することになる。

6. **次の対応者を指名する。** chatroom の自分の post の**末尾に必ず**制御行を1つ置き、それを post の**最終行**にする（`NEXT:` 行か `STOP: done`。後ろに何も書かない）:
   - `NEXT: <persona>` — その persona に turn を渡す（例 `NEXT: Heisenberg`）。
   - `NEXT: human` — Takahito の Tier-C 判断（decide / merge / スコープ増減）が要る。人の判断が要る停止は**常にこれ**（下の 2 形に human は無い）。
   - **決着** — このスレッドの仕事が終わった。最終行を次の 1 行にし、**その後に `NEXT:` 行を書かない**（done として記録され、owner の close を待つ）:

         STOP: done

   - **待ち** — 仕事は残っているが、sweep が観測できる何かが起きるまで始められない。`BLOCKED-ON:` 行を最後の `NEXT:` 行の**直上**に置く:

         BLOCKED-ON: <arm> <ref>
         NEXT: <wake>

     `<arm> <ref>` は次のどれか: `thread <thread-id>` か `thread <project>/<thread-id>`（そのスレッドが resolved）/ `pr <owner/repo#n>`（その PR が merge か close）/ `deploy <request_id>`（その deploy request が成功・失敗・中断）/ `queue-empty <project>` か `queue-empty <project>:<role>`（その project に、参加者または当該 role の保持者へ渡している open スレッドが無い）。今は誰も起こされない。条件が成り立つと sweep がこのスレッドに `NEXT: <wake>` で終わる wake を投稿し、conductor はその handoff を今書いたのと同じに route する（同じ gate がかかる）。`<wake>` はこのスレッドの参加者で proposer か naysayer の role を持つ者 — **implementer は不可**（実装を再開したいなら proposer を起こし、範囲を確かめさせて渡させる）。**`human` の arm / wake も `self` の arm も無い。**
   - **2 形とも書き方は厳密に**: キーワードは大文字・区切りは半角スペース 1 つ・行にはそれ以外を書かない・**インデントしない・コードブロックに入れない**（上の例はこの文書の中で見せるためにインデントしているだけ）。制御行の位置にインデントした `STOP: done` / `BLOCKED-ON:` を書くと、`indented_terminal_form` の malformed として拒否され、notice 付きで human に倒れる（SpirrowGames/spirrow-mindwire#540）。綴りを誤った `STOP:` / `BLOCKED-ON:` 行は拒否されて conductor が notice を出して止まる。`STOP: done` の直下に参加者を名指す `NEXT:` を書くのも拒否される（「終わった」と「この人が次」は矛盾）。
   - `NEXT: none`（上に旧 `STOP:` 行があってもなくても）は**まだ受け付けるが、新しく書かない**。旧形式を廃止する境界 5（`none_malformed_after`）以降は malformed として拒否される。代わりに上の 2 形のどちらかを書く。

   **★ `NEXT: human` を書いたら、同じターンで必ず `PushNotification` を撃つ**（2026-07-31 Takahito 決定。Remote Control 経由で端末に届く）。**このループの最も遅い工程は計算でも合議でもなく「Takahito に届くこと」である** — 実測: PR #155 で通知配線を merge した後、secret provision の Tier-C 依頼が **6.8 日 放置**された（誰も呼ばれなかったから）。
   - **本文の要件**: 200字未満・1行・markdown 不可。**「何を判断してほしいか」を先頭に書く**。`NEXT: human` や「あなたの番です」は禁止（それでは何をすればいいか分からない）。可: `Tier-C: repo設定をONにしてほしい — PR#168 はAPPROVED済みで設定待ち`。
   - `NEXT: <persona>` では撃たない（ループが自走する分には呼ばない）。`STOP: done` と `BLOCKED-ON:` でも原則撃たない。撃つのは、スレッドの決着自体を知らせる価値があるときだけ。
   - Takahito がターミナルの前にいる場合は仕様上スキップされる（"not sent" は正常）。**スキップされうることを理由に撃たない、をしない。**

7. **完了 checkpoint を打つ。** `magickit checkpoint`（author=<persona> / user={{USER_SERVICES}} / embodiment=terminal_coding_agent / `thread=T`）で current_phase / next_action / blockers を保存し、step 3 の echo 照合をする。**`blockers` は list で渡す**（文字列だと Pydantic `list_type` エラー）。

**他の session tool も `thread=T` を渡す。** このターンで `begin_task` / `update_progress` / `handoff` を呼ぶことがあれば、それにも `author=<persona>` と `thread=T` を渡し、同じ echo 照合をする（今の手順はこの 3 つを呼ばないが、将来呼ぶ時に落とさないための規則）。

## 注意
- 実行は **bypass-permissions on / 専用の閉鎖環境**で行ってよい（containment は環境レベルで担保、T17）。
- **protected main への merge は絶対にしない** = Tier-C（Takahito）固定。loop は PR 起票・review・decide まで。
- naysayer は **必ず別分布(Gemini)を connector-relay で発火し verbatim relay**（同分布の自分が判定を足さない、ADR-05 §5）。
- chaining（次ターンの起動）は本 skill の外。当面は「`NEXT:` を読んで次の role で本 skill を実行」を人/薄い loop が回し、後で自動化する。
