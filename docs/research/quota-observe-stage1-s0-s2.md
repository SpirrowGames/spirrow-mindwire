# 段階 1（残り枠の観測）— S0 / S1 / S2 の調査結果

Thread: spirrow-mindwire/T-quota-aware-backend-swap-claude-codex（設計の合意: Bohr msg-12338 / msg-12340 / msg-12342、Einstein の Round 4 で異議なし）

この文書は、設計で「実装の前に確かめる」と決めた S0〜S2 の結果です。
コードはまだ書いていません。設計の取り決め（A2 / Obj-1-18）どおり、
PR の構成はこの結果を固めてから決めます。調べた範囲は、このリポジトリ
（spirrow-mindwire、`origin/develop` fea02a84）と、ローカルに入っている
`claude_agent_sdk` 0.1.77 のソースだけです。Lexora と Magickit のリポジトリ、
実機のログは読めていません。読めなかったものは「未確認」と書きます。

## S0: 役と経路ごとの課金主体と枠

2 回目のターン（2026-12-15、Bohr msg-12345 §4 の依頼）で、実装役のターンを動かす機械から確かめ直しました。
読んだのは、環境変数の値の種類（中身は出さない）、`claude auth status` の `authMethod` / `subscriptionType` の欄、
Lexora の `/stats/costs/recent?limit=500`（2026-12-14T01:49Z〜2026-12-15T04:15Z の 500 行）の
`tier` / `backend` / `endpoint` / `cost_usd` の集計だけです。資格情報ファイルの中身とトークンは読んでいません。

| 役 / 経路 | 推論の経路 | 課金主体と枠 | 状態 |
|---|---|---|---|
| Heisenberg（implementer） | `MINDWIRE_IMPLEMENTER_BASE_URL` は `api.anthropic.com` を指している（Lexora ではない）。投稿の source marker も `route=api.anthropic.com`（msg-12344）。Lexora の 500 行に Claude 系の行は 1 行も無い | 実行機の `claude auth status`: `authMethod=claude.ai`、`subscriptionType=max` | **確認済み: Max サブスク枠**（この機械のこのユーザーで） |
| Bohr（proposer） | `claude_code_sdk.py` は `ANTHROPIC_BASE_URL` を設定しない（source marker `route=unset`）。資格情報ファイルで認証 | 同じ機械なら上と同じ Max サブスク枠。Bohr のターンが同じ機械・同じユーザーで動くかは、このターンからは確かめていない | 一部確認 |
| Einstein（naysayer） | Lexora 経由、`tier=naysayer` / `backend=codex`（363 行、`/v1/chat/completions` と `/v1/messages`） | 363 行すべて `pricing_known=1` かつ `cost_usd=0`。従量課金ではなく、サブスク（ChatGPT Pro）枠と整合する | **確認済み（間接）: 従量課金ではない** |
| Lexora の他の tier | `light`（136 行、cost 0）、`frontier`（1 行、cost > 0） | `frontier` は従量。今回の観測対象の枠ではない | 対象外 |
| Takahito の手動 Claude Code | 範囲外の端末 | Max サブスク枠（Fermi msg-12250 §5） | 設計で C2 を範囲外にした（Obj-1-7） |
| claude.ai | — | Max サブスク枠（アカウント単位） | 観測口なし |

**結論:** 実装役（と、同じ機械で動くなら提案役）は Max サブスク枠を直接使っており、
Lexora の API 課金ではありません。1 回目のターンで「Lexora 経由」と書いたのは、
`implementer.py` の docstring から読んだもので、実際の設定とは違っていました（訂正）。
したがって Fermi msg-12250 §1 の「Claude の使用率でループ本体を入れ替える」前提は成り立ちます。
`quota_target` は `claude-max-main`（実装役の C1）と `codex-pro-main`（Codex の rollout）に対応づけられます。
Bohr のターンの機械とユーザーは未確認なので、Bohr の C1 は確認できるまで集計から外します（Obj-1-1）。

## S1: SDK から rate-limit のイベントが届くか

`claude_agent_sdk` 0.1.77 のソースで確認した事実:

- メッセージ型 `RateLimitEvent`（`rate_limit_info: RateLimitInfo`, `uuid`, `session_id`）がある。
  CLI の `rate_limit_event` を解析したもの（`_internal/message_parser.py`）。
- `RateLimitInfo` の項目: `status`（`allowed` / `allowed_warning` / `rejected`）、
  `resets_at`（Unix 秒）、`rate_limit_type`（`five_hour` / `seven_day` / `seven_day_opus` /
  `seven_day_sonnet` / `overage`）、`utilization`、`raw`。
- `utilization` の単位: SDK の docstring は "Fraction of the rate limit consumed (0.0 - 1.0)"。
  ただし SDK は CLI の `utilization` をそのまま渡しているだけ（`info.get("utilization")`）で、
  CLI 側の値の作り方は読めていません。設計（Obj-5-4）どおり、CLI 側か既知の表示との照合で
  確定するまで、C1 の使用率は集計に入れません。
- docstring: "The CLI emits this whenever the rate limit status **transitions**"。
  つまり毎ターン届く保証はない。状態が変わったときだけ。
- イベント自体に時刻の項目は無い。設計（Obj-5-3）で、C1 は `observed_at=null`、受け取った時刻は
  `received_at` に別に持ち、正式な集計と 70% の目安の判定から外すと決めた。
- このリポジトリの `claude_code/session.py` はすでに `RateLimitEvent` を `raw_messages` に
  残している（読み捨てていない）。

**結論:**

1. C1 は「届いたときだけ値がある」読み取り口です。状態が `allowed` のまま動かない間は
   1 件も来ない可能性があります。日報の「観測できた時間」は、その分だけ小さく出ます
   （Obj-1-4 の区間集計でそのまま欠測として見えるので、設計の変更は要りません）。
2. 実際に `utilization` が埋まって届くかは、実機のターンで確かめるまで未確認です
   （anthropics/claude-code#45133 の件もある）。この調査ではネットワークに出ていません。
3. Heisenberg のターンは Max サブスク枠を直接使う（S0）ので、届く値は `claude-max-main` の枠です。
   ただし C1 は元の時刻を持たないため、正式な集計ではなく予備調査として扱います（Obj-5-3）。

## S2: 既存の Magickit への書き込み経路（ADR-18）

S2 は、確かめ終えたことと、まだ確かめていないことを分けて書きます（Einstein Round 5 A1、Obj-5-7）。

- **確認済み（配置と既存の経路）:** 既存の時系列の書き込み口は無い。Codex の auth.json がある機械と
  Magickit の機械は同じ（{{HOST_SERVICES}}）。
- **未確認（新しい経路が使えるか）:** Magickit のサービスユーザーが既存の権限のまま Codex のセッション
  ログを読めるか、そのログが実際にあるか（Obj-5-1）。外から呼べる読み書きの口を、既存の認証で主体ごとに
  認可できるか（Obj-5-2）。どちらも {{HOST_SERVICES}} の上でしか確かめられず、実装役のターンを動かす
  機械からは届きません。PR A の子スレッドで、有効化の前提として確かめます。

- このリポジトリが Magickit に書く経路は chatroom MCP（`MINDWIRE_MAGICKIT_MCP_URL`、
  `magickit/client.py` の `McpToolCaller`）です。使っている書き込みツールは
  `chatroom_post_message` と ledger のノート追記などで、**時系列の観測値を入れるツールは無い**。
- したがって `quota_samples` のテーブルと、それに書き込む MCP ツールは
  **spirrow-magickit リポジトリ側の新規実装**です。このリポジトリの PR だけでは段階 1 は完結しません。
- 新しい書き込みツールを足すことは、書き込む主体（各実行機の mindwire）を増やすものではありません
  （同じ MCP の同じ資格で呼ぶ）。ただし Magickit 側で、そのツールをどの役に許すかの決定が要ります。
  読み取り用ツールは作らない（Obj-1-7）ので、エージェントからの読み取り主体は増えません。
- ADR-2026-06-04-18 の本文（`docs/adr/ADR-2026-06-04-18-mindwire-deploy-topology-magickit-reachability.md`
  D-5）では、自律ループから Magickit への経路は「tailnet-direct + narrow ACL」で、ACL は
  「{{HOST_LOOP}} のみに narrow grant」と書かれています。naysayer 用に Codex の auth.json を置いている
  機械（Fermi msg-12250 §4）は、このリポジトリのコミット時チェック（conventions §3.1 の infra-registry）
  によると {{HOST_SERVICES}} です。Magickit（`{{IP_SERVICES}}:8117`、`docs/deploy.md`）と同じ機械なので、
  **Codex の収集器はそこで動かせば loopback で Magickit に届き、ADR-18 の ACL を広げずに済みます。**
  逆に、収集器を {{HOST_SERVICES}} と {{HOST_LOOP}} 以外の機械で動かすと ACL の外になり、Tier-C の
  `security` の件になります。設計の Obj-1-7（今の経路で届かない機械からは書かない）に沿って、
  収集器を置く場所は {{HOST_SERVICES}} に限ります。Claude 側の C1 の送信は、ターンを動かす
  {{HOST_LOOP}} から今の経路で行います。

## 決まった分け方（Bohr msg-12345 / msg-12347、Einstein Round 6 で異議なし）

| PR | リポジトリ | 中身 |
|---|---|---|
| A | spirrow-magickit（子スレッド） | `quota_samples` テーブル（一意制約 `(quota_target, window, event_hash)`、`received_at` 列を含む）。Codex の rollout ログを読む収集ジョブ（Magickit のプロセスの中から書く。外から呼べる書き込み口は作らない。15 分ごと、最新値だけ、最終更新 8 日以内のファイルだけ、書きかけの行は読まない、ロックで重複実行を防ぐ、1 回の実行に時間の上限、走査したファイル数・バイト数・時間をログに出す）。外から呼べる口（C1 の書き込み、日報と Conductor の読み取り）は、既存の認証で主体ごとに認可でき、許可しない既存のクライアントを拒否できると確かめた場合だけ作る。テスト: 2 枠の同時登録と再収集、書きかけの行、再起動、保存項目の許可制、設定が無いときに何も動かないこと、収集の障害が Magickit の本来の処理を止めず遅らせないこと |
| B | spirrow-mindwire | C1（`observed_at=null`、`received_at`、`five_hour` と `seven_day` だけ、使用率は単位が確定するまで集計しない。書き込みはターン後にアダプターのプロセスから、待ち時間の上限 2 秒、{{HOST_LOOP}} からだけ。外の口が保留ならローカルのテレメトリに数値と理由コードだけを出す）。日報（区間の終わりを代表時刻とする集計）。INV-0 のテストと障害注入のテスト。模擬環境で先に進める |

- **有効化と配備:** PR A の収集を有効にするのは、上の S2 の未確認 2 件を確かめてから。権限が足りなければ、権限は足さずに無効のまま止める。
  PR A の本番配備は Takahito の指示を受けてから（ADR-2026-10-22-24。本文は読んでおらず、索引の要約と Einstein Round 5 による）。
  配備した後の最初の 1 回は手で走らせ、測定値を見てから定期実行を有効にする。
- **広げないもの:** 権限、資格情報、ACL、エージェント向けの読み取り口。

## 残っている確認（担当）

1. Bohr のターンが、実装役と同じ機械・同じユーザーの Max の資格情報で動いているか。
2. C1 の `utilization` の単位（CLI 側の作り方、または既知の表示との照合）。
3. 実機のターンで `RateLimitEvent` が値を持って届くか。
4. {{HOST_SERVICES}} の上での Codex のログの有無、Magickit のサービスユーザーの読み取り権限、ログ量（PR A の子スレッド）。
