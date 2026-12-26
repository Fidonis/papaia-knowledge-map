"""Runs the routing engine of an exported earlier release, unchanged, for `measure.py`.

    python old_engine_worker.py <exported src directory> <map directory>

The release's own modules (`config`, `mapstore`, `routing`) are imported from the exported
directory, which is why this runs in a process of its own: the names clash with the ones of the
current checkout. The embedder is the one the release's own factory returns without an embedding
endpoint, and the thresholds are the release's `Settings` defaults.

Protocol on stdin/stdout, one JSON object per line. First line out: the settings in use. Then for
each line in `{"need": str, "source_ids": [str], "floor": float | null}` one line out
`{"abstention": bool, "degraded": bool, "ranked": [[source id, score], ...]}`, or `{"error": str}`.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path


def say(obj: object) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


async def serve(old_src: Path, map_dir: Path) -> None:
    sys.path.insert(0, str(old_src / "src"))
    from config import Settings
    from mapstore.loader import MapStore
    from routing.embedder import build_embedder
    from routing.engine import RoutingEngine

    store = MapStore(map_dir)
    embedder = build_embedder(None, None, Settings.embedding_model)
    if type(embedder).__name__ != "LexicalEmbedder":
        raise RuntimeError(
            "the export has no hashed bag-of-tokens embedder, so it is not the engine from "
            "before the word matcher; check --old-ref or --old-src"
        )
    engine = RoutingEngine(
        store,
        embedder,
        abstention_threshold=Settings.abstention_threshold,
        ambiguity_margin=Settings.ambiguity_margin,
        lexical_abstention_threshold=Settings.lexical_abstention_threshold,
    )
    say(
        {
            "embedder": type(embedder).__name__,
            "abstention_threshold": Settings.abstention_threshold,
            "lexical_abstention_threshold": Settings.lexical_abstention_threshold,
            "ambiguity_margin": Settings.ambiguity_margin,
            "sources": len(store.sources),
        }
    )
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            request = json.loads(line)
            sources = [store.sources[i] for i in request["source_ids"]]
            # "floor": null keeps the release's own default; a number sets the engine's abstention
            # floor (the constructor's `abstention_threshold`) for this request.
            floor = request.get("floor")
            engine._abstention_threshold = (  # noqa: SLF001
                Settings.abstention_threshold if floor is None else floor
            )
            result = await engine.rank(request["need"], sources, k=max(1, len(sources)))
            say(
                {
                    "abstention": result.abstention,
                    "degraded": result.degraded,
                    "ranked": [[e.source.id, e.score] for e in result.ranked],
                }
            )
        except Exception as exc:  # noqa: BLE001 - reported to the caller, which stops the run
            say({"error": f"{type(exc).__name__}: {exc}"})


if __name__ == "__main__":
    try:
        asyncio.run(serve(Path(sys.argv[1]), Path(sys.argv[2])))
    except Exception as exc:  # noqa: BLE001
        say({"error": f"{type(exc).__name__}: {exc}"})
        sys.exit(1)
