"""Which screened-in papers a prevalence review stages for extraction.

Shared by ``steps/stage_prevalence.py`` (which links them) and
``ber_core.prevalence_prisma`` (which reports the papers the filter set aside),
so the two always agree on what ``prevalence.stage_filter`` keeps.
"""
from __future__ import annotations

import csv
import json
from pathlib import Path

from ber_core.identity import canonical_doi


def _decisions(path: Path) -> set[str]:
    """DOIs in a user decisions file. A corrupt file raises (never 'no decisions')."""
    if not path.exists():
        return set()
    data = json.loads(path.read_text(encoding="utf-8"))
    items = data.keys() if isinstance(data, dict) else data
    return {canonical_doi(str(d)) for d in items if d}


def has_fulltext(folder: Path) -> bool:
    stem = folder.name
    return any((folder / name).exists() for name in
               ("body.md", f"{stem}.xml", f"{stem}.fulltext.html"))


def wanted_dois(data_dir: Path, decisions=("include", "maybe")) -> set[str]:
    path = data_dir / "prevalence_screening.csv"
    out = set()
    if path.exists():
        with open(path, newline="", encoding="utf-8") as f:
            out = {canonical_doi(r["doi"]) for r in csv.DictReader(f)
                   if r.get("decision") in decisions}
    out |= _decisions(data_dir / "user_inclusions.json")
    out -= _decisions(data_dir / "user_exclusions.json")
    return out


STAGE_FILTERS = ("all", "prospective_controlled")


def stage_filter(cfg: dict) -> str:
    value = str(((cfg.get("prevalence") or {}).get("stage_filter")) or "all").strip().lower()
    if value not in STAGE_FILTERS:
        raise SystemExit(f"prevalence.stage_filter must be one of {STAGE_FILTERS}, not {value!r}")
    return value


def _exposures(data_dir: Path) -> dict[str, str]:
    path = data_dir / "prevalence_screening.csv"
    if not path.exists():
        return {}
    with open(path, newline="", encoding="utf-8") as f:
        return {canonical_doi(r["doi"]): (r.get("exposure") or "") for r in csv.DictReader(f)}


def _design_checks(data_dir: Path) -> dict:
    """doi -> design-check verdict. A corrupt file raises, like a decisions file."""
    path = data_dir / "prevalence_design_check.json"
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise SystemExit(f"{path} must be a JSON object of doi -> verdict")
    return {canonical_doi(k): v for k, v in data.items() if isinstance(v, dict)}


def filter_verdict(doi: str, exposures: dict, checks: dict, forced: set) -> str:
    """Why *doi* is staged under ``prospective_controlled``: 'forced', 'other_infection',
    'prospective_controlled' -- or why not: 'waiting' (no design check yet), 'set_aside'."""
    if doi in forced:
        return "forced"
    exposure = exposures.get(doi, "")
    if exposure and exposure != "covid_19":
        return "other_infection"
    check = checks.get(doi)
    if check is None:
        return "waiting"
    if check.get("has_comparison_group") is True and check.get("follow_up") == "prospective":
        return "prospective_controlled"
    return "set_aside"


SET_ASIDE_LABELS = {
    "no_comparison_group": "No comparison group (design check)",
    "comparison_group_unverified": "Comparison group named but not found in the text",
    "not_prospective": "Comparison group, but not prospective follow-up",
}


def set_aside_reason(check: dict) -> str:
    """Why the design check set a COVID-19 paper aside (a SET_ASIDE_LABELS key)."""
    has = check.get("has_comparison_group")
    if has == "unverified":
        return "comparison_group_unverified"
    if has is not True:
        return "no_comparison_group"
    return "not_prospective"
