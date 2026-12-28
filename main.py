"""make.fun sandbox entrypoint.

Runs offline with no secrets: copies the bind receipt PREDICTED.json
from the repository root to /output/PREDICTED.json. The live trading
bot is bot.py and runs on the entrant's own machine.
"""

import os
import shutil
import sys


def main() -> int:
    here = os.path.dirname(os.path.abspath(__file__))
    source = os.path.join(here, "PREDICTED.json")
    if not os.path.exists(source):
        print("PREDICTED.json missing at repository root", file=sys.stderr)
        return 1
    os.makedirs("/output", exist_ok=True)
    shutil.copyfile(source, "/output/PREDICTED.json")
    print("copied PREDICTED.json to /output/PREDICTED.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
