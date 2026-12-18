"""Regenerates the 40-call evaluation set from the composer in api/callgen.py.

    5 call types x 4 compliance outcomes x 2 difficulties = 40 calls

Run `python dataset/build.py` (or `make dataset`).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "api"))

from callgen import build  # noqa: E402

OUT = ROOT / "deploy/chart/agent-fleet/files/calls.json"

if __name__ == "__main__":
    calls = build()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(calls, indent=1) + "\n")
    tally: dict[str, int] = {}
    for c in calls:
        tally[c["expected"]["disposition"]] = tally.get(c["expected"]["disposition"], 0) + 1
    print(f"wrote {len(calls)} calls to {OUT.relative_to(ROOT)}: {tally}")
