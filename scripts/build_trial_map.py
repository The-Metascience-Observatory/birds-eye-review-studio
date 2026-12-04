#!/usr/bin/env python3
"""Cluster a review's studies by the treatment they test and lay them out as a map.

    python3 scripts/build_trial_map.py --config configs/x.yaml --feed <bundle>/trial_extractions.jsonl
    python3 scripts/build_trial_map.py --config configs/x.yaml --feed ... --execute

Dry run unless ``--execute``. The taxonomy (domains and clusters) is proposed by
a model once and cached in ``projects/<slug>/trial_map/taxonomy.json``; edit that
file by hand to rename or merge clusters. Later runs only file treatment names
that are new, so the map stays put between releases. ``--new-taxonomy`` discards
the cached one. Output: ``projects/<slug>/data/trial_map.json`` (copied into the
dashboard bundle by the export step).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR))

from ber_core import trial_map as tm  # noqa: E402
from ber_core.claude_cli import (  # noqa: E402
    call_claude, effective_provider, parse_json_response, raise_if_auth_failed, run_halted,
    set_log_dest_dir,
)
from ber_core.environment import load_local_env  # noqa: E402
from ber_core.storage import atomic_write_json  # noqa: E402
from ber_core.utils import load_config, load_prompt_template, project_paths  # noqa: E402

BATCH = 120


def ask(prompt: str, model: str, label: str, timeout: int = 900) -> dict | None:
    for _ in range(3):
        if run_halted():
            return None
        parsed = parse_json_response(call_claude(prompt, model, label, timeout).text or "", label)
        if isinstance(parsed, dict):
            return parsed
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", required=True)
    ap.add_argument("--feed", help="Bundle feed JSONL (default projects/<slug>/dashboard/trial_extractions.jsonl)")
    ap.add_argument("--model", default="sonnet")
    ap.add_argument("--new-taxonomy", action="store_true", help="Discard the cached taxonomy")
    ap.add_argument("--output", help="Where to write trial_map.json")
    ap.add_argument("--execute", action="store_true")
    args = ap.parse_args()

    load_local_env(BASE_DIR / ".env.local")
    config = load_config(args.config)
    paths = project_paths(config)
    topic = (config.get("topic") or {}).get("name") or paths["slug"]
    feed = Path(args.feed) if args.feed else paths["project_dir"] / "dashboard" / "trial_extractions.jsonl"
    records = [json.loads(line) for line in feed.read_text(encoding="utf-8").splitlines() if line.strip()]
    records = [r for r in records if r.get("_status") in (None, "ok")]
    studies = tm.studies_from_feed(records)
    counts = tm.name_counts(studies)
    work = paths["project_dir"] / "trial_map"
    taxonomy_path, assign_path = work / "taxonomy.json", work / "assignments.json"
    taxonomy = None if args.new_taxonomy or not taxonomy_path.exists() else \
        tm.clean_taxonomy(json.loads(taxonomy_path.read_text(encoding="utf-8")))
    assignments = json.loads(assign_path.read_text(encoding="utf-8")) if assign_path.exists() else {}
    if args.new_taxonomy:
        assignments = {}
    todo = [name for name, _ in counts.most_common() if name not in assignments]
    print(f"Trial map '{paths['slug']}': {len(studies)} studies, {len(counts)} distinct treatment "
          f"names; taxonomy {'cached' if taxonomy else 'to build'}; names to file: {len(todo)}. "
          f"Provider {effective_provider()}, model {args.model}."
          + ("" if args.execute else "  [dry run: pass --execute]"))
    if not args.execute:
        return 0

    work.mkdir(parents=True, exist_ok=True)
    set_log_dest_dir(paths["project_dir"] / "claude_code_logs")
    if taxonomy is None:
        prompt = (load_prompt_template("trial_map_taxonomy.txt", slug=paths["slug"])
                  .replace("{{TOPIC}}", topic).replace("{{NAMES}}", tm.names_block(counts)))
        raw = ask(prompt, args.model, "trial-map taxonomy", timeout=1500)
        if raw is None:
            raise_if_auth_failed()
            sys.exit("The model returned no usable taxonomy")
        taxonomy = tm.clean_taxonomy(raw)
        atomic_write_json(taxonomy_path, taxonomy, indent=1)
        print(f"  taxonomy: {len(taxonomy['domains'])} domains, "
              f"{sum(len(d['clusters']) for d in taxonomy['domains'])} clusters -> {taxonomy_path}")
    valid = set(tm.cluster_index(taxonomy))
    assignments = {k: v for k, v in assignments.items() if v in valid or v in tm.NOT_A_CLUSTER}
    todo = [name for name, _ in counts.most_common() if name not in assignments]
    template = (load_prompt_template("trial_map_assign.txt", slug=paths["slug"])
                .replace("{{TOPIC}}", topic).replace("{{CLUSTERS}}", tm.clusters_prompt(taxonomy)))
    for start in range(0, len(todo), BATCH):
        numbered, block = tm.numbered_names(todo[start:start + BATCH])
        raw = ask(template.replace("{{NAMES}}", block), args.model, f"trial-map assign {start}")
        got = tm.clean_assignments(raw or {}, numbered, valid)
        assignments.update(got)
        atomic_write_json(assign_path, assignments, indent=1)
        print(f"  filed {start + len(numbered)}/{len(todo)} names ({len(got)} usable in this batch)",
              flush=True)
        if run_halted():
            break
    result = tm.build_map(studies, taxonomy, assignments, slug=paths["slug"])
    output = Path(args.output) if args.output else paths["data_dir"] / "trial_map.json"
    atomic_write_json(output, result, indent=1)
    print(f"  map: {len(result['studies'])} studies placed in {len(result['clusters'])} clusters, "
          f"{len(result['unplaced'])} unplaced -> {output}")
    raise_if_auth_failed()
    return 0


if __name__ == "__main__":
    sys.exit(main())
