#!/usr/bin/env python3
"""Audit a review's included papers for errors and score their reported rigor.

A cheap model screens every paper; a stronger model verifies what it flags;
printed calculations are recomputed by script; a second reader re-checks the
serious findings. See ``ber_core/paper_audit.py`` and ``docs/paper-audit.md``.

    python3 scripts/paper_audit.py --config configs/x.yaml status
    python3 scripts/paper_audit.py --config configs/x.yaml screen --limit 30 --execute
    python3 scripts/paper_audit.py --config configs/x.yaml verify --execute
    python3 scripts/paper_audit.py --config configs/x.yaml check --execute
    python3 scripts/paper_audit.py --config configs/x.yaml recheck --execute
    python3 scripts/paper_audit.py --config configs/x.yaml aggregate --execute

Every stage is a dry run (it prints what it would do) unless ``--execute``, and
every stage resumes: a paper whose inputs, prompt and model are unchanged is
skipped. Papers come from a dashboard bundle feed (``--feed``, default
``projects/<slug>/dashboard/trial_extractions.jsonl``).

Config (all optional)::

    paper_audit:
      designs: [RCT, crossover, quasi-experimental, before_after]
      models: {screen: haiku, verify: sonnet, recheck: sonnet}
      recheck_min_severity: 4
      verify_top_rigor: 60      # also verify the N highest-scoring papers
      verify_control: 30        # and N random unflagged papers, as a control
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR))

from ber_core import paper_audit as pa  # noqa: E402
from ber_core import paper_store  # noqa: E402
from ber_core.claude_cli import (  # noqa: E402
    effective_provider, raise_if_auth_failed, run_halted, set_log_dest_dir,
)
from ber_core.environment import load_local_env  # noqa: E402
from ber_core.evidence import norm_doi  # noqa: E402
from ber_core.storage import atomic_write_json  # noqa: E402
from ber_core.utils import load_config, load_prompt_template, project_paths  # noqa: E402

TEMPLATES = {"numbers": "paper_audit_screen_numbers.txt",
             "design": "paper_audit_screen_design.txt",
             "verify": "paper_audit_verify.txt",
             "recheck": "paper_audit_recheck.txt"}


def build_context(config: dict, paths: dict, args) -> pa.Context:
    settings = config.get("paper_audit") or {}
    out_dir = paths["project_dir"] / "paper_audit"
    retractions = None
    rw_path = Path(args.retraction_watch) if args.retraction_watch else (
        paths["project_dir"].parent / "_resources" / "retraction_watch.csv")
    if rw_path.exists():
        from ber_core.inspect_sources import RetractionIndex
        retractions = RetractionIndex(rw_path)
    options = {k: settings[k] for k in pa.DEFAULTS if k in settings}
    for key in ("verify_top_rigor", "verify_control", "recheck_min_severity"):
        if getattr(args, key, None) is not None:
            options[key] = getattr(args, key)
    return pa.Context(
        slug=paths["slug"], out_dir=out_dir,
        templates={k: load_prompt_template(v, slug=paths["slug"]) for k, v in TEMPLATES.items()},
        models={**pa.DEFAULT_MODELS, **(settings.get("models") or {})},
        options=options,
        registry_cache=out_dir / "registry_cache", retractions=retractions,
        offline=args.offline)


def selected_feed(config: dict, paths: dict, args) -> dict:
    settings = config.get("paper_audit") or {}
    feed = Path(args.feed) if args.feed else paths["project_dir"] / "dashboard" / "trial_extractions.jsonl"
    if not feed.exists():
        sys.exit(f"Feed not found: {feed} (pass --feed <bundle>/trial_extractions.jsonl)")
    screening = Path(args.screening_csv) if args.screening_csv else feed.parent / "trial_screening.csv"
    records = pa.load_feed(feed, designs=args.designs or settings.get("designs"),
                           screening_csv=screening)
    if args.only:
        wanted = {norm_doi(line.split(",")[0]) for line in Path(args.only).read_text(
            encoding="utf-8").splitlines() if line.strip() and not line.lower().startswith("doi")}
        records = {k: v for k, v in records.items() if k in wanted}
    return records


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", required=True, help="The review's YAML config")
    ap.add_argument("stage", choices=["status", "screen", "verify", "check", "recheck",
                                      "aggregate"])
    ap.add_argument("--feed", help="Bundle feed JSONL listing the papers to audit")
    ap.add_argument("--screening-csv", help="trial_screening.csv whose is_excluded=yes rows "
                                            "are skipped (default: beside the feed)")
    ap.add_argument("--designs", type=lambda v: [d.strip() for d in v.split(",") if d.strip()],
                    help="Only these design_type values, comma-separated (RCT,crossover,...)")
    ap.add_argument("--only", help="File of DOIs (one per line) to restrict the run to")
    ap.add_argument("--limit", type=int, default=0, help="Cap papers processed this run")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--redo", action="store_true", help="Re-run the stage even if up to date")
    ap.add_argument("--verify-top-rigor", dest="verify_top_rigor", type=int)
    ap.add_argument("--verify-control", dest="verify_control", type=int)
    ap.add_argument("--recheck-min-severity", dest="recheck_min_severity", type=int)
    ap.add_argument("--retraction-watch", help="Retraction Watch CSV (default: projects/_resources)")
    ap.add_argument("--offline", action="store_true", help="Use cached registry records only")
    ap.add_argument("--output", help="aggregate: where to write paper_audit.json")
    ap.add_argument("--execute", action="store_true")
    args = ap.parse_args()

    load_local_env(BASE_DIR / ".env.local")
    config = load_config(args.config)
    paths = project_paths(config)
    ctx = build_context(config, paths, args)
    records = selected_feed(config, paths, args)
    states = {k: s for k, s in pa.load_states(ctx.out_dir).items() if k in records}
    mode = "" if args.execute else "  [dry run: pass --execute]"
    print(f"Paper audit '{paths['slug']}': {len(records)} papers in scope, "
          f"{len(states)} with audit state. Provider {effective_provider()}, "
          f"models {ctx.models}.{mode}")

    if args.stage == "status":
        from collections import Counter
        print("  status:", dict(Counter(s.get("status") for s in states.values())))
        print("  not started:", len(records) - len(states))
        plan = pa.verification_plan(states, top_rigor=ctx.option("verify_top_rigor"),
                                    control=ctx.option("verify_control"),
                                    seed=ctx.option("control_seed"))
        print("  verification plan:", dict(Counter(plan.values())))
        return 0

    if args.stage == "aggregate":
        result = pa.aggregate(states, slug=paths["slug"], models=ctx.models, options=ctx.options)
        output = Path(args.output) if args.output else paths["data_dir"] / "paper_audit.json"
        print("  funnel:", result["funnel"])
        print("  control:", result["control"])
        if args.execute:
            atomic_write_json(output, result, indent=1)
            print(f"  wrote {output}")
        return 0

    refs = {norm_doi(r.paper_id): r for r in paper_store.discover_project_papers(
        paths["project_dir"], root=paths["papers_dir"])}
    set_log_dest_dir(paths["project_dir"] / "claude_code_logs")

    if args.stage == "screen":
        todo = [k for k in sorted(records)
                if args.redo or (states.get(k) or {}).get("status") not in (
                    "screened", "verified", "no_text")]
        missing = [k for k in todo if k not in refs]
        todo = [k for k in todo if k in refs]
        if args.limit:
            todo = todo[:args.limit]
        print(f"  to screen: {len(todo)}  (no paper folder: {len(missing)})")
        if not args.execute:
            return 0

        def work(key):
            state = pa.screen_paper(ctx, refs[key], records[key])
            if state.get("status") != "halted":
                pa.save_state(ctx.paper_path(key), state)
            return state.get("status")

        print("  result:", dict(pa.run_pool(todo, work, workers=args.workers, label="screen")))

    elif args.stage == "verify":
        plan = pa.verification_plan(states, top_rigor=ctx.option("verify_top_rigor"),
                                    control=ctx.option("verify_control"),
                                    seed=ctx.option("control_seed"))
        todo = [k for k in sorted(plan) if k in refs and (
            args.redo or states[k].get("status") != "verified")]
        if args.limit:
            todo = todo[:args.limit]
        from collections import Counter
        print(f"  to verify: {len(todo)}  {dict(Counter(plan[k] for k in todo))}; "
              f"toolkit checks available: {len(ctx.specs) or 'loading on execute'}")
        if not args.execute:
            return 0
        ctx.specs = pa.tool_specs()
        print(f"  toolkit checks offered to the verifier: {sorted(ctx.specs) or 'none'}")

        def work(key):
            state = pa.verify_paper(ctx, refs[key], states[key], plan[key])
            if (state.get("verify") or {}).get("status") != "halted":
                pa.save_state(ctx.paper_path(key), state)
            return (state.get("verify") or {}).get("status")

        print("  result:", dict(pa.run_pool(todo, work, workers=args.workers, label="verify")))

    elif args.stage == "check":
        todo = [k for k, s in sorted(states.items()) if any(
            i.get("check_request") and not i.get("check") and i["verdict"] != "rejected"
            for i in s.get("issues") or [])]
        print(f"  papers with recomputations to run: {len(todo)}; "
              f"toolkit: {pa.toolkit_path() or 'NOT FOUND'}")
        if not args.execute:
            return 0
        if not pa.toolkit_path():
            print("  no `metascience` on PATH; nothing run")
            return 0

        def work(key):
            ran = pa.check_paper(ctx, states[key])
            pa.save_state(ctx.paper_path(key), states[key])
            return f"ran_{min(ran, 3)}{'+' if ran > 3 else ''}"

        print("  result:", dict(pa.run_pool(todo, work, workers=min(args.workers, 4), label="check")))

    elif args.stage == "recheck":
        floor = ctx.option("recheck_min_severity")
        todo = [k for k, s in sorted(states.items()) if k in refs and any(
            not i.get("second_opinion") or args.redo
            for i in pa.published_candidates(s, floor))]
        if args.limit:
            todo = todo[:args.limit]
        print(f"  papers with findings at severity >= {floor} awaiting a second reader: {len(todo)}")
        if not args.execute:
            return 0

        def work(key):
            if args.redo:
                for issue in states[key].get("issues") or []:
                    issue.pop("second_opinion", None)
            state = pa.recheck_paper(ctx, refs[key], states[key])
            if (state.get("recheck") or {}).get("status") != "halted":
                pa.save_state(ctx.paper_path(key), state)
            return (state.get("recheck") or {}).get("status")

        print("  result:", dict(pa.run_pool(todo, work, workers=args.workers, label="recheck")))

    print("  cost this run (USD, as reported by the CLI):",
          {k: round(v, 2) for k, v in ctx.cost.items()})
    if run_halted():
        print("  run halted early; completed papers are saved and the stage resumes")
    raise_if_auth_failed()
    return 0


if __name__ == "__main__":
    sys.exit(main())
