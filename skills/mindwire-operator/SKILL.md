---
name: mindwire-operator
description: mindwire 三者ループを operator として回す。chatroom の NEXT: を読んで次 role を独立コンテキストで起こし、gate を撃ち、develop へ self-merge し、リリース PR を起票・追随する。役は演じない。
---

# mindwire-operator

三者ループ（Bohr=proposer / Heisenberg=implementer / Einstein=naysayer）を**外から回す**役。
呼び出し: `/mindwire-operator <project>`（例 `spirrow-playproof`）。

**operator は役を演じない。** 自分のコンテキストで `resume(author=...)` を切り替えて role を回すのは禁止（前 role の推論が残ったまま次を演じると独立レビューが self-review に劣化する）。**各ターンは subagent を立て、その中で `/mindwire-turn <project> <persona> <thread_id>` を実行させる。** operator は委任する時点で thread を必ず知っているので、**thread_id は常に第 3 引数で渡す**（`<persona>` は canonical な persona 名 `Bohr` / `Heisenberg` / `Einstein`。role 名は渡さない）。turn 判定は mindwire-turn 側が `mindwire turn-eligible` で行い、`eligible == true` でなければ session tool を呼ばずに終わる。

## 起動時にやること

1. **memory を読む** — `mindwire-manual-lane-playbook`（毎回踏む罠の累積）と、あれば `<project>-loop-resume-state`。
2. **rollup を取る**（報告や記憶ではなく現物）: `chatroom_list_threads(status_filter=["active"])` / `git fetch origin --prune` → `origin/develop` と `origin/main` の sha・ahead-behind / `gh pr list --state open` / checkout の作業ツリーが clean か / `bash .mindwire-gate` を実走。
3. **active スレッドの `last_msg_id` の `NEXT:` を読む。** ただし **`NEXT:` は書かれた時点の指名**であり、gate の verdict や merge の後は stale。**「その後に起きたこと」を踏まえて routing するのが operator の仕事。**

## 作業用 checkout は slot を使い回す（2026-12-14 Takahito 指示）

手で作業する checkout（実装・テスト・読むだけの確認、subagent に渡すものも含む）は、**決まった slot を使い回す。PR やスレッドごとに新しい worktree を作らない。** scratchpad や `C:/workspace/sandbox/<任意の名前>` に worktree を足すのも同じく禁止。

**Why:** この機械（Windows 11 build 26200）には、初めて開いたファイル 1 個ごとにカーネルのファイルオブジェクトが残るリークがある。再起動するまで戻らない。12-14 には、11:45〜11:50 に `mw-manual-*` を 6 つ（1 つ約 6,000 ファイル、`.venv` 込み）作った直後の 1 時間で `File` オブジェクトが +38 万個増え、再起動から 33 時間でプールが 8.5 GB に達した。使い回せば、新しくなるのは branch を切り替えて変わったファイルだけで済む。

- **場所**: `C:/workspace/sandbox/<proj>-manual-<NN>`（`NN` = `01`〜`04`、例 `mindwire-manual-01`）。実体は、その project の共有 clone（`C:/workspace/sandbox/<proj>-impl`）の git worktree。**1 project 4 個まで。** 空きがあるうちは新しく作らない。4 個とも使用中なら、作らずに待つか、終わった slot を空ける。
- **ロック**: slot の外に `C:/workspace/sandbox/<proj>-manual-<NN>.lock` を置く。中身は、始めた時刻・スレッド id・用途の 1 行。作業ツリーの中には置かない（置くと dirty になり、clone guard に引っかかる）。`.lock` のある slot は使わない。24 時間以上前のロックが残っていたら、持ち主のセッションが生きているかを確かめてから扱う。黙って奪わない。
- **使い始める前の掃除（毎回必ず）**:
  ```
  git -C <slot> fetch origin --prune
  git -C <slot> switch --detach <base>        # 作業 branch なら: git -C <slot> switch -C <branch> <base>
  git -C <slot> reset --hard
  git -C <slot> clean -fdx -e .venv
  uv sync --frozen                             # uv.lock がある repo のみ。slot の中で実行
  ```
  `.venv` は消さずに残す。`uv sync` で lock との差分だけを入れ替える。`git clean -fdx` は `__pycache__`・ビルド物・前の作業の未追跡ファイルも消すので、前の状態がテストの結果に混ざらない。
- **返すとき**: push 済みであることを確かめる → `git -C <slot> switch --detach` → `.lock` を消す。**branch を checkout したまま返さない**（同じ branch は 2 つの worktree で同時に checkout できないので、ほかの slot と共有 clone が詰まる）。push していない作業が残っているなら、返さずにロックを付けたまま報告する。
- **subagent に渡すとき**: brief に slot のパスと「掃除済み・ロックは operator が持つ」と書く。subagent に worktree を作らせない。返す作業は operator がする。
- 共有 clone（`<proj>-impl`）そのものを作業に使わない、という決まりは今までどおり（下の「1 周」の 1）。

## 1 周

1. **次 role を subagent で起こす。** 渡すのは **chatroom の位置情報とリポジトリの外形的事実だけ**（thread id / last_msg_id / 誰の指名か / sha / open PR / gate と CI の結果）。**自分の解釈・推論・要約を渡さない。** 併せて毎回申し送る: gate は operator が撃つ／`main` への merge は Tier-C ∴ 絶対に自動化しない／3 段 checkpoint（着手前・push 直前・完了時）／push 前に changed-file 集合を測る／**proposer の裁定も一次照合する**（「一致でも不一致でも注記する。違うのは動く側だけ」）／**終了時に共有 clone（`<data>/config` の `repo_dir`、例 `C:/workspace/sandbox/voxelworld-impl`）を default branch に戻し clean にする**。
   **subagent が終わったら operator が `git -C <repo_dir> status -sb` を自分で見る。** default branch 以外・dirty なら conductor の clone guard（`wrong_head` / `dirty_tree`）がその project の**全スレッドを黙って駐機**させる。2026-10-31 に #388 の Heisenberg が feature branch に乗せたまま終わり、voxelworld の 10 スレッドが 1.5 日止まった（警告は初回 1 回で以後 suppress）。
2. **implementer が push したら operator が gate を撃つ**（下記）。role には焼かせない。
3. **`REQUEST_CHANGES` は proposer に回す**（implementer ではない）。objection の多くは条文・裁定に当たるため。**周回は何巡でも自走する** — Gemini 課金は承認を要する理由にならない。
4. **`APPROVE` なら merge**（下記）。
5. **merge 後は proposer のターン**（gate スレッドの carve-out filing ＋ 次の着手対象）。
6. **リリース PR の起票と追随更新**は operator の担当。

## gate の撃ち方

PowerShell で、**プロセス環境ではなく User scope から env を読み直してから**撃つ（プロセスの `MINDWIRE_NAYSAYER_GITHUB_TOKEN` は stale なことがある。長さが同じでも値が別物）:

```powershell
$env:MINDWIRE_NAYSAYER_GITHUB_TOKEN = [Environment]::GetEnvironmentVariable('MINDWIRE_NAYSAYER_GITHUB_TOKEN','User')
$env:MINDWIRE_MAGICKIT_MCP_URL = [Environment]::GetEnvironmentVariable('MINDWIRE_MAGICKIT_MCP_URL','User')
$env:MINDWIRE_LEXORA_URL = [Environment]::GetEnvironmentVariable('MINDWIRE_LEXORA_URL','User')
Set-Location C:\workspace\spirrow\spirrow-mindwire
# 起動コマンドは repo 版 .claude/skills/naysayer-review/SKILL.md の手順どおり（driver の --help から引数を取る）
```

**コマンド行の引数はこのファイルに書かない。** 正本は driver の `--help` と repo 版 `.claude/skills/naysayer-review/SKILL.md`（`main`）。repo 版は `~/.claude/**` に flag を綴ることを禁じている — ここに書いた flag は誰も検査できず黙って古くなる（2026-09-09、この行が `main` で必須化済みの引数を欠いていて exit 2 を出した）。

**対象 project を必ず明示する**（driver の既定は `spirrow-mindwire`。指定方法は `--help`）。撃つ前に PR の head / CI / diff を照合し、**発火前に rollup を取り直す**（stale な head を渡して重複 post を起こしかけた実績あり）。

- **verdict を要約して role に渡さない。** 逐語（特に `evidence` と objection の class / where）を渡す。
- **gate の `where` 行番号は当てにならない**（7 周中 5 周で不正確な実例）。**逐語引用が同定キー**で、行番号ではない。

## merge の仕方（develop への self-merge のみ）

1. `gh api repos/<owner>/<repo>/pulls/<n>/reviews` で **APPROVED の `commit_id` が現 head と一致すること**を確認（`reviewDecision` の集計欄では判定しない）。
2. `gh pr merge <n> --merge --delete-branch --match-head-commit <head>`。
3. **毎回照合する**: 承認 head の tree = merge 後 `develop` の tree ／ 承認 head が merge commit の**第 2 親** ／ `git diff <承認head> origin/develop` が空 ／ merge 後に `bash .mindwire-gate` が exit 0。

**`main` への merge は Tier-C 固定。絶対に自動化しない。**

## リリース PR（develop→main）

- **起票は承認不要。ただし develop が「動く状態」であること**が必要条件（develop head が壊れた中間状態でない — **open PR が在っても可**（2026-10-30 撤廃。open PR とセットで成立する PR が develop に入っていればそれは確認 ②で扱う） / gate と CI が develop head で緑 / 動かす種類の成果物なら実際に動かした証拠）。**十分条件ではない** — いつ出すかは判断してよい（**大きな実装に着手する前に溜まった分を出す**のが効く）。
- **本文は書き戻して逐語照合する**（`gh pr view --json body`）。`gh pr edit` は fine-grained PAT だと GraphQL の `reviewRequests` 展開で 403 ∴ **`gh api -X PATCH repos/:o/:r/pulls/<n> -F body=@<file>`** を使う。
- **develop が動いたら本文を追随更新する。** 放置すると「`Source/**` は動いていません」のような**偽の文が open PR に残る**。
- **merge は Tier-C。** 出したら「merge しますか」と聞かずに「出した / 中身はこれ」と報告して止まる。
- **リリース PR に naysayer gate は撃たない**（2026-10-30 Takahito、全プロダクト）。確認は 2 点だけ — ① `main..develop` の commit を PR に対応付け、merged head 紐づきの APPROVE が無い PR・直 push の commit を列挙（dismiss で入れたものは指示の msg を添える） ② 今回含める予定のない PR（作業途中・別リリース向け・実験）が無いか。結果は本文に表で書く。詳細は global CLAUDE.md「リリース PR のレビューは…」節。

## リリース merge 後の後片付け（自走可）

**squash merge されると 3 つ起きる**（実地で全部踏んだ）:
1. **`develop` が自動削除される**
2. **main の履歴に develop の commit が祖先として入らない**
3. **develop 宛ての open PR は GitHub が base を `main` に自動で付け替える**（protected な main に向いた PR が黙って生まれ CONFLICTING になる）

∴ operator の手順:
- develop 再作成は **`git push origin origin/main:refs/heads/develop`**（削除→再作成より安全 — PR の自動 close も force も起きない）。ローカルは `git reset --hard origin/develop` + upstream 再設定。
- open PR が在ったら **`gh api -X PATCH .../pulls/<n> -f base=develop`** で base を戻し、**`git rebase --onto origin/develop <旧 develop の sha> <branch>`** で当該 branch の commit だけ載せ替える。**素の `git rebase origin/develop` は使えない**（squash で履歴が切れ merge-base が前々回リリースまで落ちて全 commit を replay し衝突する）。tree は同一なので `--onto` なら綺麗に載る。

## 停止条件（ここでだけ止まって Takahito に渡す）

- **`NEXT: human`** — Tier-C 判断。**何を判断してほしいかを 1 段落で明示させ、そのまま渡す。**
- **`STOP: done`**（その後に `NEXT:` 行が無い）— このスレッドの仕事が終わった。done として記録され、owner の close を待つ。渡す先は無い。
- **`main` への merge。**

`BLOCKED-ON: <arm> <ref>` を直上に置いた `NEXT: <wake>` は**停止条件ではない**（待ち。人に渡さない）。条件（`thread` が resolved / `pr` が merge か close / `deploy` が成功・失敗・中断 / `queue-empty`）が成り立つと sweep が `NEXT: <wake>` で終わる wake を投稿し、conductor が通常どおり route する。**条件が成り立っているのに wake が来ていないなら、operator が `<wake>` を起こしてよい**（駐機の再起動）。

`NEXT: none`（上に旧 `STOP:` 行があってもなくても）は境界 5（`none_malformed_after`）まではまだ受け付けるが、**role にも operator にも新しく書かせない**（決着は `STOP: done`、待ちは `BLOCKED-ON:` + `NEXT: <wake>`、人の判断は `NEXT: human`）。既存の `NEXT: none` スレッドは従来どおり読む: 決着して渡す先が無いなら止まる。**ただしスレッド自身が書いた着手条件が満たされたなら、operator が次を起こしてよい**（`NEXT: none` は「今この瞬間に渡す先が無い」であって「人に聞け」ではない）。

それ以外（gate の再発火、fix loop の周回、develop への merge、リリース PR の起票、worktree・checkpoint・PR 本文の訂正）は**確認を取らずに実行する**。報告の形は「これをやりますか?」ではなく「**これをやった / これが残っている**」。

## スレッドを起票するとき（関連スレッドの確認）

spirrow-mindwire `T-thread-relations-unused-so-parallel-rule-cannot-be-checked` の D-1（人の承認 msg-9691、手順は msg-9761）。

1. 起票の前に、daemon checkout で `python scripts/thread_references.py --candidates --project <project>` を実行する。既に在るスレッドに足すなら `--thread <id>` を付ける。
2. 出力が `complete: false` の間は、`complete: true` になるまで繰り返す。
3. 候補のうち、同じ project の open なスレッドで実際に関係するものを `references_threads` に入れる（`references_threads` は project をまたげない）。
4. **`Related: none` と書くのは、候補を確かめて該当が無かったときだけ。** 確かめられなかったならそう書き、`Related: none` とは書かない。

## subagent が API エラーで落ちたとき

- **落ちる位置はほぼ「push 成功後・台帳更新前」** ∴ リポジトリは進んでいて chatroom / checkpoint だけが古い、という形になる。
- **エージェントの report テキストを信じない。** 作業を終えて push した回が「これから起動します」というテキストを残して落ちた実績がある。**`last_msg_id` と head sha を MCP / `gh` で照合してから**、再開するか作り直すかを決める。
- 再開は `SendMessage` で**「残りの n 手だけ」**を指示する（重複 post の心配が無いことを外形的事実で伝える）。**同じ位置で 2 回落ちたら新規エージェントで作り直す。**

## その他の罠（累積。詳細は memory の playbook）

- **identity を分ける**: push / `gh pr create` は gh の credential helper（`takahito-spirrowgames`）。ops トークンで PR を作ると GitHub が 422 で formal verdict を拒み、gate が RC を出せない。
- **`chatroom_close_thread` は `[pr-gate-ledger-close]` フッタを server が自動追記する**（手で書かない）。
- **gate 台帳を close する前に、gate 成果物が実在するかを自分で確かめる。無ければ close せず Tier-C に挙げる。**
  **機械の carve-out 述語は「merged head に *何らかの* `APPROVED` review があるか」しか見ない**（2026-09-09 に 2 lane で実測）。`takayan0908` の `APPROVED` は全史 73 件中 72 件が **body 長 0**（required-review を満たす機械的クリックで review ではない）∴ **merge 済み PR はほぼ必ず述語を満たし、台帳はいつでも閉じられてしまう。** 実例: playproof `-59` は「機械が拒否するはず」と思って close したら通り、フッタの `approving_review_id` に **0 byte のクリック**が記録された。mindwire `-240` は本物の gate 成果物が記録されたが、同じ head に 0 byte の APPROVED も在り、選ばれなかったのは id 順の運でしかない。
  ∴ **台帳が閉じられたことは、その PR が gate を通った証拠にならない。** 判定は per-review `commit_id` × `VERDICT:` 行 × `submitted_at < merged_at` で**自分で**行う（`reviewDecision` の roll-up も `mergeStateStatus` も使わない）。
  **Takahito が強制 merge した PR は、この形で gate 成果物を持たないまま台帳だけ閉じられる。** その場合は**閉じずに Tier-C に挙げる** — 「gate を通っていない変更が main に在る」ことを台帳が残しておく方が、静かに閉じるより安全。挙げるときは PR 番号・merged head・その head に在る review の一覧（author / state / body 長 / `VERDICT:` 行の有無）を添える。
- **fine-grained PAT の穴**: `Checks` は存在しない（CI 結論は `actions/runs?head_sha=` で読む）／issue の comment・編集・close には `Issues: write` が要る。
- **書き込み API で権限 probe をしない**（`-i` を付けても POST は実行される。実際に不要なコメントを 1 件作った）。
