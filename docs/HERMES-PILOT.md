# Local Hermes review pilot

The pilot gives advisory feedback only. Its output cannot qualify a PR,
post a comment, authorize a merge or start a factory stage.

[Build the Go CLI](TOOLSET-INSTALL.md) on the trusted Docker Desktop host.
Use the reviewed checkout for both the launcher and Dockerfile. Start Docker
in Linux mode and the local Strata service. Preflight checks for
`gyro-gyro-s` and builds the digest-pinned Hermes image without inference.

```powershell
.\bin\factory.exe hermes-pilot --check
```

Choose a small change from a fetched PR ref. Inspect it for secrets before
sending it. Replace `origin/topic` and the file path below with your own.
Keep the trusted branch checked out.

```powershell
git diff --no-ext-diff --no-textconv origin/main...origin/topic -- src/main.go |
    .\bin\factory.exe hermes-pilot
```

Supply a nonempty UTF-8 diff of at most 16,000 bytes without NUL characters.
Split larger changes by file. The result is one JSON object with `advisory`,
`model`, `diff_sha256` and `recommendations`. The hash covers the received
bytes, including any shell newline conversions. Treat the response as
untrusted text.

Each review runs as a non-root user in a disposable, read-only container
with a temporary profile, no tools, no network and no host mounts.
`src/pilot/bridge/hermes_review.py` connects the Hermes API to standard I/O.
Only the Go launcher contacts Strata at `127.0.0.1:47831`. It accepts a
single complete text response. No GitHub token, host Hermes profile or
cloud API key is required. Docker retains the image for reuse.

If preflight fails, check `docker info`, registry access and the local model
list. For HTTP 502, check local inference capacity and retry a smaller diff
when the model is available. The pilot has no cloud fallback.
