# 段階 1（残り枠の観測）— S0 / S1 / S2 の調査結果

Thread: spirrow-mindwire/T-quota-aware-backend-swap-claude-codex（設計の合意: Bohr msg-12338 / msg-12340 / msg-12342、Einstein の Round 4 で異議なし）

この文書は、設計で「実装の前に確かめる」と決めた S0〜S2 の結果です。
コードはまだ書いていません。設計の取り決め（A2 / Obj-1-18）どおり、
PR の構成はこの結果を固めてから決めます。読めなかったものは「未確認」と書きます。

調べた範囲は、ターンごとに次のとおりです。

- **1 回目のターン（msg-12344）:** このリポジトリ（spirrow-mindwire、`origin/develop` fea02a84）と、
  ローカルに入っている `claude_agent_sdk` 0.1.77 のソースだけ。ネットワークには出ていません。
  S1 と S2 はこのターンの結果です。
- **2 回目のターン（msg-12349）:** S0 のために、実装役のターンを動かす機械で `claude auth status` と
  環境変数の種類を見て、Lexora の `/stats/costs/recent` を 500 行読みました（ネットワークに出たのはこれだけ）。
- **3 回目のターン（PR gate round 1 への対応）:** 実装役のターンのプロセス自身の環境で、代わりの認証の
  有無を確かめました（S0 の表）。

Lexora と Magickit のリポジトリ、実機の Codex のログは、どのターンでも読めていません。

## S0: 役と経路ごとの課金主体と枠

2 回目のターン（2026-12-15、Bohr msg-12345 §4 の依頼）で、実装役のターンを動かす機械から確かめ直しました。
読んだのは、環境変数の値の種類（中身は出さない）、`claude auth status` の `authMethod` / `subscriptionType` の欄、
Lexora の `/stats/costs/recent?limit=500`（2026-12-14T01:49Z〜2026-12-15T04:15Z の 500 行）の
`tier` / `backend` / `endpoint` / `cost_usd` の集計だけです。資格情報ファイルの中身とトークンは読んでいません。

| 役 / 経路 | 推論の経路 | 課金主体と枠 | 状態 |
|---|---|---|---|
| Heisenberg（implementer） | `MINDWIRE_IMPLEMENTER_BASE_URL` は `api.anthropic.com` を指している（Lexora ではない）。投稿の source marker も `route=api.anthropic.com`（msg-12344）。Lexora の 500 行に Claude 系の行は 1 行も無い | 実行機の `claude auth status`: `authMethod=claude.ai`、`subscriptionType=max`。加えて 3 回目のターンで、**実装役のターンのプロセス自身の環境**（SDK が CLI に渡した環境）を見た: `ANTHROPIC_API_KEY`・`ANTHROPIC_AUTH_TOKEN`・`CLAUDE_CODE_OAUTH_TOKEN`・`CLAUDE_CODE_USE_BEDROCK`・`CLAUDE_CODE_USE_VERTEX` はどれも未設定、`ANTHROPIC_BASE_URL` は `api.anthropic.com`。設定ファイル（`apiKeyHelper` を含み得る）は読み込まれていない（source marker `setting_sources=empty`）。値は見ておらず、有無と種類だけ | **確認済み（このターンの実効環境で代わりの認証は無い）: Max サブスク枠**。ただし確かめたのは 2026-12-15 のこの機械・このユーザーの 1 ターン分。別の実行機や設定の変更があれば、その都度見直しが要る |
| Bohr（proposer） | `claude_code_sdk.py` は `ANTHROPIC_BASE_URL` を設定しない（source marker `route=unset`）。資格情報ファイルで認証 | 同じ機械なら上と同じ Max サブスク枠。Bohr のターンが同じ機械・同じユーザーで動くかは、このターンからは確かめていない | 一部確認 |
| Einstein（naysayer） | Lexora 経由、`tier=naysayer` / `backend=codex`（363 行、`/v1/chat/completions` と `/v1/messages`） | 363 行すべて `pricing_known=1` かつ `cost_usd=0`。これは **Lexora が記録した費用** がゼロというだけ。Lexora の料金設定がゼロで、上流では別に従量で課金される構成でも同じ結果になる | **確認済み: Lexora の記録上の費用はゼロ**。**未確認: 実際の課金方式と、どのアカウント（ChatGPT Pro かどうか）の枠か** |
| Lexora の他の tier | `light`（136 行、cost 0）、`frontier`（1 行、cost > 0） | `frontier` は従量。今回の観測対象の枠ではない | 対象外 |
| Takahito の手動 Claude Code | 範囲外の端末 | Max サブスク枠（Fermi msg-12250 §5） | 設計で C2 を範囲外にした（Obj-1-7） |
| claude.ai | — | Max サブスク枠（アカウント単位） | 観測口なし |

**結論:** 実装役は、確かめたターンの実効環境では Max サブスク枠を直接使っており、
Lexora の API 課金ではありません。1 回目のターンで「Lexora 経由」と書いたのは、
`implementer.py` の docstring から読んだもので、実際の設定とは違っていました（訂正）。
したがって Fermi msg-12250 §1 の「Claude の使用率でループ本体を入れ替える」前提は、実装役については成り立ちます。
実装役の C1 は `claude-max-main` に対応づけられます。

Codex 側は、Lexora の記録上の費用がゼロだとわかっただけで、実際の課金方式とアカウントは未確認です。
`codex-pro-main` は Codex の rollout ログの置き場所（Fermi msg-12250 §4 の auth.json の機械）から付ける名前で、
そのログが ChatGPT Pro の枠の値かどうかは、PR A の子スレッドで rollout ログの持ち主のアカウントを確かめるまで
暫定とします。Einstein の Lexora 経由の推論がその枠を使っているかも、同じく未確認です。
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
   1 件も来ない可能性があります。
   **C1 は正式な集計に一切寄与しません。** `observed_at=null` なので、日報の正式な指標
   （区間の終わり t での観測できた時間、4 枠の同時観測率、参考線を超えた区間数、70% の目安の判定）
   への C1 の寄与は、届いた件数が 0 件でも 100 件でも常にゼロです。`received_at` を正式な区間集計に
   使ってはいけません。C1 を数えるのは、予備調査として別に出す指標（`received_at` で数えた C1 の受信件数と、
   受信時刻ベースの近似の観測区間）だけで、正式な指標とは名前も表も分けて出します。
2. 実際に `utilization` が埋まって届くかは、実機のターンで確かめるまで未確認です
   （anthropics/claude-code#45133 の件もある）。S1 の調査（1 回目のターン）ではネットワークに出ていません。
3. Heisenberg のターンは、確かめた実効環境では Max サブスク枠を直接使う（S0）ので、届く値は
   `claude-max-main` の枠です（S0 の確認範囲の限り）。ただし C1 は元の時刻を持たないため、
   正式な集計ではなく予備調査として扱います（Obj-5-3）。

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
- したがって `quota_samples` のテーブルは **spirrow-magickit リポジトリ側の新規実装**です。
  このリポジトリの PR だけでは段階 1 は完結しません。
- Magickit 側の入出力の口は、次の 3 つを分けて扱います（中身は下の「決まった分け方」の PR A に一本化）。
  - **内部書き込み（必ず作る）:** Codex の収集ジョブが Magickit のプロセスの中から関数呼び出しで書く。
    外から呼べる口ではない。
  - **外からの書き込み（条件付き）:** mindwire のアダプターからの C1 の書き込み。既存の認証で呼び出し元を
    個別に見分け、サーバー側で主体ごとに許可を絞れ、許可しない既存クライアントを拒否できると
    確かめた場合だけ作る。確かめられなければ作らない（C1 はローカルのテレメトリにだけ出す）。
  - **読み取り（条件付き、エージェント向けではない）:** 日報の処理と Conductor が使う読み取り口。
    条件は外からの書き込みと同じ。どのエージェントの `allowed_tools` にも、`mindwire-readonly` にも
    載せないので、エージェントからの読み取り主体は増えません（Obj-1-7）。確かめられなければ作らず、
    日報は Magickit の中のジョブで作る。
- ADR-2026-06-04-18 の本文（`docs/adr/ADR-2026-06-04-18-mindwire-deploy-topology-magickit-reachability.md`
  D-5）では、自律ループから Magickit への経路は「tailnet-direct + narrow ACL」で、ACL は
  「{{HOST_LOOP}} のみに narrow grant」と書かれています。naysayer 用に Codex の auth.json を置いている
  機械（Fermi msg-12250 §4）は、このリポジトリのコミット時チェック（conventions §3.1 の infra-registry）
  によると {{HOST_SERVICES}} で、Magickit（`docs/deploy.md`）と同じ機械です。
  **ADR-18 の ACL を広げずに済む根拠は、収集ジョブが Magickit のプロセスの中から書くこと**です
  （ネットワークの経路を一切使わない）。同じ機械から loopback で Magickit に届くかは確かめておらず
  （Magickit が tailnet のアドレスだけで待ち受けていれば届かない）、この設計はそれに依存しません。
  逆に、収集器を {{HOST_SERVICES}} と {{HOST_LOOP}} 以外の機械で動かすと ACL の外になり、Tier-C の
  `security` の件になります。設計の Obj-1-7（今の経路で届かない機械からは書かない）に沿って、
  収集器を置く場所は {{HOST_SERVICES}} に限ります。Claude 側の C1 の送信は、ターンを動かす
  {{HOST_LOOP}} から今の経路で行います。

## 決まった分け方（Bohr msg-12345 / msg-12347、Einstein Round 6 で異議なし）

| PR | リポジトリ | 中身 |
|---|---|---|
| A | spirrow-magickit（子スレッド） | `quota_samples` テーブル（一意制約 `(quota_target, window, event_hash)`、`received_at` 列を含む）。Codex の rollout ログを読む収集ジョブ（Magickit のプロセスの中から書く。外から呼べる書き込み口は作らない。15 分ごと、最新値だけ、最終更新 8 日以内のファイルだけ、書きかけの行は読まない、ロックで重複実行を防ぐ、1 回の実行に時間の上限、走査したファイル数・バイト数・時間をログに出す）。外から呼べる口（C1 の書き込み、日報と Conductor の読み取り）は、既存の認証で主体ごとに認可でき、許可しない既存のクライアントを拒否できると確かめた場合だけ作る。テスト: 2 枠の同時登録と再収集、書きかけの行、再起動、保存項目の許可制、設定が無いときに何も動かないこと、収集の障害が Magickit の本来の処理を止めず遅らせないこと |
| B | spirrow-mindwire | C1（`observed_at=null`、`received_at`、`five_hour` と `seven_day` だけ、使用率は単位が確定するまで集計しない。書き込みはターン後にアダプターのプロセスから、待ち時間の上限 2 秒、{{HOST_LOOP}} からだけ。外の口が保留ならローカルのテレメトリに数値と理由コードだけを出す）。日報（区間の終わりを代表時刻とする集計）。INV-0 のテストと障害注入のテスト。模擬環境で先に進める |

- **有効化と配備:** 「確かめる」は調査を終えることではなく、条件が成り立つと確認できたことを指す。
  - PR A の内部収集（プロセスの中からの書き込み）を有効にする条件は、下の「残っている確認」の 4 が成り立つこと
    だけ。4 が成り立たなければ（ログが無い、既存の権限で読めない）、権限は足さずに収集を無効のまま止める。
  - 外からの読み書きの口を作る条件は、5 が成り立つこと。5 の調査を終えて成り立たないと分かった場合は、
    外の口を保留したまま、4 が成り立てば内部収集だけを有効にする（日報は Magickit の中のジョブで作る、Obj-5-2）。
  PR A の本番配備は Takahito の指示を受けてから（ADR-2026-10-22-24。本文は読んでおらず、索引の要約と Einstein Round 5 による）。
  配備した後の最初の 1 回は手で走らせ、測定値を見てから定期実行を有効にする。
- **広げないもの:** 権限、資格情報、ACL、エージェント向けの読み取り口。

## 残っている確認（担当）

S0〜S2 の「未確認」はすべてここに集めます。本文の有効化の条件は、この一覧の番号で参照します。

1. Bohr のターンが、実装役と同じ機械・同じユーザーの Max の資格情報で動いているか（S0）。
2. Codex の実際の課金方式と、rollout ログ・Einstein の推論がどのアカウントの枠を使っているか。
   確かめるまで `codex-pro-main` への対応づけは暫定（S0、PR A の子スレッド）。
3. C1 の `utilization` の単位（CLI 側の作り方、または既知の表示との照合）と、実機のターンで
   `RateLimitEvent` が値を持って届くか（S1）。
4. {{HOST_SERVICES}} の上での Codex のログの有無、Magickit のサービスユーザーが既存の権限のまま読めるか、
   ログ量（S2、Obj-5-1、PR A の子スレッド）。PR A の収集を有効にする前提。
5. 既存の認証で外からの口の呼び出し元を主体ごとに見分けてサーバー側で認可できるか、許可しない既存
   クライアントからの呼び出しが拒否されるか（S2、Obj-5-2、PR A の子スレッド）。外からの読み書きの口を
   作る前提。

## W3（PR B）で確かめたこと：`utilization` の単位（残っている確認の 2）

2026-12-18、`origin/develop` f0a0028f の時点で、`claude_agent_sdk` 0.1.77 に同梱の `claude.exe` を読みました
（実機のターンの値は見ていません）。

- CLI は `utilization` を応答ヘッダー `anthropic-ratelimit-unified-<5h|7d>-utilization` の値を `Number(...)` で
  そのまま入れている。
- 警告のしきい値はこの値と `0.9`、`0.75`、`0.5`、`0.25` で比べている。
- statusLine の `rate_limits.<window>.used_percentage` は `utilization*100` で作っている。
- SDK は値をそのまま渡すだけ（`info.get("utilization")`）。

**結論:** SDK 0.1.77 の同梱 CLI では、`utilization` は 0〜1 の割合です。C1 は 100 倍して `used_percent` にし、
0〜100 に収まらない値は `schema_mismatch` にします。
SDK のバージョンが 0.1.77 以外のときは、単位をもう一度確かめるまで `schema_mismatch` に戻します
（`src/spirrow_mindwire/adapters/_quota_telemetry.py` の `UTILIZATION_UNIT_CONFIRMED_SDK_VERSIONS`）。
C1 は `observed_at=null` なので、単位が確定しても正式な集計への寄与はゼロのままです。

実機のターンで値が届くか（残っている確認の 3）は、配備後のテレメトリ（`quota-telemetry` の行）で確かめます。
有効にするには、ターンを動かす機械で `MINDWIRE_QUOTA_TELEMETRY_HOST` に機械の論理名を、
`MINDWIRE_QUOTA_TELEMETRY_LOG` に書き出し先のローカルファイルのパスを設定します（両方そろわなければ動きません）。
書き出し先は通常のファイルに限ります（FIFO・デバイス・ディレクトリは拒否して C1 は動きません）。1 つのプロセスで使う書き出し先は最初に開けた 1 つに固定され、別のパスを指定した collector は動きません。
`quota-telemetry` の行は conductor のログには出ず、このファイルにだけ追記されます。
通常のログと出力先を共有しないので、このファイルへの書き込みが詰まっても通常のログは止まりません。
収集できているかは、ターンのたびにこのファイルに `quota-telemetry turn` の行が 1 行増えることで確かめます。
設定しなければ何も動きません（INV-0）。
