"""Read the Codex execution settings and build the matching codex exec arguments."""
import re
from pathlib import Path

from common import QueueError, read_json

SETTINGS_NAME = "execution_settings.json"
SETTING_KEYS = {"model": None, "reasoning_effort": "model_reasoning_effort",
                "subagent_model": "agent_default_subagent_model",
                "subagent_reasoning_effort": "agent_default_subagent_reasoning_effort"}
REQUIRED_KEYS = ("model", "reasoning_effort", "subagent_model", "subagent_reasoning_effort")


def codex_settings(directory):
    """The four settings from execution_settings.json in directory; QueueError if the file is missing or invalid."""
    path = Path(directory) / SETTINGS_NAME
    if not path.is_file():
        raise QueueError(str(path) + " is missing, so the Codex execution model cannot be determined")
    data = read_json(path)
    missing = [key for key in REQUIRED_KEYS if not data.get(key)]
    if missing:
        raise QueueError(SETTINGS_NAME + " is missing: " + ", ".join(missing))
    chosen = {key: data[key] for key in SETTING_KEYS if data.get(key)}
    bad = [key for key, value in chosen.items() if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", value)]
    if bad:
        raise QueueError(SETTINGS_NAME + " contains invalid settings values: " + ", ".join(bad))
    return chosen


def codex_flags(settings):
    """-m <model>, then one -c option for each of the other settings."""
    flags = ["-m", settings["model"]]
    for key, option in SETTING_KEYS.items():
        value = settings.get(key)
        if option and value:
            flags += ["-c", f'{option}="{value}"']
    return flags
