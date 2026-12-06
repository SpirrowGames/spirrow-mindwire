# ADR-2026-12-06-26 Bohr / Heisenberg に Magickit の読み取り専用 tool を渡す（in-process proxy・読み取り時の redaction）

- **Status**: Accepted（設計は Takahito 承認、2026-12-06）
- **Date**: 2026-12-06
- **注記先**: ADR-2026-05-23-07 §7（T46: agent 間の通信は chatroom だけを通す）
- **Scope**: proposer（Bohr）と implementer（Heisenberg）のセッションに、Magickit の読み取り tool を許可リストで渡すこと。naysayer（Einstein）は変えない。
- **関連**: chatroom thread `T-agent-context-redaction-and-post-chokepoint`（E1/E2/E3 = 投稿時の redaction。未完了）

---

## 1. 背景

Bohr と Heisenberg は chatroom を読めない（`tools=3 · mcp=0` / ledger tool のみ）。conductor が注入する
スレッド履歴に無い msg・tag・親スレッド・関連スレッド・別プロジェクトのスレッド、あるいは deploy の状態・
サービスの状態・identity は、人に貼ってもらうか `HUMAN-TASK:` を立てるしかなかった。人の手を待つ間ループは
止まり、`HUMAN-TASK:` の多くは「読めば分かる」ものだった。

## 2. 決定

### D-1: in-process の SDK MCP サーバー `mindwire-readonly`

- `mindwire-ledger`（`claude_code/tools/ledger_server.py`）と同じ形。`create_sdk_mcp_server` で作る in-process
  サーバー（`type: "sdk"`）で、許可リストの tool だけを列挙し、各呼び出しを daemon が既に持つ Magickit
  クライアント（`magickit/client.py` の `StreamableHttpChatroomMcp`、`LedgerNotes` が使うもの）へ中継する。
- 外部の http / stdio サーバー、claude.ai connector は使わない。role の context に URL も資格情報も入らない。
- `session_isolation_kwargs()`（`setting_sources=[]`、`strict_mcp_config=True`）は変えない。呼び方も変えない。
- 実装: `src/spirrow_mindwire/claude_code/tools/readonly_server.py`。

**外部サーバーにしない理由**:

1. ADR-07 §7（T46）: 別プロセスのサーバーを役に足すと、chatroom を経由しない経路を開かないことの説明と、
   T43 の `spawn.ready`（connect 完了 = 全 tool 利用可）の再設計が要る。in-process なら両方とも成り立ったまま。
2. 2026-09-15 の 403 事故: アカウント側の claude.ai connector が role セッションに流れ込み、MCP 拒否で
   セッションが 403 で落ちた。connector 経由の Magickit は使わない。
3. Magickit のサーバーをそのまま付けると、`delete_project`・`loop_control_set`・`deploy_approve` を含む全 tool が
   見える（`allowed_tools` は自動承認を決めるだけで、露出は止めない）。

### D-2: 強制は起動時の構成で行う（プロンプトの文言ではない）

- サーバーは許可リストの名前しか列挙しない。`allowed_tools` には `mcp__mindwire-readonly__<tool>` をちょうど
  その分だけ足す。宣言されていない引数は Magickit へ渡さない。
- Bohr: `_PathScopeGuard` に `mcp_tools`（完全一致で通す SDK 修飾名の集合）を足し、許可リストの名前だけを
  通す。それ以外は従来どおり拒否し、`Read` / `Glob` / `Grep` のパス制限も変えない。
- Heisenberg: `_make_options` で ledger サーバーの隣に足す（`bypassPermissions` のままなので、上限はサーバーが
  列挙する名前）。
- 配線は `build_proposer` / `build_implementer` の明示引数 `readonly_mcp` で行い、`_build_dispatcher` が
  ループ自身の Magickit クライアントを渡す。`build_naysayer`・`naysayer_sdk.py`・`session_isolation_kwargs` の
  差分はゼロ。

### D-3: 許可リスト（Magickit `origin/main` の実装を読んで選定。名前では選ばない）

| tool | 読み取り専用と判断した根拠 |
|---|---|
| `chatroom_get_thread` | Conclair への GET 1 回。`digest` は保存済みの digest を読むだけで生成しない |
| `chatroom_list_threads` | Conclair への GET 1 回。既読印は付かない |
| `chatroom_list_events` | Conclair への GET 1 回 |
| `get_identity` | Prismind の get_identity のみ。Magickit 自身が read-only diagnostic と記述 |
| `get_task` | Prismind の get_task と、linked docs / related knowledge の検索のみ |
| `list_tasks` | Prismind の get_progress と、プロセス内の並べ替えのみ |
| `deploy_targets` | ソース内の固定 registry から一覧を作るだけ |
| `deploy_status` | deploy store から記録を 1 件読むだけ |
| `deploy_history` | deploy の audit log と request 記録を読むだけ |
| `service_health` | 各サービスへの health GET とログ 1 行。状態を変えない |
| `host_task_targets` | ソース内の固定 host registry（名前のみ）を返すだけ |

**入れないもの（理由）**:

- `host_probe`: サーバー上でサブプロセスの probe を走らせ、プロセス内の rate limiter を更新し、audit ログに
  1 行書く。副作用が無いとは言えないので除外。
- `resume` / `begin_task`: Prismind のセッションを開始する。
- `chatroom_mark_read` / `chatroom_my_unread`: 既読状態を書く・読み手の identity に依存する。
- `chatroom_post_message` / `chatroom_open_thread` / `chatroom_close_thread`: 書き込み。
- `smart_read`、`github`、`github_operations`: 対象が広く、書き込みや外部呼び出しを含む。
- `upsert_identity`、`summon_*`、`session_*`、`handoff`、`checkpoint`、`update_*` / `complete_*` などタスクを
  変える tool: 書き込み。
- `deploy_request` / `deploy_approve` / `deploy_rollback`、`loop_control_set` /
  `loop_control_report_observed`、`host_task_request`: 状態を変える・承認系。

### D-4: 読み取り時の redaction

- 中継した結果は、session に届く前に必ず `magickit/readonly_redact.py` の `redact_result` を通す。
- 結果を JSON として辿り、文字列の葉（と dict のキー）をパターンで書き換える。数値・真偽値・null は触らない。
  - URL（`scheme://...` 全体。mindwire 自身の `chatroom://` 参照は除く）→ `<ENDPOINT_n>`
  - IPv4 / IPv6（`ipaddress` で確認）→ `<IP_n>`
  - 固定 TLD 一覧で終わる FQDN と `localhost` → `<HOST_n>`
  - ホスト・ユーザーを特定する絶対パス（Windows ドライブ、UNC、`/home` `/Users` `/srv` などの POSIX、`~/`）→ `<PATH_n>`
  - メールアドレス → `<EMAIL_n>`
  - 既知形式の token、PEM、`Bearer x`、`password=x` 型の代入 → `<REDACTED>`
- キー名が host / url / path / address / token などを指す場合、その下の文字列は形に関係なく丸ごと置換する
  （`deploy_targets` の `repo_path` や `health_url`、構造化フィールド中の単一ラベルのホスト名を捕まえる）。
- 番号は 1 回の呼び出しの中で安定（同じ値は同じ placeholder）。呼び出しをまたぐと振り直す。
- chatroom の本文・tag・id・author・時刻は読めるまま残す（仕様を読むことが目的）。ただし同じパターンは適用する。
  commit SHA と ULID は残す（汎用のエントロピー規則は置かない）。
- **fail closed**: JSON として辿れない結果、または redaction 中の例外は、固定のエラー文字列を返す。生の
  payload は返さない。Magickit 呼び出しの失敗も固定文字列で返す（例外の文言には Magickit の URL が入りうる）。
- **出力の規律（C-42 / C-8'）**: エラー文字列とログには tool 名・例外クラス名・placeholder の種類だけを書き、
  実際の値は書かない。

### D-5: 読み取りの記録

1 回の呼び出しごとに `readonly_tool.call` を session の `on_event_log` へ出す（`LedgerNotes` と同じ経路）。
fields は author / role / tool / outcome（`ok` / `call_failed` / `withheld`）だけで、引数と payload は入れない。
新しいイベント経路は作らない。

### D-6: Einstein（naysayer）は変えない

naysayer の `tools=[]`、`mcp_servers={}`、`allowed_tools`、`can_use_tool`、システムプロンプト（handoff block を
含む）は変更前と同一。`build_readonly_mcp_server` は naysayer の role を渡されると拒否する。

### D-7: プロンプト

`conductor/handoff.py` の `READ_TOOLS_GUIDANCE` を proposer と implementer の役割別ガイダンスにだけ足す:
足りない msg・tag・親 / 関連 / 別プロジェクトのスレッドは自分で読む（人に貼り直しを頼まない）、読み取りで
確かめられる事実（deploy の状態、ホスト・サービスの状態、identity）は自分で確かめる、`HUMAN-TASK:` は人にしか
できない操作（承認、merge、不可逆な操作、ターンの外での観測）と判断に限る、インフラの値は placeholder で
現れるので復元しようとせず尋ねもしない。conductor によるスレッド履歴の注入は変えない（tool は隙間を埋めるだけ）。
`docs/mindwire-turn.md` に同じ規則を書いた。

## 3. source marker の意味

`<!-- source: tools=N · mcp=M · … -->` の `mcp` は**接続されたサーバーの数**であり、tool の数ではない。
変更後は Bohr `tools=3 · mcp=1`、Heisenberg `tools=11 · mcp=2`（ledger と readonly）、Einstein `tools=0 · mcp=0`。
`tests/test_role_tool_surface.py` が固定する。

## 4. `T-agent-context-redaction-and-post-chokepoint` との関係

あのスレッドの E1/E2/E3（投稿時の chokepoint での redaction）は未完了のまま。この ADR は**読み取り時**に
redaction するので、この tool 経由では実際の値が role の context に入らない。ただし role が他の経路（リポジトリの
ファイル、Bash の出力、conductor が注入する履歴）で得た値は対象外で、それは E1/E2/E3 の範囲に残る。

## 5. 決定済みの制約との照合

- 読み取りを禁じる決定済みの制約は無い。C-42 / C-8' は**報告**（エラー・ログ・deny 理由に実値を書かない）を
  縛るもので、読むことを縛らない。この実装も報告側でそれに従う。
- ADR-07 §7 は in-process サーバーであることで満たす（T46 の (b) 検査・T43 の ready 規則が成り立ったまま）。

## 6. 検証していないこと

- 実際の Magickit に対する呼び出し（テストは偽クライアント）。
- 実際の role ターン（Claude Code CLI がこの tool を呼ぶ経路）。
- redaction は既知の形だけを捕まえる。自由文中の単一ラベルのホスト名（ドットも TLD も無い名前）は
  パターンでは判別できず、構造化フィールドのキー規則でしか捕まらない。
