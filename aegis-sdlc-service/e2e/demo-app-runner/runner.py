"""Stand-in for the platform that runs the demo app: starts the app from the deploy volume and restarts it when the
deploy step (the mock GitHub's CD) publishes a new commit there. The version it reports is the commit it was given."""

import os
import subprocess
import time
from pathlib import Path

DEPLOY = Path(os.environ.get("DEPLOY_DIR", "/deploy"))
SHA_FILE = DEPLOY / "current.sha"
DOWN_FILE = DEPLOY / "down"  # while it exists the platform keeps the app stopped (the app-down-env scenario)
APP_DIR = DEPLOY / "current"


def read_sha() -> str:
    try:
        return SHA_FILE.read_text().strip()
    except OSError:
        return ""


def main() -> None:
    running: subprocess.Popen[bytes] | None = None
    running_sha = ""
    while True:
        if DOWN_FILE.exists():
            if running is not None:
                running.terminate()
                running.wait(10)
                running, running_sha = None, ""
                print("app stopped", flush=True)
            time.sleep(1)
            continue
        wanted = read_sha()
        if wanted and wanted != running_sha and (APP_DIR / "app.py").exists():
            if running is not None:
                running.terminate()
                running.wait(10)
            print(f"deploying {wanted}", flush=True)
            running = subprocess.Popen(
                ["python", "app.py"], cwd=APP_DIR, env={**os.environ, "GIT_SHA": wanted}
            )
            running_sha = wanted
        elif running is not None and running.poll() is not None:
            running_sha = ""  # crashed: start again
        time.sleep(1)


if __name__ == "__main__":
    main()
