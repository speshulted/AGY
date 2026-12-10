"""Stand-ins for the network-facing CLI steps, used through EP_INGEST_CMD / EP_SCREEN_CMD / EP_GRADE_CMD.

usage: fake_pipeline.py ingest | screen --date D | grade
Env: FAKE_INGEST_JSON (stats printed by ingest), FAKE_INGEST_EXIT, FAKE_SCREEN_EXIT, FAKE_GRADE_EXIT,
FAKE_CANDIDATES_FILE (copied to $EP_DATA_DIR/candidates_<date>.json with run_date set).
"""

import json
import os
import sys
from pathlib import Path


def main() -> int:
    kind = sys.argv[1]
    if kind == "ingest":
        code = int(os.environ.get("FAKE_INGEST_EXIT", "0"))
        if code == 0:
            print(os.environ.get("FAKE_INGEST_JSON", json.dumps({"universe_scanned": 100, "pass1_ohlcv_loaded": 95, "iwm_as_of": "2026-12-01"})))
        return code
    if kind == "screen":
        code = int(os.environ.get("FAKE_SCREEN_EXIT", "0"))
        if code != 0:
            print("fake screen failing on purpose", file=sys.stderr)
            return code
        date = sys.argv[sys.argv.index("--date") + 1]
        payload = json.loads(Path(os.environ["FAKE_CANDIDATES_FILE"]).read_text(encoding="utf-8"))
        payload["run_date"] = date
        out = Path(os.environ["EP_DATA_DIR"]) / f"candidates_{date}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(payload), encoding="utf-8")
        print(json.dumps({"candidates_path": str(out)}))
        return 0
    if kind == "grade":
        return int(os.environ.get("FAKE_GRADE_EXIT", "0"))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
