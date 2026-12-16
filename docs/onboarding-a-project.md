# Adding a project to the loop

This page is the checklist for putting a new repository under the Stage 3 loop: what has to exist
on GitHub, on the loop host, in the repository and in the sweep config before the loop's first
role turn runs there. Each item names the code that requires it and what you see when it is
missing, so a failed first turn can be traced back to a step here.

It does not repeat the mechanisms. Those stay where they are documented:

| Topic | Where |
|---|---|
| `sweep.json` keys, discovery, launch order | `deploy/sweep.json.example` (comment block), [`deploy.md`](deploy.md) → *Which thread gets driven* |
| Preflight P0–P3 (why a role turn is refused before it starts) | `src/spirrow_mindwire/preflight.py` (module docstring) |
| `.mindwire-gate` and the bootstrap alert | [`architecture.md`](architecture.md) §8bis.5, `src/spirrow_mindwire/gate_bootstrap.py` |
| Clone slots | [`clone-slot-enable.md`](clone-slot-enable.md) |
| `.naysayer-ignore` | [`naysayer-ignore.md`](naysayer-ignore.md) |
| Stop watchdog scope | [`deploy.md`](deploy.md) → *The stop watchdog*, `src/spirrow_mindwire/stall_ledger/scope.py` |

Who does what: creating the repository and its rulesets needs an org admin (a person). Everything
from step 2 on is loop-host operations and needs no approval (`sweep.json` edits, clone arming,
quarantine clearing).

The examples use `spirrow-example` as the chatroom project and `C:/workspace/sandbox/example-impl`
as the clone. Real paths come from the infra registry.

## 1. GitHub repository

The loop refuses to start a role turn on a repository that does not meet these. All of them are
checked by preflight on every dispatch (`preflight.py`), so a gap shows up on the first turn, not
later.

- **The repository is under `https://github.com/SpirrowGames/`.** Preflight **P2** refuses any
  remote URL outside that prefix.
- **The default branch has an active ruleset the loop identity cannot bypass**, providing all three
  rule types `deletion`, `non_fast_forward` and `pull_request`. Preflight **P1** reads GitHub's
  rules for the branch and requires, for each of the three types, a ruleset that is
  `enforcement: active` (not `evaluate`) and `current_user_can_bypass: never` for the loop's token.
  Classic branch protection alone does not satisfy it. When P1 cannot confirm this, the role turn
  is never started.
- **A `develop` branch exists.** The implementer's system prompt
  (`adapters/implementer.py`, `_BASE_IMPLEMENTER_SYSTEM_PROMPT`) tells it to open its PRs against
  `develop`, and to merge feature branches only into `develop`. Merging or pushing to `main` is
  Tier C. A repository without `develop` leaves the implementer nowhere to open a PR, and the gh
  guard then denies `gh pr create` (`gh_develop_missing`) instead of letting it fall back to
  `main`. Create `develop` from the tip of `main`. The whole branch rule, including how `develop`
  is kept after a release, is [`branch-flow.md`](branch-flow.md).
- **The default branch is `main`, not `develop`.** The two items above pull in opposite
  directions when `develop` is the default branch: the P1 ruleset (`pull_request`,
  `non_fast_forward`) then lands on `develop` and the loop cannot merge there, and lifting it
  makes P1 refuse every turn. Keep `main` as the default branch (it may sit idle, with no
  releases, if the project only ever runs on `develop`) and make sure no ruleset names `develop`.
  This happened with `latchkey` (T-onboard-latchkey-to-the-loop, 2026-12-04): the repository
  started with `develop` as its only branch and default, and an org admin had to create `main`
  from it and switch the default.
- **An empty repository needs a first commit before anything else.** With no branch at all
  there is nothing to clone into a usable state and no branch for P1 to read. Push the first
  commit to `main`, make `main` the default branch, then create `develop` from it. Pushing to
  `develop` first makes it the default, which is the case above.
- **The gate's reviewer can review.** The PR-gate submits its verdict as a GitHub review from the
  login in `[naysayer_gating].review_login` (`spirrowgames-ops`), using
  `MINDWIRE_NAYSAYER_GITHUB_TOKEN`. That account needs access to the new repository.
- **CI runs on pull requests.** The gate checks CI before it reviews; a repository with no checks
  gives it nothing to read.

## 2. The implementer's clone on the loop host

```bash
git clone https://github.com/SpirrowGames/<repo>.git C:/workspace/sandbox/example-impl
bash C:/workspace/spirrow/spirrow-docs/scripts/install_githooks.sh C:/workspace/sandbox/example-impl
```

- **Its own clone.** Not a linked worktree (Claude Code anchors a worktree to the main repository,
  so writes land outside `repo_dir` and are denied), and never the daemon's own checkout
  (preflight **P0**).
- **Arm the secret guard by naming the clone**, not with `--all`. `core.hooksPath` is per clone and
  is not carried by `git clone`. Without it the first dispatch fails preflight **P3**
  (`no core.hooksPath set`). P3 also requires the force-push guard (`pre-push` carrying
  `# mindwire-guard: non-ff-expect v1`) in the same directory; the shared `githooks` directory has
  it. Check:

  ```bash
  git -C C:/workspace/sandbox/example-impl config --get --path core.hooksPath
  # → C:/workspace/spirrow/spirrow-docs/githooks
  ```

  To check that the hooks actually fire (not only that they are there), run from the daemon
  checkout: `python -m spirrow_mindwire.probe_prepush_guard C:/workspace/sandbox/example-impl`.
- **Check that `origin/HEAD` names the default branch.** `git clone` records `origin/HEAD` once
  and `git fetch` does not update it. If the default branch changed after the clone (or the
  repository was empty when it was cloned), run `git -C <clone> remote set-head origin -a` and
  check out the branch it reports.
- **Leave it clean, on its default branch.** A clone left on another branch or with uncommitted
  changes parks every candidate of the repository (`dirty-clone-parked`, reason `wrong_head` or
  `dirty_tree`; see *The stop watchdog*, `clone:<repo>`).
- **With clone slots on** (`[loop].slots_root` set in production), role turns run in
  `<slots_root>/<leaf of repo_dir>/slot-NN/`, not in this clone. The clone is still required: the
  slot copies its `core.hooksPath` and takes the repository name and `origin` URL from it. The
  first role turn creates the mirror and `slot-01`, then parks the thread with
  `workspace-untrusted`, because Claude Code trust is per path. Run `claude` once interactively in
  that slot directory, accept the trust dialog, and clear the thread's quarantine with
  `deploy/Clear-Quarantine.ps1`. See [`clone-slot-enable.md`](clone-slot-enable.md) → *Trust*.

## 3. Files at the repository root

| File | Needed | What reads it |
|---|---|---|
| `.mindwire-gate` | yes | The implementer runs `bash .mindwire-gate` before every commit (exit 0 = green). Without it the implementer falls back to whatever test suite it can find. |
| `.naysayer-ignore` | only for data files the gate should not read | The PR-gate, at the PR head. See [`naysayer-ignore.md`](naysayer-ignore.md). |
| `.mindwire-n3.toml` | no | Only classifies requests for the routing log since ADR-14 §10 (every naysayer request goes to codex). Leave it out. |
| `.mindwire-deploy.yaml` | no | Specified (`spec/deploy/per-project-deploy-rule.md`, status *proposed*) but not implemented: no code reads it. |

You do not have to write `.mindwire-gate` before onboarding. When a project has a live thread
and its clone has no `.mindwire-gate` on the working tree or on the upstream branch, the sweep opens
a system-alert thread `T-gate-bootstrap-<project>-…` in that project. Its first message says what
the gate must do. The implementer writes the file from the repository and it goes through the
PR-gate and a merge like any change. The sweep closes the alert on the first tick after the file
is there.

## 4. The sweep config

`<data_dir>/config/sweep.json` (template: `deploy/sweep.json.example`). Keep the file's line
endings, write it atomically (a temporary file, then a rename), and keep a `sweep.json.bak-<date>`
copy. The sweep reads it on every tick.

**The one required entry is `clones`:**

```json
"clones": {
  "spirrow-example": "C:/workspace/sandbox/example-impl"
}
```

The key is the chatroom project: the exact `project` string the project's threads are opened
under. The value is the absolute path of the clone from step 2. Everything that serves a project
is derived from this entry:

| What | How it uses `clones` |
|---|---|
| Discovery (`intake`, `mode: on` in production) | Every live thread of a `clones` project becomes a candidate without being listed, if its last activity is within `max_idle_days` (default 14) and it is not in `exclude`. |
| First PR-gate (`auto_gate`) | Scans the open PRs of each clone's `origin` repository and fires the gate into the thread named by the PR body's `Thread:` line. Only PRs whose base is in `gate_bases` (default `main`, `develop`) are gated. |
| PR → project mapping | An unqualified `Thread:` / `Closes-thread:` id is resolved through the clones' `origin` remotes (`repo_projects.py`). Two projects whose clones point at the same repository make that lookup ambiguous, and nothing is resolved. |
| Stop watchdog | Its projects are the `clones` keys plus the projects of `candidates` and `projects`; its repositories are the clones' `origin` remotes (`stall_ledger/scope.py`). |
| Settled close, ledger drift | Run for the same projects, when switched on. |

A project the sweep does not know about is never scanned, so it never shows up in any of these
diagnostics. The sweep's projects are only the ones `sweep.json` names: the `candidates`'
projects, the `clones` keys and `projects` (the union `scripts/unregistered_threads.py`
enumerates, see its docstring, and `settled_close/config.py` `sweep_projects`). Nothing reads the
chatroom's own project set (`sweep_projects` says why), so a project with live threads that is in
none of those three keys raises no `clones 未登録`, no `project liveness` line and no alert. Its
threads simply never get a turn. This is how `spirrow-cognilens` went unnoticed from 2026-12-05
to 2026-12-08 (T-cognilens-not-in-conductor-clones). Adding the `clones` entry is the step that
makes the project visible at all.

A project that is in `candidates` or `projects` but has no `clones` entry is scanned. Its
discovered threads appear in the digest as `clones 未登録` (not registrable), and its open PRs
are not counted (`project liveness: no clones entry`).

**Everything else is optional:**

- `candidates` — list a thread only to give it priority over discovered ones, or to keep a thread
  that has been idle longer than `max_idle_days`. Each entry needs `project`, `thread_id` and an
  absolute `repo_dir`. Do not list `T-pr-review-*` threads.
- `exclude` — `"<project>/<thread_id>"` entries discovery must never pick up.
- `projects` — chatroom projects to watch (park-wake classification) without launching anything
  for them.
- `owner_map` — only if the file already has one. When present, it turns on the resource-axis HOLD;
  add the new repository's `<host>/<org>/<repo>` key (lowercased) with its owning project. The tick
  log prints the resource it observed for each `repo_dir`, so the key can be copied from there.

## 5. loop_control

A project with no `loop_control` row runs: magickit answers `desired_state: "run"` for it
(`conductor/control.py`). To stage the onboarding (for example, to write `.mindwire-gate` by hand
first), set `hold` with `loop_control_set` before adding the `clones` entry, and `run` when you
are done.

## 6. Check the first ticks

Read `<data_dir>/logs/conductor-YYYY-MM-DD.log` after the next tick:

- No `clones 未登録` for the project in the digest, and no `project liveness: no clones entry`.
- The `unregistered intake` line counts the project's live threads (auto-registered, or why
  not). To see the same from the command line:
  `python scripts/unregistered_threads.py` from the daemon checkout.
- The first role turn passes preflight. A refusal is logged as
  `preflight-refused <project>/<thread>: exit=… check=P<n> …`, and the role is not started:
  P0 and P3 point to step 2, P1 and P2 to step 1.
- With clone slots: `slot-borrowed <key>: <slots_root>\<repo>\slot-01 …`, or a
  `workspace-untrusted` park (step 2).
- If the repository has no `.mindwire-gate` yet: a `T-gate-bootstrap-spirrow-example-…` thread
  opened in the project.

## Changing the default branch after onboarding

The slot's base branch is whatever the bare mirror's `HEAD` names (`clone_slot_prep.py`,
`_mirror_default`). That `HEAD` is set by `clone --mirror` when the mirror is created; after that
the slot preparation only runs `fetch --prune origin` on it (`_ensure_mirror`). Measured on the
`latchkey` mirror on 2026-12-05 after GitHub's default changed from `develop` to `main`:
`fetch --prune origin` brought in `refs/heads/main` and left `HEAD` on `develop`. So when the default branch changes on GitHub, the shared clone, the mirror and any
existing slot keep the old one until you change them.

Do this only inside the stop window of [`clone-slot-enable.md`](clone-slot-enable.md) →
*The stop window*, steps 1–3: the scheduled conductor task disabled with no wrapper left, no
`mindwire-loop` or `claude` process of the conductor left, and every lease in `slot-leases.json`
free. Taking the project out of `clones` stops new turns only; it does not stop a turn already
running, and that turn may be using the shared clone, the mirror or a slot that the steps below
change. Keep the task disabled until step 6 is done.

1. Take the project out of `clones` in `sweep.json` (backup and atomic write, as in step 4), so the
   first tick after the window does not start a turn before the steps below are finished.
2. Shared clone: `fetch`, `remote set-head origin -a`, check out the new default branch, clean.
3. Mirror (`<slots_root>/<repo>.git`): run `git -C <mirror> fetch --prune origin` in the mirror
   itself (the shared clone's fetch does not touch it). Confirm that
   `git -C <mirror> rev-parse --verify refs/heads/<new>` equals the shared clone's
   `origin/<new>`. Only then run `git -C <mirror> symbolic-ref HEAD refs/heads/<new>`. Pointing
   `HEAD` at a ref the mirror has not fetched leaves it naming a branch that does not exist.
4. Each existing slot: clean, not leased. The next borrow branches from the mirror's new default.
5. Re-run preflight against the shared clone; P1 must pass on the new default branch.
6. Put the `clones` line back, then re-enable the scheduled task.

History: the `latchkey` switch on 2026-12-05 was done without this stop window. It relied on the
project's only slot being untrusted, so a turn would park at `workspace-untrusted` (measured on the
loop host on 2026-12-05: slot-01 unleased and untrusted when checked during the switch).
Do not rely on that for a project whose slots are trusted.

If the repository was renamed (GitHub redirects the old URL), update `origin` in the shared clone,
the mirror and each slot in the same pass.

## Not part of onboarding

- **Deploy.** Deploys go through magickit (`deploy_request` / `deploy_approve`) and its deploy
  targets, not through MindWire. A project that deploys a service needs a target there.
- **`pr_review_sweep.json`.** It feeds the manual audit scripts `scripts/pr_review_sweep_phase*.py`;
  no tick reads it. Add the project only when you run that audit.
- **The daemon's own `[loop]` section.** The sweep rewrites `[loop].project`, `[loop].repo_dir` and
  `[conductor].task_thread_id` for every candidate; do not edit them for a new project.
