# coding-agent-queue

A supervisor for a small queue of coding agents on one machine. Driven by a host program, it schedules a few Codex workers, applies fixed rule checks to each result (exit code, result file, failure phrases, unchanged requirement file), and decides what happens next. In this repository it is exercised with scripted fake workers, not with a real Codex worker.

I built it to run coding agents in my own work, with the help of AI coding assistants.

## What is in this repository

This is the scheduling and checking core of the supervisor, as a Python library, with its tests and an offline demo that drives the loop with scripted fake workers. The Windows launcher and the host that ran the loop in my own setup (a coordinating session, the lead, see below) are not included. On Windows the bundled process backend starts workers in a job object.

- The loop is the `CodexQueue` class in `agent_queue/supervisor/codex_queue.py`. A host creates it, calls `cycle()` repeatedly, and calls `close()` to stop and cancel running workers.
- The command line, `agent_queue/supervisor/codex_queue.py`, registers and inspects tasks (`add`, `list`, `defer`, `deferred-list`, `withdraw-deferred`, `health`, `pickup`, `cancel`, `resume`). It does not start the loop.
- `agent_queue/demo/queue_demo.py` is the example of driving the loop: it creates `CodexQueue` objects and calls `cycle()` with scripted workers.

## Why

The agents do the work. Code, not the agent, checks whether the conditions for accepting that work were met. A worker process that exits with code 0 is not enough: the supervisor also reads the result file and compares the requirement file with the version that was queued.

Two terms are used throughout. The lead is the coordinating session that assigns work (it writes requirement files and queues tasks). The operator is the person who answers confirmation cards and resumes a paused queue.

## What the tests and the demo check

- Requirement checks. A task records the hash of its requirement file. If the file changes before launch, the task is held for the lead. If it changes during the run, the result is not accepted.
- Admission holds. A new worker waits when its folder overlaps a running task's folder, when free memory is low, when the parallel limit is reached, or when a `codex exec` process that the queue did not start is running. The reason is recorded. The patrol, a separate call the host makes, goes further and stops outside `codex exec` processes that were started with a model option (see Limits).
- Result classification. The supervisor tells apart a failed run (a crash, or exit code 0 with no result file), an incomplete result (the result file says the work was not done, or is empty), a changed requirement, and a service limit.
- One retry. A crashed worker is requeued once, with a note about the earlier attempt. A second failure stays failed.
- Pause on a service limit. If a worker exits with a nonzero code and an error line in its log reports a usage or access limit, the queue pauses, keeps the task, and does not start more work until the operator resumes it.
- Read-only reviewer. A separate module (`agent_queue/tools/codex_tasks.py`) that the host calls; the queue loop itself does not call it. The reviewer call runs in a read-only sandbox with the model settings of the state folder the host passes, and its answer must match a fixed schema, including nested fields.
- Confirmation cards. A separate module (`agent_queue/supervisor/confirm.py`) that the host calls; the queue loop itself does not call it. Open decisions, including a reviewer's open questions, become cards for the operator, and each answer records who gave it (operator, lead, queue, or unknown).
- Cancel and restart. Cancelling stops the worker's process tree. If the supervisor restarts while a worker is running, it cannot confirm how that worker ended, so it marks the task failed and retries it once.

## Run it

You need Python 3.10 or newer. From the repository root, `scripts/run_all.py` creates a `.venv` if needed, installs `requirements.txt`, runs the tests, and then runs the offline demo.

Windows

```powershell
py -3 scripts/run_all.py
```

macOS / Linux

```bash
python3 scripts/run_all.py
```

If the default Python is older than 3.10, name a newer one, for example `py -3.11` on Windows or `python3.11` on macOS and Linux.

On Debian or Ubuntu, `python3 -m venv` needs the `python3-venv` package. If a run failed before that package was installed, delete the `.venv` folder and run the command again.

Installing the requirements (pytest) may contact a package index. The tests and the demo need no model, API key, or internet access.

There are two test folders: `agent_queue/tests` holds unit tests of the individual modules, and `tests` holds rule-level tests of the behaviour this documentation describes.

## Limits

- It is a single-machine tool. The default is one worker at a time, and up to three.
- The demo uses scripted fake workers (`agent_queue/demo/fake_codex.py`) that follow a short script in the task text. It checks the rules above. It is not a measure of real agent performance, and I have not compared this setup with a single strong agent.
- The patrol (`CodexQueue.patrol()`) stops the process tree of any `codex exec` process on the machine that was started with a model option (`-m` or `--model`) and that the queue did not start. Interactive Codex processes (not `exec`) and their descendants are treated as protected and are never stopped.
- The bundled process backend is Windows-only. It starts each worker without a console window inside a job object and stops worker process trees. The portable demo replaces it with plain subprocesses; the Windows path is exercised only by Windows-only unit tests with Python stand-in processes, not with a real Codex worker. On other systems the default backend and the command line do not run, and a host must give `CodexQueue` its own process backend, as the demo does.
- Workers get the supervisor's environment without `CODEX_HOME`, so Codex uses its default home folder, and with `TEMP` and `TMP` inside the task folder.
- The check for an incomplete result is a list of failure phrases. A different wording of failure may be missed.

More detail, including how the Codex executable is found and which environment the workers get, is in [docs/worker_queue.md](docs/worker_queue.md) and [docs/limits_and_known_failures.md](docs/limits_and_known_failures.md). The license is in [LICENSE.md](LICENSE.md).
