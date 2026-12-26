"""Counts questions that repeat an `example_queries` entry of the map.

    python check_leak.py --questions questions.json [--split dev ...] [--maps map map-bare ...]
        [--list] [--drop-examples]

A question and an example query are compared after normalising (lower case, punctuation and
white space reduced to single spaces). A question is `equal` to an example when the normalised
texts are the same, `near` when the token sets have a Jaccard similarity of at least 0.8 (and the
texts are not equal). The report holds counts per split only; `--list` also prints the question
ids (use it on dev only). Only the splits named with `--split` (default: dev) are read.

`--drop-examples` removes from the manifests of the map directories (the `map*` directories of
this folder by default) every example query that is equal or near to a question of the named
splits, and prints how many it removed. The manifests are edited line by line, nothing else in
them changes.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
THRESHOLD = 0.8
_WORD = re.compile(r"\w+", re.UNICODE)


def tokens(text: str) -> list[str]:
    return _WORD.findall(text.lower())


def normal(text: str) -> str:
    return " ".join(tokens(text))


def jaccard(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a | b) if a | b else 0.0


def load_examples(maps: list[Path]) -> dict[Path, list[str]]:
    found: dict[Path, list[str]] = {}
    for directory in maps:
        for path in sorted((directory / "manifests").glob("*.yaml")):
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            examples = [e for e in data.get("example_queries") or [] if isinstance(e, str)]
            if examples:
                found[path] = examples
    return found


def classify(question: str, example: str) -> str | None:
    if normal(question) == normal(example):
        return "equal"
    if jaccard(set(tokens(question)), set(tokens(example))) >= THRESHOLD:
        return "near"
    return None


def drop_from(path: Path, doomed: set[str]) -> int:
    """Removes the list items of `example_queries` whose text is in `doomed`; returns how many."""
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    out: list[str] = []
    removed = 0
    in_list = False
    skipping = False
    kept_items = 0
    for line in lines:
        if line.rstrip("\n") == "example_queries:":
            in_list, kept_items = True, 0
            index = len(out)
            out.append(line)
            continue
        if in_list and line.startswith("- "):
            item = yaml.safe_load(line[2:])
            if isinstance(item, str) and item in doomed:
                removed += 1
                skipping = True
                continue
            skipping = False
            kept_items += 1
        elif in_list and line.startswith((" ", "\t")) and line.strip():
            if skipping:
                continue  # continuation of a removed item
        elif in_list:
            in_list = False
            skipping = False
            if kept_items == 0:
                out[index] = "example_queries: []\n"
        out.append(line)
    if in_list and kept_items == 0:
        out[index] = "example_queries: []\n"
    if removed:
        path.write_text("".join(out), encoding="utf-8", newline="")
    return removed


def main() -> int:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    p.add_argument("--questions", type=Path, default=HERE / "questions.json")
    p.add_argument("--split", action="append", help="split to read (repeatable; default: dev)")
    p.add_argument("--maps", nargs="*", type=Path, help="map directories (default: map*)")
    p.add_argument("--list", action="store_true", help="print the ids (dev only)")
    p.add_argument("--drop-examples", action="store_true")
    args = p.parse_args()
    splits = args.split or ["dev"]
    maps = args.maps or sorted(d for d in HERE.glob("map*") if (d / "manifests").is_dir())
    data = json.loads(args.questions.read_text(encoding="utf-8"))
    questions = [q for q in data["questions"] if q.get("split") in splits]
    examples = load_examples(maps)
    flat = sorted({e for items in examples.values() for e in items})

    doomed: set[str] = set()
    for split in splits:
        mine = [q for q in questions if q.get("split") == split]
        ids: dict[str, list[str]] = {"equal": [], "near": []}
        for q in mine:
            kinds = {classify(q["question"], e) for e in flat} - {None}
            for e in flat:
                if classify(q["question"], e):
                    doomed.add(e)
            for kind in ("equal", "near"):
                if kind in kinds and not (kind == "near" and "equal" in kinds):
                    ids[kind].append(str(q["id"]))
        print(
            f"split {split}: {len(mine)} questions, {len(ids['equal'])} equal to an example "
            f"query, {len(ids['near'])} near (Jaccard >= {THRESHOLD})"
        )
        if args.list:
            for kind in ("equal", "near"):
                print(f"  {kind}: {', '.join(ids[kind]) or '-'}")
    if args.drop_examples:
        removed = sum(drop_from(path, doomed) for path in examples)
        print(f"removed {removed} example queries")
    return 0


if __name__ == "__main__":
    sys.exit(main())
