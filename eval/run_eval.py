"""Gold-set evaluation of the routing engine (command line).

Run from inside src/ (the uv project root):

    KM_MAP_DIR=/path/to/map uv run python ../eval/run_eval.py ../eval/goldenset.yaml

Routes every question exactly as a caller would see it — role trimming (per
question `roles`), entry kinds, abstention codes, both abstention floors — and
reports Hit@1/Hit@3 (single), completeness@3 (multi), MRR and abstention
precision/recall/F1; for sets of ten or more questions also separately for
the development and held-out parts (see src/evaluation.py). Uses the embedder
configured through KM_EMBEDDING_*; without one it measures the lexical
fallback — label results accordingly.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

os.environ.setdefault("OIDC_ISSUER_URL", "http://unused.invalid")
os.environ.setdefault("OIDC_AUDIENCE", "unused")

from config import get_settings  # noqa: E402
from evaluation import evaluate_split, load_goldset  # noqa: E402
from mapstore.loader import MapStore  # noqa: E402
from mcp_app.server import create_service  # noqa: E402


async def main(goldset_path: str) -> int:
    settings = get_settings()
    service = create_service(settings, MapStore(settings.map_dir))
    result = await evaluate_split(service, load_goldset(goldset_path))
    for part, metrics in result.items():
        summary = {k: v for k, v in metrics.items() if k != "rows"}
        print(f"[{part}] {json.dumps(summary, ensure_ascii=False)}")
    misses = [row for row in result["all"]["rows"] if not row["ok"]]
    for row in misses:
        print(
            f"  miss: {row['q']!r} expected {row['expect']} got {row['got']} "
            f"(abstention={row['abstention']}, code={row['abstention_code']})"
        )
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    sys.exit(asyncio.run(main(sys.argv[1])))
