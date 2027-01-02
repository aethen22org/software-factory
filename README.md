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
| Poll every minute | Go script scheduled by Hermes | A verified action and no competing worker |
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

## Build and test

Use Go 1.26 or newer from the checkout root. On this Windows host the local SDK
is available at `state/tools/go/bin/go.exe` if `go` is missing from PATH.

```sh
go -C src run ./cmd/build
bin/factory version --check
bin/factory tool-setup --check
go -C src test -timeout=0 ./...
python -B -m unittest discover -s tests -t .
```

The build produces `bin/factory` (`factory.exe` on Windows). Git ignores `bin/`.
Bump `src/version/VERSION` using MAJOR.MINOR.PATCH for releases. The check compares
the version and a digest of Go sources and module files with this checkout.
Rebuild after pulling changes. The installed cron entry points also check freshness.

The Go CLI loads configuration once in `src/config` and passes it to each command.
Hermes runs the two Bash scripts in `src/cron` with Bash (Git Bash on Windows).
Each script starts the installed Go binary. The optional advisory pilot uses
a separate Python bridge inside its container. CI tests both paths.

Logs, drafts, state and run outputs stay local. The authorized daily review publishes
its report before applying one-day log retention and cleaning verified finished work.
Preview with `bin/factory daily-review --cleanup dry`.
**Upgrading an existing clone** requires the
[log and draft migration](skills/software-factory/references/control-plane.md#one-time-untrack-migration)
before pulling the change that untracks these files.
