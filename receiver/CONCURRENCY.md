# Concurrent receiver requests

Orca 1.4.295 on Linux runs a development plugin worker per plugin key and application profile. Separate profiles can share a destination account and its Offload state. Each receiver process therefore synchronizes admission on the local filesystem before inspecting or mutating uploads, jobs or replay receipts.

Each contender announces a ticket directory under `~/.orca-offload/paired/.admission`, named by its PID, a unique ID and a token for when the process started. It waits for earlier tickets and removes its own directory when the operation finishes.

A later invocation clears a ticket whose owner is gone:

- the PID does not exist, or belongs to another account (everything sharing this state runs as its owner);
- the PID is in use by a process with a different start token, on Linux from `/proc/PID/stat` and the boot ID, on macOS from `ps -o lstart=`;
- the ticket has no start token (written by a receiver of v0.5.4 or earlier, or on a platform without one) and is older than this boot. Such a ticket is otherwise trusted for as long as its PID is in use.

A live owner is never evicted. A request that is not admitted within 7 seconds fails with a busy message; the source's request limit is 10 seconds, and it repeats requests that are safe to repeat. Names in the directory that are not tickets, such as a `.DS_Store`, are ignored and left in place.

A detached job retains its disk reservation until its result is committed; afterwards it is charged the committed result's size until released. The runner records its PID and start token in the job's `started` file. A request that needs quota, and any poll of the job, gives a failed result to a job whose runner is gone, and to a job whose runner had not started after 60 seconds. For the second case the receiver creates `started` itself first, so a runner that starts late finds the job taken and exits without running the helper.

Use the same receiver version in every Orca profile sharing a local HOME. A receiver of v0.5.4 or earlier rejects the newer ticket names with `Invalid receiver admission state` for as long as a newer receiver holds a ticket. The profiles share a quota, upload/job identifiers and receipts. Coordination depends on local process identity and local filesystem visibility. A network-mounted home shared by several machines requires separate receiver state per machine.

## Verification

Run `orca plugin test receiver --json` with the installed Orca CLI. The SDK fixture submits simultaneous requests against small limits and verifies quota rejection and idempotent retry. Separate Node processes exercise shared-home quota admission, exclusive updates and recovery of a dead ticket owner. `admission.test.mjs` also covers tickets whose PID belongs to another account or was reused, tickets from before this boot, and stray names. All fixtures use disposable home directories.
