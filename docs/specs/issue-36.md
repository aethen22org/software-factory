# Spec — aethen22org/software-factory#36: stop requesting a revision once it delivers

[Approved triage](https://github.com/aethen22org/software-factory/issues/36#issuecomment-8078861546) · Bugfix, medium · Base `7d4f0aa` · Branch `factory-software-factory-36`

A revision asks for another version of the same deliverable. It is not approval to move on.
Once GitHub confirms the requested attempt delivered, the scan must stop offering that work,
forget its instructions and leave the issue at the ordinary approval gate.

## Reproduction and scope

For #35, [request 8078245256](https://github.com/aethen22org/software-factory/issues/35#issuecomment-8078245256)
used `factory: revise-spec:`. Spec attempt 2 produced [commit 9bff81c](https://github.com/aethen22org/software-factory/commit/9bff81cbef727d8a62fee5815d590537c081d225)
and [comment 8078539687](https://github.com/aethen22org/software-factory/issues/35#issuecomment-8078539687).
Replay the interval after the lock was released and before approval, with that request linked
to attempt 2. Every scan must return exactly this issue line and an empty work list:

```text
aethen22org/software-factory#35 await-spec-approval none
```

At `7d4f0aa`, `gate_comment()` drops the stage from the spaced form and leaves `-spec:` in
the hyphenated notes (`scripts/factory-scan.py:557-570`). `scan_issues()` picks the stage from
labels alone and never checks delivery (`:871-874`). Copying the rerun check verbatim would
also be wrong: the triage wait label can predate the request (`:1503-1504`).

Implementation is limited to `scripts/factory-scan.py` and `tests/test_rerun_gate.py`.
No new labels, config, automatic spawn path, live ledger repair or changes to approval rules.

## 1. Parse the request once

Keep the configured `revise_prefix`, case-insensitive owner and command checks, bot exclusion,
first non-empty command line and newest valid signal selection. Keep the comment ID separate
from the text. A canonical `(signal, id)` makes the target explicit:

| Owner command | Signal |
| --- | --- |
| `factory: revise spec: Keep A: B` or `factory: revise-spec: Keep A: B` | `revise:spec:Keep A: B` |
| `factory: revise triage: Add tests` or `factory: revise-triage: Add tests` | `revise:triage:Add tests` |
| `factory: revise: Clarify` (existing shorthand) | `revise::Clarify` |

Split only the command and stage delimiters. Preserve note case, embedded colons and continuation
lines after the actual command, even with leading blank lines. Do not copy the command into the
notes. Unknown stages and prefix lookalikes are not shorthand. Empty notes request clarification,
not work. Only a matching `await-triage-approval` or `await-spec-approval` can select a revision.
Bind shorthand to the waiting stage once; never reinterpret the same ID at the next gate.

## 2. Link one comment to the attempt it requests

Compute the ordinary phase action first. A revision can replace an idle matching wait only;
it cannot displace a verified approval, abort, merge, or any in-flight lifecycle decision.
Keep the existing `revise-triage` / `revise-spec` handoff in `pending.json`. The orchestrator
handles it; `main()` does not directly spawn these actions (`:2152-2172`). Do not add a
second launcher or change `stage_from_action("revise-triage")`.

- On first selection, record `revise_signal_id` (REST comment ID), `revise_stage` and
  `revise_attempt = next_attempt(entry, stage)`. Pass the stage and clean notes with the work.
  This is a target, **not** an increment to `<stage>_attempt`. Only a successful launch records
  the actual stage count and `run_started_at`. A refused launch cannot spend the request.
- Check the stored ID and stage **before** choosing another attempt. Require a positive target,
  `stage_attempt(entry, stage) >= revise_attempt` and a run start belonging to that stage's
  requested run or its retry. Never borrow another stage's clock or infer a link from old
  artifacts on a legacy entry. Repeated scans, including failed reads, must not move the target
  past a run that could still be verified. Keep `MAX_STAGE_ATTEMPTS` and the lock checks intact.
- Only positive evidence (§3) marks that ID and stage consumed. Persist that decision, e.g.
  `revise_consumed = true` on the same record. Do not delete the identity and rediscover it
  next tick. A different ID is fresh even with identical notes; reset the consumed flag and
  target the next attempt. A later outage cannot reopen an already verified request.
- On consumption, suppress only the revision. Keep the ordinary action and its stage, approval
  metadata and prune list. With no other action, emit `none` and enqueue nothing. Add no ID,
  timestamp, diagnostic or scope to the digest and make no GitHub write to acknowledge delivery.

## 3. Require fresh GitHub evidence

Use a strict revision probe, not `stage_delivered()` (`:1444-1486`), which deliberately treats
some read failures as success to avoid respawns. Parse times with `_utc()`. A missing, malformed,
future or unrelated `run_started_at` cannot establish delivery. Require evidence at or after the
matching start, on this issue and for this stage. Any one of these is sufficient:

- **Either stage:** a paginated issue comment with a matching stage report (triage result or spec
  report/link), a fresh `created_at` and `BOT_MARKER` at the end after trimming whitespace.
  Reject quoted markers, pings, unrelated reports and edits of pre-run comments.
- **Triage:** the current `factory:awaiting-approval` label plus a fresh `labeled` event for that
  label in paginated issue events. Mere presence, an old event or an `unlabeled` event is not proof.
- **Spec:** a new commit changing `docs/specs/issue-<n>.md` on the issue branch (`entry["branch"]`
  or `factory-<repo-name>-<n>`). Query the repository commits endpoint filtered by `sha` and
  `path`; require a commit SHA and fresh `commit.committer.date`. Branch existence, an unrelated
  head commit, a local file or the original spec commit is insufficient.

Return `True` on proof, `False` on a complete negative read, `None` when a required read or its
ordering is unusable and nothing else proves delivery. Only `is True` spends the request. With a
known request but no proof, keep `revise-<stage>` live and retain the notes. If the command read
itself fails, do not invent a signal or erase pending state.

## 4. Persist cleanup and prevent prompt leakage

Associate revision scope with its source ID and stage. Clear `entry["scope"]` to `""` on
consumption only if owned by that revision. Keep a rerun's scope and `rerun_*` bookkeeping
independent, even if the texts match. Never overwrite unrelated scope to store revision notes.

`spawn_stage_worker()` currently reads the signal, `latest_owner_comment()` and the shared scope
(`:1572-1583`). Pass the notes once, only to the matching active revision or its retry. Exclude
revision commands from generic owner guidance, without losing ordinary owner prose. A subsequent
approval transition must not forward old instructions through **any** of these paths, even when
approval and delivery are first seen on the same tick.

`main()` currently saves only for certain side effects or liveness changes (`:2275-2276`). Include
actual revision state changes in that save condition, both on pending-only selection and on idle
consumption. Use `save_ledger()`; an in-memory change alone is lost between monitor processes.

## 5. Acceptance tests

Extend the offline fixtures in `tests/test_rerun_gate.py`. Exercise the real parser (the existing
`stub_gh()` replaces it), stub paginated reads and child processes, and use a temporary ledger.

1. Cover both spellings for both stages, mixed case, leading blanks, multiline notes with colons,
   shorthand, wrong phase, invalid stage, blank notes, non-owner, bot and quoted commands.
2. Select a request, save/reload, simulate the matching launch and prove each evidence route
   independently. For #35 and the triage equivalent, reload after consumption and compare two
   sorted digests byte for byte. Assert `work == []`, no spawn, no GitHub writes and cleared scope.
3. Keep unstarted, refused, undelivered and unverifiable requests live. Include stale labels,
   comments and commits, wrong stage/path/branch, bad timestamps, malformed responses and a
   failed read followed by successful proof of the **same** attempt without another launch.
4. Check a new ID with identical notes, a live lock, the attempt cap, and a verified approval
   arriving alongside delivery. Inspect the next generated prompt for stale notes in all three
   paths. Prove unrelated rerun scope survives and existing rerun/merge precedence stays green.

Run `python -m unittest discover -s tests`. Baseline on `7d4f0aa`: 250 tests run, 2 skipped,
no failures. The revision cases above are requirements for coding, not claims about that baseline.
