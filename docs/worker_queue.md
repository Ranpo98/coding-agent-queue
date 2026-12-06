# Worker queue

The lead is the coordinating session that assigns work and reads results. The operator is the person who answers confirmation cards and resumes a paused queue.

## Who runs the loop

The supervisor is a library class, `CodexQueue` in `agent_queue/supervisor/codex_queue.py`. A host process creates it and drives the loop: it calls `cycle()` repeatedly, and `close()` to stop and cancel running workers. The patrol, `patrol()`, is a separate call; `cycle()` does not run it. In my own setup the lead session is the host; that host is not part of this repository. `agent_queue/demo/queue_demo.py` is the example host.

A host can pass an `add_notice(kind, text, **extra)` callable to receive the queue's notices. `NoticeLog` in `agent_queue/supervisor/execution.py` is an append-only JSONL notice log that can serve as that callable; kept in the state folder, it also records the repeat counts that the health check reads.

## Control flow

1. The lead writes a requirement file and queues a task. The supervisor records the file's MD5 hash. A task is refused while the queue is paused or if its working folder does not exist.
2. Admission checks the parallel limit (one by default, up to three), folder overlap, memory, a `codex exec` process that the queue did not start, and a service pause. When a task is held, the reason is written to the queue file.
3. The worker runs `codex exec` in its assigned folder with a `workspace-write` sandbox and writes a result file; its output goes to `run.log` next to that file. Its process identity is recorded. On Windows the bundled backend starts each worker suspended and without a console window, puts it in its own job object, and then resumes it.
4. When the worker ends, the supervisor checks the exit code, the result file, phrases in the result that report incomplete work, and the requirement hash. Exit code 0 alone does not make a task done.
5. A worker that exits with a nonzero code and no failure phrase in its result, or that was running when the supervisor restarted, gets one retry after 15 minutes, with a note about the previous attempt. A task whose result says it was not done is marked `not_done` and is not retried. If the requirement file changed before launch, the task is not started and waits for the lead (`waiting_for_lead`); if it changed during the run, the result is not accepted (`not_done`).
6. If the worker exits with a nonzero code and an error line in its log reports a usage or access limit, the queue pauses and keeps the task. The phrases are in `agent_queue/tools/capacity_pause.py`. It stays paused until the operator resumes it with the `resume` command. The supervisor does not change the worker's service settings.
7. Outside the loop, the host can call a read-only reviewer (`agent_queue/tools/codex_tasks.py`) that returns a verdict in a fixed format, and turn the reviewer's open questions into confirmation cards (`confirm.from_review` in `agent_queue/supervisor/confirm.py`). The queue loop calls neither.
8. The lead records that it picked up a finished task. Pickup is refused while the task is running or its processes are not confirmed gone.

Tasks may also be added to a list of deferred tasks. When no queued task is due to start, no task is waiting for cleanup, a worker slot is free and the queue is not paused, the loop moves the next deferred task into the queue.

## Status and reason codes

Task status in the queue file:

- `queued`, `running`, `done`, `cancelled`.
- `failed`: the worker crashed, could not start, left no result file, its result could not be read, or its processes could not be confirmed stopped.
- `not_done`: the result reports incomplete work, is empty, or the requirement changed during the run.
- `waiting_for_lead`: the requirement changed before launch, so the task was not started.

A task that was retried records `picked_up_by: "retry"` and `retried_as`, so it is not reported as waiting for pickup. The retry records `retry_of` (after a crash) or `paused_retry_of` (after a service pause) with the id of the task it replaces. `codex_patrol.json` keeps `snapshot_at`, the time of the last process snapshot that succeeded, so a failed patrol still shows when the process list was last read.

Reason codes in the health report (`queue_health` in the queue file and in `codex_patrol.json`; its status is `ok` or `stuck`):

- `scheduling error`: the last `cycle()` failed.
- `process patrol error`: the last patrol failed.
- `repeat notice`: the same notice has repeated for more than 30 minutes.
- `process cleanup in progress`: a task's processes are not yet confirmed gone, so new work is held.
- `queued_timeout`: a task has waited in the queue for more than 30 minutes (a retry counts from its scheduled time).
- `not picked up after completion`: a task finished more than an hour ago and no pickup is recorded.
- `cannot verify result`: a result file could not be read.
- `result_not_done`: a task is `not_done` and not yet picked up.
- `service_paused`: the queue is paused after a usage or access limit.

The thresholds are in `agent_queue/supervisor/codex_queue_health.py`: a notice that recurs within 15 seconds of its last occurrence counts as the same episode (`REPEAT_GAP`), the waiting and repeat limit is 30 minutes (`WAIT_SECONDS`), and the pickup limit is one hour (`PICKUP_SECONDS`).

## Commands

`python agent_queue/supervisor/codex_queue.py` registers and inspects tasks. It accepts `add`, `list`, `defer`, `deferred-list`, `withdraw-deferred`, `health`, `pickup`, `cancel` and `resume`. It does not start the loop, so a task added this way runs only while a host drives the loop on the same state folder. The state folder defaults to `_state/queue` under `agent_queue`. The command line needs Windows (see [limits](limits_and_known_failures.md)).

## Settings the loop reads

Each worker start reads `execution_settings.json` from the state folder. It has four string fields, `model`, `reasoning_effort`, `subagent_model` and `subagent_reasoning_effort`, which are passed to Codex. Each task records the model settings it was started with (`settings` in the queue file). The parallel limit and the memory thresholds come from `codex_queue_settings.json` in the same folder; without it the queue runs one worker at a time. The demo writes its own copies of both files.

The reviewer reads `execution_settings.json` from the folder the host passes to `run_codex`. Each reviewer call works in its own folder under `codex_tasks` in the folder named by `TEMP` (the system temporary folder when `TEMP` is unset), where it writes the answer format and the answer.
