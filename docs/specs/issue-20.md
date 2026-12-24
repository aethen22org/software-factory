# Spec — aethen22org/software-factory#20: merge stage reads two gh fields that do not exist

Attempt 1, stage spec. Worktree `C:/github/wt-fsf-20`, branch
`factory-software-factory-20`, base `origin/main` `38964fa`. Line numbers below were read
from that checkout (`scripts/factory-scan.py`, 1671 lines), not quoted from the triage.

## 1. What the code does today

`scripts/factory-scan.py`, merge stage:

- `merge_sha(cfg, repo, pr)` — `:1426-1432`:
  `run(["gh", "pr", "view", str(pr), "--repo", repo, "--json", "mergeCommitSha"])`, then
  `str(data.get("mergeCommitSha") or "")`.
- `open_threads(cfg, repo, pr)` — `:1448-1456`:
  `run([... "--json", "reviewThreads"])`, then `sum(1 for t in data.get("reviewThreads") if not t.get("isResolved"))`.
  Returns `(False, msg)` when the read fails or `reviewThreads` is absent (`:1451-1455`).
- `merge_stage(cfg, item, led)` consumes them at `:1527-1529` (threads) and `:1555` (sha):
  `tok, threads = open_threads(...)`; `if not tok: return blocked(f"pr={pr} {threads}")`.
  The blocked path (`:1513-1516`) logs `kind=merge status=blocked` and changes no labels, so
  the item stays `await-merge` and every tick re-requests the same merge.

Observed live: `gh pr view --json reviewThreads` fails on the installed gh — `reviewThreads`
is a GraphQL-only field, not a REST `pr view` field. So `merge_stage()` dies at `:1527-1529`
**before** any merge write, on items with zero real inline threads: PR #17 (issue #9) and
PR #19 (issue #10) both blocked there with `review threads unreadable`. `--json mergeCommitSha`
is likewise not a supported field (the supported one is `mergeCommit`), so `merge_sha()` always
returned `""`: every merge log line read `sha=none` and `ledger.merge_sha` stayed empty
(`:1561`, `:1563`).

Why the tests never caught it: `tests/test_phase_precedence.py:58-85` stubs `scan.run` and its
`pr view` branch returns a canned `{"reviewThreads": [], "state": "MERGED", "mergeCommitSha":
"abcdef…"}` (`:75-77`). The fake honors the wrong field names, so the suite is green while the
real gh cannot supply them. The regression tests below therefore assert the **command shape**,
not just the parsed value.

## 2. Replacement for `open_threads()`

Read the REST review-comments endpoint instead of a nonexistent `pr view` field, through the
paginated helper already in this module (`gh_json_pages`, `:252`, the same machinery
`issue_events_actor_label()` uses — unpaginated reads drop owner signals past page 1):

```python
def open_threads(cfg, repo, pr):
    """Unresolved inline review threads -> (ok, count). REST review comments carry no
    thread-resolution flag, so a top-level inline comment counts as one open thread;
    any resolved/isResolved key present is honoured. A read failure blocks the merge,
    never merges (#20)."""
    ok, items = gh_json_pages(["gh", "api", "--paginate",
                               f"repos/{repo}/pulls/{pr}/comments"])
    if not ok:
        return False, f"review threads unreadable: {str(items)[:200]}"
    if isinstance(items, dict):            # single-page payload
        items = items.get("comments") or []
    if not isinstance(items, list):
        return False, "review comments missing from api read"
    threads = 0
    for c in items:
        if not isinstance(c, dict) or c.get("in_reply_to_id"):
            continue                       # replies belong to their parent thread
        if c.get("resolved") or c.get("isResolved"):
            continue                       # resolved thread -> not open
        threads += 1
    return True, threads
```

Contract, unchanged in shape: `(ok, count)`; `ok == False` means "unreadable", and the message
is what gets logged. Truthiness is the contract — never compare `== True` (same rule as
`issue_events_actor_label()`).

Fail-closed rules that must hold:
- a non-zero exit / transport error from the api read → `(False, msg)` → `merge_stage()`
  blocks (`:1527-1529`) and merges nothing;
- `(True, None)` from `run()` (empty body) is **not** a zero count — it is unreadable → `(False, msg)`;
- `[]` → `(True, 0)`, which is the common case for a PR with no inline comments.

Semantics note (deliberate, conservative): counting REST review comments is **not** the same
concept as GraphQL `reviewThreads`. A thread with several comments counts as several here, and
an unresolved-but-comment-only thread cannot be distinguished from a resolved one unless the
payload carries `resolved`/`isResolved`. Over-count only ever escalates to the gate owner
(`:1530-1535`) — it can never merge something that should have waited. GraphQL would be exact
but needs `read:project`-style scopes and a different token; out of scope.

## 3. Replacement for `merge_sha()`

```python
def merge_sha(cfg, repo, pr):
    """Squash-merge commit sha of the merged PR (#13 review F4, field name fixed by #20).
    Read-only; '' when unreadable, which the log line reports as sha=none."""
    ok, data = run(["gh", "pr", "view", str(pr), "--repo", repo, "--json", "mergeCommit"])
    if ok and isinstance(data, dict):
        mc = data.get("mergeCommit") or {}
        return str(mc.get("oid") or "")
    return ""
```

`mergeCommit.oid` is the squash commit sha. `mergeCommit: null` (or an unreadable read) returns
`""`, so `:1563`/`:1566` keep printing `sha=none` and `ledger.merge_sha` stays empty — the
existing fallback behaviour is preserved, it just finally gets real data.

## 4. What must stay unchanged (hard limits)

Edits confined to `open_threads()` (`:1448-1456`) and `merge_sha()` (`:1426-1432`). The
thread-check block in `merge_stage()` (`:1527-1535`) keeps its exact order: read threads →
`blocked()` on unreadable → `_escalate_label(key, ESCALATED)` + `status=escalated` log when
`threads > 0` → merge write.

Explicitly forbidden in this PR:
- rewriting `merge_gate()` (`:1343-1403`) or `issue_events_actor_label()` — bot-comment
  timestamp ordering and the actor check are #7/#15 semantics;
- changing phase precedence (`phase_from_labels`), `ready-to-merge` rank, or teardown order
  (`:1556-1561`: close → `factory:done` → only then remove `factory:review` +
  `factory:ready-to-merge` → card → log);
- changing collect/respawn/cap semantics, `pr_for_issue()` (`:1406-1423`, no-state-filter),
  `pr_checks()` (`:1435-1445`, `none-reported` is green), `card_done()`, `probe_pid()`,
  `run_output_idle()`, digest byte-stability;
- config discovery / `resolve_locations()` (owned by PR #19, issue #10);
- UTC-stamp or `stage_delivered()` tolerance changes (owned by issue #16, coding attempt 3);
- removing or relaxing the fail-closed path, adding a retry that merges on an unreadable read,
  or switching `gh api` to GraphQL;
- no new dependency (stdlib only), no label inventory changes, no force-push.

Concurrency: PR #19 and #16 both edit `scripts/factory-scan.py`. The two hunks here
(`:1426-1432`, `:1448-1456`) are far from theirs; whichever merges first, keep the edits inside
those two functions and re-run the suite after a conflict resolution.

## 5. Regression tests — new file `tests/test_factory_scan_merge.py`

Reuse the stub machinery from `tests/test_worker_lifecycle.py` (`CFG`, `REPO`, `KEY`,
`issue_item`, `scan`, `LifecycleTest.setUp`/`tearDown` with `self.orig` restore) and the
`stub_gh` pattern from `tests/test_phase_precedence.py:58-95`. The new stub must branch on the
**api comments path before** the generic `/comments` match, and must not fake
`reviewThreads`/`mergeCommitSha`, otherwise the test again honors the wrong field names:

```python
def fake_run(args, timeout=60):
    self.gh_calls.append(list(args))
    joined = " ".join(args)
    if "api" in joined and "/pulls/" in joined and "/comments" in joined:
        return self.thread_read          # (ok, list) or (False, msg)
    if "pr view" in joined and "mergeCommit" in joined:
        return True, {"mergeCommit": {"oid": SHA}}   # or {"mergeCommit": None}
    ...
```

Tests:

1. `test_open_threads_uses_api_comments_endpoint` — assert one recorded call equals
   `["gh", "api", "--paginate", "repos/<REPO>/pulls/7/comments"]`, and assert **no** recorded
   call contains `reviewThreads`. Fixture: one top-level inline comment (`in_reply_to_id: None`)
   → `(True, 1)`.
2. `test_open_threads_counts_replies_and_resolved_as_zero` — replies
   (`in_reply_to_id: 101`) → 0; a top-level comment with `resolved: True` (and one with
   `isResolved: True`) → 0; `[]` → `(True, 0)`.
3. `test_open_threads_fail_closed` — thread read `(False, "gh api: HTTP 500")` →
   `(False, msg)` containing `review threads unreadable`; `(True, None)` → `(False, …)`.
4. `test_merge_sha_reads_merge_commit_oid` — `--json mergeCommit` is the recorded field name
   (no `mergeCommitSha` in any call); `{"mergeCommit": {"oid": "abcdef0123456789"}}` →
   `"abcdef0123456789"`; `{"mergeCommit": None}` → `""`; failed read → `""`.
5. `test_merge_stage_reaches_merge_write_when_threads_readable` — gate ok (`events` labeled
   `factory:approve-merge` by `Aethen22`, `scan.issue_events_actor_label` unpinned as in
   `test_phase_precedence.py:139-146`), checks `no checks reported` → `none-reported`, thread
   read `(True, [])` → the recorded calls include `["gh", "pr", "merge", "--squash", …]`,
   state `MERGED`, teardown order `issue close` → `--add-label factory:done` →
   `--remove-label factory:review` + `factory:ready-to-merge`, and the `kind=merge status=ok`
   note contains `merged pr=7 sha=abcdef0123456789; checks=none-reported`.
6. `test_merge_stage_blocks_without_merge_when_threads_unreadable` — thread read fails →
   `status=blocked`, **no** `pr merge` call recorded, labels untouched.
7. `test_merge_stage_escalates_on_open_threads` — `(True, 2)` → `factory:escalated` added,
   `status=escalated`, no merge write.
8. Keep `tests/test_phase_precedence.py` green: its stub's `/comments` branch returns `[]`,
   which the new `open_threads()` reads as `(True, 0)`, so its merge tests pass without edits.
   Do not weaken or delete them.

Run: `PYTHONUTF8=1 python -m unittest discover -s tests` **and** the same command with
`PYTHONUTF8` unset (pytest is not installed). Both must exit 0; that is the merge gate since
this repo has no CI.

## 6. Acceptance criteria

- `docs/specs/issue-20.md` exists on `factory-software-factory-20` and is pushed (normal push).
- `open_threads()` issues `gh api … /pulls/<pr>/comments` (paginated) and never
  `--json reviewThreads`; every read failure returns `(False, msg)`.
- `merge_sha()` issues `--json mergeCommit` and returns `mergeCommit.oid`, else `""`.
- A gate-passing item with 0 threads reaches the merge write end-to-end in tests; the log line
  and `ledger.merge_sha` carry a real sha; `sha=none` still appears when gh omits `mergeCommit`.
- `merge_gate()`, `issue_events_actor_label()`, phase precedence, teardown order,
  collect/respawn/cap, config discovery: byte-identical to `38964fa`.
- Full suite green under both UTF-8 settings. PR body says `Closes #20`.

## 7. Non-goals

- Exact GraphQL thread resolution, thread-reply collapsing, or per-thread reporting.
- Any change to gate verification, approval labels, `forge-*` detection, or who may label.
- CI/checks plumbing, card mirroring behaviour, liveness probing, digest stability.
- Resolving #10 (config discovery) or #16 (UTC stamps) — separate items, separate PRs.
