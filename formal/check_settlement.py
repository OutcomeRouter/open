"""Run the bounded TLC Settlement model with and without its version-binding guard."""
import argparse
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CASES = [
    ("SettlementGuard.cfg", None),
    ("SettlementNoGuard.cfg", "ApprovalBindsToVersion"),
]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("jar", type=Path)
    parser.add_argument("--java", default="java")
    args = parser.parse_args()
    for cfg_name, expected_violation in CASES:
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            shutil.copy(ROOT / "Settlement.tla", work)
            shutil.copy(ROOT / cfg_name, work)
            result = subprocess.run(
                [
                    args.java,
                    "-XX:+UseParallelGC",
                    "-cp",
                    str(args.jar.resolve()),
                    "tlc2.TLC",
                    "-workers",
                    "1",
                    "-deadlock",
                    "-config",
                    cfg_name,
                    "Settlement.tla",
                ],
                cwd=work,
                capture_output=True,
                text=True,
                timeout=120,
            )
            log = result.stdout + result.stderr
            if expected_violation:
                ok = result.returncode != 0 and f"Invariant {expected_violation} is violated" in log
            else:
                ok = result.returncode == 0 and "No error has been found" in log
            if not ok:
                raise SystemExit(log)
            states = re.search(r"(\d+) distinct states found", log)
            print(
                f"{cfg_name}: {expected_violation or 'all invariants hold'}; "
                f"{states[1] if states else '?'} distinct states visited"
            )


if __name__ == "__main__":
    main()
