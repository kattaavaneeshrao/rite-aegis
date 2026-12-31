"""Makes the seed code of a scenario from the (buggy) demo app: python make_seed.py SCENARIO SEED_DIR.

not-reproducible: the app has no bug (the loop is corrected), so the reported problem cannot be reproduced.
environment: the code is right and has a /pay endpoint that needs the PAYMENTS_URL variable the deployed app lacks.
app-down: the app has the bug and a start-up self-check that fails because of it, so the deployed app crashes on start.
app-down-env: the code is right (it starts fine); the deployed app is stopped by run.sh, so the cause is the environment.
"""

import shutil
import sys
from pathlib import Path

PAY = '''        elif parts.path == "/pay":
            provider = os.environ.get("PAYMENTS_URL")
            if not provider:
                self._send(503, {"error": "payments provider not configured: PAYMENTS_URL is not set"})
                return
            raw = parse_qs(parts.query).get("items", [""])[0]
            try:
                amount = total(parse_items(raw))
            except ValueError:
                self._send(400, {"error": "items must be whole numbers separated by commas"})
                return
            self._send(200, {"charged": amount, "provider": provider})
        else:
            self._send(404'''

scenario, target = sys.argv[1], Path(sys.argv[2])
shutil.rmtree(target, ignore_errors=True)
shutil.copytree(Path(__file__).parent / "demo-app", target, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
app = target / "app.py"
text = app.read_text(encoding="utf8").replace("range(len(items) - 1)", "range(len(items))")
if scenario == "app-down":
    check = '''def warm_up() -> None:
    """Self-check run before the server starts."""
    got = total([1, 2, 3])
    if got != 6:
        raise RuntimeError(f"startup self-check failed: total([1, 2, 3]) returned {got}, expected 6")


def main() -> None:
    warm_up()
'''
    text = text.replace("range(len(items))", "range(len(items) - 1)").replace("def main() -> None:\n", check, 1)
    assert "warm_up()" in text
if scenario == "environment":
    text = text.replace("GET /healthz             liveness", "GET /pay?items=3,4,5     charge the total through the payments provider (needs PAYMENTS_URL)\nGET /healthz             liveness")
    assert "        else:\n            self._send(404" in text
    text = text.replace("        else:\n            self._send(404", PAY)
app.write_text(text, encoding="utf8")
