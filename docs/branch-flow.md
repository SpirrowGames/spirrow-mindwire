# Branch flow for every repository the loop works in

This file is the single source of truth (SOT) for the branch rule of every repository the
autonomous loop works in. `deploy.md` and `onboarding-a-project.md` link here instead of
restating it, and a target repository carries at most a one-line pointer to this file. Decided
in T-enforce-develop-branch-flow-all-repos (Takahito's ruling 2026-12-09; design v0.1 D5, Bohr
msg-11656, approved through v0.8, Einstein msg-11673).

**Why the SOT is here and not in each target repository.** The implementer runs with
`setting_sources=[]` and does not read a target repository's `CLAUDE.md` or docs. The rule binds
the loop only through code, and the code that enforces it lives in this repository (below). This
closes the follow-up the old "Where this rule has to live" note in `deploy.md` left open.

## The flow

**feature → develop → release → main.**

- Every repository the loop works in has a `develop` branch, cut from the tip of `main`.
- The default branch is `main`, never `develop`, and no ruleset names `develop`. A ruleset on
  `develop` stops the loop from merging there (see `onboarding-a-project.md`).
- Feature PRs target `develop`. The loop merges an APPROVEd, CI-green PR into `develop` itself
  (the MERGE route; Tier A under ADR-2026-05-23-07).
- A PR into `main` is a release PR only: its head is `develop` or `release/<name>`. The loop may
  open one; merging it is the human's Tier-C step, never the loop's.
- Production follows `main`. mindwire's daemon checkout tracks `origin/main`
  (`deploy/sync-repo.ps1`); every deploy target reads `origin/main`; magickit deploys only on
  Takahito's instruction (ADR-2026-10-22-24). A merge into `develop` reaches production only
  through a release PR that a human merges.
- An urgent fix is cut from `main` as `release/<name>` and released the same way.
- `develop` is never deleted and never re-cut from `main`. Deleting the base branch moves its
  open PRs onto `main`.

## After a release: bringing develop up to main

Two ways, chosen by what is on `main` and not on `develop` (design v0.3 Obj-2-4):

- **Fast path (fast-forward).** Only when all three hold: `main` is ahead of `develop`; the only
  commit on `main` that `develop` lacks is the release PR's merge commit; and that merge commit's
  second parent is the release PR's head. Then `git push origin origin/main:refs/heads/develop`,
  without force. A person (or Fermi) does this. It is the voxelworld procedure marked
  `EPHEMERAL-DEVELOP-PROCEDURE-V1` in voxelworld `docs/branching.md`. That text lives in another
  repository and is not copied here; whether every step of it agrees with the three conditions
  above has not been checked from this repository.
- **Back-merge PR (everything else).** A hotfix release (`release/*` with its own commits), a
  squash-merged release, or `main` and `develop` that have diverged: the implementer cuts
  `sync/main-to-develop-<YYYYMMDD>` from `origin/main` and opens a PR into `develop`. It goes
  through the gate like any PR, and the loop merges it.

Merge release PRs with a merge commit so the fast path stays available. A squash merge does not
break anything; it only sends the sync down the back-merge path.

## What enforces it

| Rule | Where | What happens when it does not hold |
|---|---|---|
| A PR targets `develop`; `main` only for a release head | gh guard D1, `src/spirrow_mindwire/gh_write_guard.py` (`_pr_create_base_key`) | `gh pr create` is denied as `gh_base_not_develop` |
| `develop` exists in the clone | gh guard D1 | `gh pr create --base develop` is denied as `gh_develop_missing`; the deny text says to stop and ask for develop to be created, never to fall back to `main` |
| A verdict counts only on the base it was given against | R6 key (head, base), `conductor/gate_records.py` (`verdict_heads_on_base`) | a PR whose base moved is reviewed again |
| A failed loop merge into `develop` reaches a person | `MERGE_SELF_INSTRUCTION`, `conductor/gate_records.py` | the implementer queries develop and the PR, then hands a manual develop merge to the human |
