#!/usr/bin/env python3
"""Prevalence review, phase 5: link repeat reports of one cohort, canonicalise symptoms.

Several papers often report the same cohort at different times (a 6-, 12- and
24-month follow-up of one hospital's survivors; three analyses of one
health-record database). Synthesis must count each cohort once per pool, so
every paper gets a ``cohort_id``:

1. deterministic rules (``ber_core.prevalence_synthesis.compare_profiles``):
   normalised cohort name or shared cohort acronym, a shared country, the same
   exposure, and overlapping recruitment periods -> linked;
2. pairs the rules call ambiguous (similar names or settings, a paper with no
   cohort name) go to ONE cheap LLM pass (``ber_core.batch_classify``; resumable,
   the decision map is written atomically after every batch).

Each distinct ``outcome_label`` is also mapped to a canonical symptom name with
the instrument / threshold kept separately ("Fatigue (FAS >= 22)" -> fatigue,
qualifier "FAS >= 22"). With ``--no-llm`` the outcome domain stands in.

Reads:   --gold-dir DIR (one JSON per paper) or --input JSONL (default
         data/prevalence_verified.jsonl, else data/prevalence_extractions.jsonl)
Writes (into --out-dir; default the gold dir's parent for --gold-dir, else data/):
         prevalence_cohorts.json         {paper_id: {cohort_id, cohort_label, reason, members, key}}
         prevalence_cohort_pairs.json    LLM decisions on ambiguous pairs (resume cache)
         prevalence_symptom_map.json     {outcome_label: {symptom, qualifier, source}}
Model:   config models.classification (override with --model).
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR))

from ber_core import prevalence_synthesis as ps  # noqa: E402
from ber_core.batch_classify import classify_batches, load_map, write_map_atomic  # noqa: E402
from ber_core.utils import load_config, log_status, project_paths  # noqa: E402

COHORTS_FILE = "prevalence_cohorts.json"
PAIRS_FILE = "prevalence_cohort_pairs.json"
SYMPTOMS_FILE = "prevalence_symptom_map.json"


def resolve_io(args, paths) -> tuple[list[dict], Path, dict]:
    if args.gold_dir:
        gold = Path(args.gold_dir)
        records = ps.load_records(gold_dir=gold)
        out_dir = Path(args.out_dir) if args.out_dir else gold.parent
        source = {"gold_dir": str(gold)}
    else:
        inp = Path(args.input) if args.input else ps.default_input(paths["data_dir"])
        records = ps.load_records(input_path=inp)
        out_dir = Path(args.out_dir) if args.out_dir else paths["data_dir"]
        source = {"input": str(inp)}
    return records, out_dir, source


def link(records, out_dir: Path, *, use_llm: bool, model: str, batch_size: int,
         force: bool) -> dict:
    strong, ambiguous = ps.candidate_pairs(records)
    log_status(0, 0, "OK", f"{len(records)} papers: {len(strong)} deterministic links, "
                           f"{len(ambiguous)} ambiguous pairs")
    pairs_path = out_dir / PAIRS_FILE
    decisions = {} if force else load_map(pairs_path, label=PAIRS_FILE)
    if use_llm and ambiguous:
        profiles = {r.get("paper_id"): ps.cohort_profile(r) for r in records}
        pending = [p for p in ambiguous if ps._pair_id(p[0], p[1]) not in decisions]
        if pending:
            classify_batches(pending, batch_size=batch_size,
                             make_prompt=lambda b: ps.cohort_prompt(b, profiles),
                             accept=ps.accept_cohort_decisions, model=model,
                             label="cohort pairs", store=decisions, store_path=pairs_path)
    elif ambiguous:
        log_status(0, 0, "SKIP", f"--no-llm: {len(ambiguous)} ambiguous pairs left unlinked")
    assignments = ps.assign_cohorts(records, strong, decisions if use_llm else {}, ambiguous)
    write_map_atomic(out_dir / COHORTS_FILE, assignments)
    n_cohorts = len({a["cohort_id"] for a in assignments.values()})
    multi = {}
    for a in assignments.values():
        if len(a["members"]) > 1:
            multi[a["cohort_id"]] = a["members"]
    log_status(0, 0, "OK", f"{n_cohorts} cohorts; {len(multi)} with more than one report")
    for cid, members in sorted(multi.items()):
        keys = sorted(str(assignments[m]["key"]) for m in members)
        print(f"    {cid}: {', '.join(keys)}", file=sys.stderr)
    return assignments


def canonicalise(records, out_dir: Path, *, use_llm: bool, model: str, batch_size: int,
                 force: bool) -> dict:
    index = ps.outcome_label_index(records)
    path = out_dir / SYMPTOMS_FILE
    store = {} if force else load_map(path, label=SYMPTOMS_FILE)
    if use_llm:
        pending = sorted((lab for lab in index
                          if (store.get(lab) or {}).get("source") != "llm"), key=str.lower)
        if pending:
            log_status(0, 0, "OK", f"{len(pending)} outcome labels to canonicalise")
            classify_batches(pending, batch_size=batch_size,
                             make_prompt=lambda b: ps.symptom_prompt(b, index),
                             accept=ps.accept_symptoms, model=model,
                             label="symptom labels", store=store, store_path=path)
    for lab, info in index.items():
        if lab not in store:
            store[lab] = ps.fallback_symptom(lab, info["domain"])
    write_map_atomic(path, store)
    n_llm = sum(1 for v in store.values() if v.get("source") == "llm")
    log_status(0, 0, "OK", f"{len(index)} outcome labels: {n_llm} canonicalised by the model, "
                           f"{len(store) - n_llm} by domain fallback")
    return store


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", required=True)
    ap.add_argument("--gold-dir", help="Directory of per-paper gold JSON records")
    ap.add_argument("--input", help="Prevalence JSONL (default: verified, else extractions)")
    ap.add_argument("--out-dir", help="Where the maps are written")
    ap.add_argument("--no-llm", action="store_true", help="Deterministic rules only")
    ap.add_argument("--model", help="Override config models.classification")
    ap.add_argument("--pair-batch-size", type=int, default=12)
    ap.add_argument("--label-batch-size", type=int, default=60)
    ap.add_argument("--skip-symptoms", action="store_true")
    ap.add_argument("--force", action="store_true", help="Ignore cached LLM decisions")
    args = ap.parse_args()

    if not args.no_llm:
        from ber_core.environment import load_local_env
        load_local_env(BASE_DIR / ".env.local")
    cfg = load_config(args.config)
    paths = project_paths(cfg)
    records, out_dir, _source = resolve_io(args, paths)
    if not records:
        print("No prevalence records found.", file=sys.stderr)
        return 1
    out_dir.mkdir(parents=True, exist_ok=True)
    use_llm = not args.no_llm
    model = args.model or (cfg.get("models") or {}).get("classification") or "haiku"
    if use_llm:
        from ber_core.claude_cli import set_log_dest_dir
        set_log_dest_dir(paths["project_dir"] / "claude_code_logs")

    link(records, out_dir, use_llm=use_llm, model=model,
         batch_size=args.pair_batch_size, force=args.force)
    if not args.skip_symptoms:
        canonicalise(records, out_dir, use_llm=use_llm, model=model,
                     batch_size=args.label_batch_size, force=args.force)
    if use_llm:
        from ber_core.claude_cli import raise_if_auth_failed
        raise_if_auth_failed()
    return 0


if __name__ == "__main__":
    sys.exit(main())
