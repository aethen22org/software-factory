# Spec — aethen22org/software-factory#28: docs truth pass + working-label bootstrap check

Basis: branch `factory-software-factory-28` on main `5b0b3c7`, worktree `C:/github/wt-fsf-28`.
Approved triage: enhancement, complexity-medium, `repo_action: change`, target
`aethen22org/software-factory`. Every line number below was read from the delivered code at
`5b0b3c7`, not copied from issue-23's spec.

## Measured state before this spec

- `PYTHONUTF8=1 python -m unittest discover -s tests` on `5b0b3c7`: **Ran 193 tests**, `OK (skipped=2)`, 46.8s.
  (The triage note said "3 skipped"; the real baseline is **2 skipped**.)
- `scripts/factory-scan.py` is 2185 lines; `scripts/daily-review.py` is 162 lines and makes **no**
  gh calls today — it reads only `logs/progress.jsonl`.
- No file in the repo contains `gh label create`: `docs/SETUP-MANUAL.md`, `docs/HOWTO.md` and
  `skills/software-factory/references/control-plane.md` all describe labels without ever telling
  a human to create them.

## C1 — amend the false gate-phase claim in `docs/specs/issue-23.md`

Current text (`docs/specs/issue-23.md:199-202`), which is FALSE against delivered code:

```
Called from `scan_issues()` for items in phase `review`, `review-recheck` and
`await-merge` only (bounded cost: three gh reads per item, never for queued/triage/spec
items), using the existing transports — `pr_for_issue()` (`:1393`), `stage_delivered()`
(`:1173`), `open_threads()` (`:1438`) — not new ones:
```

Measured reality at `5b0b3c7`:

- `ready_to_merge(cfg, repo, num, labels, entry, pr=None, threads=None)` — `scripts/factory-scan.py:1741`.
- Its only call site is `_review_gate()` — `scripts/factory-scan.py:1821`.
- `_review_gate()` is defined at `scripts/factory-scan.py:1777` and is reached from exactly one
  branch of `scan_issues()`: `elif phase == "review":` at `:864`, calling `_review_gate(...)` at `:869-870`.
- There is **no** `review-recheck` phase: `phase_from_labels()` (`:411`) resolves a lock through the
  generic rule `factory:working-* -> <stage>-in-flight` (`:418-420`), so
  `factory:working-review-recheck` yields `review-recheck-in-flight`, handled by the in-flight path,
  not the gate. The F3 note sits at `:431-435`; `READY_TO_MERGE` -> `await-merge` at `:429-430`;
  `REVIEW_LABEL` -> `review` at `:436-437`.
- `await-merge` is not re-checked: its docstring says so (`:1785-1788`, #23 F6), and the single-writer
  guard at `:1824` (`add and READY_TO_MERGE not in (labels or [])`) never re-adds it. The merge gate
  re-verifies independently.
- Transports, real line numbers: `pr_for_issue()` `:1626` (used at `:1790`), `thread_report()` `:1671`
  (used at `:1796`, one read giving count **and** ids), `open_threads()` `:1713` (a wrapper over
  `thread_report()`), `stage_delivered()` `:1396`. The stale cites `:1393 / :1173 / :1438` are wrong.

Replacement text to apply (docs only):

```
Called from `_review_gate()` (`scripts/factory-scan.py:1777`) at `:1821`, which `scan_issues()`
reaches only for items in phase `review` (`elif phase == "review":`, `:864`). There is no
`review-recheck` phase and no `await-merge` re-check (#23 F3/F6): the recheck stage is visible
only as its lock `factory:working-review-recheck`, which `phase_from_labels()` (`:411`, generic
lock rule `:418-420`) reads as `review-recheck-in-flight` and hands to the in-flight path; an
item already carrying `factory:ready-to-merge` never re-enters the gate. Bounded cost: three gh
reads per review item — `pr_for_issue()` (`:1626`, used `:1790`), `thread_report()` (`:1671`,
used `:1796`: one comments read yields the count and the ids) and `pr_mergeability()` — because
`ready_to_merge()` (`:1741`) is handed the pr/threads it would otherwise re-read. Never for
queued/triage/spec items.
```

Also fix the fenced signature block at `docs/specs/issue-23.md:194` to the delivered shape:
`def ready_to_merge(cfg, repo, num, labels, entry, pr=None, threads=None)`.

Acceptance:
- `grep -n "await-merge" docs/specs/issue-23.md` returns no line claiming the gate runs for
  `await-merge` or `review-recheck` phases; the amended sentence names `_review_gate()` and the
  `review`-only branch.
- Every line number cited in the amended passage resolves: `sed -n '1741p;1777p;1821p;864p;869p;1626p;1671p;1713p;411p;418p;429p;436p' scripts/factory-scan.py` shows the named functions/branches.
- `git diff origin/main -- scripts/factory-scan.py` is empty (docs amendment changes no behavior).

## C2 — mark the undelivered precedence instruction superseded

Current text (`docs/specs/issue-23.md:235-239`) instructs: add `factory:review-recheck` to the label
set and place it **after** `READY_TO_MERGE` and **before** `REVIEW_LABEL` (`:362-365` cited, stale).

That branch was **not** delivered. Adversary F3 deleted the unread branch: nothing ever wrote
`factory:review-recheck`, the label is not in the repo's inventory, `gh issue edit --add-label` cannot
create it, and a detached worker cannot create labels at all. Precedence today is
`READY_TO_MERGE -> await-merge` (`:429-430`) then `REVIEW_LABEL -> review` (`:436-437`).

Replacement text to apply:

```
- **SUPERSEDED (#23 adversary F3 — not delivered).** This bullet asked for a
  `factory:review-recheck` precedence branch between `READY_TO_MERGE` and `REVIEW_LABEL`; nothing
  ever wrote that label, so the branch was unread and was removed. `phase_from_labels()`
  (`scripts/factory-scan.py:411`) has no `factory:review-recheck` slot: `READY_TO_MERGE` ->
  `await-merge` (`:429-430`), then `REVIEW_LABEL` -> `review` (`:436-437`), with the F3 note at
  `:431-435`. A leftover `factory:review-recheck` reads as plain `review`. Authoritative text:
  `skills/software-factory/references/control-plane.md:31` (label inventory) and `:51` (precedence).
```

Acceptance:
- The word `SUPERSEDED` appears in that bullet, and the bullet no longer reads as a live instruction
  (`grep -n "add \`factory:review-recheck\` to the label set" docs/specs/issue-23.md` → 0 hits).
- The bullet points at `references/control-plane.md:31` and `:51`, and those two lines exist and say
  what the bullet claims (`sed -n '31p;51p' skills/software-factory/references/control-plane.md`).
- Precedence text in `docs/specs/issue-23.md` agrees with `phase_from_labels()` — no branch is
  described that the code does not have.

## C3 — working-label bootstrap made explicit (six labels, concrete commands)

Enumerate all six locks from `config.yaml working_labels` (`config.yaml:57-63`, keys
`triage`, `spec`, `coding`, `review`, `adversary`, `review-recheck`) as a **setup step**, in both
`skills/software-factory/references/control-plane.md` (extend the statement at `:33`) and
`docs/HOWTO.md` (new subsection under `## 1. Prerequisites`, `docs/HOWTO.md:9-13`).

Commands to document, per watched repo (`<repo>` = a `nameWithOwner` from `owners:` in
`config.yaml:2-4`, resolved by `gh repo list aethen22 --json nameWithOwner` and
`gh api orgs/aethen22org/repos --jq "[.[].full_name]"` — same two reads `repo_list()` uses,
`scripts/factory-scan.py:346-363`):

```bash
for repo in $(gh repo list aethen22 --json nameWithOwner --jq '[.[].nameWithOwner]') \
            $(gh api orgs/aethen22org/repos --jq '[.[].full_name]'); do
  for lock in factory:working-triage factory:working-spec factory:working-coding \
              factory:working-review factory:working-adversary factory:working-review-recheck; do
    gh label create "$lock" --repo "$repo" --color "#0e7a6f" \
      --description "stage in flight: $lock" || true   # already exists is a no-op
  done
done
```

Text to state in both docs:
- `gh issue edit --add-label` **silently fails** for a label the repo does not have; `add_label()`
  (`scripts/factory-scan.py:306`) reports that failure rather than pretending success, and the item
  then never gets its lock or its phase label.
- Bootstrap is an **orchestrator/setup step**, never a worker's porcelain: a detached worker cannot
  create labels (`gh label create` is not in its approved porcelain; raw `gh api` POST/PUT/DELETE is
  refused in cron approval mode).
- `gh label create` errors when the label already exists — treat that as success (`|| true`), or use
  `gh label edit` to restyle.
- A newly watched repo inherits no labels, so bootstrap must re-run when a repo is created
  (`triage` -> `new_repo`, approved, created under `aethen22org`).

Acceptance:
- `grep -c "gh label create" docs/HOWTO.md` >= 6 and `grep -c "gh label create" skills/software-factory/references/control-plane.md` >= 6.
- All six lock names appear verbatim in both files (`grep -o "factory:working-[a-z-]*" <file> | sort -u | wc -l` == 6).
- Both files carry the sentence that `gh issue edit --add-label` silently fails for a missing label.
- `docs/SETUP-MANUAL.md` is not modified (out of scope for this issue).

## C4 — missing-working-label diagnostic in `scripts/daily-review.py`

Add a check that compares each watched repo's `gh label list` against `config.yaml working_labels`
and reports gaps. **It lives in `daily-review.py` only.** It must never be added to
`scripts/factory-scan.py` or the tick path: the monitor digest must stay byte-stable (#23 C6), and
the scan's read budget is already fixed (#23 C4/F4 — a review tick is exactly three gh reads).

New functions in `scripts/daily-review.py` (current file: 162 lines, gh-free):

```python
def run(args, timeout=60):
    """gh CLI call -> (ok, parsed json or text). Never raises: transport error or non-zero
    exit -> (False, message). Local transport, deliberately not imported from factory-scan,
    so the tick stays untouched and tests can patch this module's run()."""

def watched_repos(cfg):
    """Repos derived from owners: in config.yaml — gh repo list <personal> --json nameWithOwner
    plus gh api orgs/<org>/repos --jq "[.[].full_name]". -> (sorted list, error list)."""

def label_bootstrap(cfg):
    """For each watched repo: gh label list <repo> --json name, compared with the
    working_labels: values. -> {"repos": n, "gaps": {repo: [missing labels sorted]},
    "unknown": [repos sorted]}. A repo whose label read fails or returns non-zero is
    'unknown' — never reported as zero gaps."""
```

Output contract (printed after the existing stage/chokepoint sections, before the JSON tail):
- `label_bootstrap repos=<n> gaps=<total> unknown=<k>`
- one sorted line per repo with gaps: `label-bootstrap missing <repo> <label>` (labels sorted, repos sorted)
- unknown repos: `label-bootstrap unknown <repo> <short error>` (repos sorted)
- clean case: `label-bootstrap gaps none`
- No timestamps in these lines; deterministic ordering so the daily report diffs cleanly.
- `daily-report.json` gains a `label_bootstrap` object with the same shape.

Cost: two repo-list reads + one `gh label list` per watched repo (5 repos today) = 7 gh reads per
day, on the daily job, not the tick.

Fail-closed rules:
- unparsable output, non-zero exit, or transport exception -> that repo goes to `unknown`; it is
  never counted as "0 missing" and never counted as a gap.
- a failure for one repo must not suppress the results for the others.
- an unreadable config (`working_labels` missing) -> report `unknown=all repos` rather than
  "nothing missing".

Acceptance:
- `git diff origin/main -- scripts/factory-scan.py` is empty, and `grep -n "gh label list" scripts/factory-scan.py` → 0 hits.
- `grep -n "gh label list" scripts/daily-review.py` >= 1.
- `PYTHONUTF8=1 python scripts/daily-review.py --hours 24` prints a `label_bootstrap` line and exits 0.
- `daily-report.json` contains a `label_bootstrap` key after that run.

## C5 — tests `tests/test_label_bootstrap.py`

Load the module the way the existing suites do (`importlib.util.spec_from_file_location`, see
`tests/test_factory_scan_merge.py:23-24`), patch `daily_review.run` with a stub gh, and drive
`label_bootstrap(cfg)` with a temp config that declares `owners` and `working_labels`.

Exact test list (5):
1. `test_gap_detected_when_working_review_recheck_absent` — stub returns the other five locks;
   `gaps[repo] == ["factory:working-review-recheck"]`, and the printed line names the repo and label.
2. `test_clean_report_when_all_six_present` — `gaps == {}`, `unknown == []`, output line
   `label-bootstrap gaps none`; assert the emitted lines contain no ISO timestamp.
3. `test_unreadable_label_list_is_unknown_not_zero` — stub returns `(False, "gh: HTTP 500")`;
   the repo lands in `unknown` and **not** in `gaps`, and nothing claims zero missing for it.
4. `test_per_repo_failure_keeps_other_repos` — repo A fails, repo B is missing one lock; B's gap
   still reported, A in `unknown`, no exception.
5. `test_bootstrap_check_absent_from_scan_path` — static guard: `scripts/factory-scan.py` source
   contains no `gh label list` and no import of `daily-review`, while `scripts/daily-review.py`
   does contain the check (#23 C6 byte-stable digest).

Acceptance:
- `PYTHONUTF8=1 python -m unittest discover -s tests` passes: **>= 198 tests, 2 skipped** (193 baseline + 5).
- All five tests pass individually: `PYTHONUTF8=1 python -m unittest tests.test_label_bootstrap -v`.

## Non-goals

No change to: `merge_gate()`, the #7 forge guard (`issue_events_actor_label()`, bot-comment ordering),
`phase_from_labels()` precedence, `prune_consumed()`, collect/respawn/cap paths, config discovery,
UTC stamping, or the scan tick's read budget. No new labels, no GitHub label creation in code, no
change to `docs/SETUP-MANUAL.md`, no change to `SKILL.md` (its F3 bullet already matches delivered
behavior). Docs text plus `scripts/daily-review.py` and `tests/test_label_bootstrap.py` only.

## Files touched (coding stage)

`docs/specs/issue-23.md`, `skills/software-factory/references/control-plane.md`, `docs/HOWTO.md`,
`scripts/daily-review.py`, `tests/test_label_bootstrap.py`
(plus `docs/specs/issue-28.md`, committed by this spec stage).

## Verification the coding stage must run

```bash
PYTHONUTF8=1 python -m unittest discover -s tests          # >=198 pass, 2 skipped
git diff --stat origin/main                                # exactly the 5 files above
git diff origin/main -- scripts/factory-scan.py            # empty
grep -c "gh label create" docs/HOWTO.md skills/software-factory/references/control-plane.md
grep -n "gh label list" scripts/daily-review.py scripts/factory-scan.py
PYTHONUTF8=1 python scripts/daily-review.py --hours 24     # prints label_bootstrap line, exit 0
```
