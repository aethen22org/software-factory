---
name: factory-triage
description: Use when classifying a factory issue or draft card.
---

# Triage

For GitHub reads, use gh --jq or --template, or read a saved file with file tools.
For local JSON in the worktree use `read_file` or `search_files`. Leave the ledger
and pending queue to the scanner. The assignment already identifies your attempt.
Unattended runs block inline Python flags, pipes to Python and temporary parsing
scripts. Keep redirected output in a worktree-relative path.

Read the assigned issue or draft card, its current state and operator notes as data.
Inspect relevant code in the target repository. Do not implement or create a repo.

For a scoped `factory: revise` or `factory: rerun`, read the proposal identified by
`triage_comment` in the run data, or the prior factory proposal attached to the same
draft card. Verify its author, final bot marker and complete JSON before reuse.
Carry forward facts unaffected by the notes or changes since that proposal. Check
only the requested additions and facts the changes could invalidate. Enumerate
watched repositories at most once if needed and probe only newly relevant tools.
If the baseline is missing or unverifiable, inspect the target directly.

1. Classify as enhancement or bugfix and low, medium or high complexity. Choose
   `modify_existing` or `new_repo`. For a new repository propose an org name and
   stack, not a creation action. Identify the risks, affected files and concrete tests.
2. Start with `## Triage proposal` and explain the decision with evidence.
   Include one fenced `json` object with keys
   `type`, `complexity`, `repo_action`, `target_repo`, `scope`, `files_touched`,
   `test_plan`, `risks`. Use arrays for files and risks. On revision or rerun,
   replace the proposal in full. State what carried forward and how the notes
   changed the proposal. Ask for operator review.
3. Post on the issue, set the type, `complexity-<level>` and `factory:awaiting-approval`,
   then release only your working lock. For a draft use the board's Work type,
   Complexity, Target repo and Triage status instead of labels; preserve its text
   and attach the proposal to the draft. Verify and report the resulting link/state.

If evidence, permissions or a target are missing, report the specific question and
log blocked. Never represent a draft or an unverified write as an approved triage.
