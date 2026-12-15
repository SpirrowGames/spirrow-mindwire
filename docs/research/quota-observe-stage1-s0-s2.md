# 段階 1（残り枠の観測）— S0 / S1 / S2 の調査結果

Thread: spirrow-mindwire/T-quota-aware-backend-swap-claude-codex（設計の合意: Bohr msg-12338 / msg-12340 / msg-12342、Einstein の Round 4 で異議なし）

この文書は、設計で「実装の前に確かめる」と決めた S0〜S2 の結果です。
コードはまだ書いていません。設計の取り決め（A2 / Obj-1-18）どおり、
PR の構成はこの結果を固めてから決めます。調べた範囲は、このリポジトリ
（spirrow-mindwire、`origin/develop` fea02a84）と、ローカルに入っている
`claude_agent_sdk` 0.1.77 のソースだけです。Lexora と Magickit のリポジトリ、
実機のログは読めていません。読めなかったものは「未確認」と書きます。

## S0: 役と経路ごとの課金主体と枠

| 役 / 経路 | 推論の経路（このリポジトリで確認できた事実） | 課金主体と枠 | 状態 |
|---|---|---|---|
| Bohr（proposer） | `claude_code_sdk.py` は `ANTHROPIC_BASE_URL` を設定しない。認証は実行機の Claude Code の資格情報ファイル（`_session_isolation.py` の docstring: "Inference routing ... comes from the credentials file and each adapter's `ANTHROPIC_BASE_URL`"）。投稿の source marker も `route=unset` | 資格情報ファイルが Max の OAuth なら Max サブスク枠。ファイルの種類は実機で未確認 | 未確認（実機） |
| Heisenberg（implementer） | `implementer.py:53-59` / `:703`。`ANTHROPIC_BASE_URL` を Lexora に向け、未設定なら起動を断る | Lexora の上流が何で認証しているか（Max の OAuth か API キーか）は Lexora の設定にあり、このリポジトリからは読めない。手がかり: Lexora はリクエストごとに cost row を記録している（`naysayer/preflight.py` の `/stats/costs/recent?trace_id=`）。実装役のターンの trace の cost row を読めば判定できる | 未確認（Lexora） |
| Einstein（naysayer） | 投稿の attest: `backend=codex · route=<Lexora>:8110` | Codex 経由。ChatGPT Pro 枠（Fermi msg-12250 §1）。Lexora の Codex 経路が CLI の OAuth か API かは Lexora 側で未確認 | 未確認（Lexora） |
| Takahito の手動 Claude Code | 範囲外の端末 | Max サブスク枠（Fermi msg-12250 §5） | 設計で C2 を範囲外にした（Obj-1-7） |
| claude.ai | — | Max サブスク枠（アカウント単位） | 観測口なし |

**結論:** `quota_target` の対応表（例 `claude-max-main` / `codex-pro-main`）を確定できるのは
Bohr の経路だけで、それも資格情報ファイルの種類の実機確認が前提です。Heisenberg と
Einstein の経路は Lexora の設定か cost row を読まないと確定できません。設計どおり
（Obj-1-1）、対応が確定しない読み取り口は集計から外します。

## S1: SDK から rate-limit のイベントが届くか

`claude_agent_sdk` 0.1.77 のソースで確認した事実:

- メッセージ型 `RateLimitEvent`（`rate_limit_info: RateLimitInfo`, `uuid`, `session_id`）がある。
  CLI の `rate_limit_event` を解析したもの（`_internal/message_parser.py`）。
- `RateLimitInfo` の項目: `status`（`allowed` / `allowed_warning` / `rejected`）、
  `resets_at`（Unix 秒）、`rate_limit_type`（`five_hour` / `seven_day` / `seven_day_opus` /
  `seven_day_sonnet` / `overage`）、`utilization`（0.0〜1.0）、`raw`。
- docstring: "The CLI emits this whenever the rate limit status **transitions**"。
  つまり毎ターン届く保証はない。状態が変わったときだけ。
- イベント自体に時刻の項目は無い。`observed_at` に使える元時刻は「SDK のストリームで受け取った時刻」だけ。
- このリポジトリの `claude_code/session.py` はすでに `RateLimitEvent` を `raw_messages` に
  残している（読み捨てていない）。

**結論:**

1. C1 は「届いたときだけ値がある」読み取り口です。状態が `allowed` のまま動かない間は
   1 件も来ない可能性があります。日報の「観測できた時間」は、その分だけ小さく出ます
   （Obj-1-4 の区間集計でそのまま欠測として見えるので、設計の変更は要りません）。
2. 実際に `utilization` が埋まって届くかは、実機のターンで確かめるまで未確認です
   （anthropics/claude-code#45133 の件もある）。この調査ではネットワークに出ていません。
3. Heisenberg のターンは Lexora を通るので、届く値は Lexora の上流の枠です。S0 が
   未確定の間、Heisenberg の C1 の値は集計から外す扱いになります。

## S2: 既存の Magickit への書き込み経路（ADR-18）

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

## 次の段階への影響（Bohr への判断材料）

1. 段階 1 の実装は 2 つのリポジトリにまたがる（構造上の分割）。
   - spirrow-magickit: `quota_samples` テーブル、一意制約 `(quota_target, window, event_hash)`、書き込みツール 1 本。
   - spirrow-mindwire: Codex の rollout の収集器（`mindwire quota-observe`）、C1 の送信、日報、INV-0 と障害注入のテスト。
2. S2 の ACL の件は、収集器を {{HOST_SERVICES}} に置けば信頼境界の外に出ません（上記）。
3. S0 の未確認 2 件（Bohr の資格情報の種類、Lexora の上流の認証）は、このリポジトリの外の情報です。
4. Codex の rollout ログは、この実装ターンを動かした機械には存在しません（`~/.codex/sessions` が無い）。
   形式の確認と既存ログ量の測定（Obj-2-7）は {{HOST_SERVICES}} で行う必要があります。
