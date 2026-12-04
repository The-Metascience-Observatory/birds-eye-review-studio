#!/usr/bin/env python3
"""Full-text DESIGN check for a prevalence review: is there a comparison group,
and was follow-up prospective?

The abstract screen (``screen_prevalence.py``) guesses the comparator and the
design from a title or abstract; abstracts often leave both out. This step
reads the start of each screened-in paper's FULL TEXT (abstract + methods) with
the cheap classification model and records, per paper:

    has_comparison_group   True | False | "unverified"
    comparison_type        uninfected | test_negative | other_infection |
                           hospitalised_other_cause | pre_infection_self | none
    same_instrument_both_groups, follow_up, n_exposed, n_comparison, quote

A "yes" must come with a sentence copied from the text that names the group; a
"yes" whose quote is not in the text sent is stored as ``"unverified"`` and is
not treated as a comparison group downstream. ``stage_prevalence.py`` reads the
result when config ``prevalence.stage_filter`` is ``prospective_controlled``.

Scope: every include/maybe record of ``data/prevalence_screening.csv`` (plus
``user_inclusions.json``, minus ``user_exclusions.json``) that has readable full
text. One paper per call. Resumable: the JSON map is written atomically as
results arrive.

Outputs:
    data/prevalence_design_check.json   doi -> verdict
    data/prevalence_design_check.csv    the same, flat

    python steps/check_prevalence_design.py --config configs/config_x.yaml [--workers 8]
"""
from __future__ import annotations

import argparse
import csv
import importlib.util
import json
import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # repo root, for ber_core

from ber_core import paper_store  # noqa: E402
from ber_core.batch_classify import call_json, load_map, write_map_atomic  # noqa: E402
from ber_core.claude_cli import raise_if_auth_failed, resolve_model, run_halted  # noqa: E402
from ber_core.environment import use_screening_provider  # noqa: E402
from ber_core.identity import canonical_doi  # noqa: E402
from ber_core.pipeline import load_project  # noqa: E402
from ber_core.utils import (  # noqa: E402
    _paper_folder_ref, load_prompt_template, log_status, read_best_text, write_csv_atomic,
    xml_plain_text,
)

csv.field_size_limit(10**9)

COMPARISON_TYPES = ("uninfected", "test_negative", "other_infection",
                    "hospitalised_other_cause", "pre_infection_self", "none")
#: The types that are a separate group of people without the index infection.
GROUP_TYPES = frozenset(COMPARISON_TYPES[:4])
FOLLOW_UPS = ("prospective", "retrospective_records", "cross_sectional_recall", "unclear")
MAX_CHARS = 20000
FIELDS = ["doi", "has_comparison_group", "comparison_type", "same_instrument_both_groups",
          "follow_up", "n_exposed", "n_comparison", "quote", "note", "text_source",
          "chars_sent", "model"]


def _stage_module():
    """stage_prevalence.py's screened-in set (steps are scripts, not a package)."""
    spec = importlib.util.spec_from_file_location(
        "stage_prevalence", Path(__file__).with_name("stage_prevalence.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _squash(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (text or "").lower())


def quote_found(quote: str, text: str) -> bool:
    """True when *quote* occurs in *text*, ignoring case, spacing and punctuation.

    A model that copies a sentence often normalises quotes, dashes and line
    breaks; the letters and digits must still all be there, in order.
    """
    q = _squash(quote)
    return len(q) >= 20 and q in _squash(text)


def paper_text(folder: Path, max_chars: int = MAX_CHARS) -> tuple[str | None, str]:
    """(start of the paper's text, source) for one store folder."""
    ref = _paper_folder_ref(folder, "typed")
    if ref is None:
        return None, "none"
    text, source = read_best_text(ref, max_chars=max_chars, reject_boilerplate=True,
                                  xml_max_chars=max_chars * 3, xml_tables=False)
    if not text:
        return None, source
    if source == "xml":
        text = xml_plain_text(text)
    return text[:max_chars], source


def _int_or_none(value):
    try:
        n = int(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return n if n >= 0 else None


def accept(parsed: dict | None, text: str) -> dict | None:
    """A validated verdict, or None (retried on the next run) when malformed."""
    if not isinstance(parsed, dict) or not isinstance(parsed.get("has_comparison_group"), bool):
        return None
    ctype = parsed.get("comparison_type")
    follow = parsed.get("follow_up")
    if ctype not in COMPARISON_TYPES or follow not in FOLLOW_UPS:
        return None
    quote = parsed.get("quote")
    quote = quote.strip()[:600] if isinstance(quote, str) and quote.strip() else None
    has = parsed["has_comparison_group"] and ctype in GROUP_TYPES
    if has and not (quote and quote_found(quote, text)):
        has = "unverified"
    same = parsed.get("same_instrument_both_groups")
    return {
        "has_comparison_group": has,
        "comparison_type": ctype if (has or ctype == "pre_infection_self") else "none",
        "same_instrument_both_groups": same if isinstance(same, bool) and has is True else None,
        "follow_up": follow,
        "n_exposed": _int_or_none(parsed.get("n_exposed")),
        "n_comparison": _int_or_none(parsed.get("n_comparison")) if has else None,
        "quote": quote,
        "note": str(parsed.get("note") or "")[:200],
    }


def is_prospective_controlled(verdict: dict | None) -> bool:
    """The staging rule: a verified comparison group AND prospective follow-up."""
    return bool(verdict) and verdict.get("has_comparison_group") is True \
        and verdict.get("follow_up") == "prospective"


def write_csv(data_dir: Path, store: dict) -> None:
    rows = [{"doi": doi, **v} for doi, v in sorted(store.items())]
    write_csv_atomic(data_dir / "prevalence_design_check.csv", rows, FIELDS)


def _titles(data_dir: Path) -> dict[str, str]:
    path = data_dir / "prevalence_screening.csv"
    if not path.exists():
        return {}
    with open(path, newline="", encoding="utf-8") as f:
        return {canonical_doi(r["doi"]): r.get("title") or "" for r in csv.DictReader(f)}


def _read_dois(path: Path) -> set[str]:
    if not path.exists():
        raise SystemExit(f"--only-dois file not found: {path}")
    with open(path, newline="", encoding="utf-8") as f:
        rows = [r for r in csv.reader(f) if r and r[0].strip()]
    if rows and rows[0][0].strip().lower() == "doi":
        rows = rows[1:]
    return {canonical_doi(r[0].replace("--", "/")) for r in rows}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", required=True)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--limit", type=int, default=0, help="check at most N new papers")
    ap.add_argument("--only-dois", default=None,
                    help="CSV/text file of DOIs: check only these (a missing file is an error)")
    ap.add_argument("--max-chars", type=int, default=MAX_CHARS,
                    help=f"characters of paper text sent per call (default {MAX_CHARS})")
    ap.add_argument("--model", default=None)
    ap.add_argument("--provider", default=None,
                    help="LLM provider (default: BER_SCREEN_PROVIDER, else anthropic_key with "
                         "the key from ANTHROPIC_API_KEY or ~/.config/ber/anthropic.env)")
    ap.add_argument("--recheck", action="store_true",
                    help="re-ask for papers that already have a verdict")
    args = ap.parse_args(argv)
    use_screening_provider(args.provider)

    project = load_project(args.config)
    cfg, data_dir = project.config, project.data_dir
    model = resolve_model(args.model or (cfg.get("models") or {}).get("classification", "haiku"))
    template = load_prompt_template("check_prevalence_design.txt", slug=project.slug)
    topic = (cfg.get("topic") or {}).get("name", "post-infection symptoms")

    wanted = _stage_module().wanted_dois(data_dir)
    if args.only_dois:
        wanted &= _read_dois(Path(args.only_dois))
    titles = _titles(data_dir)
    index = paper_store.build_index(project.project_dir, config=cfg)
    store_path = data_dir / "prevalence_design_check.json"
    store = load_map(store_path, label="prevalence design check")

    todo, no_text = [], 0
    for doi in sorted(wanted):
        if doi in store and not args.recheck:
            continue
        folder = index.get(paper_store.norm_doi(doi))
        if folder is None:
            no_text += 1
            continue
        todo.append((doi, folder))
    if args.limit:
        todo = todo[:args.limit]
    print(f"Screened in: {len(wanted)}  already checked: "
          f"{sum(1 for d in wanted if d in store)}  not downloaded: {no_text}  "
          f"to check: {len(todo)}  model: {model}", file=sys.stderr, flush=True)

    lock = threading.Lock()
    counts = {"ok": 0, "no_text": 0, "failed": 0}
    total = len(todo)

    def run(seq: int, doi: str, folder: Path) -> None:
        if run_halted():
            return
        text, source = paper_text(folder, args.max_chars)
        if not text:
            with lock:
                counts["no_text"] += 1
            return
        prompt = template.format(topic_name=topic, paper_id=doi, title=titles.get(doi, ""),
                                 source=source, text=text)
        parsed, _ = call_json(prompt, model, f"design {doi}", seq=seq, total=total)
        verdict = accept(parsed, text)
        if verdict is None:
            with lock:
                counts["failed"] += 1
            log_status(seq, total, "WARN", f"no usable answer  {doi}")
            return
        verdict.update(text_source=source, chars_sent=len(text), model=model)
        with lock:
            store[doi] = verdict
            counts["ok"] += 1
            if counts["ok"] % 25 == 0:
                write_map_atomic(store_path, store)
        if seq % 50 == 0:
            log_status(seq, total, "OK", f"{counts['ok']} checked")

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = [pool.submit(run, i, doi, folder) for i, (doi, folder) in enumerate(todo, 1)]
        for fut in as_completed(futures):
            fut.result()

    write_map_atomic(store_path, store)
    write_csv(data_dir, store)
    in_scope = [store[d] for d in wanted if d in store]
    summary = {
        "checked_this_run": counts["ok"], "no_readable_text": counts["no_text"],
        "failed": counts["failed"], "verdicts_in_scope": len(in_scope),
        "comparison_group": sum(1 for v in in_scope if v["has_comparison_group"] is True),
        "unverified_comparison_group": sum(1 for v in in_scope
                                           if v["has_comparison_group"] == "unverified"),
        "prospective": sum(1 for v in in_scope if v["follow_up"] == "prospective"),
        "prospective_controlled": sum(1 for v in in_scope if is_prospective_controlled(v)),
    }
    print("Design check: " + json.dumps(summary), file=sys.stderr, flush=True)
    raise_if_auth_failed()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
