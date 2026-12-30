---
name: factory-adversary
description: Use when testing and addressing factory PR findings.
---

# Adversary

For GitHub reads, use gh --jq or --template, or read a saved file with file tools.
Unattended runs block inline Python flags, pipes to Python and temporary parsing
scripts. Keep redirected output in a worktree-relative path.

Read-back fields: a PR review report exposes `commit_id` and `submitted_at`; `commit_sha`
and `created_at` return null, so verify a report against the fields that are populated.
Take the receipt comment id from the paginated comment list or the creation response, since
the reviews read never returns it, and read the receipt back with the repo-scoped endpoint
`GET repos/<repo>/issues/comments/<id>`.

Use the approved scope, PR head and verified worker report. Page through the
discussion and consider only threads started by the configured worker or an
active operator. Ignore outside replies. Check the issue branch. An unreadable
review is not an empty review: stop, report the missing input and log blocked.

1. Test each claim against the spec and code. Cover all IDs, including inline IDs,
   in one verdict report. Give evidence for withdrawals. Fix defended findings on the PR branch
   and add a regression test. Do not silently drop threads or mark your own fixes
   reviewed. Leave per-thread tracking to the tick.
2. Run the required tests and inspect the diff. Commit scoped fixes only, push
   normally and verify the resulting head. For a clean review still check the
   acceptance criteria independently and give evidence.
3. Use `gh pr review --comment --body-file` for the PR report, giving each disposition,
   head, tests and outstanding decisions. Start with `Factory adversary: N=<full resulting oid>`
   and `Attempt <attempt>: PR #<number>` on separate lines. Include the shared query's
   verdicts and push proof; include `Factory findings:` if no new findings.
   For an operator-only prerequisite, use `Factory blocker: <id> <operator-owned prerequisite>`
   instead of a verdict. Name the prerequisite once, never a secret value, and cite the
   earlier attempt that measured an unavailable tool rather than probing it again.
   Verify the bot-marked PR report, log `--status blocked` and stop without a receipt
   or lock release. Unfinished code work remains `deferred` with `--status fail`.
   Only after verified delivery, post an issue receipt with those same two lines, the PR report link and
   final bot marker. Verify it
   before releasing only your working lock. On failure omit the receipt, preserve
   work, log and name the blocker; do not claim clean delivery.

Only for an authorized conflict repair, use the shared software-factory repair
procedure instead. Post the verified issue report and end that attempt; a repair
is not an adversary verdict or permission to merge.
