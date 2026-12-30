"""Canaries and pointer-existence guard for the loop-readable obligations manifest.

Two canaries + one INV-C guard + one grep, no skip conditions. Together they
enforce the invariants the Tier-C GO msg-737 nailed down:

- **two-prime** wiring: the *rendered* system prompt each adapter assembles from a manifest
  contains that manifest's body verbatim. This is the "prompt builder receives the
  manifest by injection" invariant in test form — the assertion is on the prompt the
  loop actually sends, not on the manifest text alone. Made cheap by the injection
  shape of the two adapter constructors.
- **two-double-prime** verbatim length: every obligation whose ``origin.moved_from`` claims a
  verbatim move from source has ``len(body) == origin.original_length``. A
  well-meaning "cleanup" that shortens or reflows the moved body reds this canary
  rather than silently drifting the loop's actual instruction away from what was
  reviewed.
- **net-new sha256** pin: every obligation *without* ``origin`` carries ``body_sha256``,
  and the loader rejects a body whose SHA-256 disagrees with it (or a malformed pin).
  The net-new counterpart of two-double-prime (T-net-new-obligation-drift-detection,
  design msg-5731).
- **INV-C** (consumer-visible placement, msg-2387 §3): a conditional obligation's
  antecedent and the landing site of the change it prescribes both reach the
  *rendered* implementer prompt, and the meta-commentary round 1 stripped stays
  out of it. All three parts in one test because the findings on that entry
  pulled in opposite directions and a guard on any part alone lets the others
  regress. Each asserts against that entry's own injected block, not against the
  whole prompt — msg-2392 §2 measured a whole-prompt ``in`` going green for a
  reason unrelated to the entry.

Canary ① (a hardcoded ``_EXPECTED_IDS_BY_ROLE`` shadow list of manifest ids in
this module) was **removed** on the naysayer round-3 finding: production code
(:meth:`~spirrow_mindwire.obligations.ObligationsManifest.render_role_obligations`)
is fully data-driven — it iterates ``manifest.for_role(role)`` and renders
whatever is present — so a rename in YAML does not break prompt construction,
and canary two-prime already asserts that whatever the manifest contains
reaches the assembled prompt. Maintaining a separate shadow list of ids in the
test suite carried the cost of dual management with no mechanical benefit to
the loop's correctness. The advisory ``obligations-readback (advisory)`` CI
check (``scripts/obligations_readback.py``, invoked from
``.github/workflows/obligations-readback.yml``) is the reader-facing check for
disappearing / renamed ids across a PR — it derives its expected set from the
PR **base revision** each run and never carries a shadow list of its own.

The CLAUDE.md §N pointer + `spec/process/README.md` imperative-pointer grep tests
live in this same module deliberately — the pointers are what keep the "put
loop-facing regulations where the loop reads them" instruction discoverable, so
their existence is checked alongside the canaries the pointers refer to. The
imperative verb ("置け") is asserted on the README, not on CLAUDE.md §N, because
the msg-733 §11.2 layout deliberately makes §N a pointer only (three lines) and
puts the imperative in the destination (`spec/process/README.md`).
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest
import yaml

from spirrow_mindwire.adapters.implementer import ImplementerSdkAdapter
from spirrow_mindwire.adapters.naysayer_sdk import (
    NaysayerSdkAdapter,
    build_naysayer_system_prompt,
)
from spirrow_mindwire.naysayer.pr_review import _build_messages, _build_pass2_messages
from spirrow_mindwire.obligations import (
    ObligationsError,
    ObligationsManifest,
    default_manifest_path,
    load_manifest,
)
from spirrow_mindwire.value_objects import Role

# --------------------------------------------------------------------------- #
# canary two-prime — the rendered system prompt actually carries the manifest body
# --------------------------------------------------------------------------- #


def test_canary_2_prime_implementer_prompt_carries_the_injected_obligations(tmp_path: Path) -> None:
    """The implementer's assembled ``_system_prompt`` contains every implementer
    obligation body from the manifest it was constructed with.

    Constructing the adapter with a **freshly loaded** manifest (rather than a
    module-global default) is what the "prompt builder receives the manifest by
    injection" invariant guarantees can be tested cheaply. If the wiring silently
    drops an obligation (mis-ordered ``\\n`` join, a role-filter bug), the exact
    body no longer appears in the rendered prompt and this fires.
    """
    manifest = load_manifest()
    adapter = ImplementerSdkAdapter(
        cwd=tmp_path, obligations=manifest, inference_base_url="http://lx"
    )
    rendered = adapter._system_prompt
    for obligation in manifest.for_role(Role.IMPLEMENTER):
        assert obligation.body in rendered, (
            f"implementer obligation {obligation.id!r} body is not in the rendered "
            "system prompt — the injection wiring is broken"
        )
        # The id label must also travel with the body so a reviewer of the prompt
        # can name what binds them, not just read the text.
        assert f"[{obligation.id}]" in rendered


def test_canary_2_prime_naysayer_prompt_carries_the_injected_obligations() -> None:
    """The naysayer's assembled system prompt contains every naysayer obligation
    body from the manifest it was constructed with.

    Uses the module-level builder (``build_naysayer_system_prompt``) so the check
    is on the same rendering path production uses.
    """
    manifest = load_manifest()
    rendered = build_naysayer_system_prompt(obligations=manifest)
    for obligation in manifest.for_role(Role.NAYSAYER):
        assert obligation.body in rendered, (
            f"naysayer obligation {obligation.id!r} body is not in the rendered "
            "system prompt — the injection wiring is broken"
        )
        assert f"[{obligation.id}]" in rendered


def test_canary_2_prime_naysayer_adapter_prompt_carries_the_injected_obligations(
    tmp_path: Path,
) -> None:
    """Also assert on the adapter's assembled prompt — the wiring under test is
    the constructor path, which is where the production naysayer actually reads it.
    """
    manifest = load_manifest()
    adapter = NaysayerSdkAdapter(cwd=tmp_path, obligations=manifest, inference_base_url="http://lx")
    rendered = adapter._system_prompt
    for obligation in manifest.for_role(Role.NAYSAYER):
        assert obligation.body in rendered


# --------------------------------------------------------------------------- #
# canary two-double-prime — moved bodies preserve the original character length
# --------------------------------------------------------------------------- #


def test_canary_2_double_prime_moved_bodies_preserve_original_length() -> None:
    """Every obligation with ``origin.moved_from`` has body length equal to the
    recorded ``origin.original_length``.

    The loader enforces this at load time too (fail-closed at the composition root
    is one instance of it), but keeping the check here as an explicit canary keeps
    the invariant visible in the test index and gives a targeted failure message
    if a future PR relaxes the loader.
    """
    manifest = load_manifest()
    moved = [o for o in manifest.obligations if o.origin is not None]
    assert moved, (
        "spec/process/obligations.yaml contains no obligations with an origin.moved_from "
        "block, yet the whole design of this manifest is to be the destination of verbatim "
        "moves out of Python source or documentation sections — check whether an OBL entry "
        "lost its origin block"
    )
    for obligation in moved:
        assert obligation.origin is not None  # for the type checker
        assert len(obligation.body) == obligation.origin.original_length, (
            f"obligation {obligation.id!r}: body length {len(obligation.body)} != "
            f"origin.original_length {obligation.origin.original_length} — restore the "
            f"verbatim text moved from {obligation.origin.moved_from!r}, or bump the "
            "recorded length in the same commit and expect it to be discussed in PR review"
        )


# --------------------------------------------------------------------------- #
# canary net-new sha256 — net-new bodies are pinned by hash
# --------------------------------------------------------------------------- #


def test_canary_net_new_bodies_match_pinned_sha256() -> None:
    """Every obligation without ``origin`` carries a ``body_sha256`` pin.

    The value itself is checked by the loader (``load_manifest()`` raising is the
    red), so this canary's own job is the part the loader deliberately leaves
    out: the key must be present on every net-new entry of the real manifest. A
    new entry added without a pin reds here.
    """
    manifest = load_manifest()
    net_new = [o for o in manifest.obligations if o.origin is None]
    assert net_new, "spec/process/obligations.yaml contains no net-new obligations"
    unpinned = [o.id for o in net_new if o.body_sha256 is None]
    assert not unpinned, (
        f"net-new obligations without body_sha256: {unpinned} — add "
        "`body_sha256: <sha256 of the body after rstrip('\n'), UTF-8, lowercase hex>`"
    )
    for obligation in net_new:
        assert obligation.body_sha256 == hashlib.sha256(obligation.body.encode()).hexdigest()


def _write_single_entry_manifest(tmp_path: Path, body_sha256: str) -> Path:
    path = tmp_path / "obligations.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "obligations": [
                    {
                        "id": "OBL-FIXTURE",
                        "role": "implementer",
                        "body_sha256": body_sha256,
                        "body": "fixture body",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return path


def test_loader_accepts_matching_body_sha256(tmp_path: Path) -> None:
    pin = hashlib.sha256(b"fixture body").hexdigest()
    (entry,) = load_manifest(_write_single_entry_manifest(tmp_path, pin)).obligations
    assert entry.body_sha256 == pin


def test_loader_rejects_body_sha256_mismatch(tmp_path: Path) -> None:
    stale = hashlib.sha256(b"the body as it was reviewed").hexdigest()
    actual = hashlib.sha256(b"fixture body").hexdigest()
    with pytest.raises(ObligationsError, match="does not match body_sha256") as excinfo:
        load_manifest(_write_single_entry_manifest(tmp_path, stale))
    assert actual in str(excinfo.value)


@pytest.mark.parametrize(
    "malformed",
    [
        hashlib.sha256(b"fixture body").hexdigest().upper(),
        hashlib.sha256(b"fixture body").hexdigest()[:63],
        hashlib.sha256(b"fixture body").hexdigest() + "0",
    ],
    ids=["uppercase", "63-digits", "65-digits"],
)
def test_loader_rejects_malformed_body_sha256(tmp_path: Path, malformed: str) -> None:
    with pytest.raises(ObligationsError, match="64 lowercase hex digits"):
        load_manifest(_write_single_entry_manifest(tmp_path, malformed))


# --------------------------------------------------------------------------- #
# INV-C (consumer-visible placement) — a conditional obligation's antecedent must
# survive into the string production actually injects.
#
# msg-2207 (PR-gate on #199) found the antecedent of
# OBL-GATE-BOOTSTRAP-CLOSE-CARVEOUT living only in a YAML `#` comment. YAML
# loaders discard comments, so the injected `body` began "その場合、" — an anaphor
# whose referent had been dropped on the way to the reader. Bohr msg-2387 §1(3)
# traced the miss to having *recorded* self-containment as a property that
# already held rather than *requiring* it: "a property written as a description
# is checked by nobody". §6(1) therefore makes it a check, and specifies that
# the check read the production injection path rather than re-parsing the YAML
# in the test — re-implementing the loader would measure a string no consumer
# ever sees, which is the same class of fault as the one being fixed.
#
# Round 3 (msg-2391) then found the *landing site* of the prescribed change —
# that it is a magickit change, not a mindwire one — living only in a comment
# too, and msg-2392 §2 showed by measurement why the obvious guard against that
# is not a guard at all: the rendered implementer prompt already contains the
# string "magickit", in the ADR index line for ADR-2026-06-04-18, so
# ``"magickit" in rendered`` was true at head b40d024 *before* any fix. Hence
# the rule this block now follows:
#
#   measuring the consumer-visible representation is not enough; the assertion
#   has to be scoped to the part of it that corresponds to the declaration under
#   test. An ``in`` against a large enough whole is true for reasons that have
#   nothing to do with the declaration.
#
# So all three parts below assert against ``_injected_block``, this entry's own
# slice of the rendered prompt (~270 chars), not against the ~17.7k-char prompt.
# The two pre-existing parts were moved onto the slice for the same reason and
# not merely for tidiness: on the whole prompt the positive part could go green
# because some *other* entry happened to carry the same sentence, and the
# negative part could go red because some other entry happened to use the phrase
# 「義務付けられなければならない」. Neither is happening today (measured: 0
# occurrences elsewhere), which is exactly the condition under which a broken
# check looks healthy.
# --------------------------------------------------------------------------- #

_CARVEOUT_ID = "OBL-GATE-BOOTSTRAP-CLOSE-CARVEOUT"


def _injected_block(manifest: ObligationsManifest, rendered: str, role: Role, entry_id: str) -> str:
    """Return the slice of ``rendered`` that is ``entry_id``'s own injected block.

    Nothing here re-implements the loader or the renderer. The obligations region
    is obtained by calling the production renderer
    (:meth:`ObligationsManifest.render_role_obligations`) and asserting that its
    output is a literal substring of the adapter's assembled prompt — which is
    itself the claim that the adapter ships what the renderer produced, so the
    architectural boundary the round-3 gate endorsed is kept and made explicit.
    The block then runs from this entry's ``[<id>]`` header to the next entry's
    header, using the id order the manifest itself reports. Splitting on ``\\n\\n``
    would be wrong: block-scalar bodies (e.g. OBL-SPEC-SCOPE-CLOSURE) contain
    blank lines of their own.
    """
    region = manifest.render_role_obligations(role)
    assert region, f"the manifest renders no obligations at all for role {role!r}"
    assert region in rendered, (
        "the adapter's system prompt does not contain the renderer's output verbatim — "
        "the injection path has changed shape, and every assertion below would be "
        "measuring a string production no longer ships"
    )
    ids = [o.id for o in manifest.for_role(role)]
    assert entry_id in ids, (
        f"{entry_id} is not among role {role!r}'s obligations — the entry was removed "
        "or its role changed"
    )
    index = ids.index(entry_id)
    start = region.index(f"[{entry_id}]\n")
    # Ends at the next entry's header, or at the end of the region for the last entry.
    next_header = f"\n\n[{ids[index + 1]}]\n" if index + 1 < len(ids) else None
    end = region.index(next_header, start) if next_header is not None else len(region)
    return region[start:end]


def test_obl_gate_bootstrap_close_carveout_body_carries_its_antecedent(
    tmp_path: Path,
) -> None:
    """This entry's *own injected block* carries its antecedent and its landing
    site, and does not carry the meta-commentary round 1 removed.

    All three parts are asserted together on purpose. The findings on this entry
    pulled in opposite directions — round 1 (msg-2111 §2) said the span was too
    wide and carried Einstein's meta-commentary, round 2 (msg-2207) said it was
    too narrow and had lost the antecedent, round 3 (msg-2391) said it never named
    the repository the prescribed change lands in — so a guard on any part alone
    leaves the others free to regress on the next edit. msg-2387 §5: the span is
    decided by role, not by length.

    The subject is ``adapter._system_prompt`` built from ``load_manifest()`` with
    no path argument, i.e. the in-repo manifest production loads, put through the
    renderer production uses — narrowed to this entry's block. Nothing here
    re-implements ``yaml.safe_load``.
    """
    manifest = load_manifest()
    adapter = ImplementerSdkAdapter(
        cwd=tmp_path, obligations=manifest, inference_base_url="http://lx"
    )
    rendered = adapter._system_prompt
    block = _injected_block(manifest, rendered, Role.IMPLEMENTER, _CARVEOUT_ID)

    # Positive part (msg-2387 §6(1)): the antecedent, verbatim from Einstein
    # msg-1968, where Einstein delimited it with 「」 inside his 処方 sentence.
    antecedent = "もし事前ロールチェックが存在して sweeper が弾かれる事実が確認された場合"
    assert antecedent in block, (
        f"the antecedent of {_CARVEOUT_ID} is not in the block this entry injects "
        "into the implementer's system prompt. A YAML `#` comment is not a place an "
        "obligation's antecedent can live: the loader discards comments, so the "
        "implementer is handed a bare 「その場合、」 with no referent (msg-2207). Put "
        f"the antecedent back in `body`.\nBlock as injected:\n{block}"
    )

    # Landing-site part (msg-2391 / msg-2392 §4): the body commands the reader to
    # 「コードとして追加実装すること」 against `chatroom_close_thread`, and
    # `chatroom_close_thread` has in-repo call sites here (src/spirrow_mindwire/
    # gate_bootstrap.py), so a reader holding only a mindwire checkout lands on the
    # wrong repository unless the body says which one. Asserted on the block, never
    # on the whole prompt: the prompt carries "magickit" in its ADR index line for
    # ADR-2026-06-04-18, so the whole-prompt form of this check passes at head
    # b40d024, before the fix (msg-2392 §2 — reproduced independently before
    # writing this).
    assert "magickit" in block, (
        f"{_CARVEOUT_ID} does not name the repository its prescribed change lands in. "
        "The carve-out is a change to magickit's server-side chatroom_close_thread; "
        "mindwire only calls that tool. Stated only in a YAML comment, the fact is "
        "discarded by the loader and the implementer searches this repository — where "
        "chatroom_close_thread really does appear — and fails to execute a cross-repo "
        f"requirement (msg-2391).\nBlock as injected:\n{block}"
    )

    # Negative part (msg-2387 §5): the framing clause of Einstein's 処方 sentence is
    # commentary *about* the obligation, not part of it, and round 1 was right to
    # strip it. Anchored on that specific clause rather than on a general
    # "no meta-commentary" heuristic, which would be unfalsifiable here.
    for meta_fragment in (
        "実装者は「コードを確認する」だけでなく",
        "義務付けられなければならない",
    ):
        assert meta_fragment not in block, (
            f"Einstein's meta-commentary {meta_fragment!r} is back in the block "
            f"{_CARVEOUT_ID} injects — round 1 (msg-2111 §2) removed it. Widening the "
            "span to restore the antecedent, or annotating it with the landing site, "
            "must not drag the framing clause back in; the antecedent is separately "
            f"quotable because msg-1968 delimits it with 「」.\nBlock as injected:\n{block}"
        )


# --------------------------------------------------------------------------- #
# pointer chain: CLAUDE.md §N (pointer only) → spec/process/README.md (imperative).
# msg-733 §11.2 deliberately splits the human-facing regulation out of CLAUDE.md,
# so the imperative verb no longer lives in §N — it lives at the destination.
# Both checks travel with the canaries because a vanished pointer is exactly the
# fail-open the fail-open-placement rule warns against (correctly-implemented
# but invisible).
# --------------------------------------------------------------------------- #


def test_claude_md_section_n_points_at_spec_process() -> None:
    """CLAUDE.md §N must exist and name ``spec/process/obligations.yaml`` as the SOT.

    The old §N.4 imperative moved out of CLAUDE.md into ``spec/process/README.md``
    per msg-733 §11.2 (§N is pointer-only now). The invariant kept here is that
    §N still names both the section header and the target file, so a reader who
    starts at CLAUDE.md still finds their way to the manifest.
    """
    # The repo root sits three levels above `spec/process/obligations.yaml`
    # (obligations -> process -> spec -> root).
    repo_root = default_manifest_path().parent.parent.parent
    claude_md = (repo_root / "CLAUDE.md").read_text(encoding="utf-8")
    assert "## §N." in claude_md, "CLAUDE.md §N section header is missing"
    assert "spec/process/obligations.yaml" in claude_md
    assert "spec/process/README.md" in claude_md


def test_spec_process_readme_carries_the_imperative_pointer() -> None:
    """``spec/process/README.md`` must be phrased in the imperative — that is where
    the "put loop-readable obligations here" rule now lives (msg-733 §11.2).

    Named file + imperative verb (Japanese "置け" is the imperative used in the
    ported §N.4). A descriptive "is where the manifest lives" is not enough (see
    the fail-open-placement rule in the same README).
    """
    repo_root = default_manifest_path().parent.parent.parent
    readme = (repo_root / "spec" / "process" / "README.md").read_text(encoding="utf-8")
    assert "./obligations.yaml" in readme
    assert "置け" in readme, (
        "spec/process/README.md must be phrased in the imperative — a descriptive "
        '"is where the manifest lives" is not enough (see the fail-open-placement rule)'
    )


# --------------------------------------------------------------------------- #
# defensive smoke on the loader itself — the composition root treats an error
# here as SystemExit, so its shape must be a proper subclass of RuntimeError
# --------------------------------------------------------------------------- #


def test_loader_produces_an_immutable_manifest() -> None:
    """The manifest and its obligations are frozen dataclasses — a downstream
    caller cannot mutate them and reintroduce the very drift the canaries guard.
    """
    manifest = load_manifest()
    assert isinstance(manifest, ObligationsManifest)
    assert isinstance(manifest.obligations, tuple)
    for o in manifest.obligations:
        # frozen=True means attribute assignment raises FrozenInstanceError
        import dataclasses

        with __import__("pytest").raises(dataclasses.FrozenInstanceError):
            o.body = "tampered"  # type: ignore[misc]


# --------------------------------------------------------------------------- #
# negative tripwire — the PR-gate messages carry NO obligation body/id.
#
# This is the executable declaration that the Tier B PR-gate face is NOT a
# delivery destination for `spec/process/obligations.yaml`. Only the
# design-time naysayer face (`build_naysayer_system_prompt`) renders the
# manifest into a prompt — the PR-gate's pass-1 messages come out of
# `naysayer/pr_review.py::_build_messages` (the SINGLE production entry
# point that constructs the ChatMessages actually sent to Lexora on the
# verdict pass), and `_build_pass2_messages` for the pointer pass; neither
# calls `render_role_obligations` anywhere on that path (verified 2026-08-30
# in T-obligations-not-reaching-pr-gate — a full-history pickaxe on the two
# PR-gate prompt modules for "OBL-" and for verbatim obligation body fragments
# returned zero commits: this face has never carried any obligation body).
#
# CHOICE OF UNIT-UNDER-TEST — assert on `_build_messages` (and its pass-2
# sibling), NOT on the helper `build_pr_review_pass1_system_prompt` from
# `pr_review_adr_pointers.py`. That helper is one of the parts the driver
# uses today; a future edit could bypass the helper and wire
# `render_role_obligations` directly into `_build_messages`, and testing
# only the helper would leave that leak invisible. `_build_messages` /
# `_build_pass2_messages` are the actual production entry points — testing
# THEIR output is what pins "no manifest body reaches the PR-gate", however
# the internal construction changes.
#
# SCOPE — this test is a WIRING tripwire, not an INTENT detector.
# It fails only when a body/id from the manifest actually appears in the
# rendered PR-gate messages. It does NOT detect that a newly added
# `role: naysayer` obligation was meant to reach the PR-gate: adding an entry
# to `spec/process/obligations.yaml` without also wiring the PR-gate builder
# to `render_role_obligations` leaves this test green. There is no machine
# detector for intent-side face-mismatch — see
# `spec/process/README.md` §「`./obligations.yaml` の配送範囲は naysayer
# の片面 (design-time) だけである」and specifically its §「意図の申告を
# 検出する機械は存在しない」. If you are adding a route for a PR-gate
# obligation, you must edit BOTH this test (positive assertion of the new
# body appearing in the PR-gate messages) AND the PR-gate builder — a green
# CI on an obligations-only change is not proof of delivery.
# --------------------------------------------------------------------------- #


def test_pr_gate_pass1_prompt_carries_no_obligation_body() -> None:
    """The PR-gate pass-1 messages (as produced by
    `naysayer.pr_review._build_messages` — the SINGLE production entry point
    for the verdict pass) contain no obligation body or id from the
    loop-readable manifest — for any role.

    Asserts on ALL entries in the manifest (not just `role: naysayer`) so that
    if `_MANIFEST_ROLES` is ever extended (e.g. a `proposer` face) this test
    will still hold the PR-gate face empty until the wiring is explicitly
    added. The wiring change is what should red this test, at which point the
    author must edit here to declare which entries the PR-gate is now
    delivering (positive assertion), together with the builder change.

    Also asserts on `_build_pass2_messages` output — the pointer pass is
    structurally quarantined from the verdict (see
    `pr_review_adr_pointers.py`), but leakage of an obligation body into
    its system prompt would still constitute delivery to the PR-gate face
    and must red this test.
    """
    manifest = load_manifest()
    # Concatenate the system + user text from BOTH production entry points.
    # A dummy diff / slug is enough — the manifest bodies must not appear
    # anywhere in what the driver actually hands to Lexora, regardless of
    # which ChatMessage carries them.
    pass1 = _build_messages("dummy-diff", "owner/repo#0")
    pass2 = _build_pass2_messages("dummy-diff", "owner/repo#0")
    rendered = "\n".join(msg.content for msg in (*pass1, *pass2))
    for obligation in manifest.obligations:
        assert obligation.body not in rendered, (
            f"obligation {obligation.id!r} body appears in the PR-gate messages "
            "(pass-1 `_build_messages` or pass-2 `_build_pass2_messages`) — this "
            "face has never been a manifest delivery destination; if you are "
            "adding routing on purpose, edit this test to a positive assertion in the "
            "same commit and see spec/process/README.md §「`./obligations.yaml` の"
            "配送範囲は naysayer の片面 (design-time) だけである」"
        )
        assert f"[{obligation.id}]" not in rendered, (
            f"obligation id label [{obligation.id}] appears in the PR-gate messages "
            "— same rule as the body assertion above"
        )


# --------------------------------------------------------------------------- #
# SPEC-2026-09-20 §4-1 / §4-2 verbatim-body invariant (Bohr msg-3991 objection 2).
#
# The landed spec `spec/design/T-spec-pin-hardening-and-id-audit.md` is the SOLE
# source of truth for OBL-SPEC-PIN and OBL-SPEC-RECEIPT bodies (A-32 of that
# spec — the body-only 一意判定 depends on byte-exact match). These tests read
# the spec file at runtime and compare its §4-1 / §4-2 YAML fence content
# against the corresponding entry's body in `spec/process/obligations.yaml`;
# hardcoding the expected text into the test would create triple-management
# (spec / manifest / test), which msg-3991 objection 2 forbids.
#
# The spec file is landed on main (SPEC-2026-09-20 D-19 immutability) so its
# content is the invariant; drift is a manifest bug, never a spec correction.
# --------------------------------------------------------------------------- #


_LANDED_SPEC_PATH = (
    Path(__file__).resolve().parents[1] / "spec" / "design" / "T-spec-pin-hardening-and-id-audit.md"
)


def _extract_yaml_block_from_spec_section(spec_text: str, section_heading: str) -> str:
    """Return the parsed ``body:`` field of the YAML block inside *section_heading*.

    Slices the markdown between ``section_heading`` and either the next
    ``### `` / ``## `` heading or end-of-file, finds the first ```` ```yaml ````
    fence in that slice, and returns the ``body:`` of the first list entry
    inside the fence. The fence-closing ```` ``` ```` line is INCLUDED-until
    (not INCLUDED-through) so the captured content ends with the trailing
    ``\\n`` that YAML block literals preserve — the same convention
    :meth:`~spirrow_mindwire.obligations.load_manifest` normalises with
    ``body.rstrip("\\n")``, so this helper also strips one trailing newline
    for a like-for-like comparison against the loaded body.

    The end-of-file alternative matters even though today's spec follows
    every extracted section with another heading: PR-review #335 round-1
    finding (BLOCKING #2) — a helper that crashes on the last section of
    a file is a shape latent for regression the day a future spec revision
    puts a section at the end. ``\\Z`` in the lookahead makes the helper
    total over "section is at EOF" so a later change to the spec's shape
    does not silently red this test with an opaque ``AssertionError:
    section not found`` on an existing manifest.

    The H1 alternative ``\\n# `` is a symmetric defence (PR-review #335
    round-2 ADVISORY #3): omitting it would silently absorb content
    across an H1 boundary and hand the reader whichever YAML fence
    happened to appear later, if any. Neither current nor foreseeable
    spec placement is affected, but the extractor is not the place to
    take a "we do not do that today" shortcut on a boundary term.
    """
    heading_re = re.escape(section_heading)
    match = re.search(
        rf"{heading_re}[^\n]*\n(.*?)(?=\n# |\n## |\n### |\Z)",
        spec_text,
        re.DOTALL,
    )
    assert match, f"section {section_heading!r} not found in landed spec"
    section = match.group(1)
    fence_match = re.search(r"```yaml\n(.*?)```", section, re.DOTALL)
    assert fence_match, f"no ```yaml fence in section {section_heading!r}"
    fence_content = fence_match.group(1)
    parsed = yaml.safe_load(fence_content)
    assert isinstance(parsed, list) and parsed, (
        f"fence content in section {section_heading!r} did not parse to a non-empty list"
    )
    body = parsed[0]["body"]
    assert isinstance(body, str)
    # Match `spirrow_mindwire.obligations._parse_entry`'s normalisation so the
    # comparison is on the same shape production code compares (the loaded body
    # never carries a trailing block-literal newline).
    return body.rstrip("\n")


def test_obl_spec_pin_body_matches_landed_spec_section_4_1() -> None:
    """OBL-SPEC-PIN body in obligations.yaml == §4-1 body in the landed spec.

    A-32 of SPEC-2026-09-20 requires the OBL-SPEC-PIN body to be readable in
    isolation — the whole point of the "body-only 一意判定" invariant is that
    the string a runtime agent reads matches the string a design reviewer
    reviewed. The spec's §4-1 YAML fence is the reviewed artifact; the
    manifest is the runtime artifact; a drift between them means a runtime
    agent is bound by text nobody reviewed. This test reads the spec at
    runtime (Bohr msg-3991 objection 2: no hardcoded copy of the spec text
    in the test file) and rejects any drift.
    """
    spec_text = _LANDED_SPEC_PATH.read_text(encoding="utf-8")
    expected = _extract_yaml_block_from_spec_section(spec_text, "### §4-1")
    manifest = load_manifest()
    actual_entries = [o for o in manifest.obligations if o.id == "OBL-SPEC-PIN"]
    assert len(actual_entries) == 1, "OBL-SPEC-PIN must appear exactly once"
    actual = actual_entries[0].body
    assert actual == expected, (
        "OBL-SPEC-PIN body drifted from "
        "spec/design/T-spec-pin-hardening-and-id-audit.md §4-1 "
        f"(spec len={len(expected)}, manifest len={len(actual)}). "
        "SPEC-2026-09-20 A-32 requires byte-exact match — the spec is the SOT "
        "(D-19 immutability). Either restore the manifest body, or open a "
        "successor spec if the spec text needs to change."
    )


def test_obl_spec_pin_body_states_omitted_mode_is_resolved() -> None:
    """OBL-SPEC-PIN says, in its own text, that a pin with no `mode` is resolved.

    SPEC-2026-09-20 §3-A makes `mode` optional with default `resolved`, but
    the r7 body named only an unknown value (MISSING_FIELD) and `bootstrap`,
    so a valid resolved pin with no `mode` could not be decided from the
    body alone (A-32) and an agent halted on one (spirrow-lexora
    T-syntax-units-api msg-1497; spirrow-mindwire
    T-resolved-spec-pin-without-mode-is-rejected, r8). Whitespace is
    normalised so a permitted re-wrap of the body does not break this check
    (Einstein advisory on that thread); the byte-exact §4-1 match and the
    body_sha256 pin stay the strict checks.
    """
    manifest = load_manifest()
    entries = [o for o in manifest.obligations if o.id == "OBL-SPEC-PIN"]
    assert len(entries) == 1, "OBL-SPEC-PIN must appear exactly once"
    normalised = " ".join(entries[0].body.split())
    assert "A pin with no `mode` field at all is a resolved pin" in normalised
    # The unknown-value rule is kept: an absent field is the only default.
    assert (
        "A pin whose `mode` field carries any value other than `resolved` or "
        "`bootstrap` is also MISSING_FIELD"
    ) in normalised


def test_extract_yaml_block_stops_at_h1_boundary() -> None:
    """The extractor must stop at an H1 heading, not silently cross it.

    PR-review #335 round-2 ADVISORY #3: an extractor that stops at H2/H3
    but not H1 could silently absorb the content of a later section if an
    H1 is placed between them. This test constructs a spec where the
    target section is followed by an H1 heading whose own body contains a
    ```yaml fence — the extractor must stop at the H1 and NOT return
    the H1's fence content.
    """
    tiny_spec = (
        "---\nspec_id: SPEC-TEST\n---\n\n"
        "### §4-1 target section\n\n"
        "```yaml\n"
        "- id: OBL-TARGET\n"
        "  role: implementer\n"
        "  body: |\n"
        "    the intended body\n"
        "```\n\n"
        "# next H1 section\n\n"
        "```yaml\n"
        "- id: OBL-WRONG\n"
        "  role: implementer\n"
        "  body: |\n"
        "    the wrong body that must NOT be returned\n"
        "```\n"
    )
    body = _extract_yaml_block_from_spec_section(tiny_spec, "### §4-1")
    assert body == "the intended body", (
        "extractor silently absorbed content across the H1 boundary and "
        f"returned the wrong body: {body!r}"
    )


def test_extract_yaml_block_handles_section_at_end_of_file() -> None:
    """The extractor must not crash when the target section is the last in the doc.

    PR-review #335 finding (BLOCKING #2): the previous lookahead form
    ``(?=\\n### |\\n## )`` fails on a section that is the last one in the
    document (no subsequent heading before EOF), leaving the caller with an
    opaque ``AssertionError: section not found``. The helper now also
    accepts ``\\Z`` (end of string) as a valid terminator; this test pins
    that behaviour by constructing an in-test spec where the target section
    is followed by nothing.
    """
    tiny_spec = (
        "---\nspec_id: SPEC-TEST\n---\n\n"
        "# Header\n\n"
        "## §4 body\n\n"
        "### §4-1 last-section-in-doc\n\n"
        "```yaml\n"
        "- id: OBL-TEST\n"
        "  role: implementer\n"
        "  body: |\n"
        "    the only sentence\n"
        "```\n"
    )
    body = _extract_yaml_block_from_spec_section(tiny_spec, "### §4-1")
    assert body == "the only sentence"


def test_obl_spec_receipt_body_matches_landed_spec_section_4_2() -> None:
    """OBL-SPEC-RECEIPT body in obligations.yaml == §4-2 body in the landed spec.

    Same rationale as ``test_obl_spec_pin_body_matches_landed_spec_section_4_1``:
    A-33 (the successor of A-28) pins the receipt-form to 13 codes with
    NO-PIN/BOOTSTRAP as the sole worked-form code, and a drift between the
    spec and the manifest would make the runtime receipt shape divergent from
    the reviewed one.
    """
    spec_text = _LANDED_SPEC_PATH.read_text(encoding="utf-8")
    expected = _extract_yaml_block_from_spec_section(spec_text, "### §4-2")
    manifest = load_manifest()
    actual_entries = [o for o in manifest.obligations if o.id == "OBL-SPEC-RECEIPT"]
    assert len(actual_entries) == 1, "OBL-SPEC-RECEIPT must appear exactly once"
    actual = actual_entries[0].body
    assert actual == expected, (
        f"OBL-SPEC-RECEIPT body drifted from spec/design/T-spec-pin-hardening-and-id-audit.md §4-2 "
        f"(spec len={len(expected)}, manifest len={len(actual)})."
    )


# --------------------------------------------------------------------------- #
# T-fix-now-vs-followup-is-mechanical (DECIDED msg-5233; design Bohr msg-5241 §2).
# Delivery itself is covered by the canary two-prime tests above (every entry of a role);
# these pin what those canaries cannot: the role each entry is filed under, that the bodies
# name the threshold only by reference, and that the command they teach is the real one.
# --------------------------------------------------------------------------- #


def test_fix_now_obligations_are_filed_under_their_roles() -> None:
    manifest = load_manifest()
    roles = {o.id: o.role for o in manifest.obligations}
    assert roles["OBL-FIX-NOW-DEFAULT"] is Role.IMPLEMENTER
    assert roles["OBL-FIX-NOW-REVIEW"] is Role.NAYSAYER


def test_fix_now_obligation_bodies_carry_no_threshold_number() -> None:
    from spirrow_mindwire.naysayer import pr_review

    manifest = load_manifest()
    bodies = [o.body for o in manifest.obligations if o.id.startswith("OBL-FIX-NOW-")]
    assert len(bodies) == 2
    for body in bodies:
        for n in (pr_review._DIFF_WARN_THRESHOLD, pr_review._MAX_DIFF_CHARS):
            assert str(n) not in body and f"{n:,}" not in body
        assert "`mindwire pr-diff-size" in body


def test_fix_now_default_teaches_the_real_command_and_revert_format() -> None:
    from spirrow_mindwire import cli

    (entry,) = [o for o in load_manifest().obligations if o.id == "OBL-FIX-NOW-DEFAULT"]
    # The command line the body teaches parses with the real CLI parser.
    args = cli._build_parser().parse_args(["pr-diff-size", "--repo", "o/r", "--pr", "1"])
    assert args.command == "pr-diff-size"
    assert "`mindwire pr-diff-size --repo <owner/repo> --pr <n>`" in entry.body
    assert 'Revert "<original commit subject>" — moved to follow-up <tracking thread ID>' in (
        entry.body
    )
    assert "exit 3" in entry.body and "exit 0" in entry.body
    assert "force-push" in entry.body
