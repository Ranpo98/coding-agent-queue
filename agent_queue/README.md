# Agent queue

The code of the queue supervisor, as a library. See the [top-level README](../README.md) for what it does and how to run it, and [the queue notes](../docs/worker_queue.md) for the control flow. The host that drives the loop in my own setup is not included; `demo/queue_demo.py` shows how to drive it.

- `supervisor/codex_queue.py` holds `CodexQueue`, which schedules workers, checks their results, retries once, and pauses on a service limit when a host calls `cycle()`. Run as a script, it only registers and inspects tasks; it does not start the loop.
- `supervisor/codex_processes.py` is the Windows process backend: it starts each worker in a job object, reads process identities and command lines, and stops worker process trees.
- `supervisor/codex_queue_health.py` holds the health thresholds, counts repeated notices, and finds failure phrases in a result file.
- `supervisor/codex_result_failure_words.json` is the editable list of phrases that mark a result as not done.
- `supervisor/confirm.py` records decisions that require the operator (confirmation cards), including a reviewer's open questions. The host calls it; the loop does not.
- `supervisor/actor.py` records who is acting (operator, lead, queue, or unknown) so a card answer names its real author.
- `supervisor/execution.py` finds the Codex executable, builds the worker environment, and provides `NoticeLog`, an optional append-only notice log.
- `tools/capacity_pause.py` detects usage or access limits in a worker log and records and clears the service pause.
- `tools/codex_args.py` reads `execution_settings.json` and turns it into `codex exec` arguments.
- `tools/codex_tasks.py` runs the read-only reviewer and checks its answer format. The host calls it; the loop does not.
- `tools/common.py` holds small shared helpers: the local time zone, `QueueError`, and JSON reading and atomic writing.
- `tools/platform_support.py` wraps the few calls that differ between Windows and other systems (file replacement, file locks, window-less children, the Windows process table).
- `tools/protected_paths.py` is the optional write guard set through `AGENT_QUEUE_PROTECTED_ROOTS`.
- `demo/queue_demo.py` plays the host: it drives the loop with scripted workers, runs the fault checks, and calls no model.
- `demo/fake_codex.py` is the scripted stand-in for `codex exec` that the demo launches.
- `demo/local_processes.py` is a portable process backend with plain subprocesses, used by the demo.
- `tests/` holds the unit tests of these modules.
