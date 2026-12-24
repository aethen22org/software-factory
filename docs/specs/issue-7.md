# Spec — software-factory#7: make label approvals unverifiable by the pipeline

Base: merged `origin/main` @ `af82744` (worktree `C:/github/wt-fsf-7`, branch
`factory-software-factory-7`). All line numbers below are from that commit, not from the
main checkout (which sits on unmerged PR #4).

## Problem

Pipeline writes use the gate owner's token, so every `labeled` event — including a stage
worker applying `factory:approve-triage` to itself — reports `actor.login == Aethen22`.
`issue_events_actor_label()` (scripts/factory-scan.py:320-332) accepts actor alone, so a
worker that labels itself advances the phase (observed on #5). Fix: move verification from
"who labeled" to "was anything bot-written at or after the label", plus a post-run assertion
that strips a label forged inside a run window.

## 1. Approval by timestamp ordering (scripts/factory-scan.py)

New shared helper (placed next to `same_login`, :284):

```python
def _parse_ts(value):
    """GitHub ISO timestamps may end in 'Z'; fromisoformat needs an offset on 3.7-3.10."""
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    return datetime.fromisoformat(value)
```

`issue_events_actor_label(repo, num, want_label, gate_owner)` (:320-332) changes contract:

- Fetch events with `--paginate` (today :322 fetches page 1 only, so a late label is missed).
- Find the newest `labeled` event matching `want_label` whose actor folds to the gate owner;
  record its `createdAt`.
- Fetch comments with `--paginate` and reject the approval if any comment whose body contains
  `BOT_MARKER` (:144) has `created_at >= labeled.createdAt`. `>=` deliberately treats a same
  second as bot-authored: a worker posts its stage comment, then labels, so a self-approval
  always has a bot comment at or after it. A human approval written after the last bot
  comment does not.
- Return `{"actor": login, "ts": createdAt}` when the approval holds, else `None`.
  Truthiness is unchanged (`None` falsy, dict truthy), so the only caller (:416,
  `if lab in labels and issue_events_actor_label(...)`) keeps working. No other call site
  exists; callers must not compare `== True`.

`scan_issues` (:389-474):

- Approval loop (:414-418) keeps `approved[stage] = True` (pending.json consumers unchanged)
  and additionally collects `approval_meta[stage] = record`. An approve-* label is NOT evaluated
  while the same stage still holds `factory:working-<stage>`: the in-flight worker owns the gate
  owner's token and may label before posting its bot comment, so ordering has no evidence yet
  (#7 F2). The post-run assertion below handles that case instead.
- `work` entry (:472-473) gains `"approval_meta"` so the tick can log who approved what.

## 2. Spawn prompt prohibition (scripts/factory-scan.py:571-623)

In the generated prompt body (:600-606), before `{notes}`, append a fixed paragraph:

```
Label policy: never add, remove or re-add any factory:approve-* or factory:abort label.
Approvals belong to the gate owner alone. If you apply one, the next tick strips it and
escalates the item; your stage will not advance.
```

Same rule is written into skills/software-factory/SKILL.md ("Never" section and the gate
signals section), because prompts supplied via `item["prompt"]` bypass this body.

## 3. Post-run assertion in the collect path (scripts/factory-scan.py)

New helper:

```python
def forged_labels_in_window(cfg, repo, num, started_iso, end_iso):
    """Labels whose `labeled` event falls inside the run window, approve_labels values +
    abort_label only. Guarded by the same ordering rule as approval: strip only when a
    bot-marked comment exists at/after the label, so a genuine owner approval that lands
    mid-run is preserved."""
```

Window: `entry["run_started_at"]` (:454, set at :619) to `os.path.getmtime(entry["run_out"])`
(:555, UTC) — the run output's last write. If the output file is missing, window end falls
back to `datetime.now(timezone.utc)`.

Called in the in-flight branch whenever `entry["run_started_at"]` is set -- NOT only when
`run_finished(entry)` is true -- and before any deliverable/collect decision. A worker that
forged a label and died without writing a footer is respawned (`orphan-<stage>->respawn`), so
the forged approval must not survive into attempt n+1 (#7 F1). Unreadable events/comments return
`None`, which is recorded in the digest as `forge-check-unavailable <stage>` with no strip,
instead of passing silently (#7 F6):

```python
forged = forged_labels_in_window(cfg, repo, num, started, run_window_end(entry))
if forged is None:
    lines.append(f"{key} forge-check-unavailable {stage}")
    forged = []
if forged:
    for lab in forged:                      # tick-only strip; workers never touch these
        run(["gh", "issue", "edit", str(num), "--repo", repo, "--remove-label", lab])
    run(["gh", "issue", "edit", str(num), "--repo", repo,
         "--remove-label", f"factory:working-{stage}", "--add-label", ESCALATED])
    log_progress({"kind": "stage", "item": key, "stage": stage, "status": "escalated",
                  "worker": "none", "error": f"self-approved {','.join(forged)}, needs you"})
    action = f"forge-{stage}"               # no collect, no phase advance
    led[key] = {**entry, "phase": "escalated", "lock": None}
```

`forge-<stage>` carries no timestamp, so the digest (:470, sorted at :633) stays byte-stable.
The tick also posts one ping comment naming the stripped label, ending with `PING_MARKER`
(`<!-- factory-bot ping -->`): pipeline-authored, so it can never read as an owner command, but
not counted as stage evidence by `_latest_bot_comment`, so the owner's re-approval after the
ping stays trusted (#7 F4). An endswith-the-marker test is used there: a comment that merely
QUOTES `BOT_MARKER` must not fail-close every later approval (#7 F3).
main() (:626-665) needs no dispatch change: `forge-*` is informational, not spawnable; the
escalation label already blocks the item.

## 4. Approver in the job log (scripts/factory-log.py)

`main()` (:116-142): add `--approved-by` and `--approved-at` (default `""`) in the argparse
block (:117-125) and record them as `approved_by` / `approved_at` in the event dict
(:127-137). Additive: existing callers and daily-review.py read untouched fields. The tick
consumes `item["approval_meta"]["merge"]` in `run_merge()` and passes `approved_by` /
`approved_at` in every merge log line (ok / blocked / escalated), so `logs/progress.jsonl`
names the approver (#7 F5); a stage worker logs them only when the scan recorded them.

## 5. Regression fixtures (new tests/test_gate_forgery.py)

Reuse PR #4's harness style (`tests/test_worker_lifecycle.py`) — patch `run()`/`graphql()`
with canned gh payloads, no network.

| case | input | expectation |
|---|---|---|
| forged | `factory:approve-triage` labeled at T, bot comment at T+1s | `issue_events_actor_label` -> None, `approved` empty, phase stays `await-triage-approval`, action `none` |
| genuine | bot triage comment at T-13m, label at T, nothing bot at/after T | returns record, action `approve-triage->spec` |
| tie | bot comment created_at == label createdAt | rejected (`>=`) |
| bool compat | dict/None return through the old truthiness call site | no `TypeError`, `approved[stage]` still `True` |
| forge window | `run_started_at` T0, run output mtime T1, `factory:approve-spec` labeled at T0+5s, bot comment after it | action `forge-spec`, strip call recorded, log line `status=escalated` with label name, phase not advanced |
| owner mid-run | approve label inside window, no bot comment at/after | label preserved, action stays `collect-<stage>` |
| digest stability | scan twice on identical fixtures | identical sorted lines, equal `digest_sha`, no timestamps in any line |
| `_parse_ts` | `...Z` and `...+00:00` inputs | both parse to the same aware datetime |

## 6. Overlap with PR #4, and how to land

PR #4 (branch `factory-software-factory-2`) rewrites the same regions of factory-scan.py:
`issue_events_actor_label` neighbourhood (:212 hunk, adds `latest_owner_comment`), the
in-flight block in `scan_issues` (adds `stage_delivered()` / `next_attempt()` and
`empty-<stage>->respawn`), `log_progress`, `main()`, and factory-log.py's argparse/main.
It also adds `tests/test_worker_lifecycle.py`.

Landing order: **PR #4 merges first**, then rebase `factory-software-factory-7` onto
`origin/main` and re-run tests. Never rebase onto `factory-software-factory-2` directly and
never read code from the main checkout while it holds that branch.

Expected conflicts and resolution:

- `issue_events_actor_label` — keep PR #4's body, apply the return-contract and
  `--paginate` changes on top.
- in-flight block — insert the forgery assertion **after** `run_finished(entry)` and
  **after** `stage_delivered(...)`, before `collect-{stage}` is chosen; PR #4's deliverable
  check and per-stage attempt keys stay intact. Order invariant: no phase advance happens if
  a forged label exists, regardless of the deliverable check.
- `spawn_stage_worker` prompt text — PR #4's `--attempt` / per-stage attempt keys untouched;
  the prohibition paragraph is an appended block, textual conflict only.
- factory-log.py argparse/event dict — both add flags; merge as union of flags.
- tests — separate file, no conflict; import PR #4's fixture helpers if they are importable.

If #7 ever lands before #4, PR #4's coding stage must re-run the forgery assertions after
its rewrite; the spec above is the invariant either order must satisfy.

## 7. Deliberately out of scope

- **Separate bot identity**: a machine account or distinct fine-grained token for pipeline
  writes, so `labeled` events distinguish human from bot at the source. That is account/token
  provisioning touching gh auth and the org, not a scan change; it is filed as its own
  follow-up proposal. Bundling it here would make #7 high-complexity and unreviewable.
- `unlabeled` event auditing, GitHub-side clock reconciliation, rate-limit budgeting.
- Org Projects gates: `scan_projects` (:487-538) is unchanged — cards carry no labels, so
  this fix does not apply there.

## 8. Risks

- **Timestamp ordering**: comment `created_at` and event `createdAt` come from GitHub, but the
  window end is a local file mtime — a host clock ahead of UTC can widen or shrink the window.
  Mitigated by using `run_out` mtime only as an upper bound and by the bot-comment rule, which
  does not depend on local time.
- **Label strip destroys a real approval**: mitigated by stripping only labels that also have a
  bot comment at/after them, inside the run window. A strip race (owner approves while the tick
  strips) resolves on the next tick via newest-signal-wins.
- **False negative**: a worker that omits `BOT_MARKER` on its stage comment would pass the
  ordering check. The prompt prohibition plus the window assertion catch it; the marker
  requirement stays mandatory in SKILL.md.
- **API cost**: approval verification now fetches events + comments per labeled candidate
  (already the case for comments via `gate_comment`); pagination is bounded by issue size.

<!-- factory-bot -->
