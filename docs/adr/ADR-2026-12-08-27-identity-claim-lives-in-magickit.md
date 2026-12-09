# ADR-2026-12-08-27 identity の排他 claim は Magickit に置く（ADR-2026-05-29-10 への追記・Takahito 裁定 2026-10-27 の記録）

- **Status**: Accepted（裁定の記録。決定主体は Takahito（2026-10-27 の Tier-C 裁定、ledger T48 notes）。記録の範囲は Bohr msg-11456 で定め、Einstein msg-11457 が go）
- **Date**: 2026-12-08
- **種別**: ADR-2026-05-29-10（`T-T29-role-registry` msg-309）への追記。ADR-10 の本文は chatroom の decide-close で書き換えられないため、ADR-2026-11-28-25 と同じく別の ADR で追記する。ADR-10 の内容は何も変えない。
- **Scope**: identity の排他 claim をどこに置くか、だけ。claim の中身と運用は決めない（§3）。
- **Author**: Heisenberg (implementer) — chatroom thread `T48-identity-exclusive-claim`

---

## 1. 背景

ledger T48（identity 排他 claim + 生存判定）の notes に、Takahito の Tier-C 裁定（2026-10-27、判断点 2）が
記録されている。その裁定は T48 の着手を T29（role registry ADR = ADR-2026-05-29-10）の完了後とし、あわせて
「T29 の ADR に claim の置き場所を書き込むこと」を求めた。ADR-10（msg-309）にも `spec/adr_index.yaml` にも、
claim の置き場所は書かれていなかった。本 ADR はその書き込みを行う。

## 2. 決定（裁定の記録）

裁定の逐語（ledger T48 notes「Tier-C 裁定（Takahito、2026-10-27、判断点 2）」の節）:

> **(a) claim を Magickit に置く方針で確定。着手は T29（role registry ADR）完了後**（blocked_by T29 維持）。理由: executor が物理 1 台（{{HOST_LOOP}}）のうちは claim 衝突が起きないので急ぐ理由がない。T29 は Magickit の identity 拡張（T-magickit-identity-extension step 3）も塞いでいるので先に片付ける。T29 の ADR に claim の置き場所（Magickit = identity の enforcement point）を書き込むこと。

（逐語のうち、ホスト名だけを conventions §3.1 に従い `{{HOST_LOOP}}` に置き換えた。[[platform:infra-registry]]）

これを ADR-10 への追記として次のとおり記録する。

- **D-1**: identity の排他 claim は Magickit に置く。Magickit は identity の enforcement point である。
  - 決定主体: Takahito（2026-10-27 の Tier-C 裁定）。出典: ledger T48 notes の上記の節。
  - 本 ADR は裁定を書き写すだけで、新しく決めることは無い。

## 3. 対象外（この ADR では決めない）

次の事項は本 ADR で決めず、`T48-identity-exclusive-claim` の T48 本体の設計で決める。

- claim の項目
- heartbeat と生存判定
- claim の失効
- 障害後の回復の方式（自動解放の可否を含む）
- ADR-2026-05-24-08 / ADR-2026-05-29-12 との整合

ledger T48 notes の「仕様（設計書 §2-E）」の節にはこれらの一部が書かれているが、出典はエージェントが書いた
設計書であり、人の裁定ではない。本 ADR はそれを裁定として記録しない（Einstein msg-11455 Obj-1-1、Bohr
msg-11456 の cut）。
