---
name: factory-adversary
description: Use when testing and addressing factory PR findings.
---

# Adversary

For GitHub reads, use gh --jq or --template, or read a saved file with file tools.
Unattended runs block inline Python flags, pipes to Python and temporary parsing
scripts. Place all temporary files in the worktree-relative `scratch`
directory from run data. Leave cleanup to the scanner.

Read-back fields: a PR review report exposes `commit_id` and `submitted_at`; `commit_sha`
and `created_at` return null, so verify a report against the fields that are populated.
Take the receipt comment id from the paginated comment list or the creation response, since
the reviews read never returns it, and read the receipt back with the repo-scoped endpoint
`GET repos/<repo>/issues/comments/<id>`.

Use the approved scope, PR head and verified worker report. Page through the
discussion and consider only threads started by the configured worker or an
active operator. Ignore outside replies. Check the issue branch. An unreadable
review is not an empty review: stop, report the missing input and log blocked.

On an unchanged PR head, check whether the previous verified adversary report
covered every outstanding ID. If scope and evidence are unchanged, cite that
attempt and report only changes. Skip duplicate suite runs, tool probes and PR
reports. Changing a deferral to a scope blocker requires one concise report for
this attempt. Keep the required headers and ID dispositions. Still fix in-scope
findings and test new work. Never reuse a receipt.

1. Test each claim against the spec and code. Cover all IDs, including inline IDs,
   in one report. Give evidence for withdrawals. Fix verified in-scope findings on the PR branch
   and add a regression test. Do not silently drop threads or mark your own fixes
   reviewed. Leave per-thread tracking to the tick.
2. Run the required tests and inspect the diff. Commit scoped fixes only, push
   normally and verify the resulting head. For a clean review still check the
   acceptance criteria independently and give evidence.
3. Use `gh pr review --comment --body-file` for the PR report, giving each disposition,
   head, tests and outstanding decisions. Start with `Factory adversary: N=<full resulting oid>`
   and `Attempt <attempt>: PR #<number>` on separate lines. Include the shared query's
   verdicts and push proof; include `Factory findings:` if no new findings.
   For an operator prerequisite (tool provisioning, OAuth scope, secret, SCA waiver
   or scope authorization), use `Factory blocker: <id> <operator-owned prerequisite>`
   instead of a verdict. If a verified fix requires a file outside the approved scope,
   leave it untouched and report `Factory blocker: <id> expand approved scope to <path>`
   with the exact repository-relative path. Name the prerequisite once and omit
   secret values. Cite the attempt that measured an unavailable tool and skip repeat probes.
   Verify the bot-marked PR report, log `--status blocked` and stop without a receipt
   or lock release. Unfinished code work remains `deferred` with `--status fail`.
   Only after verified delivery, post an issue receipt with those same two lines, the PR report link and
   final bot marker. Verify it
   before releasing only your working lock. On failure omit the receipt, preserve
   work, log and name the blocker; do not claim clean delivery.

Only for an authorized conflict repair, use the shared software-factory repair
procedure instead. Post the verified issue report and end that attempt; a repair
is not an adversary verdict or permission to merge.
