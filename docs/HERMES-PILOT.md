# Local Hermes review pilot

Use the reviewed Software Factory checkout on the Docker Desktop host. Keep
the launcher and its Dockerfile on a trusted branch. Feed changes from a PR
as plain text only. Never run the PR's version of the launcher.

Start Docker Desktop and the existing local Strata service. The first check
builds the reviewer from the digest-pinned official Hermes image and verifies
that Strata lists `gyro-gyro-s`. It performs no inference.

```powershell
python scripts/hermes-pilot.py --check
git diff --no-ext-diff --no-textconv origin/main...HEAD -- scripts/factory-log.py | python scripts/hermes-pilot.py
```

Choose a file with a small, nonempty change. The pilot accepts up to 16,000
bytes of UTF-8 input without NUL characters. Review the diff for secrets first.
Split larger changes by file. Each review asks for one short finding and a
test, or a statement that no issue was found. The result is a single JSON
object with the input hash, model and recommendation. The hash covers the received
bytes, including any shell newline conversions. Treat the response as
untrusted prose. It cannot authorize a merge, satisfy a receipt, post to
GitHub, or start another factory stage.

Every invocation launches a disposable non-root container with a read-only
filesystem, temporary profile, no tools, no network and no host mounts. Its
loopback adapter passes one text request over standard I/O. Only the host
launcher connects to Strata, at `127.0.0.1:47831`. It requests a stream so
Strata can acknowledge a queued job before generation finishes. Hermes gets
one text answer after the model reports a normal stop and ends the stream.
No listener opens on the host. No GitHub token, host Hermes profile or cloud
API key is required.
Docker retains the image for subsequent runs.

If preflight fails, check `docker info`, Docker Hub access and the local
model list. If Strata returns HTTP 502, check local inference capacity and
retry a smaller diff once the model is available. A failed or truncated
answer supplies no review evidence. The pilot has no cloud fallback.
