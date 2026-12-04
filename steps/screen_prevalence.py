#!/usr/bin/env python3
"""Title/abstract screen for a PREVALENCE review (``review_type: prevalence``).

The intervention-review screen (``classify.py quick`` + ``screen``) asks "is this
a treatment trial?". A prevalence review asks something else: does this record
report how many people who had an infection still had symptoms weeks or months
later? The gold set showed what the old screen does to such papers: of 12
landmark COVID prevalence studies, 4 had been screened out as not relevant.

Per record (search_dois.csv), using the abstract file when there is one and the
title otherwise:

1. a keyword pre-gate drops records that mention no infection or no
   persistence/follow-up idea at all (no model call);
2. the rest go to the classification model in batches; each gets
   include / maybe / exclude, the exposure, the comparator and the design.

Outputs (resumable; the JSON map is written atomically after every batch):
    data/prevalence_screening.json   doi -> verdict
    data/prevalence_screening.csv    the same, flat, with titles
    data/classifications.csv         include/maybe -> is_relevant=yes, so the
                                     standard download step fetches them

    python steps/screen_prevalence.py --config configs/config_x.yaml [--workers 8]
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # repo root, for ber_core

from ber_core import prevalence  # noqa: E402
from ber_core.batch_classify import batches, call_json, load_map, write_map_atomic  # noqa: E402
from ber_core.claude_cli import raise_if_auth_failed, resolve_model, run_halted  # noqa: E402
from ber_core.environment import use_screening_provider  # noqa: E402
from ber_core.identity import canonical_doi  # noqa: E402
from ber_core.pipeline import load_project  # noqa: E402
from ber_core.utils import (  # noqa: E402
    doi_to_filename, load_prompt_template, log_status, write_csv_atomic,
)

csv.field_size_limit(10**9)

DECISIONS = ("include", "maybe", "exclude")
COMPARATORS = ("uninfected", "other_infection", "hospitalised_other_cause", "none", "unclear")
DESIGNS = ("prospective_cohort", "retrospective_cohort", "cross_sectional", "case_control",
           "registry_or_records", "survey", "trial_follow_up", "review", "other")

#: A record must mention an infection AND a persistence idea to reach the model.
INFECTION_TERMS = (
    r"covid", r"sars-cov", r"coronavirus", r"\bsars\b", r"\bmers\b", r"influenza", r"\bflu\b",
    r"h1n1", r"mononucleosis", r"glandular fever", r"epstein", r"\bebv\b", r"infect",
    r"viral", r"virus", r"sepsis", r"septic", r"critical(ly)? ill", r"intensive care", r"\bicu\b",
    r"dengue", r"chikungunya", r"ross river", r"west nile", r"ebola", r"zika", r"q fever",
    r"coxiella", r"giardia", r"lyme", r"borreli", r"pneumonia", r"meningitis", r"legionell",
    r"campylobacter", r"respiratory syncytial", r"pasc", r"post-acute",
)
PERSISTENCE_TERMS = (
    r"persist", r"long[- ]term", r"sequela", r"post[- ]?acute", r"post[- ]?covid", r"long covid",
    r"months?", r"years?", r"weeks?", r"follow[- ]?up", r"fatigue", r"recover", r"chronic",
    r"prevalen", r"incidence", r"symptom", r"post[- ]?infect", r"post[- ]?viral", r"pasc",
    r"survivor", r"after (discharge|infection|illness)", r"cohort",
)
_INFECTION = re.compile("|".join(INFECTION_TERMS), re.I)
_PERSISTENCE = re.compile("|".join(PERSISTENCE_TERMS), re.I)

ABSTRACT_STUB = "*Abstract not available.*"
MAX_CHARS = 2500


def passes_pregate(text: str) -> bool:
    return bool(_INFECTION.search(text or "")) and bool(_PERSISTENCE.search(text or ""))


def _titles(data_dir: Path) -> dict[str, str]:
    """doi -> title from search_raw.csv (filename-form DOIs) and any seeded titles."""
    out: dict[str, str] = {}
    for name in ("search_raw.csv", "seed_titles.csv"):
        path = data_dir / name
        if not path.exists():
            continue
        with open(path, newline="", encoding="utf-8", errors="replace") as f:
            for row in csv.DictReader(f):
                doi = canonical_doi((row.get("doi") or "").replace("--", "/"))
                title = (row.get("title") or "").strip()
                if doi and title and doi not in out:
                    out[doi] = title
    return out


def _record_text(doi: str, abstracts_dir: Path, titles: dict) -> tuple[str, str]:
    """(text, source) for one record: the abstract file, else the title."""
    path = abstracts_dir / f"{doi_to_filename(doi)}_abstract.md"
    if path.exists():
        text = path.read_text(encoding="utf-8", errors="replace").strip()
        if ABSTRACT_STUB not in text and len(text) >= 150:
            return text[:MAX_CHARS], "abstract"
        # A stub still carries the title (its first heading).
        first = text.splitlines()[0].lstrip("# ").strip() if text else ""
        return (first or titles.get(doi, "")), "title"
    return titles.get(doi, ""), "title"


def build_prompt(template: str, cfg: dict, items: list[tuple[str, str, str]]) -> str:
    vocab = prevalence.vocabulary(cfg)
    records = "\n\n".join(
        f"[id: {doi}] [{source}]\n{text}" for doi, text, source in items)
    return template.format(
        topic_name=(cfg.get("topic") or {}).get("name", "post-infection symptoms"),
        min_follow_up_days=vocab["min_follow_up_days"],
        exposure_list=", ".join(c.replace("_", " ") for c in vocab["exposure_categories"]
                                if c != "none"),
        exposure_categories=" | ".join(vocab["exposure_categories"]),
        article_types=" | ".join(cfg.get("article_types") or ["Original Research"]),
        records=records,
    )


def accept(items, parsed, cfg) -> dict:
    """Validated verdicts keyed by DOI; anything malformed is retried next run."""
    vocab = prevalence.vocabulary(cfg)
    types = set(cfg.get("article_types") or [])
    wanted = {doi for doi, _, _ in items}
    sources = {doi: source for doi, _, source in items}
    out = {}
    for res in (parsed or {}).get("results") or []:
        if not isinstance(res, dict):
            continue
        doi = canonical_doi(str(res.get("id") or ""))
        if doi not in wanted or res.get("decision") not in DECISIONS:
            continue
        out[doi] = {
            "decision": res["decision"],
            "reason": str(res.get("reason") or "")[:200],
            "exposure": res.get("exposure") if res.get("exposure") in vocab["exposure_categories"] else "unclear",
            "comparator": res.get("comparator") if res.get("comparator") in COMPARATORS else "unclear",
            "design": res.get("design") if res.get("design") in DESIGNS else "other",
            "article_type": res.get("article_type") if res.get("article_type") in types else "Original Research",
            "text_source": sources[doi],
            "stage": "model",
        }
    return out


#: Article type written to classifications.csv for screened-in records: one the
#: download step's ``pdf_types`` accepts, so every include/maybe gets fetched.
DESIGN_TYPE = {
    "prospective_cohort": "Prospective Cohort Study",
    "retrospective_cohort": "Retrospective Cohort Study",
    "cross_sectional": "Cross-Sectional Study",
    "case_control": "Case-Control Study",
    "registry_or_records": "Retrospective Cohort Study",
    "survey": "Survey Study",
    "trial_follow_up": "Prospective Cohort Study",
}


def write_outputs(data_dir: Path, store: dict, titles: dict) -> dict:
    rows = []
    for doi, v in sorted(store.items()):
        rows.append({"doi": doi, "title": titles.get(doi, ""), **v})
    fields = ["doi", "title", "decision", "reason", "exposure", "comparator", "design",
              "article_type", "text_source", "stage", "model"]
    write_csv_atomic(data_dir / "prevalence_screening.csv", rows, fields)

    class_rows = []
    for r in rows:
        keep = r["decision"] in ("include", "maybe")
        class_rows.append({
            "doi": doi_to_filename(r["doi"]),
            "article_type": DESIGN_TYPE.get(r.get("design"), "Original Research") if keep
            else (r.get("article_type") or "Original Research"),
            "title": r["title"], "is_relevant": "yes" if keep else "no",
            "is_excluded": "no" if keep else "yes",
            "exclusion_reason": "" if keep else r.get("reason", ""),
            "certainty": r["decision"], "organism": "human",
        })
    write_csv_atomic(data_dir / "classifications.csv", class_rows,
                     ["doi", "article_type", "title", "is_relevant", "is_excluded",
                      "exclusion_reason", "certainty", "organism"])
    counts = {d: sum(1 for r in rows if r["decision"] == d) for d in DECISIONS}
    counts["pregate_excluded"] = sum(1 for r in rows if r.get("stage") == "pregate")
    return counts


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", required=True)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--batch-size", type=int, default=15)
    ap.add_argument("--limit", type=int, default=0, help="screen at most N new records")
    ap.add_argument("--model", default=None)
    ap.add_argument("--provider", default=None,
                    help="LLM provider for screening (default: BER_SCREEN_PROVIDER, else "
                         "anthropic_key with the key from ANTHROPIC_API_KEY or "
                         "~/.config/ber/anthropic.env)")
    ap.add_argument("--write-only", action="store_true",
                    help="rewrite the CSV outputs from the JSON map and stop (no screening); "
                         "lets downloads start while a long screen is still running")
    ap.add_argument("--defer-title-only", action="store_true",
                    help="leave records with no abstract file for a later run "
                         "(use while fetch_abstracts.py is still running)")
    args = ap.parse_args(argv)
    if not args.write_only:
        use_screening_provider(args.provider)

    project = load_project(args.config)
    cfg = project.config
    data_dir, abstracts_dir = project.data_dir, project.abstracts_dir
    model = resolve_model(args.model or (cfg.get("models") or {}).get("classification", "haiku"))
    template = load_prompt_template("screen_prevalence.txt", slug=project.slug)

    with open(data_dir / "search_dois.csv", newline="", encoding="utf-8") as f:
        dois = [canonical_doi((r.get("doi") or "").replace("--", "/"))
                for r in csv.DictReader(f)]
    dois = list(dict.fromkeys(d for d in dois if d))
    titles = _titles(data_dir)
    store_path = data_dir / "prevalence_screening.json"
    store = load_map(store_path, label="prevalence screening")
    if args.write_only:
        counts = write_outputs(data_dir, store, titles)
        print("Screen totals: " + json.dumps(counts), file=sys.stderr, flush=True)
        return 0
    todo, gated = [], 0
    for doi in dois:
        if doi in store:
            continue
        text, source = _record_text(doi, abstracts_dir, titles)
        if args.defer_title_only and source == "title":
            continue
        if not text.strip():
            store[doi] = {"decision": "exclude", "reason": "no title or abstract",
                          "stage": "pregate", "text_source": "none"}
            gated += 1
        elif not passes_pregate(text):
            store[doi] = {"decision": "exclude", "reason": "pre-gate: no infection or follow-up terms",
                          "stage": "pregate", "text_source": source}
            gated += 1
        else:
            todo.append((doi, text, source))
    if args.limit:
        todo = todo[:args.limit]
    write_map_atomic(store_path, store)
    print(f"Records: {len(dois)}  already screened: {len(dois) - len(todo) - gated}  "
          f"pre-gated out now: {gated}  to the model: {len(todo)}  model: {model}",
          file=sys.stderr, flush=True)

    lock = threading.Lock()
    chunks = list(batches(todo, args.batch_size))

    def run(bi, chunk):
        if run_halted():
            return 0
        parsed, _ = call_json(build_prompt(template, cfg, chunk), model,
                              f"screen batch {bi}/{len(chunks)}", seq=bi, total=len(chunks))
        hits = accept(chunk, parsed, cfg)
        for v in hits.values():
            v["model"] = model
        with lock:
            store.update(hits)
            write_map_atomic(store_path, store)
        log_status(bi, len(chunks), "OK" if len(hits) == len(chunk) else "WARN",
                   f"{len(hits)}/{len(chunk)} screened")
        return len(hits)

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = [pool.submit(run, i, c) for i, c in enumerate(chunks, 1)]
        for fut in as_completed(futures):
            fut.result()

    counts = write_outputs(data_dir, store, titles)
    print("Screen totals: " + json.dumps(counts), file=sys.stderr, flush=True)
    raise_if_auth_failed()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
