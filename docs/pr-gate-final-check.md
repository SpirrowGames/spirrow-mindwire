# PR gate final check (after the review-round cap)

Thread `T-pr-gate-cap-final-closure-check`. Rulings: msg-12644 D-1..D-4 (Takahito, 2026-12-17) and
msg-12781 (2026-12-18). Design: Bohr v2 (msg-12676) .. v10 (msg-12805), go'd by Einstein after v10.
Code: `naysayer/final_check.py` (pure parts), `final_check_material.py` (what the model sees),
`final_check_store.py` (locks and the sidecar), `final_check_driver.py` (the order of the steps),
and the entry in `pr_review.py` (`_final_check_gate`).

## What it does

When the gate has posted `max_review_rounds` verdict reviews on a PR and the author pushes a new
head H after the last one (L), the naysayer judges **once** whether every open blocking objection
of L is fixed exactly as its `fix_min` or `fix_cut` proposed, with no other behaviour added and CI
green. The answer is either an APPROVE or a COMMENT that hands the PR to the human as a Tier-C
`dispute` (D-3). It never posts REQUEST_CHANGES (D-2). Merges stay as they are (D-4).

## When it acts

Only with `[naysayer_gating] final_check = true` (the default), `max_review_rounds > 0`,
`shadow = false` and a wired review outbox. Otherwise the cap escalation is exactly as before.

Entry, with CI green (any other CI state is the L1 CI gate's, unchanged):

| Situation | What happens |
|---|---|
| Cap hit, H ≠ L, L went out through the outbox (L's GitHub review id = the outbox's `submitted.review_id`, the intent's head = L, event APPROVE / REQUEST_CHANGES) | The final check starts (one claim) |
| Cap hit, H ≠ L, L not in the outbox (capped before the outbox was wired, or the record was compacted) | The old cap escalation |
| Cap hit, H = L, L APPROVED | The prior APPROVE is re-emitted (head-unchanged skip) |
| Cap hit, H = L, L CHANGES_REQUESTED | A COMMENT hold with no claim; the final check runs on the next head |

## Reasons it hands to the human

Before the model: `ledger_unreadable`, `ledger_over_budget`, `last_review_partial`,
`empty_set_unexplained`, `ids_invalid`, `fix_option_missing`, `changed_after_approve`,
`no_open_objections`, `delta_unreadable`, `base_moved`, `prompt_over_budget`. The call:
`model_unavailable` (Lexora non-2xx, e.g. 502), `final_check_interrupted` (sent, outcome unknown),
`backend_unverified` (the cost row does not prove codex answered). The answer: `final_check_unparsed`,
`output_incomplete`, `not_fixed`, `unclear`, `beyond_fix`, `weakens_verification`,
`regression_in_delta`. Before the post or on a later visit: `head_moved`, `ci_changed`,
`approve_undelivered`, `final_check_spent`.

What the driver guarantees: every open blocking objection and every hunk of the delta is answered,
and no answer outside the allowed set passes. It cannot guarantee that the model reads the code
correctly.

The delta is judged automatically only when L and H have the same merge-base; a PR that took in a
base update after the cap goes to the human (`base_moved`).

## Cost

The model is the Lexora naysayer tier (naysayer-codex, `codex_only`, ChatGPT Pro subscription):
no metered billing, no fallback to another model, no retry (msg-12781). The cost-row read-back
refuses an answer a backend other than codex gave; it does not undo a call already made.

## Records, locks and what to keep together

- **Sidecar** `<outbox>.final_check.jsonl`: `fc_claim`, `fc_result`, `fc_override`, append-only,
  fsync'd, parsed as strictly as the outbox. A corrupt sidecar stops the final check until a
  person repairs it. **Keep, move and back up `<outbox>.jsonl` and `<outbox>.final_check.jsonl`
  as one unit.**
- **Per-PR lock** `<outbox>.fc.<owner>__<repo>__<n>.lock`, held for the whole final check of one
  PR. The outbox lock is taken only briefly (sidecar reads/appends, the post), never across the
  model call, and always after the per-PR lock. The per-PR lock is waited on for at most the
  Lexora client timeout + the attest deadline + 660 s; the main waits inside it are the model
  call, the cost-row read-back, the head/CI re-check, the outbox lock wait (up to 600 s) and the
  POST with its retries.
- **GitHub markers.** Each final-check review carries one hidden line
  `<!-- mindwire:final-check v1 claim=… outcome=… reasons=… head=… -->` as the last line above the
  verdict footer. `trusted_fc_markers` is the only reader. It rejects: posts by any login other
  than the gate's, markers anywhere but that position (quotes and code blocks included),
  outcome/state pairs other than approve/APPROVED, approve/DISMISSED and human/COMMENTED, and
  malformed claim ids. It cannot reject a well-formed but never-issued claim id posted by the
  gate's own login: that login is inside the trust boundary, and there is no separate ledger of
  issued ids (so the evidence survives the loss of the sidecar).

**Residual risk.** If the sidecar is lost before the GitHub marker of the latest result — or of a
later switch to the human — exists, that record is gone: e.g. after the claim only, after
`fc_result` but before the post, after a rejected POST, or a `fc_override{human}` after an
earlier final APPROVE. Losing the whole sidecar never turns into a wrong approval: restoring an
approval needs `fc_result{approve}` for the same head as well as the APPROVED marker; a claim known
only from its marker is re-appended (`fc_claim` with the marker's head) and handed to the human.

## Tally

Per (repository, PR, claim id), from the sidecar and trusted markers only (`final_check.tally`):
started, approved (APPROVED markers only — a dismissed one counts as started, not approved),
decided for the human, and delivered to the human. Old-style cap escalations are not counted; the
pre-feature cap count stays in the `rounds_capped` log. The log line `naysayer final_check …` is
auxiliary.
