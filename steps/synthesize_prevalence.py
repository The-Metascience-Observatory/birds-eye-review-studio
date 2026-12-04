#!/usr/bin/env python3
"""Prevalence review, phase 6: pool prevalence, excess over background, head-to-head.

Builds the dashboard bundle described in ``docs/prevalence-bundle.md`` from the
prevalence records plus the phase-5 maps (``steps/link_prevalence_cohorts.py``).
Deterministic: no LLM. Pooling is ``ber_core.meta_analysis.pool`` (random
effects; method from config ``prevalence.synthesis``).

Reads:   --gold-dir DIR or --input JSONL (default data/prevalence_verified.jsonl,
         else data/prevalence_extractions.jsonl)
         prevalence_cohorts.json, prevalence_symptom_map.json (beside the gold dir
         for --gold-dir, else data/; override with --cohorts / --symptom-map).
         When the cohort map is missing, the deterministic linker runs in process.
         Citations: gold/candidates_verified.tsv and data/*.csv with a doi column
         (override with --citations).
         Search summary for metadata: config search: block, data/search_raw.csv,
         data/search_dois.csv.
Writes:  --out-dir (default projects/<slug>/dashboard/):
         prevalence_bundle.json, estimates.csv, contrasts.csv
         [--split-series] series_<family>.json, one per outcome family
         prisma.json: the screening flow (``ber_core.prevalence_prisma``), every
         stage's count and exclusion reasons, recomputed from the review's files.
         Not written for --gold-dir runs, which skip the search and screen.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR))

from ber_core import prevalence_prisma  # noqa: E402
from ber_core import prevalence_synthesis as ps  # noqa: E402
from ber_core.storage import atomic_write_json  # noqa: E402
from ber_core.utils import load_config, log_status, project_paths  # noqa: E402

CITATION_CANDIDATES = ("classifications.csv", "search_results.csv", "trial_screening.csv")


def _rel(path: Path) -> str:
    try:
        return str(Path(path).resolve().relative_to(BASE_DIR))
    except ValueError:
        return Path(path).name


def _load_json(path: Path) -> dict | None:
    if path and Path(path).exists():
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", required=True)
    ap.add_argument("--gold-dir")
    ap.add_argument("--input")
    ap.add_argument("--out-dir")
    ap.add_argument("--cohorts")
    ap.add_argument("--symptom-map")
    ap.add_argument("--citations", nargs="*")
    ap.add_argument("--split-series", action="store_true", default=None,
                    help="Write series_<family>.json per outcome family (default: config "
                         "prevalence.synthesis.split_series, else one file)")
    args = ap.parse_args()

    cfg = load_config(args.config)
    paths = project_paths(cfg)
    project_dir, data_dir = paths["project_dir"], paths["data_dir"]
    if args.gold_dir:
        gold = Path(args.gold_dir)
        records = ps.load_records(gold_dir=gold)
        map_dir = gold.parent
        inputs = {"gold_dir": _rel(gold)}
    else:
        inp = Path(args.input) if args.input else ps.default_input(data_dir)
        records = ps.load_records(input_path=inp)
        map_dir = data_dir
        inputs = {"input": _rel(inp)}
    if not records:
        print("No prevalence records found.", file=sys.stderr)
        return 1

    cohorts_path = Path(args.cohorts) if args.cohorts else map_dir / "prevalence_cohorts.json"
    cohorts = _load_json(cohorts_path)
    if cohorts is None:
        log_status(0, 0, "WARN", f"{_rel(cohorts_path)} missing: deterministic cohort links only "
                                 "(run steps/link_prevalence_cohorts.py)")
        strong, _amb = ps.candidate_pairs(records)
        cohorts = ps.assign_cohorts(records, strong)
        inputs["cohorts"] = "deterministic (in process)"
    else:
        inputs["cohorts"] = _rel(cohorts_path)
    symptoms_path = Path(args.symptom_map) if args.symptom_map else map_dir / "prevalence_symptom_map.json"
    symptom_map = _load_json(symptoms_path) or {}
    inputs["symptom_map"] = _rel(symptoms_path) if symptom_map else "outcome_domain fallback"

    cite_paths = ([Path(p) for p in args.citations] if args.citations is not None else
                  [project_dir / "gold" / "candidates_verified.tsv"]
                  + [data_dir / n for n in CITATION_CANDIDATES])
    cite_paths = [p for p in cite_paths if p.exists()]
    citations = ps.load_citations(cite_paths)
    inputs["citations"] = [_rel(p) for p in cite_paths]

    result = ps.synthesize(records, cfg, cohorts=cohorts, symptom_map=symptom_map,
                           citations=citations, inputs=inputs,
                           search=ps.search_summary(cfg, data_dir))
    out_dir = Path(args.out_dir) if args.out_dir else project_dir / "dashboard"
    split = args.split_series
    if split is None:
        split = bool(((cfg.get("prevalence") or {}).get("synthesis") or {}).get("split_series"))
    written = ps.write_bundle(result, out_dir, split_series=split)
    meta = result["bundle"]["metadata"]
    if not args.gold_dir:
        flow = prevalence_prisma.build_flow(
            project_dir, data_dir, cfg, synthesis_meta=meta,
            synthesis_papers={str(r.get("paper_id")) for r in records})
        for problem in prevalence_prisma.check_flow(flow):
            log_status(0, 0, "WARN", f"screening flow does not add up: {problem}")
        written["prisma"] = out_dir / "prisma.json"
        atomic_write_json(written["prisma"], flow)
        e, inc = flow["eligibility"], flow["included"]
        log_status(0, 0, "OK", f"flow: {flow['identification']['n_records']} records -> "
                               f"{flow['screening']['n_passed']} passed screen -> "
                               f"{flow['retrieval']['n_retrieved']} with full text -> "
                               f"{e['n_assessed']} assessed ({e['n_excluded']} excluded) -> "
                               f"{inc['n_reports']} in synthesis")
    pools = result["bundle"]["pools"]
    pooled = sum(1 for kind in ("excess", "head_to_head", "trajectories")
                 for p in pools[kind] if p["pooled"])
    log_status(0, 0, "OK", f"{meta['n_papers_usable']}/{meta['n_papers']} papers, "
                           f"{meta['n_cohorts']} cohorts, {meta['n_estimates_usable']} estimates, "
                           f"{meta['n_contrasts_usable']} contrasts, {meta['n_derived_pairs']} derived pairs")
    log_status(0, 0, "OK", f"pools: {len(pools['excess'])} excess, {len(pools['head_to_head'])} "
                           f"head-to-head, {len(pools['trajectories'])} trajectory ({pooled} with k>=2); "
                           f"{len(result['bundle']['series'])} series")
    for name, path in written.items():
        print(f"    {name}: {_rel(path)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
