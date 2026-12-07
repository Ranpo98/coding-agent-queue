"""Set up the local environment, then run the tests and the scripted queue demo offline."""
import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

if sys.version_info < (3, 10):
    sys.exit(f"Python 3.10 or newer is required (found {sys.version.split()[0]}). "
             "Run it with a newer Python, for example python3.11 scripts/run_all.py "
             "(on Windows: py -3.11 scripts/run_all.py)")
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def run(label, args, environment, timeout):
    command = [sys.executable, *args]
    print(f"\n{label}: {' '.join(args)}", flush=True)
    with subprocess.Popen(
        command, cwd=ROOT, env=environment, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    ) as process:
        print(f"pid={process.pid}", flush=True)
        try:
            output, _ = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            output, _ = process.communicate()
            print(output, end="", flush=True)
            print(f"TIMEOUT pid={process.pid} exit={process.returncode}", flush=True)
            return False
        print(output, end="", flush=True)
        print(f"exit={process.returncode}", flush=True)
        return process.returncode == 0


def ensure_venv(skip_install):
    """Create .venv and install requirements on first use, then rerun this script inside it."""
    venv = ROOT / ".venv"
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if Path(sys.prefix).resolve() == venv.resolve():
        return
    if not python.exists():
        subprocess.run([sys.executable, "-m", "venv", str(venv)], cwd=ROOT, check=True)
    if not skip_install:
        subprocess.run([str(python), "-m", "pip", "install", "-r", str(ROOT / "requirements.txt")],
                       cwd=ROOT, check=True)
    sys.exit(subprocess.run([str(python), str(Path(__file__).resolve()), "--skip-install"], cwd=ROOT).returncode)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--skip-install", action="store_true", help="use installed dependencies")
    ensure_venv(parser.parse_args().skip_install)
    with tempfile.TemporaryDirectory(prefix="offline-demo-", dir=ROOT) as directory:
        environment = dict(os.environ)
        environment.update({
            "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
            "TEMP": directory, "TMP": directory, "TMPDIR": directory,
            "HOME": directory, "USERPROFILE": directory,
        })
        steps = (
            ("Pytest", ["-m", "pytest", "-q", "-p", "no:cacheprovider", "agent_queue/tests", "tests"], 180),
            ("Scripted queue demo", ["agent_queue/demo/queue_demo.py", "--out", str(Path(directory) / "demo")], 60),
        )
        for label, args, timeout in steps:
            if not run(label, args, environment, timeout):
                return 1
    print("\nAll offline checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
