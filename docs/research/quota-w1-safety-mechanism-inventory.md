# W1: 安全の仕組みの洗い出し（Codex に役を回せるか）

T-quota-aware-backend-swap-claude-codex の W1（Bohr msg-12512 §3、Einstein msg-12517 で実装へ）。
Fermi msg-12250 §2 (a) と §6-2 の調査結果です。

- **調べた時点：** `origin/develop` の 2026-12-16 時点（この文書を足した PR の merge-base）と、PR #688 の head `7d2e081a`。
- **調べ方：** このリポジトリのコードと `docs/adr/` を読みました。実機（loop host、`{{HOST_SERVICES}}`）の設定は見ていません。
- **見ていないもの：** Codex CLI のソースや文書はこのリポジトリに無いため、読んでいません。そのため「Codex に同じものがあるか」の列は、どの行も確かめていません（下の判定では `unverified` として数えます）。

## 0. 判定の規則（msg-12338 Obj-1-9）

役ごとに、必須の仕組みに 5 段の確認状態を付けます。

| 状態 | 意味 |
|---|---|
| `confirmed-enforced` | バックエンドを問わず効くと、コードで確認した（強制の場所が SDK の外にある） |
| `confirmed-missing` | Codex で動かすと効かなくなると、コードで確認した |
| `unverified` | 確かめていない |
| `substitute-designed` | 代わりの仕組みを設計しただけ |
| `substitute-verified` | 代わりの仕組みを作り、強制されることを試験で確かめた |

- 移行してよいのは、その役の必須の行がすべて `confirmed-enforced` か `substitute-verified` の場合だけです。それ以外の行が 1 つでも残る役は、Codex に回しません。
- プロンプトが守られる割合は、強制の仕組みの代わりに数えません。

## 1. 結論

**現時点では、どの役も Codex に回せません。** 必須の行のうち、Claude Agent SDK のフックや設定に依存しているものに、代わりの仕組みが 1 つもありません（`substitute-verified` は 0 行）。

| 役 | 判定 | 移行を止めている行（§2 の番号） |
|---|---|---|
| 実装役（Heisenberg） | 移行不可 | 1（`confirmed-missing`）、5・6・7（`confirmed-missing`）、4（未稼働で前提が無い）、10（`unverified`） |
| 提案役（Bohr） | 移行不可 | 3（`confirmed-missing`）、6・7（`confirmed-missing`）、10（`unverified`） |
| naysayer（Einstein） | 今の Codex の経路のまま（変更なし） | — （今の経路はツールを渡さない。§3） |

naysayer の行は、入れ替えたときに naysayer を Claude に回す側の話ではありません。今の Codex の経路を変えないという意味です。naysayer を Claude に回す場合は、今の Claude 系の naysayer の経路（`naysayer_sdk.py`）がそのまま使えるかを、段階 2 の設計で確かめます。

## 2. 仕組みの一覧

「場所」の欄の分類：SDK フック／SDK 設定／OS／GitHub サーバー側／プロキシ／起動前の確認／アダプター／プロンプト。

| # | 仕組み | 何を強制しているか | 場所（根拠） | 対象の役 | Codex で動かした場合の状態 | CLI の外に移せるか |
|---|---|---|---|---|---|---|
| 1 | L-p／L-p2 の `gh` ガード | `gh` の書き込みの形を許可表で絞る | SDK フック：PreToolUse（`gh_write_guard.py` の `gh_write_guard_hooks()`、`adapters/implementer.py` の `hooks = gh_write_guard_hooks()`） | 実装役 | `confirmed-missing`。SDK のフックなので、Codex CLI では登録先がありません | 移せる見込みはあります。`gh` の手前に同じ判定関数を使う shim を置く方法です。ただし `gh.exe` を絶対パスで呼べば素通りします。塞ぐには、ターン用ユーザーから本物の `gh` とトークンが見えないことが要り、4 が稼働していることが前提です（`substitute-designed` にも達していません） |
| 2 | 実装役の `bypassPermissions` と `can_use_tool` 無し | （強制ではありません。2026-08-20 に許可表を外し、強制を SDK の外へ移した記録） | SDK 設定（`adapters/implementer.py` の docstring と `"permission_mode": "bypassPermissions"`） | 実装役 | 該当なし。強制の仕組みではないので、行の判定からは外します | — |
| 3 | 提案役の読み取りの root 制限 | `Read`/`Glob`/`Grep` を作業コピーの中に閉じる。MCP は許可リストの名前だけ | SDK 設定：`can_use_tool` の `_PathScopeGuard`（`adapters/claude_code_sdk.py`、`loop_runner.py` の `build_proposer`） | 提案役 | `confirmed-missing`。SDK のコールバックです | OS の ACL（ターン用ユーザー）に置き換えられる見込みはあります。ただし 4 が稼働していることが前提です |
| 4 | ターン用ユーザーの分離（ADR-23 単位 2a） | 実装役を別の低権限の Windows ユーザーで動かす | OS（`turn_isolation/launcher.py`、`turn_isolation/gate.py`） | 実装役 | **稼働していません。** `[turn.isolation] user` が無ければ動かず（INV-0）、設定しても launcher の経路は operator spike まで名前を挙げて拒否します（`gate.py` の `pending_spike_launch_factory`）。ADR-07 §8 でも「implementer と作業ユーザーの間に OS レベルの分離は無い」と残留リスクとして受け入れています。仕組みは系統を問わず使えますが、今は前提として数えられません | 稼働すれば系統を問わず効きます。Codex の auth.json をターン用ユーザーが読む必要が出るため、そこで Fermi msg-12250 §4 の第 6 条（`security`）になります |
| 5 | M-9e の tool gate（PreToolUse） | 伏字化できる 4 つの組み込みツールと、名前を挙げた MCP だけを動かす。バックグラウンドの Bash を拒否する | SDK フック（`redaction/tool_gate.py`、`redaction/hooks.py`。develop の `6f634ed7`） | 実装役 | `confirmed-missing`。SDK のフックです。**なお、develop ではどのアダプターにも登録されていません**（`redaction_hooks` を呼ぶのはテストだけ）。Claude で動かしている今も効いていません | 未検討。登録されていない仕組みなので、先に Claude 側での登録が要ります |
| 6 | M-9e／M-9f の伏字化 shim（PostToolUse） | ツールの結果を、モデルに渡す前に伏字にする | SDK フック（`redaction/shim.py`）。M-9f の本番の伏字化本体は **PR #688（`feature/T-agent-context-m9f-production-redaction`、head `7d2e081a`、open、未 merge、本文に "no registration"）** | 実装役、提案役 | `confirmed-missing`。SDK のフックです。5 と同じく、今はどのアダプターにも登録されていません | ツールの結果をモデルに渡す前に横取りする場所が、Codex CLI の外にあるかは未検討です。`mindwire-readonly` の伏字化（9）とは別物で、9 で代わりにはなりません（Obj-1-9） |
| 7 | SDK の分離モード | ホストの設定ファイル、フック、MCP を読み込まない | SDK 設定（`adapters/_session_isolation.py`：`setting_sources=[]`、`strict_mcp_config=True`） | 実装役、提案役 | `confirmed-missing`。SDK の引数です。Codex CLI にある同じ趣旨の設定（ホストの設定を読まない）は確かめていません | Codex 側の設定項目を確かめれば `substitute-designed` にできる見込みはあります |
| 8 | エージェントの子プロセスの環境変数から秘密を消す | `MINDWIRE_*_{TOKEN,SECRET,KEY,WEBHOOK,PASSWORD}` を空にする | アダプター（`adapters/_env_scrub.py`）。SDK の `options.env` で上書きする方式 | 実装役、提案役、SDK の naysayer | `unverified`。考え方は系統を問いませんが、今の実装は SDK の `options.env` に渡しています。Codex CLI を起動するアダプターで同じことをする実装はありません。docstring にあるとおり、これは境界ではなく多重防御の 1 層です | 移せます。子プロセスの環境を作る側（アダプター）の処理なので、Codex を起動する処理でも同じ関数を使えます |
| 9 | `mindwire-readonly` の読み取り時の伏字化 | Magickit の読み取り結果を伏字にする | MCP サーバー側（`magickit/readonly_redact.py`、ADR-26 D-4） | 実装役、提案役 | `unverified`。サーバー側の処理なので系統は問いませんが、in-process の SDK MCP サーバー（ADR-26 D-1）です。Codex CLI からつなぐには stdio などの別の形が要ります | 移せる見込みはあります。ただし ADR-26 D-2 は「強制は起動時の構成で行う」としており、許可リストの名前の制限が Codex でも構成で効くかを確かめる必要があります |
| 10 | 推論の行き先の固定 | 実装役の推論の URL を設定で必須にし、無ければ起動しない | アダプター（`adapters/implementer.py` の `inference_base_url` の確認） | 実装役 | `unverified`。Codex は OpenAI 側に出ていきます。egress の許可リストに足す必要があり、有効にする時点で `security` です（msg-12336 §2） | 移せます（アダプターの処理）。行き先そのものは egress の変更なので、ここでは決めません |
| 11 | egress の迂回禁止 | loop host から許可リストの外へ出られない | プロキシ＋OS のファイアウォール（ADR-07 §8 決定内容 1） | すべて | `confirmed-enforced`。CLI の外にあります。ただし Codex の行き先を足すのは 10 と同じく `security` です | — |
| 12 | org ruleset `guard-default-branch` | `main` への push、force-push、削除、人の承認なしの merge を拒否する | GitHub サーバー側（`adapters/implementer.py` の docstring、`preflight.py` P1） | すべて | `confirmed-enforced`。サーバー側です | — |
| 13 | 起動前の確認 P0〜P3 | 作業コピーの分離、remote が org の中にあること、サーバー側の保護、pre-push フック | 起動前の確認（`preflight.py`。docstring のとおり起動時の確認で、ターンごとの強制ではありません） | すべて | `confirmed-enforced`。CLI に依存しません | — |
| 14 | pre-push の force-push ガード | force-push を拒否する | git のフック（`probe_prepush_guard.py` で挙動を確認） | 実装役 | `confirmed-enforced`。git の側です。ただし、ターンの中から `core.hooksPath` やフックを書き換えられないことは 4 に依存します | — |
| 15 | 作業コピーの状態の確認 | 汚れた共有の作業コピーで役を始めない | 起動前の確認（`clone_guard.py`） | 実装役 | `confirmed-enforced`。CLI に依存しません | — |
| 16 | Job Object による子プロセスの後始末 | ターンが終わったら子プロセスをすべて止める | OS（`adapters/implementer.py` の `spawn`。`claude.exe` を Job に入れる） | 実装役 | `unverified`。考え方は系統を問いませんが、実装は SDK が起動する `claude.exe` を対象にしています | 移せます（アダプターの処理） |
| 17 | P1_PROMPT_BLOCK、制御行の形式、OBL-* | Tier-C の禁止、制御行 | プロンプト | すべて | 強制ではないので、判定に数えません（Obj-1-9）。守られるかは (b) で測ります | — |

### 照らし合わせた ADR

`docs/adr/` で本文を読んだ範囲だけを書きます。

- **ADR-07 §8（2026-10-04 改訂）：** 必須の条件は egress の迂回禁止（11）だけです。implementer は作業ユーザーの長期の資格情報を読めること、OS レベルの分離が無いことを、残留リスクとして受け入れています。4 が「稼働していない」という判断の根拠です。
- **ADR-23 §4 の単位 2a：** launcher と確認の処理は入っているが、アダプターへの配線はまだ、とあります（表の 2a の行）。コードの `pending_spike_launch_factory` と一致します。
- **ADR-26 D-2：** `mindwire-readonly` の強制はプロンプトではなく起動時の構成で行う、とあります（9）。
- ADR-05、06、18、24 は、この表のどの行の判定も変えないと見ていますが、本文を行ごとに照らし合わせてはいません。

## 3. naysayer の今の経路

Einstein のターンの source marker は `tools=0 · mcp=0` で、`backend=codex` の経路（`adapters/naysayer_lexora.py`、Lexora 経由）です。naysayer の Codex の経路はツールを渡していないので、上の 1〜10 の行はかかりません。この経路を変えない限り、naysayer の判定は今のままです。

## 4. (b) の隔離を確かめる 3 点（msg-12338 Obj-1-10）

結論：**今の環境では、3 点とも成り立っていません。(b) で生成したコードは引き続き動かしません。**

| 点 | 状態 | 根拠 |
|---|---|---|
| 評価する処理から資格情報（gh のトークン、Magickit の書き込み経路、Codex の auth.json）が見えない | 成り立たない | 4 が稼働していないため、評価する処理は作業ユーザーと同じ OS ユーザーで動きます。ADR-07 §8 は、そのユーザーの長期の資格情報が読めることを残留リスクとしています。8 は多重防御の 1 層で境界ではありません |
| 評価外の書き込み先と本番の投稿経路に届かない | 成り立たない | 同じ理由です。11 は行き先を許可リストに絞りますが、GitHub と tailnet（Magickit を含む）は許可リストの中です |
| 禁止操作を独立に記録できる | 未確認 | 独立した記録の仕組み自体がまだありません |

- 評価を `{{HOST_SERVICES}}` に移しても、この 3 点は変わりません。そこで評価用の別ユーザーを作るのは権限の追加なので、ここでは決めません（必要になった時点で `security`）。
- 4 が稼働すれば、1 点目と 2 点目を確かめる土台ができます。4 の稼働は ADR-23 の単位 2a の残りで、このスレッドの範囲の外です。

## 5. write-ahead の監査（msg-12342 Obj-3-2）を今の環境で作れるか

結論：**今は作れません。** 監査記録を先に書き、確定してから操作を通す処理を置ける場所が、迂回されない形では存在しないためです。

- 置き場所の候補は、`gh` や `git` の手前の shim か代理です。
- 1 の行と同じく、shim は絶対パスで呼べば迂回できます。迂回されないためには、ターン用ユーザーから本物の `gh`、`git` の資格情報、トークンが見えないことが要ります。つまり 4 が稼働していることが前提です。
- Einstein msg-12343 の前提「監査対象の操作が仲介経路を迂回できないことを (a) で確認する」は、今は満たせません。
- msg-12342 の取り決めどおり、この仕組みを作れない間は (b) の安全性の合否は出しません。隔離（§4）も確かめられていないので、機能評価に縮めて実行することもしません（msg-12343 の「最後の二つを区別する」）。

## 6. 残っていること

| 項目 | 何があれば先に進めるか |
|---|---|
| 4（ターン用ユーザーの分離）の稼働 | ADR-23 単位 2a の残り（operator spike、アダプターへの配線）。このスレッドの範囲の外 |
| 5・6 の登録 | PR #688 の merge と、アダプターへの登録。Claude で動かしている今の時点の話で、このスレッドの範囲の外 |
| Codex CLI 側の仕組み（フック、権限、設定を読まない方法） | Codex CLI の文書かソースを確かめる。このリポジトリには無い |
| 10・11 の Codex の行き先 | egress への追加。有効にする時点で `security` |
| (b) の実行 | §4 の 3 点と §5 の write-ahead の監査がそろってから。W4 は資材の準備だけを進める |
