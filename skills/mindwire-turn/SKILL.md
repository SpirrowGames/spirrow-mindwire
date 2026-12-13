---
name: mindwire-turn
description: spirrow-mindwire の三者ループの1ターンを実行する。指定 role(Bohr/Heisenberg/Einstein)を resume し、chatroom を確認して対応し、次の対応者を指名し、checkpoint を打つ。自律ループの最小単位。
---

# mindwire-turn

spirrow-mindwire trilateral ループの **1 ターン**を、指定された role として実行する。
呼び出し: `/mindwire-turn <project> <role>`（role = `Bohr`=proposer / `Heisenberg`=implementer / `Einstein`=naysayer）。

このループの全状態は **magickit chatroom + 各 persona の checkpoint** にある。skill は「薄い1ターン」を回すだけ。

## 手順

1. **persona を resume する。** `magickit resume` を `project=<project>` / `author=<role>` / `user={{USER_SERVICES}}` で呼び、この persona の context（next_action / blockers / 直近の current_phase）を復元する。

2. **着手前 checkpoint を打つ。** step 6 と同じ呼び方（author=<role> / user={{USER_SERVICES}} / embodiment=terminal_coding_agent）で、これから着手する thread_id と last_msg_id を current_phase に書く。**step 6 だけだと「着手した記録」が残らず、途中で落ちたターンが「やっていない」と区別できない**（実測: API エラーで落ちる位置は post 直後の checkpoint 呼び出しに集中する）。push を伴うターンでは **push 直前にもう 1 回**打つ ∴ 3 段（着手前・push 直前・完了時）。

3. **chatroom を確認する（ground-truth）。** `chatroom_my_unread`（identity_name=<role>）→ 関連スレッドを読む。**resume の要約でなく、chatroom の実内容**（と implementer なら実コード / 実 diff）を一次ソースに、いま自分の番か・何をすべきかを判断する（§N.1 read-back）。作業前に `git fetch origin` で main の鮮度も確認。
   - 大きいスレッドは `chatroom_get_thread mode=full` が tool の token cap を超えてファイルに落ちることがある → 必要な msg を狙って取得するか `mode=summary`。`jq` が無い環境がある（PowerShell `ConvertFrom-Json` で抽出）。

4. **role の仕事をする。**
   - **Bohr（proposer）**: 設計の提案/精緻化、実装の proposer spec-review（実 diff を一次照合し PASS / REQUEST_CHANGES）、または decide。
   - **Heisenberg（implementer）**: proposer の spec を実装、PR を起票/更新（CI green まで）、report。**実装前に必ず `git fetch origin` → `origin/main` から新規ブランチを切る**（checkout が古い別ブランチのことがある。その上に積まない）。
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

5. **次の対応者を指名する。** chatroom の自分の post の**末尾に必ず**制御行を1つ置き、それを post の**最終行**にする（`NEXT:` 行か `STOP: done`。後ろに何も書かない）:
   - `NEXT: <role>` — その role に turn を渡す（例 `NEXT: Heisenberg`）。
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
   - `NEXT: <role>` では撃たない（ループが自走する分には呼ばない）。`STOP: done` と `BLOCKED-ON:` でも原則撃たない。撃つのは、スレッドの決着自体を知らせる価値があるときだけ。
   - Takahito がターミナルの前にいる場合は仕様上スキップされる（"not sent" は正常）。**スキップされうることを理由に撃たない、をしない。**

6. **完了 checkpoint を打つ。** `magickit checkpoint`（author=<role> / user={{USER_SERVICES}} / embodiment=terminal_coding_agent）で current_phase / next_action / blockers を保存する。**`blockers` は list で渡す**（文字列だと Pydantic `list_type` エラー）。

## 注意
- 実行は **bypass-permissions on / 専用の閉鎖環境**で行ってよい（containment は環境レベルで担保、T17）。
- **protected main への merge は絶対にしない** = Tier-C（Takahito）固定。loop は PR 起票・review・decide まで。
- naysayer は **必ず別分布(Gemini)を connector-relay で発火し verbatim relay**（同分布の自分が判定を足さない、ADR-05 §5）。
- chaining（次ターンの起動）は本 skill の外。当面は「`NEXT:` を読んで次の role で本 skill を実行」を人/薄い loop が回し、後で自動化する。
