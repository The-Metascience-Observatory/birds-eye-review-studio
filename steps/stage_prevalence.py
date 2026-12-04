#!/usr/bin/env python3
"""Stage screened-in papers for prevalence pass 2.

A prevalence review has no separate full-text eligibility pass: pass 2 itself
returns ``eligibility.reports_prevalence`` and records the reason when a paper
cannot give a prevalence. So staging is the abstract screen's include/maybe set,
restricted to papers that have readable full text (publisher XML, full-text
HTML or a converted body.md), plus the user's force-includes and minus the
user's excludes (``data/user_inclusions.json`` / ``user_exclusions.json``, the
same files the intervention pipeline honours).

Config ``prevalence.stage_filter`` narrows that set. ``all`` (the default) stages
every screened-in paper. ``prospective_controlled`` stages a paper only when

* the abstract screen's exposure is not COVID-19 (other infections are the
  comparison arm of the review and are kept whatever their design), or
* the full-text design check (``check_prevalence_design.py``,
  ``data/prevalence_design_check.json``) found a quoted comparison group AND
  prospective follow-up, or
* the user force-included it.

A paper with no design-check verdict yet is not staged (counted as "waiting for
the design check"). ``--clean`` never unlinks a paper that pass 2 has already
extracted.

Links are symlinks into the paper store (``paper_store.bucket_link_target``),
written to ``<project>/eligible_prevalence/``. Dry run unless ``--execute``;
``--clean`` also removes links that are no longer wanted.

    python steps/stage_prevalence.py --config configs/config_x.yaml --execute --clean
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # repo root, for ber_core

from ber_core import paper_store  # noqa: E402
from ber_core.identity import canonical_doi  # noqa: E402
from ber_core.pipeline import load_project  # noqa: E402

BUCKET = "eligible_prevalence"


from ber_core.prevalence_staging import (  # noqa: E402,F401  (the step's own names)
    STAGE_FILTERS, _decisions, _design_checks, _exposures, filter_verdict, has_fulltext,
    stage_filter, wanted_dois,
)


def _extracted(data_dir: Path) -> set[str]:
    """Papers pass 2 has already extracted (their links survive --clean)."""
    path = data_dir / "prevalence_extractions.jsonl"
    out = set()
    if path.exists():
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    out.add(canonical_doi(str(json.loads(line).get("paper_id") or "")))
                except ValueError:
                    continue
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", required=True)
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--clean", action="store_true")
    ap.add_argument("--include-maybe", dest="include_maybe", action="store_true", default=True)
    ap.add_argument("--no-maybe", dest="include_maybe", action="store_false")
    args = ap.parse_args(argv)

    project = load_project(args.config)
    decisions = ("include", "maybe") if args.include_maybe else ("include",)
    wanted = wanted_dois(project.data_dir, decisions)
    index = paper_store.build_index(project.project_dir, config=project.config)
    bucket = project.project_dir / BUCKET
    if args.execute:
        # A re-screen re-files folders between type buckets; a link left
        # pointing at the old place reads as "no text" in pass 2, which then
        # records the paper as done. Re-point every bucket link first.
        fixed = paper_store.relink_buckets(project.project_dir, index, config=project.config)
        if fixed:
            print(f"Re-pointed {fixed} bucket link(s) at moved folders", file=sys.stderr)

    mode = stage_filter(project.config)
    why = {"waiting": 0, "set_aside": 0}
    if mode != "all":
        exposures = _exposures(project.data_dir)
        checks = _design_checks(project.data_dir)
        forced = _decisions(project.data_dir / "user_inclusions.json")
    staged, no_text, no_folder = [], 0, 0
    for doi in sorted(wanted):
        folder = index.get(paper_store.norm_doi(doi))
        if mode != "all" and folder is not None and has_fulltext(folder):
            verdict = filter_verdict(doi, exposures, checks, forced)
            why[verdict] = why.get(verdict, 0) + 1
            if verdict in ("waiting", "set_aside"):
                continue
        if folder is None:
            no_folder += 1
        elif not has_fulltext(folder):
            no_text += 1
        else:
            staged.append(folder)
    keep = {f.name for f in staged}
    existing = {p.name: p for p in bucket.iterdir()} if bucket.exists() else {}
    to_add = [f for f in staged if f.name not in existing]
    to_remove = [p for name, p in existing.items() if name not in keep] if args.clean else []
    if to_remove and mode != "all":
        # Extraction already paid for: keep the link so the record stays readable.
        done = {index[k].name for k in (paper_store.norm_doi(d) for d in _extracted(project.data_dir))
                if k in index}
        to_remove = [p for p in to_remove if p.name not in done]

    if args.execute:
        bucket.mkdir(parents=True, exist_ok=True)
        for folder in to_add:
            os.symlink(paper_store.bucket_link_target(folder, bucket), bucket / folder.name)
        for link in to_remove:
            if link.is_symlink():
                link.unlink()
    verb = "staged" if args.execute else "would stage"
    print(f"Screened in: {len(wanted)}  with full text: {len(staged)}  "
          f"no full text yet: {no_text}  not downloaded: {no_folder}\n"
          + (f"filter {mode}: " + "  ".join(f"{k} {v}" for k, v in sorted(why.items())) + "\n"
             if mode != "all" else "") +
          f"{verb} {len(to_add)} new, {'removed' if args.execute else 'would remove'} "
          f"{len(to_remove)}; bucket {bucket}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
