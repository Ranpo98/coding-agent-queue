"""How a read-only reviewer agent is called, and the answer formats it must return.

A separate module that the host calls; the queue loop itself does not call the reviewer. The reviewer runs in a
read-only sandbox, so it only looks and writes conclusions. Every answer is checked against its format here,
including nested fields. Each call works in its own folder under SCRATCH and keeps the inherited environment.
"""
import json
import os
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT / "tools"), str(PROJECT / "supervisor")]

import platform_support  # noqa: E402
import protected_paths  # noqa: E402

# codex_tasks under TEMP, or under the system temporary folder when TEMP is unset
SCRATCH = Path(os.environ.get("TEMP", tempfile.gettempdir())) / "codex_tasks"

VERDICTS = ("pass", "minor_fix", "reject")
REVIEW_CHECKS = ("requirements", "correctness", "artifacts", "regressions")

REVIEW_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["verdict", "summary", "checks", "issues", "questions"],
    "properties": {
        "verdict": {"type": "string", "enum": list(VERDICTS)},
        "summary": {"type": "string"},
        "checks": {
            "type": "object", "additionalProperties": False,
            "required": list(REVIEW_CHECKS),
            "properties": {name: {"type": "string"} for name in REVIEW_CHECKS},
        },
        "issues": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["where", "what", "severity"],
            "properties": {"where": {"type": "string"}, "what": {"type": "string"},
                           "severity": {"type": "string", "enum": ["minor", "major"]}}}},
        # Open decisions; the host can turn them into confirmation cards (confirm.from_review). Empty when there is nothing to ask.
        "questions": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["topic", "question", "where", "choices", "recommend"],
            "properties": {"topic": {"type": "string"}, "question": {"type": "string"}, "where": {"type": "string"},
                           "choices": {"type": "array", "items": {"type": "string"}},
                           "recommend": {"type": "integer"}}}},
    },
}

ANSWER_SCHEMAS = {"review": REVIEW_SCHEMA}
_TYPES = {"object": dict, "array": list, "string": str, "integer": int, "boolean": bool}


def schema_errors(value, schema, path="answer"):
    """Errors for the JSON Schema subset used by the answer formats above."""
    kind = schema.get("type")
    if kind is None:
        return []
    if not isinstance(value, _TYPES[kind]) or (kind == "integer" and isinstance(value, bool)):
        return [f"{path} must be of type {kind}"]
    errors = []
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path} has an unknown value: {value!r}")
    if kind == "object":
        properties = schema.get("properties", {})
        errors += [f"{path}.{name} is missing" for name in schema.get("required", []) if name not in value]
        if schema.get("additionalProperties") is False:
            errors += [f"{path}.{name} is not allowed" for name in value if name not in properties]
        for name, item in value.items():
            if name in properties:
                errors += schema_errors(item, properties[name], f"{path}.{name}")
    if kind == "array":
        for index, item in enumerate(value):
            errors += schema_errors(item, schema["items"], f"{path}[{index}]")
    return errors


def read_answer(path, schema):
    """The reviewer's answer, or RuntimeError if it is not valid JSON in the required format."""
    try:
        answer = json.loads(Path(path).read_text(encoding="utf-8"))
    except ValueError as error:
        raise RuntimeError(f"Reviewer answer is not valid JSON: {error}") from error
    errors = schema_errors(answer, schema)
    if errors:
        raise RuntimeError("Reviewer answer does not match its format: " + "; ".join(errors[:5]))
    return answer


def codex_command(directory):
    """The Codex executable, the settings from execution_settings.json in directory, and the matching arguments."""
    import execution
    codex = execution.find_codex()
    if not codex:
        raise SystemExit("Codex executable not found on this computer")
    settings = execution.codex_settings(directory)
    return codex, settings, execution.codex_flags(settings)


def run_codex(prompt, schema, label, directory):
    """One read-only codex exec with the settings in directory (a queue state folder); returns (answer, usage, settings)."""
    codex, settings, flags = codex_command(directory)
    work = SCRATCH / (label + "-" + uuid.uuid4().hex[:6])
    protected_paths.refuse_protected_target(work)
    work.mkdir(parents=True, exist_ok=True)
    protected_paths.refuse_protected_target(work / "schema.json")
    (work / "schema.json").write_text(json.dumps(schema, ensure_ascii=False), encoding="utf-8")
    answer_file = work / "answer.json"
    protected_paths.refuse_protected_target(answer_file)
    command = [codex, "exec", *flags, "--ephemeral", "--skip-git-repo-check", "--sandbox", "read-only", "--cd", str(work),
               "--json", "--output-schema", str(work / "schema.json"), "-o", str(answer_file)]
    command.append("-")  # the prompt comes on stdin
    result = subprocess.run(command, input=prompt.encode("utf-8"), capture_output=True, timeout=1800, cwd=str(work),
                            **platform_support.no_window())
    usage = {}
    for line in result.stdout.decode("utf-8", "replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        for key, value in (event.get("usage") or {}).items():
            if isinstance(value, int):
                usage[key] = usage.get(key, 0) + value
    if result.returncode != 0 or not answer_file.is_file():
        raise RuntimeError("Codex provided no conclusion: " + result.stderr.decode("utf-8", "replace")[-600:])
    return read_answer(answer_file, schema), usage, settings
