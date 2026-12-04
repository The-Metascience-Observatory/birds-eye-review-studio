"""PRISMA-style flow for a prevalence review, recomputed from the review's files.

Every count comes from the artifact that decided it, so the diagram can be
rebuilt at any point of a running review and always matches the data:

| stage | source |
|---|---|
| records identified, per source | ``data/search_raw.csv`` (``source_api``) |
| records without a DOI, duplicates | ``search_raw.csv`` vs ``data/search_dois.csv`` |
| title/abstract screen | ``data/prevalence_screening.csv`` (``stage`` pregate = keyword gate, model = AI screen) |
| excluded as conference abstract / news | ``data/user_exclusions.json`` reasons |
| full text retrieved / not retrieved | the paper store (``body.md``, publisher XML/HTML, PDF, ``conversion_failed.marker``) |
| full-text eligibility, with reasons | ``data/prevalence_extractions.jsonl``, overridden per paper by ``prevalence_verified.jsonl`` |
| included in synthesis | the synthesis result (``metadata.n_papers_usable``, ``n_cohorts``) when given |

Papers still moving through the pipeline are shown as "awaiting" boxes, never
folded into an exclusion, so the arithmetic closes at every stage:

    unique = screened (+ not screened)
    screened = excluded by keyword gate + excluded by AI screen + passed
    sought = passed + force-included
           = excluded (no full report) + excluded by hand + not retrieved + retrieved
    retrieved = assessed + awaiting assessment
    assessed = excluded with reasons + eligible
    eligible = included in synthesis + awaiting verification

Written by ``steps/synthesize_prevalence.py`` as ``prisma.json`` beside the bundle.
"""
from __future__ import annotations

import csv
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from ber_core import paper_store, prevalence_staging as staging
from ber_core.evidence import load_exclusion_dois, load_inclusion_dois
from ber_core.identity import canonical_doi

SCHEMA = "prevalence-prisma/1"

SOURCE_LABELS = {
    "openalex": "OpenAlex", "pubmed": "PubMed", "europepmc": "Europe PMC",
    "semantic_scholar": "Semantic Scholar", "scopus": "Scopus", "dimensions": "Dimensions",
    "crossref": "Crossref",
}

INELIGIBLE_LABELS = {
    "selected_symptomatic_sample": "Participants selected because they already had symptoms",
    "no_eligible_time_point": "No follow-up time point after the infection",
    "no_counts_or_percentages": "No counts or percentages for a symptom outcome",
    "review_or_meta_analysis": "Review or meta-analysis, not a primary study",
    "modelling_only": "Modelling study with no primary data",
    "not_about_exposure": "Not about an eligible infection",
    "other": "Other reason",
    "unstated": "Reason not stated",
    "unreadable": "Full text could not be read",
}

#: Manual-exclusion reason text -> (code, label). Matched by prefix, so
#: "conference abstract (probable), ..." lands with "conference abstract".
MANUAL_REASONS = (
    ("conference abstract", "conference_abstract", "Conference abstract, no full report"),
    ("news item", "news_item", "News item, not a study report"),
)


def _rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.strip():
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    return out


def _doi(value) -> str:
    return canonical_doi(str(value or "")) or ""


def _reason_list(counter: Counter, labels: dict) -> list[dict]:
    return [{"code": code, "label": labels.get(code, code.replace("_", " ").capitalize()), "n": n}
            for code, n in sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))]


def manual_reason(text: str) -> tuple[str, str]:
    t = (text or "").strip().lower()
    for prefix, code, label in MANUAL_REASONS:
        if t.startswith(prefix):
            return code, label
    return "excluded_by_reviewer", "Excluded by the reviewer"


def fulltext_state(folder: Path | None) -> str:
    """readable | awaiting_conversion | conversion_failed | none."""
    if folder is None or not folder.is_dir():
        return "none"
    stem = folder.name
    names = {p.name for p in folder.iterdir()}
    if names & {"body.md", f"{stem}.xml", f"{stem}.fulltext.html"}:
        return "readable"
    if f"{stem}.pdf" in names:
        return "conversion_failed" if "conversion_failed.marker" in names else "awaiting_conversion"
    return "none"


def final_records(data_dir: Path) -> dict[str, dict]:
    """paper -> its latest record: the verified one when it exists, else pass 2."""
    out = {}
    for rec in _jsonl(data_dir / "prevalence_extractions.jsonl"):
        out[_doi(rec.get("paper_id"))] = rec
    for rec in _jsonl(data_dir / "prevalence_verified.jsonl"):
        if (rec.get("_verification") or {}).get("status") in ("verified", "not_selected"):
            out[_doi(rec.get("paper_id"))] = rec
    out.pop("", None)
    return out


def eligibility_outcome(rec: dict) -> tuple[bool, str | None]:
    """(eligible, reason code) for one assessed paper. Mirrors
    ``prevalence_synthesis.record_usable``."""
    status = rec.get("_status")
    elig = rec.get("eligibility") or {}
    if status not in (None, "ok", "ineligible"):
        return False, "unreadable"
    if elig.get("reports_prevalence") is not True:
        reason = elig.get("ineligible_reason")
        return False, reason if reason in INELIGIBLE_LABELS and reason != "null" else "unstated"
    if (rec.get("study") or {}).get("selected_for_symptoms") is True:
        return False, "selected_symptomatic_sample"
    return True, None


def build_flow(project_dir: Path, data_dir: Path, config: dict | None = None, *,
               synthesis_meta: dict | None = None, synthesis_papers: set | None = None,
               index: dict | None = None) -> dict:
    """The flow as a JSON-ready dict (schema ``prevalence-prisma/1``).

    *synthesis_meta* is the bundle's ``metadata`` (``n_papers_usable``,
    ``n_cohorts``); *synthesis_papers* the paper ids synthesis read. Without
    them the last box counts eligible papers only.
    """
    project_dir, data_dir = Path(project_dir), Path(data_dir)

    # --- Identification -----------------------------------------------------------
    raw = _rows(data_dir / "search_raw.csv")
    by_source = Counter((r.get("source_api") or "unknown") for r in raw)
    with_doi = [r for r in raw if _doi(r.get("doi"))]
    unique = {_doi(r.get("doi")) for r in _rows(data_dir / "search_dois.csv")} - {""}
    if not unique:
        unique = {_doi(r.get("doi")) for r in with_doi}

    # --- Title / abstract screen -------------------------------------------------
    screen = {_doi(r.get("doi")): r for r in _rows(data_dir / "prevalence_screening.csv")}
    screen.pop("", None)
    screened = {d: r for d, r in screen.items() if d in unique}
    gate = sum(1 for r in screened.values()
               if r.get("stage") == "pregate" and r.get("decision") == "exclude")
    ai_excl = sum(1 for r in screened.values()
                  if r.get("stage") != "pregate" and r.get("decision") == "exclude")
    passed = {d for d, r in screened.items() if r.get("decision") in ("include", "maybe")}
    decisions = Counter(screened[d].get("decision") for d in passed)
    title_only = sum(1 for r in screened.values()
                     if r.get("stage") != "pregate" and r.get("text_source") == "title")

    # Papers added outside the search (hand-picked landmark papers): assessed
    # but never passed through the screen.
    records = final_records(data_dir)
    forced = load_inclusion_dois(data_dir / "user_inclusions.json")
    forced = {_doi(d) for d in forced} - passed
    other_methods = {d for d in records if d not in passed} - forced

    # --- Retrieval -------------------------------------------------------------------
    excl_path = data_dir / "user_exclusions.json"
    manual = {}
    if excl_path.exists():
        load_exclusion_dois(excl_path)  # raises on a corrupt file
        raw_excl = json.loads(excl_path.read_text(encoding="utf-8") or "{}")
        raw_excl = raw_excl.get("exclusions", raw_excl) if isinstance(raw_excl, dict) else {}
        manual = {_doi(k): str(v) for k, v in raw_excl.items() if not str(k).startswith("_")}
    sought = passed | forced | other_methods
    if index is None:
        index = paper_store.build_index(project_dir, config=config)

    manual_reasons: Counter = Counter()
    manual_labels = {}
    not_retrieved = retrieved_readable = awaiting_conv = conv_failed = 0
    readable = set()
    for d in sought:
        if d in manual and d not in records:
            code, label = manual_reason(manual[d])
            manual_reasons[code] += 1
            manual_labels[code] = label
            continue
        state = "readable" if d in records else fulltext_state(index.get(paper_store.norm_doi(d)))
        if state == "readable":
            retrieved_readable += 1
            readable.add(d)
        elif state == "awaiting_conversion":
            awaiting_conv += 1
        elif state == "conversion_failed":
            conv_failed += 1
        else:
            not_retrieved += 1

    # --- Full-text eligibility --------------------------------------------------------
    assessed = {d for d in readable if d in records}
    # Under prevalence.stage_filter the design check deliberately sets papers
    # aside: an exclusion with a reason, not work in progress.
    set_aside: Counter = Counter()
    awaiting_design = 0
    if staging.stage_filter(config or {}) != "all":
        exposures = staging._exposures(data_dir)
        checks = staging._design_checks(data_dir)
        forced_in = staging._decisions(data_dir / "user_inclusions.json")
        for d in readable - assessed:
            verdict = staging.filter_verdict(d, exposures, checks, forced_in)
            if verdict == "set_aside":
                set_aside[staging.set_aside_reason(checks[d])] += 1
            elif verdict == "waiting":
                awaiting_design += 1
    reasons: Counter = Counter()
    eligible = set()
    for d in assessed:
        if d in manual:  # a reviewer's exclusion of an assessed paper wins
            code, label = manual_reason(manual[d])
            reasons[code] += 1
            manual_labels[code] = label
            continue
        ok, why = eligibility_outcome(records[d])
        if ok:
            eligible.add(d)
        else:
            reasons[why] += 1

    # --- Included ------------------------------------------------------------------------
    if synthesis_papers is not None:
        in_synthesis = {_doi(p) for p in synthesis_papers} & eligible
    else:
        in_synthesis = eligible
    meta = synthesis_meta or {}

    flow = {
        "schema": SCHEMA,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "identification": {
            "records_by_source": [
                {"source": s, "label": SOURCE_LABELS.get(s, s), "n": n}
                for s, n in sorted(by_source.items(), key=lambda kv: -kv[1])],
            "n_records": len(raw),
            "n_without_doi": len(raw) - len(with_doi),
            "n_duplicates": max(0, len(with_doi) - len(unique)),
            "n_unique": len(unique),
            "n_other_methods": len(other_methods),
        },
        "screening": {
            "n_screened": len(screened),
            "n_not_screened": len(unique) - len(screened),
            "n_screened_on_title_only": title_only,
            "n_excluded_keyword_gate": gate,
            "n_excluded_ai_screen": ai_excl,
            "n_passed": len(passed),
            "n_passed_include": decisions.get("include", 0),
            "n_passed_maybe": decisions.get("maybe", 0),
        },
        "retrieval": {
            "n_sought": len(sought),
            "n_force_included": len(forced),
            "n_other_methods": len(other_methods),
            "excluded_no_full_report": _reason_list(manual_reasons, manual_labels),
            "n_excluded_no_full_report": sum(manual_reasons.values()),
            "n_not_retrieved": not_retrieved,
            "n_conversion_failed": conv_failed,
            "n_awaiting_conversion": awaiting_conv,
            "n_retrieved": retrieved_readable,
        },
        "eligibility": {
            "n_assessed": len(assessed),
            "set_aside_by_design": _reason_list(set_aside, staging.SET_ASIDE_LABELS),
            "n_set_aside_by_design": sum(set_aside.values()),
            "n_awaiting_design_check": awaiting_design,
            "n_awaiting_assessment": len(readable - assessed) - sum(set_aside.values()) - awaiting_design,
            "excluded": _reason_list(reasons, {**INELIGIBLE_LABELS, **manual_labels}),
            "n_excluded": sum(reasons.values()),
            "n_eligible": len(eligible),
        },
        "included": {
            "n_reports": len(in_synthesis),
            "n_awaiting_verification": len(eligible - in_synthesis),
            "n_reports_usable": meta.get("n_papers_usable"),
            "n_cohorts": meta.get("n_cohorts"),
            "n_estimates": meta.get("n_estimates_usable"),
            "n_contrasts": meta.get("n_contrasts_usable"),
        },
    }
    flow.update(to_visualize(flow))
    return flow


def to_visualize(flow: dict) -> dict:
    """The ``{main_flow, exclusions, sources}`` shape the website's shared
    ``PrismaFlow`` component renders (same as ``ber_core.prisma.to_visualize_json``).
    Branches marked ``pending`` are papers still moving through the pipeline,
    not exclusions."""
    i, s, r, e, inc = (flow[k] for k in
                       ("identification", "screening", "retrieval", "eligibility", "included"))
    spine, branches = [], []

    def add(label, n, stage):
        spine.append({"label": label, "n": n, "stage": stage})
        return len(spine)

    def branch(step, label, n, details=None, pending=False):
        if n:
            branches.append({"from_step": step, "label": label, "n": n,
                             **({"details": details} if details else {}),
                             **({"pending": True} if pending else {})})

    def fmt(n):
        return f"{n:,}"

    step = add("Records identified from databases", i["n_records"], "identification")
    branch(step, "Records without a DOI", i["n_without_doi"])
    branch(step, "Duplicate records", i["n_duplicates"])
    step = add("Records screened (title and abstract)", s["n_screened"], "screening")
    branch(step, "Excluded by keyword gate (no infection term, or no follow-up term)",
           s["n_excluded_keyword_gate"])
    branch(step, "Excluded at title/abstract screen", s["n_excluded_ai_screen"],
           [f"{fmt(s['n_screened_on_title_only'])} screened on the title alone (no abstract)"]
           if s["n_screened_on_title_only"] else None)
    branch(step, "Not yet screened", s["n_not_screened"], pending=True)
    sought_details = [f"{fmt(s['n_passed_include'])} include, {fmt(s['n_passed_maybe'])} maybe "
                      "at the screen"]
    if r["n_other_methods"]:
        sought_details.append(f"{fmt(r['n_other_methods'])} landmark papers added by hand")
    if r["n_force_included"]:
        sought_details.append(f"{fmt(r['n_force_included'])} included by the reviewer")
    step = add("Reports sought for retrieval", r["n_sought"], "retrieval")
    branch(step, "No full report exists", r["n_excluded_no_full_report"],
           [f"{x['label']}: {fmt(x['n'])}" for x in r["excluded_no_full_report"]])
    branch(step, "Full text could not be obtained", r["n_not_retrieved"])
    branch(step, "PDF could not be converted to text", r["n_conversion_failed"])
    branch(step, "PDF awaiting conversion to text", r["n_awaiting_conversion"], pending=True)
    step = add("Reports with readable full text", r["n_retrieved"], "retrieval")
    branch(step, "Set aside: not a prospective study with a control group",
           e.get("n_set_aside_by_design", 0),
           [f"{x['label']}: {fmt(x['n'])}" for x in e.get("set_aside_by_design") or []]
           + ["Other infections are kept whatever their design"])
    # Papers with no design-check verdict are those whose text the check could
    # not read (a publisher file with no article body): they never reach staging.
    branch(step, "No article body for the design check (publisher file without text)",
           e.get("n_awaiting_design_check", 0))
    branch(step, "Not yet assessed", e["n_awaiting_assessment"], pending=True)
    step = add("Reports assessed for eligibility", e["n_assessed"], "eligibility")
    branch(step, "Excluded at full-text assessment", e["n_excluded"],
           [f"{x['label']}: {fmt(x['n'])}" for x in e["excluded"]])
    step = add("Reports reporting an eligible prevalence", e["n_eligible"], "eligibility")
    branch(step, "Not yet verified", inc["n_awaiting_verification"], pending=True)
    add("Reports included in synthesis", inc["n_reports"], "included")
    sources = [{"name": x["label"], "n": x["n"]} for x in i["records_by_source"]]
    counts = {}
    if inc.get("n_cohorts"):
        counts["included_note"] = (f"{fmt(inc['n_reports'])} reports from {fmt(inc['n_cohorts'])} "
                                   "distinct cohorts (repeat reports of one cohort are linked)")
    return {"main_flow": spine, "exclusions": branches, "sources": sources, "counts": counts}


def check_flow(flow: dict) -> list[str]:
    """Arithmetic the diagram relies on; empty when every stage closes."""
    i, s, r, e, inc = (flow[k] for k in
                       ("identification", "screening", "retrieval", "eligibility", "included"))
    problems = []

    def same(name, a, b):
        if a != b:
            problems.append(f"{name}: {a} != {b}")

    same("unique = screened + not screened", i["n_unique"], s["n_screened"] + s["n_not_screened"])
    same("screened = gate + AI + passed", s["n_screened"],
         s["n_excluded_keyword_gate"] + s["n_excluded_ai_screen"] + s["n_passed"])
    same("sought = passed + forced + other", r["n_sought"],
         s["n_passed"] + r["n_force_included"] + r["n_other_methods"])
    same("sought splits", r["n_sought"],
         r["n_excluded_no_full_report"] + r["n_not_retrieved"] + r["n_conversion_failed"]
         + r["n_awaiting_conversion"] + r["n_retrieved"])
    same("retrieved = assessed + set aside + awaiting", r["n_retrieved"],
         e["n_assessed"] + e.get("n_set_aside_by_design", 0)
         + e.get("n_awaiting_design_check", 0) + e["n_awaiting_assessment"])
    same("assessed = excluded + eligible", e["n_assessed"], e["n_excluded"] + e["n_eligible"])
    same("eligible = included + awaiting verification", e["n_eligible"],
         inc["n_reports"] + inc["n_awaiting_verification"])
    return problems
