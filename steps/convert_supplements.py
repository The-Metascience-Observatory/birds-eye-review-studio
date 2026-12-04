#!/usr/bin/env python3
"""Convert supplementary PDFs to Markdown so pass 2 can read them.

Pass 2 (``extraction_inputs.load_supplements``) reads Word and Excel supplements
natively, but a PDF supplement only when a converted ``<name>.md`` sits beside
it, and nothing produced one. In the post-viral gold set 29 of 58 papers kept
in-scope numbers in a supplement, usually a PDF appendix (per-symptom tables,
sensitivity analyses).

This step writes ``<supplement>.md`` next to each ``supplementary/*.pdf`` that
has none, with pymupdf4llm: fast, CPU-only, and table-aware enough for appendix
tables (the full docling route is reserved for the main article). Very long
appendices are cut to ``--max-pages``. Idempotent; atomic writes.

    python steps/convert_supplements.py --config configs/config_x.yaml \
        [--bucket eligible_prevalence] [--workers 6]
"""
from __future__ import annotations

import argparse
import os
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # repo root, for ber_core

from ber_core import paper_store  # noqa: E402
from ber_core.pipeline import load_project  # noqa: E402
from ber_core.storage import atomic_text  # noqa: E402


def convert_one(pdf: str, max_pages: int) -> tuple[str, str]:
    import pymupdf
    import pymupdf4llm
    path = Path(pdf)
    out = path.with_suffix(".md")
    try:
        with pymupdf.open(path) as doc:
            pages = list(range(min(len(doc), max_pages)))
            total = len(doc)
        md = pymupdf4llm.to_markdown(str(path), pages=pages, show_progress=False)
        md = md.replace("\x00", "")
        if total > max_pages:
            md += f"\n\n[Converted pages 1-{max_pages} of {total}.]\n"
        if len(md.strip()) < 50:
            return pdf, "empty"
        atomic_text(out, md)
        return pdf, "ok"
    except Exception as exc:  # one bad file must not stop the rest
        return pdf, f"error: {type(exc).__name__}: {str(exc)[:120]}"


def pending(folders) -> list[Path]:
    todo = []
    for folder in folders:
        supp = Path(folder) / "supplementary"
        if not supp.is_dir():
            continue
        for pdf in sorted(supp.rglob("*.pdf")):
            if not pdf.with_suffix(".md").exists():
                todo.append(pdf)
    return todo


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", required=True)
    ap.add_argument("--bucket", default=None,
                    help="only papers linked from this project bucket (e.g. eligible_prevalence)")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--max-pages", type=int, default=80)
    args = ap.parse_args(argv)

    project = load_project(args.config)
    if args.bucket:
        bucket = project.project_dir / args.bucket
        folders = [p.resolve() for p in bucket.iterdir()] if bucket.exists() else []
    else:
        folders = list(paper_store.build_index(project.project_dir, config=project.config).values())
    todo = pending(folders)
    print(f"Supplementary PDFs to convert: {len(todo)} (from {len(folders)} papers)",
          file=sys.stderr, flush=True)
    counts: dict[str, int] = {}
    with ProcessPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = [pool.submit(convert_one, str(p), args.max_pages) for p in todo]
        for fut in as_completed(futures):
            pdf, status = fut.result()
            key = status.split(":")[0]
            counts[key] = counts.get(key, 0) + 1
            if key != "ok":
                print(f"  {status}  {os.path.relpath(pdf)}", file=sys.stderr)
    print(f"Done: {counts}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
