#!/usr/bin/env python3
"""A scripted stand-in for the `codex exec` command line. It calls no model.

The demo puts one line in the task text: DEMO {"seconds": 1, "outcome": "ok"}.
The supervisor launches this file exactly as it would launch the real CLI, so its scheduling,
result checks and failure handling run unchanged.
"""
import json
import sys
import time
from pathlib import Path


def option(args, *names):
    for index, word in enumerate(args[:-1]):
        if word in names:
            return args[index + 1]
    return None


def script_of(text):
    for line in text.splitlines():
        if line.startswith("DEMO "):
            return json.loads(line[5:])
    return {}


def limit_failure():
    print("ERROR: You've hit your usage limit. Try again later.", flush=True)
    return 1


def main():
    args = sys.argv[1:]
    if not args or args[0] != "exec":
        return 2
    output = option(args, "-o", "--output-last-message")
    schema = option(args, "--output-schema")
    script = script_of(sys.stdin.read())
    time.sleep(float(script.get("seconds", 0)))
    outcome = script.get("outcome", "ok")
    folder = Path(option(args, "-C", "--cd") or ".")
    print(f"worker started in sandbox {option(args, '--sandbox')}", flush=True)
    marker = folder / ".attempted"
    if outcome == "crash_once" and not marker.exists():
        marker.write_text("1", encoding="utf-8")
        return 3
    if outcome == "crash_always":
        return 3
    if outcome == "service_limit_once" and not (folder / ".limit_reported").exists():
        (folder / ".limit_reported").write_text("1", encoding="utf-8")
        return limit_failure()
    if outcome == "no_result":
        return 0
    text = script.get("result", "Finished the requested work.")
    if outcome == "says_not_done":
        text = "The report was not generated, because the input folder could not be read."
    if schema:
        answer = script.get("answer", {})
        required = json.loads(Path(schema).read_text(encoding="utf-8")).get("required", [])
        missing = [key for key in required if key not in answer]
        if missing:
            print(f"ERROR: answer lacks {missing}", flush=True)
            return 4
        text = json.dumps(answer)
        print(json.dumps({"usage": {"input_tokens": 100, "output_tokens": 20}}), flush=True)
    Path(output).write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
