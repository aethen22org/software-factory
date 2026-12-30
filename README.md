# Software Factory

Software Factory uses Hermes to move GitHub issues from triage through a reviewed
pull request. GitHub labels and comments carry the decisions. A local ledger
tracks detached workers, attempts and delivery evidence.

The scanner watches repositories owned by `aethen22` and `aethen22org`.
A draft in the organization's Projects backlog can propose a new repository.
Active members of [the collaborators team](https://github.com/orgs/aethen22org/teams/collaborators)
can start work, request revisions, approve stages and authorize landing across
both scopes. An issue from anyone else waits for an operator's acceptance.

| Step | Runtime | Required before advancing |
|---|---|---|
| Poll every minute | Python monitor and local Strata | A verified action and no competing worker |
| Triage | Local Strata | Operator approves the proposal |
| Specification | Local Strata | Operator approves the full text posted to the issue |
| Coding | GPT-6 Astra | An open pull request and a receipt for its head |
| Review and adversarial review | GPT-6 Astra | Current-head evidence and no open findings |
| Merge | Orchestrator | Fresh operator approval, matching head and green checks |

An operator may request a separate Astra critique of a draft before coding.
It returns suggestions only. Workers have no factory deadline or retry limit.
A quiet worker keeps its lock. See [worker lifecycle](docs/WORKER-LIFECYCLE.md)
for how the scanner handles a failed or uncertain run.

## Operating the factory

- [Set up the profile and scheduled jobs](docs/SETUP-MANUAL.md).
- [Run the private Docker CI pilot](docs/LOCAL-CI.md) and [try the isolated Hermes reviewer](docs/HERMES-PILOT.md).
- [Bootstrap labels and use operator commands](docs/HOWTO.md).
- [Review the configuration and cleanup rules](skills/software-factory/references/control-plane.md).
- Run the offline suite with `python -m unittest discover -s tests` from this checkout.

Logs, drafts, state and run outputs stay local. The authorized daily review publishes
its report before applying one-day log retention and cleaning verified finished work.
Preview with `python scripts/daily-review.py --cleanup dry`.
**Upgrading an existing clone** requires the
[log and draft migration](skills/software-factory/references/control-plane.md#one-time-untrack-migration)
before pulling the change that untracks these files.
