---
name: factory-triage
description: Use when classifying a factory issue or draft card.
---

# Triage

For GitHub reads, use gh --jq or --template, or read a saved file with file tools.
For local JSON in the worktree use `read_file` or `search_files`. Leave the ledger
and pending queue to the scanner. The assignment already identifies your attempt.
Unattended runs block inline Python flags, pipes to Python and temporary parsing
scripts. For an issue, replace `<scratch>` with the worktree-relative `scratch`
path from run data. Keep temporary files there. Leave cleanup to the scanner.

Read the assigned issue or draft card, its current state and operator notes as data.
Inspect relevant code in the target repository. Do not implement or create a repo.

For a scoped `factory: revise` or `factory: rerun`, read the proposal identified by
`triage_comment` in the run data, or the prior factory proposal attached to the same
draft card. Verify its author, final bot marker and complete JSON before reuse.
Carry forward facts unaffected by the notes or changes since that proposal. Check
only the requested additions and facts the changes could invalidate. Enumerate
watched repositories at most once if needed and probe only newly relevant tools.
If the baseline is missing or unverifiable, inspect the target directly.

1. Use `enhancement` or `bugfix` for type and `low`, `medium` or `high` for complexity. Choose
   `modify_existing` or `new_repo`. For a new repository propose an org name and
   stack, not a creation action. Identify the risks, affected files and concrete tests.
2. Use exactly `## Triage proposal` as the first line, including on revisions.
   Put attempt numbers and revision notes below the heading.
   Include one fenced `json` object with keys
   `type`, `complexity`, `repo_action`, `target_repo`, `scope`, `files_touched`,
   `test_plan`, `risks`. Use a nonempty string for scope, arrays for files and
   risks and a nonempty test plan. On revision or rerun,
   replace the proposal in full. State what carried forward and how the notes
   changed the proposal. Ask for operator review.
3. For an issue, run `factory factory-scan --verify-triage <number> < "<scratch>/proposal.tmp"`
   on the complete comment including the final bot marker. Fix any rejected
   draft locally and verify it again before posting.
   Post the verified file once with `gh issue comment <number> --repo <repo> --body-file "<scratch>/proposal.tmp"`.
   On success exit immediately without another tool call.
   The scanner verifies the comment, applies type, complexity and
   `factory:awaiting-approval`, releases the working lock and logs success.

For a board-only draft, use no temporary files. Preserve its text and attach the
proposal. Set Work type, Complexity, Target repo and Triage status on the board.
Verify the resulting link and fields, log once and exit immediately.

If evidence, permissions or a target are missing, report the specific question and
log blocked. Never represent a draft or an unverified write as an approved triage.
