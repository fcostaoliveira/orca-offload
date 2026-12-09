# Concurrent receiver requests

Orca 1.4.295 on Linux runs a development plugin worker per plugin key and application profile. Separate profiles can share a destination account and its Offload state. Each receiver process therefore synchronizes admission on the local filesystem before inspecting or mutating uploads, jobs or replay receipts.

Each contender announces its PID and unique ticket directory under `~/.orca-offload/paired/.admission`. It waits for earlier tickets and removes its own directory when the operation finishes. A later invocation can clear a dead process’s ticket. A live or reused PID is treated conservatively. If the wait times out, inspect the active worker and retry. A detached job retains its disk reservation until its result is committed; afterwards it is charged the committed result's size until released.

Use the same receiver version in every Orca profile sharing a local HOME. The profiles share a quota, upload/job identifiers and receipts. Coordination depends on local process identity and local filesystem visibility. A network-mounted home shared by several machines requires separate receiver state per machine.

## Verification

Run `orca plugin test receiver --json` with the installed Orca CLI. The SDK fixture submits simultaneous requests against small limits and verifies quota rejection and idempotent retry. Separate Node processes exercise shared-home quota admission, exclusive updates and recovery of a dead ticket owner. All fixtures use disposable home directories.
