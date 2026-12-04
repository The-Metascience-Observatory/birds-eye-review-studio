#!/usr/bin/env python3
"""Prevalence pass-2 verification: a stronger model checks selected entries.

Pass 2 (``extract_pass2.py --design-type prevalence``) extracts every estimate
and contrast of a paper with one cheaper-model call and a confidence score per
entry. This step sends a SUBSET of those entries, with the paper's text, to a
stronger reviewer model (Claude Opus by default) that confirms, corrects,
removes or marks each one uncertain. It never adds entries.

Selection (``select_items``), per record:
  * entries with ``confidence`` below ``prevalence.verify.confidence_below``;
  * entries with a validator error or warning (``_validation.issues``);
  * every contrast, every estimate of a comparator group, and every estimate in
    ``prevalence.verify.always_domains`` (the headline results);
  * a seeded random audit sample (``prevalence.verify.audit_fraction``) of the
    rest, so the error rate of UNflagged entries can be estimated;
  * the paper-level eligibility decision when pass 2 judged the paper ineligible.

Completeness (``needs_completeness``; config ``prevalence.verify.completeness``
controlled | all | off): a second reviewer call per paper, with the WHOLE text,
the groups and a compact list of what was extracted, ADDS missing entries in
``completeness_domains`` (all groups, all contrasts) and fills missing time
points. It runs on papers with a comparison group, validator errors or no
entries (controlled) or on every eligible paper (all). Each addition must pass
``prevalence.validate_record`` (quote checked against the source) and not
duplicate an existing entry; failures are dropped and listed in
``_verification.completeness.rejected``. Additions carry
``verification.status = "added"``. Prompt prompts/verify_prevalence_complete.txt,
which embeds the rules and schema cut from extract_pass2_prevalence.txt.

Reads:
    --input  prevalence JSONL (default data/prevalence_extractions.jsonl), and the
    paper store, rebuilt exactly as pass 2 builds it (read_best_text +
    build_extraction_inputs). Prompt prompts/[{slug}/]verify_prevalence.txt.
Writes:
    --output (default data/prevalence_verified.jsonl): the same records with the
    corrections applied; a ``verification`` block on each checked entry
    (status, reason, model, flags, audit, original values when corrected); a
    record-level ``_verification`` block (counts, removed entries, eligibility
    verdict, re-run validator issues). Records with nothing selected pass through
    with ``_verification.status = "not_selected"``.
Models:
    config prevalence.verify.model (default "opus") on provider
    prevalence.verify.provider (default "claude_cli"), scoped with
    ``claude_cli.llm_context``. In a studio-managed run the provider the server
    chose for the review owner wins, so the config cannot pick a host login.
Resumability:
    Records already in the output with a finished status are skipped; ``error``
    records are dropped and redone. The output is appended under a lock and
    rewritten atomically in input order at the end.
"""
from __future__ import annotations

import argparse
import contextvars
import copy
import hashlib
import json
import os
import random
import re
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # repo root, for ber_core

from ber_core import paper_store, prevalence  # noqa: E402
from ber_core.claude_cli import (  # noqa: E402
    call_claude, effective_provider, is_refusal, llm_context, parse_json_response,
    raise_if_auth_failed, resolve_model, run_halted, set_log_dest_dir,
)
from ber_core.extraction_inputs import MAX_BATCHES, build_extraction_inputs  # noqa: E402
from ber_core.quote_verification import verify_quote  # noqa: E402
from ber_core.storage import atomic_text  # noqa: E402
from ber_core.utils import (  # noqa: E402
    emit_run_summary, load_config, load_prompt_template, log_status, project_paths,
    read_best_text, read_jsonl, xml_plain_text,
)

BASE_DIR = Path(__file__).resolve().parents[1]  # repo root
try:
    from ber_core.environment import load_local_env as _load_dotenv
    _load_dotenv(BASE_DIR / ".env.local", override=False)
except ImportError:
    pass

CLI_TIMEOUT = 1200      # long inputs and many verdicts on a slow model
MAX_ATTEMPTS = 2
XML_MAX_CHARS = 180_000  # steps/extract_pass2.py
MD_MAX_CHARS = 80_000    # steps/extract_pass2.py

DEFAULTS = {
    "provider": "claude_cli",
    "model": "opus",
    "confidence_below": 0.85,
    "always_domains": ["fatigue", "any_symptom", "not_recovered",
                       "post_infection_syndrome", "mecfs_case_definition"],
    "audit_fraction": 0.05,
    "seed": 20261119,
    # Above this many characters of source, only the sections holding the
    # selected entries' quotes (plus the first section) are sent.
    "max_text_chars": 400_000,
    # A paper with more selected entries than this is checked in several calls.
    "max_entries_per_call": 120,
    # Completeness pass: the reviewer ADDS missing headline entries.
    #   controlled: papers with a comparison group, validator errors, or no entries
    #   all: every eligible paper;  off: never.
    "completeness": "controlled",
    "completeness_domains": ["fatigue", "any_symptom", "not_recovered",
                             "post_infection_syndrome", "mecfs_case_definition",
                             "post_exertional_malaise", "cognitive"],
    "completeness_max_new": 50,      # new entries per answer (output-length bound)
    "completeness_max_rounds": 4,    # follow-up calls while the reviewer says more_missing
}

STATUSES = ("confirmed", "corrected", "removed", "uncertain")
#: Record-level statuses that count as done on resume.
_DONE = {"verified", "not_selected", "skipped"}
#: Fields a reviewer may never change.
_FROZEN = {"estimate_id", "contrast_id", "verification", "_source"}
_PRIVATE = ("_source", "_recheck")
#: Fields whose correction fixes provenance, not the data.
_COSMETIC = {"quote", "location", "confidence", "confidence_note"}


# --- Settings ---------------------------------------------------------------------

def verify_settings(cfg: dict) -> dict:
    block = ((cfg or {}).get("prevalence") or {}).get("verify") or {}
    out = {k: copy.deepcopy(block.get(k, v)) for k, v in DEFAULTS.items()}
    out["confidence_below"] = float(out["confidence_below"])
    out["audit_fraction"] = float(out["audit_fraction"])
    out["always_domains"] = [str(d) for d in out["always_domains"] or []]
    out["max_text_chars"] = int(out["max_text_chars"])
    out["max_entries_per_call"] = max(1, int(out["max_entries_per_call"]))
    out["completeness"] = str(out["completeness"]).strip().lower()
    if out["completeness"] not in ("controlled", "all", "off"):
        raise ValueError("prevalence.verify.completeness must be controlled | all | off")
    out["completeness_domains"] = [str(d) for d in out["completeness_domains"] or []]
    out["completeness_max_new"] = max(1, int(out["completeness_max_new"]))
    out["completeness_max_rounds"] = max(1, int(out["completeness_max_rounds"]))
    if not 0 <= out["audit_fraction"] <= 1:
        raise ValueError("prevalence.verify.audit_fraction must be in [0, 1]")
    return out


# --- Selection --------------------------------------------------------------------

_PATH = re.compile(r"^(estimates|contrasts)\[(\d+)\]")


def _issue_flags(record: dict) -> dict[tuple[str, int], list[str]]:
    """Validator issues (error/warning) by (kind, index)."""
    out: dict[tuple[str, int], list[str]] = {}
    for issue in ((record.get("_validation") or {}).get("issues") or []):
        if issue.get("severity") not in ("error", "warning"):
            continue
        m = _PATH.match(str(issue.get("path") or ""))
        if not m:
            continue
        flag = f"validator_{issue['severity']}:{issue.get('code')}"
        if issue.get("detail"):
            flag += f" ({issue['detail']})"
        out.setdefault((m.group(1), int(m.group(2))), []).append(flag)
    return out


def _audit_draw(seed, paper_id: str, kind: str, index: int, entry: dict) -> float:
    """A uniform draw fixed by (seed, paper, entry): stable across reruns and
    independent of how many other entries or papers there are."""
    eid = entry.get("estimate_id") or entry.get("contrast_id") or index
    key = f"{seed}|{paper_id}|{kind}|{eid}|{index}"
    return random.Random(hashlib.sha256(key.encode()).hexdigest()).random()


def select_items(record: dict, settings: dict) -> dict:
    """What to send to the reviewer for one record.

    Returns ``{"entries": [{kind, index, check_id, flags, audit}], "eligibility": bool}``.
    """
    groups = {g.get("group_id"): g for g in record.get("groups") or [] if isinstance(g, dict)}
    issues = _issue_flags(record)
    paper_id = str(record.get("paper_id") or "")
    always = set(settings["always_domains"])
    selected = []
    for kind in ("estimates", "contrasts"):
        for i, entry in enumerate(record.get(kind) or []):
            if not isinstance(entry, dict):
                continue
            flags = list(issues.get((kind, i), []))
            conf = prevalence._number(entry.get("confidence"))
            if conf is None:
                flags.append("confidence_missing")
            elif conf < settings["confidence_below"]:
                flags.append(f"low_confidence ({conf:g})")
            if kind == "contrasts":
                flags.append("contrast")
            else:
                if (groups.get(entry.get("group_id")) or {}).get("role") == "comparator":
                    flags.append("comparator_group")
            if entry.get("outcome_domain") in always:
                flags.append(f"headline_domain:{entry.get('outcome_domain')}")
            audit = False
            if not flags:
                audit = _audit_draw(settings["seed"], paper_id, kind, i, entry) \
                    < settings["audit_fraction"]
                if not audit:
                    continue
            selected.append({"kind": kind, "index": i, "check_id": f"{kind}[{i}]",
                             "flags": flags, "audit": audit})
    eligibility = (record.get("eligibility") or {}).get("reports_prevalence") is False
    return {"entries": selected, "eligibility": eligibility}


# --- Paper text -------------------------------------------------------------------

def paper_inputs(ref, record: dict, cfg: dict):
    """The source batches pass 2 sent for this paper, rebuilt the same way."""
    used = record.get("_text_source")
    xml_first = used != "md" and bool(((cfg.get("fulltext") or {}).get("xml_first", True)))
    text, source = read_best_text(ref, xml_first=xml_first, reject_boilerplate=True,
                                  max_chars=None)
    if text is None:
        return None, source
    max_batches = (cfg.get("fulltext") or {}).get("extraction_max_batches", MAX_BATCHES)
    return build_extraction_inputs(
        ref, text, source, max_chars=XML_MAX_CHARS if source == "xml" else MD_MAX_CHARS,
        max_batches=max_batches), source


def _quote_in(quote, text: str) -> bool:
    if not quote or not text:
        return False
    if verify_quote(str(quote), text)["status"] in ("exact", "fuzzy"):
        return True
    # A quote the extractor stitched with "..." : every piece must be there.
    pieces = [p for p in re.split(r"\s*(?:\.\.\.|…)\s*", str(quote)) if len(p.strip()) >= 12]
    return len(pieces) > 1 and all(
        verify_quote(p, text)["status"] in ("exact", "fuzzy") for p in pieces)


def choose_batches(batches, entries: list[dict], max_chars: int):
    """Batches to send: all when they fit, else the first plus those holding a
    selected entry's quote (or named by its ``_source``). Returns (batches, note)."""
    total = sum(len(b.text) for b in batches)
    if total <= max_chars or len(batches) == 1:
        note = (f"The text below is everything the extractor read ({len(batches)} "
                f"section(s)).")
        return list(batches), note
    keep = {0}
    for entry in entries:
        for j, batch in enumerate(batches):
            if entry.get("_source") == batch.source or _quote_in(entry.get("quote"), batch.text):
                keep.add(j)
    chosen = [batches[j] for j in sorted(keep)]
    while len(chosen) > 1 and sum(len(b.text) for b in chosen) > max_chars:
        chosen.pop()
    omitted = len(batches) - len(chosen)
    note = (f"The paper is long: of its {len(batches)} source sections only {len(chosen)} "
            f"are included below (the first section and those containing the quotes of "
            f"the entries to check); {omitted} section(s) are omitted. If an entry's "
            f"evidence is not in the text below, answer `uncertain`, not `removed`.")
    return chosen, note


# --- Prompt -----------------------------------------------------------------------

_PROMPT_KEYS = ("topic_name", "prevalence_outcome_domains_str", "min_follow_up_days",
                "outcome_scope", "paper_id", "text_note", "full_text", "groups_json",
                "eligibility_block", "entries_json", "extracted_json", "time_missing_json",
                "domains", "subgroup_stratifiers_str", "max_new", "extraction_rules",
                "entry_schema")


def render_prompt(template: str, values: dict) -> str:
    """Fill ``{key}`` placeholders in ONE pass, so a brace or a placeholder name
    inside the paper text is never substituted, and JSON braces stay literal."""
    pattern = re.compile(r"\{(" + "|".join(_PROMPT_KEYS) + r")\}")
    return pattern.sub(lambda m: str(values.get(m.group(1), m.group(0))), template)


def _public(entry: dict) -> dict:
    return {k: v for k, v in entry.items() if k not in _PRIVATE and k != "verification"}


def build_prompt(template: str, cfg: dict, record: dict, items: list[dict],
                 eligibility: bool, text: str, text_note: str) -> str:
    ph = prevalence.prompt_placeholders(cfg)
    entries = []
    for item in items:
        entry = record[item["kind"]][item["index"]]
        entries.append({"check_id": item["check_id"], "flags": item["flags"],
                        "entry": _public(entry)})
    elig_block = ""
    if eligibility:
        elig_block = ("Paper-level eligibility decision to check (the extractor judged "
                      "this paper ineligible):\n"
                      + json.dumps(record.get("eligibility") or {}, ensure_ascii=False, indent=1)
                      + "\n\n")
    values = {
        "topic_name": ph["{topic_name}"],
        "prevalence_outcome_domains_str": ph["{prevalence_outcome_domains_str}"],
        "min_follow_up_days": ph["{min_follow_up_days}"],
        "outcome_scope": ph["{outcome_scope}"],
        "paper_id": record.get("paper_id"),
        "text_note": text_note,
        "full_text": text,
        "groups_json": json.dumps(record.get("groups") or [], ensure_ascii=False, indent=1),
        "eligibility_block": elig_block,
        "entries_json": json.dumps(entries, ensure_ascii=False, indent=1) if entries else "[]",
    }
    raw = render_prompt(template, values)
    if "SYSTEM:" in raw and "USER:" in raw:
        system, user = raw.split("USER:", 1)
        return system.replace("SYSTEM:", "", 1).strip() + "\n\n" + user.strip()
    return raw


# --- Applying verdicts ------------------------------------------------------------

def _apply_corrections(entry: dict, corrections: dict, groups: set) -> tuple[dict, list[str]]:
    """Apply *corrections* to *entry* in place; returns (original values, problems)."""
    original, problems = {}, []
    for field, value in corrections.items():
        if entry.get(field) == value:
            continue
        if field in _FROZEN:
            problems.append(f"field {field} may not be changed")
            continue
        if field in ("group_id", "exposed_group_id", "comparator_group_id") and value not in groups:
            problems.append(f"{field}={value!r} is not a defined group")
            continue
        if field == "time_point" and isinstance(value, dict) and isinstance(entry.get(field), dict):
            merged = {**entry[field], **value}
            if merged != entry[field]:
                original[field] = copy.deepcopy(entry[field])
                entry[field] = merged
            continue
        original[field] = copy.deepcopy(entry.get(field))
        entry[field] = value
    return original, problems


def _entry_errors(record: dict, kind: str, entry: dict, cfg: dict) -> set:
    """Validator errors of *entry* alone (no quote check), as (code, field) pairs."""
    probe = {"eligibility": {"reports_prevalence": True}, "groups": record.get("groups") or [],
             kind: [entry]}
    out = set()
    for issue in prevalence.validate_record(probe, cfg):
        if issue["severity"] == "error" and issue["path"].startswith(f"{kind}[0]"):
            out.add((issue["code"], issue["path"][len(f"{kind}[0]"):]))
    return out


def apply_verdicts(record: dict, selection: dict, response: dict, model: str,
                   haystack: str, alt_text: str | None, cfg: dict | None = None) -> dict:
    """Apply the reviewer's verdicts to a COPY of *record* and return it.

    A correction without a quote found in the source is not applied: the entry
    becomes ``uncertain`` and the rejected correction is kept for a human.
    """
    out = copy.deepcopy(record)
    groups = {g.get("group_id") for g in out.get("groups") or [] if isinstance(g, dict)}
    by_id = {}
    for v in (response or {}).get("entries") or []:
        if isinstance(v, dict) and v.get("check_id") is not None:
            by_id.setdefault(str(v["check_id"]), v)
    counts = Counter()
    audit_counts = Counter()
    removed: list[dict] = []
    drop: set[tuple[str, int]] = set()
    missing = 0
    for item in selection["entries"]:
        entry = out[item["kind"]][item["index"]]
        verdict = by_id.get(item["check_id"])
        status = str((verdict or {}).get("verdict") or "").strip().lower()
        block = {"status": status, "reason": (verdict or {}).get("reason"), "model": model,
                 "flags": item["flags"], "audit": item["audit"]}
        if verdict is None or status not in STATUSES:
            missing += 1
            block.update(status="uncertain",
                         reason="the reviewer returned no usable verdict for this entry"
                         + (f" ({status!r})" if status else ""))
        elif status == "corrected":
            corrections = verdict.get("corrections")
            quote = verdict.get("quote")
            problem = None
            if not isinstance(corrections, dict):
                corrections = {}
            if not quote or not (_quote_in(quote, haystack)
                                 or (alt_text and _quote_in(quote, alt_text))):
                problem = "correction quote not found verbatim in the source"
            if problem is None:
                trial = copy.deepcopy(entry)
                original, problems = _apply_corrections(trial, corrections, groups)
                requested = [k for k in corrections if k not in _COSMETIC]
                applied = [k for k in original if k not in _COSMETIC]
                new_errors = set()
                if cfg is not None and applied:
                    new_errors = (_entry_errors(out, item["kind"], trial, cfg)
                                  - _entry_errors(out, item["kind"], entry, cfg))
                if requested and not applied:
                    problem = "; ".join(problems) or "no applicable corrections"
                elif new_errors:
                    # e.g. a time_zero outside the schema's enumeration.
                    problem = "correction fails validation: " + ", ".join(
                        f"{code}{path}" for code, path in sorted(new_errors))
                else:
                    if trial.get("quote") != quote:
                        original.setdefault("quote", entry.get("quote"))
                        trial["quote"] = quote
                    if verdict.get("location"):
                        original.setdefault("location", entry.get("location"))
                        trial["location"] = verdict["location"]
                    if not original:
                        problem = "correction changes nothing"
                    else:
                        entry.clear()
                        entry.update(trial)
                        block["original"] = original
                        # A fixed quote or location is provenance, not a data
                        # error: kept apart from the error rate.
                        block["substantive"] = bool(applied)
                        if problems:
                            block["rejected_fields"] = problems
            if problem is not None:
                block.update(status="uncertain", correction_rejected=problem,
                             proposed_corrections=corrections, proposed_quote=quote)
        if verdict is not None and verdict.get("location") and block["status"] != "corrected":
            block["location"] = verdict.get("location")
        entry["verification"] = block
        counts[block["status"]] += 1
        if block.get("substantive") is False:
            counts["corrected_provenance_only"] += 1
        if item["audit"]:
            audit_counts[block["status"]] += 1
            if block.get("substantive") is False:
                audit_counts["corrected_provenance_only"] += 1
        if block["status"] == "removed":
            drop.add((item["kind"], item["index"]))
            removed.append({"kind": item["kind"], "entry": entry})
    for kind in ("estimates", "contrasts"):
        if out.get(kind):
            out[kind] = [e for i, e in enumerate(out[kind]) if (kind, i) not in drop]

    eligibility_block = None
    if selection["eligibility"]:
        ev = (response or {}).get("eligibility")
        if not isinstance(ev, dict) or str(ev.get("verdict")).lower() not in STATUSES:
            eligibility_block = {"status": "uncertain", "model": model,
                                 "reason": "the reviewer returned no eligibility verdict"}
        else:
            status = str(ev["verdict"]).lower()
            eligibility_block = {"status": status, "reason": ev.get("reason"), "model": model,
                                 "quote": ev.get("quote")}
            if status == "corrected" and ev.get("reports_prevalence") is True:
                if ev.get("quote") and (_quote_in(ev["quote"], haystack)
                                        or (alt_text and _quote_in(ev["quote"], alt_text))):
                    eligibility_block["original"] = copy.deepcopy(out.get("eligibility"))
                    out["eligibility"] = {**(out.get("eligibility") or {}),
                                          "reports_prevalence": True, "ineligible_reason": None}
                    # Nothing was extracted and the reviewer adds nothing.
                    eligibility_block["needs_reextraction"] = True
                else:
                    eligibility_block.update(status="uncertain",
                                             correction_rejected="eligibility quote not found in the source")
            elif status == "corrected":
                eligibility_block["status"] = "confirmed"
        out.setdefault("eligibility", {})["verification"] = eligibility_block

    out["_verification"] = {
        "status": "verified", "model": model,
        "n_checked": sum(counts.values()), "counts": dict(counts),
        "audit_counts": dict(audit_counts), "missing_verdicts": missing,
        "removed_entries": removed, "eligibility": eligibility_block,
    }
    return out


def revalidate(record: dict, cfg: dict, haystack: str | None, alt_text: str | None) -> dict:
    issues = prevalence.validate_record(record, cfg, haystack, alt_text=alt_text)
    return {"errors": sum(1 for i in issues if i["severity"] == "error"),
            "warnings": sum(1 for i in issues if i["severity"] == "warning"),
            "issues": [i for i in issues if i["severity"] != "info"]}


# --- Completeness pass --------------------------------------------------------------

def needs_completeness(record: dict, settings: dict) -> list[str]:
    """Why the completeness pass should run on *record* (empty list: it should not)."""
    mode = settings["completeness"]
    if mode == "off" or (record.get("eligibility") or {}).get("reports_prevalence") is not True:
        return []
    if mode == "all":
        return ["mode_all"]
    reasons = []
    if int(((record.get("_validation") or {}).get("errors")) or 0) > 0:
        reasons.append("validator_errors")
    if not (record.get("estimates") or record.get("contrasts")):
        reasons.append("no_entries")
    groups = [g for g in record.get("groups") or [] if isinstance(g, dict)]
    comparators = {g.get("group_id") for g in groups if g.get("role") == "comparator"}
    if comparators:
        reasons.append("has_comparator_group")
        domains = set(settings["completeness_domains"])
        if not record.get("contrasts"):
            reasons.append("comparator_without_contrasts")
        if not any(e.get("group_id") in comparators and e.get("outcome_domain") in domains
                   for e in record.get("estimates") or []):
            reasons.append("comparator_without_headline_estimates")
    return reasons


def extraction_rules(cfg: dict, slug: str | None = None) -> tuple[str, str]:
    """(rules, schema) cut from the review's pass-2 prevalence prompt, filled, so
    the reviewer adds entries under exactly the rules the extractor had."""
    raw = prevalence.fill_prompt(load_prompt_template("extract_pass2_prevalence.txt", slug=slug), cfg)
    raw = raw.replace("{{", "{").replace("}}", "}")
    start = raw.find("RULES")
    end = raw.find("Return a single JSON object")
    rules = raw[start:end].strip() if 0 <= start < end else raw
    s0 = raw.find('"groups": [')
    s1 = raw.find('"risk_of_bias"')
    schema = raw[s0:s1].strip().rstrip(",") if 0 <= s0 < s1 else ""
    return rules, schema


def _value_of(entry: dict, kind: str):
    if kind == "contrasts":
        return prevalence._number(entry.get("value"))
    for field in ("percent", "rate_value"):
        v = prevalence._number(entry.get(field))
        if v is not None:
            return v
    k, n = prevalence._number(entry.get("numerator")), prevalence._number(entry.get("denominator"))
    return 100.0 * k / n if k is not None and n else None


def _compact(entry: dict, kind: str) -> dict:
    tp = entry.get("time_point") or {}
    out = {"outcome": entry.get("outcome_label"), "domain": entry.get("outcome_domain"),
           "time": f"{tp.get('value')} {tp.get('unit')}" if isinstance(tp, dict) else None,
           "value": _value_of(entry, kind)}
    if kind == "contrasts":
        out = {"groups": f"{entry.get('exposed_group_id')} vs {entry.get('comparator_group_id')}",
               "measure": entry.get("measure"), "adjusted": entry.get("adjusted"), **out}
    else:
        out = {"group": entry.get("group_id"), **out}
        if entry.get("numerator") is not None:
            out["n"] = f"{entry.get('numerator')}/{entry.get('denominator')}"
    if entry.get("subgroup_stratifier") not in (None, "none"):
        out["subgroup"] = f"{entry.get('subgroup_stratifier')}={entry.get('subgroup_label')}"
    return out


def _dedup_key(entry: dict, kind: str) -> tuple:
    days = prevalence.nominal_time_in_days(entry.get("time_point"))
    value = _value_of(entry, kind)
    who = ((entry.get("group_id"),) if kind == "estimates" else
           (entry.get("exposed_group_id"), entry.get("comparator_group_id"),
            entry.get("measure"), bool(entry.get("adjusted"))))
    sub = " ".join(str(entry.get("subgroup_label") or "").lower().split())
    return (*who, entry.get("outcome_domain"), sub,
            None if days is None else round(days / 7),
            None if value is None else round(value, 1))


def _next_id(entries: list[dict], field: str, prefix: str) -> str:
    used = {e.get(field) for e in entries}
    n = len(entries) + 1
    while f"{prefix}{n}" in used:
        n += 1
    return f"{prefix}{n}"


def _probe_errors(groups: list[dict], kind: str, entry: dict, cfg: dict,
                  haystack: str | None, alt_text: str | None) -> list[str]:
    probe = {"eligibility": {"reports_prevalence": True}, "groups": groups, kind: [entry]}
    return sorted({f"{i['code']}{i['path'][len(kind) + 3:]}"
                   for i in prevalence.validate_record(probe, cfg, haystack, alt_text=alt_text)
                   if i["severity"] == "error" and i["path"].startswith(f"{kind}[0]")})


_ENTRY_PRIVATE = ("reason", "check_id", "verification", "estimate_id", "contrast_id", "_source")


def apply_completeness(out: dict, response: dict, cfg: dict, settings: dict, model: str,
                       haystack: str, alt_text: str | None) -> dict:
    """Add the reviewer's new groups and entries to *out* in place, and fill
    missing time points. Every addition must pass ``validate_record`` with its
    quote checked against the source; any that fails is dropped and reported."""
    log = {"added_groups": 0, "added_estimates": 0, "added_contrasts": 0,
           "time_points_filled": 0, "rejected": []}
    groups = [g for g in out.get("groups") or [] if isinstance(g, dict)]
    remap = {}
    for g in (response or {}).get("new_groups") or []:
        if not isinstance(g, dict):
            continue
        new_id = _next_id(groups, "group_id", "G")
        group = {**g, "group_id": new_id, "verification": {"status": "added", "model": model}}
        probe = {"eligibility": {"reports_prevalence": True}, "groups": groups + [group]}
        errors = [i for i in prevalence.validate_record(probe, cfg)
                  if i["severity"] == "error" and i["path"].startswith(f"groups[{len(groups)}]")]
        if errors:
            log["rejected"].append({"kind": "group", "label": g.get("label"),
                                    "errors": sorted({i["code"] for i in errors})})
            continue
        remap[g.get("group_id")] = new_id
        groups.append(group)
        log["added_groups"] += 1
    out["groups"] = groups

    domains = set(settings["completeness_domains"])
    for kind, field, prefix, group_fields in (
            ("estimates", "estimate_id", "E", ("group_id",)),
            ("contrasts", "contrast_id", "C", ("exposed_group_id", "comparator_group_id"))):
        entries = [e for e in out.get(kind) or [] if isinstance(e, dict)]
        seen = {_dedup_key(e, kind) for e in entries}
        for raw in (response or {}).get(f"added_{kind}") or []:
            if not isinstance(raw, dict):
                continue
            reason = raw.get("reason")
            entry = {k: v for k, v in raw.items() if k not in _ENTRY_PRIVATE}
            for gf in group_fields:
                entry[gf] = remap.get(entry.get(gf), entry.get(gf))
            entry.setdefault("subgroup_stratifier", "none")
            label = entry.get("outcome_label")
            if entry.get("outcome_domain") not in domains:
                log["rejected"].append({"kind": kind, "label": label,
                                        "errors": [f"domain_not_requested:{entry.get('outcome_domain')}"]})
                continue
            key = _dedup_key(entry, kind)
            if key in seen:
                log["rejected"].append({"kind": kind, "label": label, "errors": ["duplicate"]})
                continue
            entry[field] = _next_id(entries, field, prefix)
            errors = _probe_errors(groups, kind, entry, cfg, haystack, alt_text)
            if errors:
                log["rejected"].append({"kind": kind, "label": label, "errors": errors,
                                        "quote": entry.get("quote")})
                continue
            entry["verification"] = {"status": "added", "model": model, "reason": reason}
            entries.append(entry)
            seen.add(key)
            log[f"added_{kind}"] += 1
        out[kind] = entries

    for fix in (response or {}).get("time_point_fixes") or []:
        if not isinstance(fix, dict) or not isinstance(fix.get("time_point"), dict):
            continue
        m = _PATH.match(str(fix.get("check_id") or ""))
        if not m or int(m.group(2)) >= len(out.get(m.group(1)) or []):
            continue
        kind, idx = m.group(1), int(m.group(2))
        entry = out[kind][idx]
        if prevalence.time_in_days(entry.get("time_point")) is not None:
            continue  # only MISSING time points are filled here
        quote = fix.get("quote")
        if not quote or not (_quote_in(quote, haystack) or (alt_text and _quote_in(quote, alt_text))):
            log["rejected"].append({"kind": "time_point_fix", "label": entry.get("outcome_label"),
                                    "errors": ["quote_not_found"]})
            continue
        old = entry.get("time_point") if isinstance(entry.get("time_point"), dict) else {}
        trial = {**entry, "time_point": {**old, **fix["time_point"]}}
        if prevalence.time_in_days(trial["time_point"]) is None or (
                _entry_errors(out, kind, trial, cfg) - _entry_errors(out, kind, entry, cfg)
                - {("time_missing", ".time_point")}):
            log["rejected"].append({"kind": "time_point_fix", "label": entry.get("outcome_label"),
                                    "errors": ["fix_fails_validation"]})
            continue
        block = dict(entry.get("verification") or {"flags": ["time_missing"], "audit": False})
        if block.get("status") in (None, "confirmed", "uncertain", ""):
            block["status"] = "corrected"
        block["substantive"] = True
        block["model"] = model
        block.setdefault("original", {})["time_point"] = copy.deepcopy(old)
        block["time_point_filled"] = {"reason": fix.get("reason"), "quote": quote}
        trial["verification"] = block
        out[kind][idx] = trial
        log["time_points_filled"] += 1
    return log


def text_packs(batches, max_chars: int) -> list[list]:
    """Consecutive batches packed into calls of at most *max_chars* (one batch
    may exceed it alone). Completeness needs the WHOLE paper, not just the
    sections holding quotes."""
    packs, cur, size = [], [], 0
    for b in batches:
        if cur and size + len(b.text) > max_chars:
            packs.append(cur)
            cur, size = [], 0
        cur.append(b)
        size += len(b.text)
    if cur:
        packs.append(cur)
    return packs


def build_completeness_prompt(template: str, cfg: dict, record: dict, settings: dict,
                              text: str, note: str, rules: tuple[str, str]) -> str:
    ph = prevalence.prompt_placeholders(cfg)
    extracted = {kind: [{"id": e.get("estimate_id") or e.get("contrast_id"), **_compact(e, kind)}
                        for e in record.get(kind) or [] if isinstance(e, dict)]
                 for kind in ("estimates", "contrasts")}
    missing_time = [{"check_id": f"{kind}[{i}]", **_compact(e, kind)}
                    for kind in ("estimates", "contrasts")
                    for i, e in enumerate(record.get(kind) or [])
                    if isinstance(e, dict) and prevalence.time_in_days(e.get("time_point")) is None]
    values = {
        "topic_name": ph["{topic_name}"], "paper_id": record.get("paper_id"),
        "text_note": note, "full_text": text,
        "groups_json": json.dumps([{k: v for k, v in g.items() if k != "verification"}
                                   for g in record.get("groups") or []],
                                  ensure_ascii=False, indent=1),
        "extracted_json": json.dumps(extracted, ensure_ascii=False),
        "time_missing_json": json.dumps(missing_time, ensure_ascii=False) if missing_time else "(none)",
        "domains": ", ".join(settings["completeness_domains"]),
        "subgroup_stratifiers_str": ph["{subgroup_stratifiers_str}"],
        "max_new": str(settings["completeness_max_new"]),
        "extraction_rules": rules[0], "entry_schema": rules[1],
    }
    raw = render_prompt(template, values)
    if "SYSTEM:" in raw and "USER:" in raw:
        system, user = raw.split("USER:", 1)
        return system.replace("SYSTEM:", "", 1).strip() + "\n\n" + user.strip()
    return raw


def run_completeness(out: dict, inputs, cfg: dict, settings: dict, template: str,
                     rules: tuple[str, str], model: str, haystack: str,
                     alt_text: str | None, cost: Counter, reasons: list[str]) -> dict | None:
    """The completeness rounds for one paper. Returns its log, or None when halted."""
    packs = text_packs(inputs.batches, settings["max_text_chars"])
    log = {"ran": True, "reasons": reasons, "calls": 0, "added_groups": 0,
           "added_estimates": 0, "added_contrasts": 0, "time_points_filled": 0,
           "rejected": [], "more_missing_left": False, "notes": [], "errors": []}
    for p, pack in enumerate(packs):
        text = "\n\n".join(f"----- SOURCE SECTION {b.batch_id}: {b.source} -----\n{b.text}"
                           for b in pack)
        note = ("The text below is the whole paper." if len(packs) == 1 else
                f"The paper is long: this is part {p + 1} of {len(packs)} of its text "
                f"({', '.join(b.batch_id for b in pack)}). Add only what this part reports.")
        for _ in range(settings["completeness_max_rounds"]):
            prompt = build_completeness_prompt(template, cfg, out, settings, text, note, rules)
            parsed, info = _ask(prompt, model, str(out.get("paper_id")))
            for k in ("cost", "input_tokens", "output_tokens", "elapsed"):
                cost[k] += info[k]
            log["calls"] += 1
            if info["status"] == "halted":
                return None
            if parsed is None:
                log["errors"].append(info["status"])
                break
            step = apply_completeness(out, parsed, cfg, settings, model, haystack, alt_text)
            for k in ("added_groups", "added_estimates", "added_contrasts", "time_points_filled"):
                log[k] += step[k]
            log["rejected"] += step["rejected"]
            if parsed.get("note"):
                log["notes"].append(str(parsed["note"])[:500])
            added = step["added_estimates"] + step["added_contrasts"]
            log["more_missing_left"] = bool(parsed.get("more_missing"))
            if not parsed.get("more_missing") or not added:
                break
    return log


# --- One paper ---------------------------------------------------------------------

_WRITE_LOCK = threading.Lock()


def _append(path: Path, record: dict) -> None:
    with _WRITE_LOCK:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
            f.flush()


#: Hard cap on model calls for one run (``--max-calls``; 0 = no cap). Every
#: call_claude, parse retries included, takes one slot BEFORE it is made, so the
#: run never exceeds the cap. A paper that runs out of slots part-way is not
#: written (like a halted one) and is redone in full on the next run.
_CALL_BUDGET = {"max": 0, "used": 0, "exhausted": False}
_BUDGET_LOCK = threading.Lock()


def _take_call_slot() -> bool:
    with _BUDGET_LOCK:
        if _CALL_BUDGET["max"] and _CALL_BUDGET["used"] >= _CALL_BUDGET["max"]:
            _CALL_BUDGET["exhausted"] = True
            return False
        _CALL_BUDGET["used"] += 1
        return True


def _ask(prompt: str, model: str, paper_id: str) -> tuple[dict | None, dict]:
    """One reviewer call with a parse retry. Returns (parsed, cost info)."""
    info = {"cost": 0.0, "input_tokens": 0, "output_tokens": 0, "elapsed": 0.0,
            "status": None}
    for attempt in range(MAX_ATTEMPTS):
        text = prompt if attempt == 0 else (
            prompt + "\n\nYour previous answer could not be parsed. Respond with ONLY "
            "the complete JSON object.")
        if not _take_call_slot():
            info["status"] = "halted"
            return None, info
        resp = call_claude(text, model, paper_id, timeout=CLI_TIMEOUT, use_stdin=True)
        info["cost"] += resp.cost_usd
        info["input_tokens"] += resp.input_tokens
        info["output_tokens"] += resp.output_tokens
        info["elapsed"] += resp.elapsed
        if run_halted():
            info["status"] = "halted"
            return None, info
        if resp.is_policy_error:
            info["status"] = "policy_skip"
            return None, info
        parsed = parse_json_response(resp.text, paper_id)
        if isinstance(parsed, dict):
            return parsed, info
        if resp.text.strip() and is_refusal(resp.text):
            info["status"] = "refused"
            return None, info
    info["status"] = "parse_error"
    return None, info


def verify_one(record: dict, ref, cfg: dict, settings: dict, template: str,
               model: str, seq: int, total: int, complete_template: str | None = None,
               rules: tuple[str, str] | None = None, completeness_only: bool = False) -> dict:
    """Verify one record; returns the output record (never raises for a bad paper).

    Two passes, both on the stronger model: the CHECK pass (verdicts on the
    selected entries) and, when ``needs_completeness`` says so, the COMPLETENESS
    pass (missing headline entries added). ``completeness_only`` runs just the
    second on a record the check pass already verified (an earlier run).
    """
    paper_id = str(record.get("paper_id") or "")
    if record.get("_status") not in ("ok", "ineligible"):
        return {**record, "_verification": {"status": "skipped",
                                            "reason": f"pass-2 status {record.get('_status')}"}}
    selection = ({"entries": [], "eligibility": False} if completeness_only
                 else select_items(record, settings))
    use_complete = complete_template is not None and rules is not None
    comp_reasons = needs_completeness(record, settings) if use_complete else []
    if not selection["entries"] and not selection["eligibility"] and not comp_reasons:
        if completeness_only:
            return record
        return {**record, "_verification": {"status": "not_selected", "n_checked": 0}}
    if ref is None:
        return {**record, "_verification": {"status": "error", "reason": "paper not in the store"}}
    inputs, source = paper_inputs(ref, record, cfg)
    if inputs is None or not inputs.batches:
        return {**record, "_verification": {"status": "error", "reason": f"no text ({source})"}}
    expected = [b.get("sha256") for b in ((record.get("_extraction_inputs") or {}).get("batches") or [])]
    got = [hashlib.sha256(b.text.encode()).hexdigest() for b in inputs.batches]
    text_matches = bool(expected) and expected == got
    haystack = "\n\n".join(b.text for b in inputs.batches)
    alt_text = xml_plain_text(haystack) if source == "xml" else None
    cost = Counter()

    if completeness_only:
        out = copy.deepcopy(record)
        out.setdefault("_verification", {})
        if out["_verification"].get("status") != "verified":
            out["_verification"].update(status="verified", model=model, n_checked=0)
        batches = []
    elif selection["entries"] or selection["eligibility"]:
        selected_entries = [record[i["kind"]][i["index"]] for i in selection["entries"]]
        batches, note = choose_batches(inputs.batches, selected_entries, settings["max_text_chars"])
        text = "\n\n".join(f"----- SOURCE SECTION {b.batch_id}: {b.source} -----\n{b.text}"
                           for b in batches)
        chunk = settings["max_entries_per_call"]
        parts = [selection["entries"][i:i + chunk]
                 for i in range(0, len(selection["entries"]), chunk)] or [[]]
        merged = {"entries": [], "eligibility": None}
        log_status(seq, total, "START", f"{len(selection['entries'])} entries"
                   + (" +eligibility" if selection["eligibility"] else "")
                   + f"  {len(text):,} chars  {len(parts)} call(s)")
        for n, items in enumerate(parts):
            elig = selection["eligibility"] and n == 0
            prompt = build_prompt(template, cfg, record, items, elig, text, note)
            parsed, info = _ask(prompt, model, paper_id)
            for k in ("cost", "input_tokens", "output_tokens", "elapsed"):
                cost[k] += info[k]
            if info["status"] == "halted":
                return {"_halted": True}
            if parsed is None:
                log_status(seq, total, "FAIL", f"{info['status']}  {paper_id}")
                return {**record, "_verification": {"status": "error", "reason": info["status"],
                                                    "_cost": cost["cost"]}}
            merged["entries"] += [v for v in parsed.get("entries") or [] if isinstance(v, dict)]
            if elig:
                merged["eligibility"] = parsed.get("eligibility")
        out = apply_verdicts(record, selection, merged, model, haystack, alt_text, cfg)
    else:
        out = apply_verdicts(record, selection, {}, model, haystack, alt_text, cfg)
        batches = []

    # Completeness, on the corrected record (an eligibility the check pass
    # overturned can now be filled).
    if use_complete:
        comp_reasons = needs_completeness(out, settings)
    if comp_reasons:
        log_status(seq, total, "COMPLETE", f"{', '.join(comp_reasons)}  {paper_id}")
        comp = run_completeness(out, inputs, cfg, settings, complete_template, rules, model,
                                haystack, alt_text, cost, comp_reasons)
        if comp is None:
            return {"_halted": True}
        out["_verification"]["completeness"] = comp
    elif use_complete:
        out["_verification"]["completeness"] = {"ran": False}

    v = out["_verification"]
    prior_cost = float(v.get("_cost") or 0) if completeness_only else 0.0
    v.update(
        validation=revalidate(out, cfg, haystack, alt_text),
        text_source=source, text_matches_extraction=text_matches,
        _cost=round(prior_cost + cost["cost"], 4),
        _input_tokens=int(v.get("_input_tokens") or 0) * completeness_only + cost["input_tokens"],
        _output_tokens=int(v.get("_output_tokens") or 0) * completeness_only + cost["output_tokens"])
    if not completeness_only:
        v.update(sections_sent=[b.batch_id for b in batches], sections_total=len(inputs.batches))
    c = v.get("counts") or {}
    comp = v.get("completeness") or {}
    log_status(seq, total, "DONE", "  ".join(f"{k[:4]}={c.get(k, 0)}" for k in STATUSES)
               + (f"  +{comp.get('added_estimates', 0)}est +{comp.get('added_contrasts', 0)}con"
                  f" -{len(comp.get('rejected') or [])}rej" if comp.get("ran") else "")
               + f"  ${cost['cost']:.3f}  {cost['elapsed']:.0f}s  {paper_id}")
    return out


# --- Re-checking scope removals ---------------------------------------------------

#: A removal whose reason is about the outcome scope. Runs before 2026-11-26
#: rendered the scope inside "outside the review's scope (...)", so the model
#: read the IN-scope list as exclusions; ``--recheck-scope`` puts these entries
#: back and asks again with the reworded rule.
_SCOPE_REASON = re.compile(r"\bscope\b|in-scope", re.IGNORECASE)


def scope_removals(record: dict) -> list[dict]:
    """Removed entries of *record* whose removal was a scope judgement."""
    v = record.get("_verification") or {}
    if v.get("status") != "verified":
        return []
    return [r for r in v.get("removed_entries") or []
            if _SCOPE_REASON.search(str(((r.get("entry") or {}).get("verification") or {})
                                        .get("reason") or ""))]


def needs_scope_recheck(record: dict) -> bool:
    v = record.get("_verification") or {}
    return "scope_recheck" not in v and bool(scope_removals(record))


def recheck_scope_one(record: dict, ref, cfg: dict, settings: dict, template: str,
                      model: str, seq: int, total: int) -> dict | None:
    """Re-check a verified record's scope removals; returns the updated record,
    ``{"_halted": True}``, or None (nothing to do, or the call failed: the
    record is kept as it was and retried next run).

    The removed entries are put back and sent with their original flags; the
    new verdicts replace the old ones (an entry removed again stays removed).
    The record's other verdicts, completeness additions and counts are kept,
    with the old removals swapped for the new verdicts."""
    paper_id = str(record.get("paper_id") or "")
    picked = scope_removals(record)
    if not picked or ref is None:
        return None
    inputs, source = paper_inputs(ref, record, cfg)
    if inputs is None or not inputs.batches:
        return None
    work = copy.deepcopy(record)
    old_v = work.pop("_verification")
    picked_ids = {id(r) for r in picked}
    kept_removed = [r for r in (record["_verification"].get("removed_entries") or [])
                    if id(r) not in picked_ids]
    items, previous = [], []
    for n, rem in enumerate(picked):
        entry = copy.deepcopy(rem["entry"])
        old = entry.pop("verification", None) or {}
        entry["_recheck"] = n
        previous.append({"status": old.get("status"), "reason": old.get("reason"),
                         "model": old.get("model")})
        kind = rem["kind"]
        field, prefix = ("estimate_id", "E") if kind == "estimates" else ("contrast_id", "C")
        # The completeness pass may have reused a removed entry's id: rename it.
        if entry.get(field) in {e.get(field) for e in work.get(kind) or []}:
            previous[-1]["id"] = entry[field]
            entry[field] = _next_id(work.get(kind) or [], field, prefix)
        work.setdefault(kind, []).append(entry)
        idx = len(work[kind]) - 1
        # The check id is the entry's own id: a positional "estimates[12]" was
        # read as a position in the list shown, shifting every verdict.
        items.append({"kind": kind, "index": idx, "check_id": str(entry[field]),
                      "flags": list(old.get("flags") or []), "audit": bool(old.get("audit"))})
    selection = {"entries": items, "eligibility": False}
    haystack = "\n\n".join(b.text for b in inputs.batches)
    alt_text = xml_plain_text(haystack) if source == "xml" else None
    batches, note = choose_batches(inputs.batches, [work[i["kind"]][i["index"]] for i in items],
                                   settings["max_text_chars"])
    text = "\n\n".join(f"----- SOURCE SECTION {b.batch_id}: {b.source} -----\n{b.text}"
                       for b in batches)
    chunk = settings["max_entries_per_call"]
    parts = [items[i:i + chunk] for i in range(0, len(items), chunk)]
    log_status(seq, total, "START", f"recheck {len(items)} scope removals  {len(text):,} chars  "
               f"{len(parts)} call(s)")
    cost = Counter()
    merged = {"entries": []}
    for part in parts:
        parsed, info = _ask(build_prompt(template, cfg, work, part, False, text, note),
                            model, paper_id)
        for k in ("cost", "input_tokens", "output_tokens", "elapsed"):
            cost[k] += info[k]
        if info["status"] == "halted":
            return {"_halted": True}
        if parsed is None:
            log_status(seq, total, "FAIL", f"{info['status']}  {paper_id}")
            return None
        merged["entries"] += [v for v in parsed.get("entries") or [] if isinstance(v, dict)]
    out = apply_verdicts(work, selection, merged, model, haystack, alt_text, cfg)
    new_v = out.pop("_verification")
    for kind in ("estimates", "contrasts"):
        for e in out.get(kind) or []:
            if "_recheck" in e:
                e["verification"]["previous"] = previous[e.pop("_recheck")]
    for rem in new_v["removed_entries"]:
        e = rem["entry"]
        e["verification"]["previous"] = previous[e.pop("_recheck")]
    # Counts: the old removals are replaced by the new verdicts.
    counts = Counter(old_v.get("counts") or {})
    counts["removed"] -= len(picked)
    counts.update(new_v["counts"])
    audit = Counter(old_v.get("audit_counts") or {})
    audit["removed"] -= sum(1 for i in items if i["audit"])
    audit.update(new_v["audit_counts"])
    old_v.update(
        counts={k: c for k, c in counts.items() if c}, audit_counts={k: c for k, c in audit.items() if c},
        removed_entries=kept_removed + new_v["removed_entries"],
        missing_verdicts=int(old_v.get("missing_verdicts") or 0) + new_v["missing_verdicts"],
        validation=revalidate(out, cfg, haystack, alt_text),
        _cost=round(float(old_v.get("_cost") or 0) + cost["cost"], 4),
        scope_recheck={"model": model, "n_rechecked": len(picked), "counts": new_v["counts"],
                       "calls": len(parts), "_cost": round(cost["cost"], 4)})
    out["_verification"] = old_v
    c = new_v["counts"]
    log_status(seq, total, "DONE", "  ".join(f"{k[:4]}={c.get(k, 0)}" for k in STATUSES)
               + f"  ${cost['cost']:.3f}  {cost['elapsed']:.0f}s  {paper_id}")
    return out


# --- Summary -----------------------------------------------------------------------

def summarize(records: list[dict]) -> dict:
    overall, audit, flagged = Counter(), Counter(), Counter()
    by_flag: dict[str, Counter] = {}
    elig = Counter()
    statuses = Counter()
    comp = Counter()
    rejected = Counter()
    cost = 0.0
    for rec in records:
        v = rec.get("_verification") or {}
        c = v.get("completeness") or {}
        if c.get("ran"):
            comp["papers"] += 1
            comp["calls"] += c.get("calls", 0)
            for k in ("added_groups", "added_estimates", "added_contrasts", "time_points_filled"):
                comp[k] += c.get(k, 0)
            comp["papers_more_missing_left"] += bool(c.get("more_missing_left"))
            for r in c.get("rejected") or []:
                rejected[(r.get("errors") or ["?"])[0].split(":")[0]] += 1
        statuses[v.get("status")] += 1
        cost += float(v.get("_cost") or 0)
        if v.get("eligibility"):
            elig[v["eligibility"]["status"]] += 1
        entries = [e for k in ("estimates", "contrasts") for e in rec.get(k) or []]
        entries += [r["entry"] for r in v.get("removed_entries") or []]
        for e in entries:
            block = e.get("verification")
            if not block or block.get("status") == "added":
                continue
            keys = [block["status"]]
            if block.get("substantive") is False:
                keys.append("corrected_provenance_only")
            for key in keys:
                overall[key] += 1
                (audit if block.get("audit") else flagged)[key] += 1
                for flag in block.get("flags") or []:
                    name = flag.split(" ")[0].split(":")[0]
                    by_flag.setdefault(name, Counter())[key] += 1
    return {"records": dict(statuses), "overall": dict(overall), "audit": dict(audit),
            "flagged": dict(flagged), "by_flag": {k: dict(c) for k, c in by_flag.items()},
            "eligibility": dict(elig), "completeness": dict(comp),
            "completeness_rejected": dict(rejected), "cost": round(cost, 2)}


def _rate(c: dict) -> str:
    """Share of decided entries whose DATA was wrong (corrected or removed). A
    correction of only the quote or location counts as right."""
    fixed = c.get("corrected_provenance_only", 0)
    wrong = c.get("corrected", 0) - fixed + c.get("removed", 0)
    decided = wrong + fixed + c.get("confirmed", 0)
    if not decided:
        return "n/a"
    lo, hi = prevalence.wilson_interval(wrong, decided)
    return (f"{wrong}/{decided} = {100 * wrong / decided:.1f}% "
            f"(95% CI {100 * lo:.1f}-{100 * hi:.1f}%; {c.get('uncertain', 0)} uncertain excluded)")


def print_summary(s: dict) -> None:
    p = lambda *a: print(*a, file=sys.stderr, flush=True)  # noqa: E731
    p(f"\n  Records: {s['records']}   reviewer cost ${s['cost']:.2f}")
    p(f"  Entries checked: {sum(s['overall'].values())}  {s['overall']}")
    p(f"  Flagged entries: {s['flagged']}  error rate {_rate(s['flagged'])}")
    p(f"  Audit sample (unflagged): {s['audit']}")
    p(f"  Implied error rate of UNFLAGGED entries: {_rate(s['audit'])}")
    for name, c in sorted(s["by_flag"].items()):
        p(f"    flag {name:22s} {sum(c.values()):4d} checked, error rate {_rate(c)}")
    if s.get("completeness"):
        p(f"  Completeness pass: {s['completeness']}")
        p(f"    additions rejected (first error): {s['completeness_rejected']}")
    if s["eligibility"]:
        p(f"  Ineligible-paper decisions checked: {s['eligibility']}")


# --- Main -----------------------------------------------------------------------------

def _load_existing(path: Path) -> dict[str, dict]:
    done = {}
    for rec in read_jsonl(path, on_error="warn"):
        status = (rec.get("_verification") or {}).get("status")
        if status in _DONE:
            done[str(rec.get("paper_id"))] = rec
    return done


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", required=True, help="Path to the review's YAML config")
    ap.add_argument("--input", default=None,
                    help="Prevalence JSONL (default data/prevalence_extractions.jsonl)")
    ap.add_argument("--output", default=None,
                    help="Output JSONL (default data/prevalence_verified.jsonl)")
    ap.add_argument("--model", default=None, help="Reviewer model (overrides config)")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--limit", type=int, default=0, help="Verify at most N papers")
    ap.add_argument("--max-calls", type=int, default=0,
                    help="Stop after N model calls in total, retries included (0 = no cap). "
                         "A paper cut off part-way is not written and is redone next run")
    ap.add_argument("--paper", action="append", default=None,
                    help="Only this paper_id (repeatable)")
    ap.add_argument("--completeness", choices=["controlled", "all", "off"], default=None,
                    help="Override prevalence.verify.completeness")
    ap.add_argument("--recheck-scope", action="store_true",
                    help="Only re-check already-verified records' scope removals (entries "
                         "removed as out of scope), with the current prompt")
    ap.add_argument("--dry-run", action="store_true",
                    help="Print what would be selected; no model calls, nothing written")
    args = ap.parse_args()

    cfg = load_config(args.config)
    settings = verify_settings(cfg)
    if args.completeness:
        settings["completeness"] = args.completeness
    prevalence.vocabulary(cfg)  # fail early on a broken vocabulary
    paths = project_paths(cfg)
    in_path = Path(args.input) if args.input else paths["data_dir"] / "prevalence_extractions.jsonl"
    out_path = Path(args.output) if args.output else paths["data_dir"] / "prevalence_verified.jsonl"
    if not in_path.exists():
        print(f"ERROR: input not found: {in_path}", file=sys.stderr)
        return 2
    records = read_jsonl(in_path, on_error="warn")
    if args.paper:
        wanted = {p.lower() for p in args.paper}
        records = [r for r in records if str(r.get("paper_id")).lower() in wanted]

    if args.dry_run and args.recheck_scope:
        existing = _load_existing(out_path)
        wanted = {str(r.get("paper_id")) for r in records}
        n = Counter()
        chunk = settings["max_entries_per_call"]
        for pid, rec in existing.items():
            if pid in wanted and needs_scope_recheck(rec):
                k = len(scope_removals(rec))
                n["papers"] += 1
                n["entries"] += k
                n["calls_at_least"] += -(-k // chunk)
        print(json.dumps(dict(n), indent=1))
        return 0
    if args.dry_run:
        n = Counter()
        for rec in records:
            if rec.get("_status") not in ("ok", "ineligible"):
                continue
            sel = select_items(rec, settings)
            n["papers_with_checks"] += bool(sel["entries"] or sel["eligibility"])
            n["entries_total"] += len(rec.get("estimates") or []) + len(rec.get("contrasts") or [])
            n["entries_selected"] += len(sel["entries"])
            n["audit"] += sum(1 for i in sel["entries"] if i["audit"])
            n["eligibility"] += sel["eligibility"]
            n["completeness"] += bool(needs_completeness(rec, settings))
        print(json.dumps(dict(n), indent=1))
        return 0

    # Managed (studio) runs keep the provider the server chose for the owner.
    managed = os.environ.get("BER_MANAGED_RUN") == "1"
    provider = None if managed else settings["provider"]
    set_log_dest_dir(paths["project_dir"] / "claude_code_logs")
    template = load_prompt_template("verify_prevalence.txt", slug=paths["slug"])
    complete_template = rules = None
    if settings["completeness"] != "off":
        complete_template = load_prompt_template("verify_prevalence_complete.txt", slug=paths["slug"])
        rules = extraction_rules(cfg, slug=paths["slug"])

    existing = _load_existing(out_path)
    # Drop error/partial lines so they are redone, keeping finished ones.
    atomic_text(out_path, "".join(json.dumps(r, ensure_ascii=False) + "\n"
                                  for r in existing.values()))
    wanted_ids = {str(r.get("paper_id")) for r in records}
    todo = [(r, False) for r in records if str(r.get("paper_id")) not in existing]
    if args.recheck_scope:
        todo = [(r, "scope") for pid, r in existing.items()
                if pid in wanted_ids and needs_scope_recheck(r)]
    elif complete_template is not None:
        # Verified before the completeness pass existed (or with it off): run
        # only that pass on the verified record, keeping the paid-for verdicts.
        todo += [(r, True) for pid, r in existing.items() if pid in wanted_ids
                 and "completeness" not in (r.get("_verification") or {})
                 and needs_completeness(r, settings)]
    if args.limit > 0:
        todo = todo[:args.limit]
    _CALL_BUDGET.update(max=max(0, args.max_calls), used=0, exhausted=False)
    refs = {paper_store.norm_doi(ref.paper_id): ref
            for ref in paper_store.discover_project_papers(paths["project_dir"], config=cfg)}

    with llm_context(provider=provider):
        model = resolve_model(args.model or settings["model"])
        print(f"Reviewer: {effective_provider()} / {model}   input {in_path}   output {out_path}\n"
              f"{len(existing)} already verified, {len(todo)} to do "
              f"({sum(1 for _, only in todo if only is True)} completeness only, "
              f"{sum(1 for _, only in todo if only == 'scope')} scope rechecks), {args.workers} workers"
              + (f", at most {args.max_calls} model calls" if args.max_calls else ""),
              file=sys.stderr, flush=True)
        if effective_provider() == "codex_cli" and "opus" in str(args.model or settings["model"]):
            print("  WARNING: provider codex_cli maps 'opus' to a Codex model; set "
                  "prevalence.verify.provider: claude_cli for Claude Opus", file=sys.stderr)
        start = time.monotonic()
        total = len(todo)
        halted = False
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            futures = {}
            for i, (rec, only) in enumerate(todo):
                ref = refs.get(paper_store.norm_doi(str(rec.get("paper_id") or "")))
                # Each task runs in a copy of THIS context, so it sees the scoped
                # provider; the auth-failure latch dict is shared by reference.
                ctx = contextvars.copy_context()
                if only == "scope":
                    futures[pool.submit(ctx.run, recheck_scope_one, rec, ref, cfg, settings,
                                        template, model, i + 1, total)] = rec
                    continue
                futures[pool.submit(ctx.run, verify_one, rec, ref, cfg, settings,
                                    template, model, i + 1, total, complete_template,
                                    rules, only)] = rec
            for future in as_completed(futures):
                if (run_halted() or _CALL_BUDGET["exhausted"]) and not halted:
                    halted = True
                    for f in futures:
                        f.cancel()
                if future.cancelled():
                    continue
                rec = futures[future]
                try:
                    out = future.result()
                except Exception as exc:  # one bad paper must not stop the run
                    print(f"  ERROR {rec.get('paper_id')}: {exc!r}", file=sys.stderr, flush=True)
                    if str(rec.get("paper_id")) in existing:
                        continue  # keep the verified record; completeness retried next run
                    out = {**rec, "_verification": {"status": "error", "reason": repr(exc)[:300]}}
                if out is None or out.get("_halted"):
                    continue
                _append(out_path, out)

        # Rewrite in input order (atomic), keeping only one line per paper.
        final = _load_existing(out_path)
        latest_errors = {}
        for r in read_jsonl(out_path, on_error="skip"):
            if (r.get("_verification") or {}).get("status") not in _DONE:
                latest_errors[str(r.get("paper_id"))] = r
        order = [str(r.get("paper_id")) for r in read_jsonl(in_path, on_error="skip")]
        rows = [final.get(pid) or latest_errors.get(pid) for pid in order]
        rows = [r for r in rows if r is not None]
        atomic_text(out_path, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))

        summary = summarize(rows)
        print_summary(summary)
        print(f"Model calls this run: {_CALL_BUDGET['used']}"
              + (f" of {_CALL_BUDGET['max']} allowed" if _CALL_BUDGET["max"] else "")
              + ("; stopped at the cap, unfinished papers are redone next run"
                 if _CALL_BUDGET["exhausted"] else ""), file=sys.stderr)
        emit_run_summary("verify_prevalence",
                         {"records": summary["records"], "entries": summary["overall"],
                          "audit": summary["audit"], "total_cost": summary["cost"],
                          "start": start},
                         outputs=[out_path], model=model, data_dir=out_path.parent)
        raise_if_auth_failed()
    return 0


if __name__ == "__main__":
    sys.exit(main())
