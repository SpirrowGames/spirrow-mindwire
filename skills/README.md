# Manual-lane skills

Canonical copies of the two user-level Claude Code skills the manual lane runs:

| repo file | installed as |
|---|---|
| `skills/mindwire-turn/SKILL.md` | `~/.claude/skills/mindwire-turn/SKILL.md` |
| `skills/mindwire-operator/SKILL.md` | `~/.claude/skills/mindwire-operator/SKILL.md` |

The repo file is the source; the installed file is a copy of it. Edit the repo file, through a
PR, never the installed one. `tests/test_mindwire_turn_skill_thread.py` checks the repo copies
(T-conductor-passes-thread-to-session-tools).

## Placeholder

`mindwire-turn` writes the Magickit `user` value as `{{USER_SERVICES}}`. The real value is not
written in this public repository (conventions §3.1; the commit hook refuses it). Its value is
the `{{USER_SERVICES}}` row of the infra registry (`spirrow-docs`
`docs/platform/infra-registry.md`). Installing replaces the placeholder with that value. So the
installed file is the repo file **rendered**, not a byte copy, and every hash below is the hash of
the rendered file.

## Install (one way: repo → installed copy)

Run on the manual-lane operator host (ADR-2026-10-09-23), from this checkout, for each skill
`<skill>` in `mindwire-turn` / `mindwire-operator`. `<dest>` is `~/.claude/skills/<skill>`.

1. **The CLI first.** `mindwire-turn` calls `mindwire turn-eligible`, run with `uv run` from the
   mindwire checkout. Bring that checkout to the commit you install from (fast-forward only) and
   record its `HEAD`. Check `uv run mindwire turn-eligible --help` works. Then do one real read
   against a thread that exists, and record the JSON next to the value you expect for the message
   named by its `last_msg_id`. A `thread_not_found` answer is a failed check, not a pass. Do not
   install the skills until this step passes.
2. **Check the installed file has no local edits.** `<dest>/.installed-from` holds the commit
   and the sha256 of the file the last install wrote. If `sha256sum <dest>/SKILL.md` differs from
   that hash, someone edited the installed file. Stop, and bring the edit into the repo through
   a PR first. On the first install there is no `.installed-from`. The baseline is then the hash
   of the installed file as last recorded in a commit message under `skills/` (`git log --
   skills/`, the newest commit that names an "installed sha256"): the import commit, or a later
   commit that folded an installed-only edit into the repo.
3. **Render and copy:**

       sed 's/{{USER_SERVICES}}/<value from the registry>/g' skills/<skill>/SKILL.md > <dest>/SKILL.md

   (`mindwire-operator` has no placeholder, so this is a plain copy.)
4. **Verify and record.** Render the repo file again to a scratch location under
   `.git/mindwire-scratch/`, and check its sha256 equals `sha256sum <dest>/SKILL.md`. Then write
   `<dest>/.installed-from` with two lines: `commit <git rev-parse HEAD>` and
   `sha256 <the installed file's sha256>`.

Nothing synchronises the copies automatically. A change takes effect when it is installed.
