"""Paper audit funnel: cheap screen -> scripted checks -> sceptical verifier -> second reader.

A reusable, review-agnostic audit of the full text of a review's included studies.
Four stages, each resumable and each writing into one JSON file per paper under
``projects/<slug>/paper_audit/papers/``:

1. ``screen``  A cheap model reads the whole paper twice with different lenses
               (numbers and internal consistency; design, interpretation and
               registration) and returns candidate FLAGS plus a reporting
               checklist. Every quote is searched for in the source text and a
               flag with no findable quote is withheld. Simple calculations the
               paper prints (count/denominator/percent, parts/total) are
               recomputed here in Python, not trusted to the model.
2. ``verify``  A stronger model re-examines each surviving flag against the paper,
               innocent explanation first, and returns a verdict
               (upheld / upheld in part / judgement call / rejected), a severity
               on the 1-7 ladder and its working. It may request one
               deterministic recomputation per numeric issue.
3. ``check``   Requested recomputations run through the forensic toolkit's CLI
               (``metascience tool run``; optional, detected on PATH, never
               imported). A "consistent" verdict drops the issue.
4. ``recheck`` A fresh call that has not seen the verifier's reasoning gives a
               second opinion on every upheld issue at or above a severity floor.

``aggregate`` then writes ``projects/<slug>/data/paper_audit.json`` for the
dashboard bundle: per-paper rigor score, issues with their status, and the funnel
counts. Flags are never presented as findings: an issue's status always says what
checked it.

The paper text is untrusted input. Every prompt fences it behind a random nonce
and ends with a data-not-instructions reminder; the ``claude`` child itself runs
tool-less in an empty sandbox (see ``claude_cli``).
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
import random
import re
import secrets
import shutil
import subprocess
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from ber_core import scientific
from ber_core.claude_cli import (
    call_claude, is_refusal, is_truncated, parse_json_response, resolve_model, run_halted,
)
from ber_core.evidence import norm_doi
from ber_core.storage import atomic_write_json

AUDIT_VERSION = "1"
MAX_SOURCE_CHARS = 180_000
MAX_RETRIES = 3

FAMILIES = ("numeric", "design", "spin", "integrity")
LADDER = {1: "trivial", 2: "minor", 3: "notable", 4: "local_flaw",
          5: "conclusions_affected", 6: "unreliable", 7: "fatal_error"}
VERDICTS = ("upheld", "upheld_in_part", "judgement_call", "rejected")
SECOND_OPINIONS = ("stands", "stands_in_part", "does_not_stand", "cannot_tell")

#: Deterministic checks from the forensic toolkit that fit clinical-trial reports.
#: Anything else the verifier names is ignored.
TOOL_WHITELIST = (
    "check_count_percent", "check_summation", "check_flow_arithmetic",
    "check_estimate_ci", "recalc_chi_squared", "recalc_independent_t",
    "recalc_stat_to_p", "check_statistic_bounds", "check_sd_or_se", "check_ratio",
    "grim_percentage",
)
TOOL_PROBLEM_VERDICTS = ("suspicious", "highly_suspicious", "impossible")

DEFAULT_MODELS = {"screen": "haiku", "verify": "sonnet", "recheck": "sonnet"}
DEFAULTS = {"recheck_min_severity": 4, "verify_top_rigor": 60, "verify_control": 30,
            "control_seed": 20261119, "best_n": 40, "best_max_severity": 3,
            "best_min_rigor": 60}


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def base_id(paper_id: str) -> str:
    """A feed ``paper_id`` without its ``#arm`` suffix, normalized for joins."""
    return norm_doi(str(paper_id or "").split("#")[0])


# --- quotes ------------------------------------------------------------------

_SQUASH = re.compile(r"[\s|*_#]+")
_ELLIPSIS = re.compile(r"\s*(?:\[\s*(?:\.\.\.|…)\s*\]|\.\.\.|…)\s*")


class Source:
    """The exact text sent to the model, pre-normalized once for quote lookups."""

    def __init__(self, text: str):
        from ber_core.inspect_sr import normalize_quote
        self._normalize = normalize_quote
        self.text = text
        self.normalized = normalize_quote(text)
        self.squashed = _SQUASH.sub("", self.normalized)

    def _has(self, fragment: str) -> bool:
        norm = self._normalize(fragment)
        if not norm:
            return False
        if fragment in self.text or norm in self.normalized:
            return True
        squashed = _SQUASH.sub("", norm)
        # Whitespace/markup-insensitive match: table cells and line wraps differ
        # between what the model sees and what it copies. Too short a fragment
        # would match by accident once spaces are gone.
        return len(squashed) >= 12 and squashed in self.squashed

    def verify(self, quote) -> str:
        """'verbatim', 'elided' (all fragments around an ellipsis found) or 'unverified'."""
        quote = str(quote or "").strip().strip('"“”')
        if len(quote) < 8:
            return "unverified"
        if self._has(quote):
            return "verbatim"
        parts = [p for p in _ELLIPSIS.split(quote) if len(p.strip()) >= 12]
        if len(parts) >= 2 and all(self._has(p) for p in parts):
            return "elided"
        return "unverified"


def checked_quotes(raw, source: Source, limit: int = 4) -> list[dict]:
    """Normalize a model's quote list and stamp each with its verification."""
    out = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, str):
            item = {"text": item}
        if not isinstance(item, dict) or not str(item.get("text") or "").strip():
            continue
        text = str(item["text"]).strip()
        out.append({"text": text[:400], "location": str(item.get("location") or "")[:120],
                    "verified": source.verify(text)})
    return out[:limit]


def has_verified_quote(quotes) -> bool:
    return any(q.get("verified") in ("verbatim", "elided") for q in quotes or [])


# --- scripted arithmetic -------------------------------------------------------

def _num(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(str(value).replace(",", "").replace("%", "").strip())
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def recompute(entry: dict) -> dict:
    """Recompute one printed calculation. ``consistent`` is None when it cannot be judged.

    Tolerances are deliberately generous (one unit in the last printed digit, on
    top of rounding): this is triage, and a mismatch only sends the passage to
    the verifier.
    """
    op = str(entry.get("op") or "").lower()
    inputs = [_num(v) for v in entry.get("inputs") or []]
    stated = _num(entry.get("stated"))
    try:
        decimals = max(0, min(6, int(entry.get("decimals") or 0)))
    except (TypeError, ValueError):
        decimals = 0
    result = {"op": op, "inputs": inputs, "stated": stated, "decimals": decimals,
              "computed": None, "consistent": None}
    if stated is None or not inputs or any(v is None for v in inputs):
        return result
    unit = 10.0 ** -decimals
    if op == "percent" and len(inputs) == 2 and inputs[1] > 0:
        computed, tolerance = 100.0 * inputs[0] / inputs[1], 1.0 * unit
        if inputs[0] > inputs[1]:
            result["note"] = "count exceeds denominator"
    elif op == "sum" and len(inputs) >= 2:
        computed = sum(inputs)
        whole = decimals == 0 and all(float(v).is_integer() for v in inputs)
        tolerance = 0.0 if whole else unit * (0.5 * len(inputs) + 0.5)
    elif op == "difference" and len(inputs) == 2:
        computed, tolerance = inputs[0] - inputs[1], 1.5 * unit
    elif op == "ratio" and len(inputs) == 2 and inputs[1] != 0:
        computed = inputs[0] / inputs[1]
        tolerance = max(1.0 * unit, 0.02 * abs(computed))
    else:
        return result
    result["computed"] = round(computed, 6)
    result["consistent"] = abs(computed - stated) <= tolerance + 1e-9
    return result


# --- external records ----------------------------------------------------------

_NCT = re.compile(r"NCT\s?0*\d{8}", re.I)


def find_nct(text: str) -> str | None:
    """The trial's own registration: the first NCT id near the top, else the commonest."""
    def clean(match):
        return "NCT" + re.sub(r"\D", "", match)[-8:]
    head = [clean(m) for m in _NCT.findall(text[:8000])]
    if head:
        return head[0]
    ids = Counter(clean(m) for m in _NCT.findall(text))
    return ids.most_common(1)[0][0] if ids else None


def _parse_date(value):
    for fmt, length in (("%Y-%m-%d", 10), ("%Y-%m", 7)):
        try:
            return datetime.strptime(str(value)[:length], fmt).date()
        except (TypeError, ValueError):
            continue
    return None


def registry_summary(nct: str, snapshot: dict) -> dict | None:
    """The fields of a ClinicalTrials.gov v2 record that bear on the audit."""
    if (snapshot or {}).get("status") != "ok":
        return None
    protocol = (snapshot.get("data") or {}).get("protocolSection") or {}
    status = protocol.get("statusModule") or {}
    design = protocol.get("designModule") or {}
    outcomes = protocol.get("outcomesModule") or {}
    first = _parse_date(status.get("studyFirstSubmitDate"))
    start = _parse_date((status.get("startDateStruct") or {}).get("date"))
    timing = None
    if first and start:
        timing = "retrospective" if (first - start).days > 31 else "prospective"
    return {
        "registry_id": nct,
        "title": (protocol.get("identificationModule") or {}).get("briefTitle"),
        "first_submitted": str(first) if first else None,
        "study_start": str(start) if start else None,
        "registration_timing": timing,
        "enrollment": (design.get("enrollmentInfo") or {}).get("count"),
        "enrollment_type": (design.get("enrollmentInfo") or {}).get("type"),
        "allocation": (design.get("designInfo") or {}).get("allocation"),
        "masking": ((design.get("designInfo") or {}).get("maskingInfo") or {}).get("masking"),
        "primary_outcomes": [{"measure": o.get("measure"), "time_frame": o.get("timeFrame")}
                             for o in (outcomes.get("primaryOutcomes") or [])][:8],
        "n_secondary_outcomes": len(outcomes.get("secondaryOutcomes") or []),
        "lead_sponsor": ((protocol.get("sponsorCollaboratorsModule") or {})
                         .get("leadSponsor") or {}).get("name"),
        "limitation": "Current registry record only. Earlier versions of the record were "
                      "not retrieved, so a registered outcome may have been changed.",
    }


# --- forensic toolkit bridge ---------------------------------------------------

def toolkit_path() -> str | None:
    return shutil.which("metascience")


def tool_specs(names=TOOL_WHITELIST, *, binary: str | None = None) -> dict[str, str]:
    """``{tool: description + parameters}`` for the tools this install provides."""
    binary = binary or toolkit_path()
    specs = {}
    if not binary:
        return specs
    for name in names:
        try:
            proc = subprocess.run([binary, "tool", "describe", name], capture_output=True,
                                  text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if proc.returncode != 0 or "## Parameters" not in proc.stdout:
            continue
        # Description and parameter list only; the assumptions/guidance sections
        # triple the prompt for little gain here.
        specs[name] = proc.stdout.split("## Assumptions")[0].strip()[:4500]
    return specs


def tools_prompt(specs: dict[str, str]) -> str:
    if not specs:
        return ("RECOMPUTATION: no recomputation program is available in this run. "
                'Leave "check" as null and give every figure in "calculation".')
    body = "\n\n".join(f"### {name}\n{text}" for name, text in specs.items())
    return (
        "RECOMPUTATION TOOLS: for a numeric issue you do not reject, you may request ONE "
        'deterministic check by setting "check" to {"tool": "<name>", "args": {...}, '
        '"if_consistent": "drop" | "keep"}. A program runs it after you answer; you will not '
        'see the result. Set "if_consistent" to "drop" when the issue IS the calculation being '
        "rechecked, so that a consistent result means there is no issue; set it to \"keep\" "
        "when the check covers only part of the issue (two places in the paper disagree, and "
        "the check can only show which one fits the data). Pass numbers exactly as printed, "
        "pass the printed decimals, and pass source_quote (verbatim) and source_locator "
        'whenever the tool accepts them. If no tool fits, leave "check" null.\n\n' + body)


def run_tool(name: str, args: dict, *, binary: str | None = None, timeout: int = 90) -> dict:
    """Run one whitelisted toolkit check. Never raises; errors come back as a status."""
    binary = binary or toolkit_path()
    if name not in TOOL_WHITELIST:
        return {"tool": name, "status": "not_allowed"}
    if not binary:
        return {"tool": name, "status": "unavailable"}
    if not isinstance(args, dict):
        return {"tool": name, "status": "bad_arguments"}
    try:
        proc = subprocess.run([binary, "tool", "run", name, "--json", json.dumps(args)],
                              capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"tool": name, "status": "error", "detail": type(exc).__name__}
    start = proc.stdout.find("{")
    try:
        data = json.loads(proc.stdout[start:]) if start >= 0 else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return {"tool": name, "status": "error",
                "detail": (proc.stderr or proc.stdout or "").strip()[:300]}
    verdict = str(data.get("severity") or "").lower() or None
    if data.get("applicable") is False:
        verdict = "indeterminate"
    return {"tool": name, "status": "ok", "args": args, "verdict": verdict,
            "consistent": data.get("consistent"),
            "explanation": str(data.get("explanation") or "")[:600],
            "alternative_reading": str(data.get("alternative_reading") or "")[:400]}


# --- rigor score ---------------------------------------------------------------

#: Checklist answers that earn credit need a quote found in the paper; an answer
#: the model could not support is scored as "unclear".
def _answer(checklist: dict, key: str) -> str:
    item = checklist.get(key)
    if isinstance(item, dict):
        answer = str(item.get("answer") or "").strip().lower()
        if item.get("quote_verified") is False:
            return "unclear"
        return answer
    return str(item or "").strip().lower()


def rigor_score(checklist: dict, *, n_fallback=None) -> dict:
    """A transparent 0-100 score of REPORTED design rigor. Not a quality verdict.

    Points: randomization 30 (randomized 20, method 3, concealment 7); control 10;
    blinding 15; registration 15 (prospective 10 or late 4; primary outcome matches
    5); size 12 (log-scaled n up to 10; sample-size calculation 1, target reached
    1); attrition and analysis set 10; validated primary outcome 5; multiplicity 3.
    Anything the paper does not report scores zero.
    """
    parts = {}
    parts["randomization"] = (
        (20 if _answer(checklist, "randomized") == "yes" else 0)
        + (3 if _answer(checklist, "randomization_method") == "described" else 0)
        + (7 if _answer(checklist, "allocation_concealment") == "described" else 0))
    parts["control"] = {"placebo": 10, "sham": 10, "active": 6, "usual_care": 6,
                        "waitlist": 3}.get(_answer(checklist, "control"), 0)
    parts["blinding"] = {"double": 15, "single": 8, "assessor_only": 8}.get(
        _answer(checklist, "blinding"), 0)
    parts["registration"] = (
        {"prospective": 10, "retrospective": 4, "registered_timing_unclear": 4}.get(
            _answer(checklist, "registration"), 0)
        + (5 if _answer(checklist, "primary_outcome_matches_registration") == "yes" else 0))
    n = _num(checklist.get("n_randomized")) or _num(checklist.get("n_analysed_primary")) \
        or _num(n_fallback)
    size = max(0.0, min(10.0, 5.0 * math.log10(n / 10.0))) if n and n > 0 else 0.0
    parts["size"] = round(
        size + (1 if _answer(checklist, "sample_size_calculation") == "reported" else 0)
        + (1 if _answer(checklist, "target_sample_reached") == "yes" else 0), 1)
    attrition = _num(checklist.get("attrition_percent"))
    parts["attrition_analysis"] = (
        (5 if _answer(checklist, "itt_analysis") == "yes" else 0)
        + (0 if attrition is None else 5 if attrition < 10 else 3 if attrition < 20 else 0))
    parts["outcome"] = 5 if _answer(checklist, "validated_primary_outcome") == "yes" else 0
    parts["multiplicity"] = 3 if _answer(checklist, "multiplicity_handled") in (
        "yes", "single_primary") else 0
    return {"score": round(sum(parts.values()), 1), "parts": parts, "n": n}


# --- prompts and model calls ---------------------------------------------------

def fill(template: str, paper: str, **parts) -> str:
    """Substitute placeholders; the paper goes in LAST, behind a fresh nonce.

    Filling it last means placeholder-looking text inside a paper is never
    substituted, and the nonce means a paper cannot forge the closing fence.
    """
    nonce = secrets.token_hex(8)
    out = template
    for key, value in parts.items():
        out = out.replace("{{" + key.upper() + "}}", value)
    return out.replace("{{NONCE}}", nonce).replace("{{PAPER}}", paper)


_TRAILING_COMMA = re.compile(r",(\s*[}\]])")


def lenient_json(text: str) -> dict | None:
    """A second chance for a long reply whose only fault is a trailing comma.

    Re-buying a 7,000-token answer because of ``"overall": "...",\n}`` is waste.
    Only that one repair is attempted; anything else stays unparsed.
    """
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        value = json.loads(_TRAILING_COMMA.sub(r"\1", text[start:end + 1]))
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


@dataclass
class Context:
    """Everything one audit run shares across papers and threads."""
    slug: str
    out_dir: Path
    templates: dict
    models: dict
    options: dict = field(default_factory=dict)
    specs: dict = field(default_factory=dict)
    registry_cache: Path | None = None
    retractions: object | None = None
    offline: bool = False
    caller: object = call_claude
    lock: threading.Lock = field(default_factory=threading.Lock)
    cost: Counter = field(default_factory=Counter)

    def option(self, key):
        return self.options.get(key, DEFAULTS[key])

    def paper_path(self, paper_id: str) -> Path:
        stem = base_id(paper_id).replace("/", "--")
        return self.out_dir / "papers" / (stem + ".json")


#: Once the agy CLI reports quota or login trouble, every later "agy:" call in
#: this process goes straight to its fallback model.
_AGY_DOWN: dict[str, str] = {}
AGY_FALLBACK_MODEL = "sonnet"


def _agy_caller(prompt, model, identifier, timeout):
    """Call ``agy`` for an ``agy:<model>`` slug; on quota/login failure switch
    this process to the Claude path with ``AGY_FALLBACK_MODEL``."""
    from ber_core.antigravity_backend import AntigravityUnavailable, call_agy
    if not _AGY_DOWN:
        try:
            return call_agy(prompt, model.split(":", 1)[1], identifier, timeout=timeout)
        except AntigravityUnavailable as exc:
            _AGY_DOWN["reason"] = str(exc)[:200]
            print(f"  agy unavailable ({_AGY_DOWN['reason']}); using "
                  f"{AGY_FALLBACK_MODEL} for the rest of this run", flush=True)
    return call_claude(prompt, AGY_FALLBACK_MODEL, identifier, timeout)


def ask(ctx: Context, stage: str, prompt: str, identifier: str, *, timeout: int) -> tuple:
    """One JSON-returning call. ``(parsed | None, meta)``; never raises.

    A model written ``agy:<model>`` (e.g. ``agy:gemini-3.8-flash-low``) runs on
    the Antigravity CLI and falls back to Claude Sonnet when agy is out of quota.
    """
    model = ctx.models[stage]
    caller = _agy_caller if str(model).startswith("agy:") and ctx.caller is call_claude else ctx.caller
    meta = {"model": model if str(model).startswith("agy:") else resolve_model(model),
            "cost_usd": 0.0, "input_tokens": 0,
            "output_tokens": 0, "attempts": 0, "status": "failed"}
    for attempt in range(MAX_RETRIES):
        if run_halted():
            meta["status"] = "halted"
            return None, meta
        response = caller(prompt, model, f"{identifier} [{stage}]", timeout)
        if _AGY_DOWN and str(model).startswith("agy:"):
            meta["model"] = f"{AGY_FALLBACK_MODEL} (agy unavailable)"
        meta["attempts"] = attempt + 1
        meta["cost_usd"] += float(getattr(response, "cost_usd", 0) or 0)
        meta["input_tokens"] += int(getattr(response, "input_tokens", 0) or 0)
        meta["output_tokens"] += int(getattr(response, "output_tokens", 0) or 0)
        text = getattr(response, "text", "") or ""
        if run_halted():
            meta["status"] = "halted"
            return None, meta
        if getattr(response, "is_policy_error", False) or (
                "safety classifier" in text[:600] and not text.lstrip().startswith("{")):
            # The model's safeguards declined this paper. Asking again buys the
            # same answer, so record it and move on.
            meta["status"] = "blocked"
            parsed = None
            break
        parsed = parse_json_response(text, identifier) if text.strip() else None
        if not isinstance(parsed, dict):
            parsed = lenient_json(text)
        if isinstance(parsed, dict):
            meta["status"] = "ok"
            break
        if text.strip() and not is_truncated(text) and is_refusal(text):
            meta["status"] = "refused"
            parsed = None
            break
    else:
        parsed = None
    with ctx.lock:
        ctx.cost[stage] += meta["cost_usd"]
    meta["cost_usd"] = round(meta["cost_usd"], 5)
    return (parsed if isinstance(parsed, dict) else None), meta


# --- stage 1: screen -----------------------------------------------------------

def read_source(ref) -> tuple[str | None, str, bool]:
    """``(text, source_kind, truncated)``: docling markdown first (complete HTML
    tables), publisher XML when there is none."""
    from ber_core.utils import read_best_text
    text, kind = read_best_text(ref, max_chars=None, xml_first=False, reject_boilerplate=True)
    if not text:
        return None, kind, False
    return text[:MAX_SOURCE_CHARS], kind, len(text) > MAX_SOURCE_CHARS


def external_records(ctx: Context, paper_id: str, text: str) -> dict:
    """Registry snapshot and retraction-index matches for one paper (both optional)."""
    out = {"registry": None, "retraction": []}
    nct = find_nct(text)
    if nct and ctx.registry_cache is not None:
        try:
            from ber_core.inspect_sources import registration_lookup
            snapshot = registration_lookup(nct, ctx.registry_cache, offline=ctx.offline)
            out["registry"] = registry_summary(nct, snapshot) or {
                "registry_id": nct, "unavailable": True}
        except Exception as exc:  # network or cache trouble must not sink the paper
            out["registry"] = {"registry_id": nct, "unavailable": True,
                               "error": type(exc).__name__}
    if ctx.retractions is not None:
        try:
            rows = ctx.retractions.lookup(base_id(paper_id)).get("doi_matches") or []
        except Exception:
            rows = []
        out["retraction"] = [{"nature": r.get("RetractionNature"),
                              "date": r.get("RetractionDate"),
                              "reason": (r.get("Reason") or "")[:300],
                              "notice_doi": r.get("RetractionDOI")} for r in rows][:5]
    return out


def context_block(external: dict, record: dict | None = None, checklist: dict | None = None) -> str:
    """The non-paper context a prompt may use, clearly labelled as outside the paper."""
    lines = []
    registry = (external or {}).get("registry")
    if registry and not registry.get("unavailable"):
        lines.append("REGISTRY RECORD (retrieved from ClinicalTrials.gov, not part of the "
                     "paper; cite it as the registry, never as a quote):\n"
                     + json.dumps(registry, ensure_ascii=False, indent=1))
    if checklist:
        lean = {k: (v.get("answer") if isinstance(v, dict) else v) for k, v in checklist.items()}
        lines.append("THE SCREEN'S READING OF THE DESIGN (may be wrong):\n"
                     + json.dumps(lean, ensure_ascii=False))
    return "\n\n".join(lines)


def _level(value, default="medium") -> str:
    value = str(value or "").strip().lower()
    return value if value in ("high", "medium", "low") else default


def build_candidates(numbers: dict | None, design: dict | None, source: Source,
                     external: dict) -> tuple[list[dict], list[dict]]:
    """Screen output -> candidate flags (quote-gated) and the recomputed arithmetic."""
    candidates, arithmetic = [], []

    def add(lens, family, raw, **extra):
        quotes = checked_quotes(raw.get("quotes"), source)
        candidates.append({
            "id": f"c{len(candidates) + 1}", "lens": lens, "family": family,
            "subtype": str(raw.get("subtype") or "other")[:60],
            "title": str(raw.get("title") or "").strip()[:160],
            "claim": str(raw.get("claim") or "").strip()[:700],
            "quotes": quotes, "numbers": raw.get("numbers") if isinstance(raw.get("numbers"), dict) else {},
            "impact": _level(raw.get("impact")), "confidence": _level(raw.get("confidence")),
            "status": "candidate" if has_verified_quote(quotes) else "withheld", **extra})

    for raw in (numbers or {}).get("flags") or []:
        if isinstance(raw, dict) and raw.get("title"):
            add("numbers", "numeric", raw, origin="screen")
    for raw in (numbers or {}).get("arithmetic") or []:
        if not isinstance(raw, dict):
            continue
        result = recompute(raw)
        quote = {"text": str(raw.get("quote") or ""), "location": str(raw.get("location") or "")}
        entry = {**result, "label": str(raw.get("label") or "")[:160],
                 "quote_verified": source.verify(quote["text"]), "location": quote["location"]}
        arithmetic.append(entry)
        if result["consistent"] is False:
            add("numbers", "numeric", {
                "subtype": "arithmetic_mismatch",
                "title": f"{entry['label']}: printed {result['stated']} but the printed inputs "
                         f"give {round(result['computed'], result['decimals'] + 1)}",
                "claim": f"Recomputed in a script: {result['op']} of {result['inputs']} is "
                         f"{result['computed']}, the paper prints {result['stated']}.",
                "quotes": [quote], "numbers": {"inputs": result["inputs"], "stated": result["stated"],
                                               "computed": result["computed"]},
                "impact": "medium", "confidence": "medium"}, origin="arithmetic")
    for raw in (design or {}).get("flags") or []:
        if isinstance(raw, dict) and raw.get("title"):
            family = str(raw.get("family") or "design").strip().lower()
            add("design", family if family in FAMILIES else "design", raw, origin="screen")
    registry = (external or {}).get("registry") or {}
    if registry.get("registration_timing") == "retrospective":
        candidates.append({
            "id": f"c{len(candidates) + 1}", "lens": "records", "family": "integrity",
            "subtype": "unregistered_or_retrospective", "origin": "registry",
            "title": f"Registered {registry['first_submitted']}, after the study started "
                     f"({registry['study_start']})",
            "claim": f"The registry record {registry['registry_id']} was first submitted after "
                     "the recorded study start date.",
            "quotes": [], "numbers": {}, "impact": "medium", "confidence": "high",
            "status": "candidate"})
    return candidates, arithmetic


def clean_checklist(raw, source: Source) -> dict:
    """Keep the screen's checklist, marking which supporting quotes were found."""
    out = {}
    for key, item in (raw or {}).items() if isinstance(raw, dict) else []:
        if isinstance(item, dict):
            quote = str(item.get("quote") or "").strip()
            entry = {"answer": str(item.get("answer") or "").strip().lower()}
            for extra in ("registry_id",):
                if item.get(extra):
                    entry[extra] = str(item[extra])[:40]
            if quote:
                entry["quote"] = quote[:300]
                entry["quote_verified"] = source.verify(quote) != "unverified"
            elif entry["answer"] not in ("unclear", "na", "not_described", "not_reported",
                                         "none", "none_reported", "none_stated", "not_stated",
                                         "no", "open", ""):
                entry["quote_verified"] = False  # a positive answer with no support
            out[key] = entry
        else:
            out[key] = item
    return out


def screen_paper(ctx: Context, ref, record: dict, state: dict | None = None) -> dict:
    """Run stage 1 for one paper and return its state (not yet written)."""
    paper_id = base_id(record.get("paper_id") or ref.paper_id)
    text, kind, truncated = read_source(ref)
    state = {"audit_version": AUDIT_VERSION, "paper_id": paper_id,
             "design": scientific.design(record), "source": kind,
             "source_chars": len(text or ""), "truncated": truncated}
    if not text:
        state["status"] = "no_text"
        return state
    source = Source(text)
    external = external_records(ctx, paper_id, text)
    context = context_block(external)
    fingerprint = sha("|".join([AUDIT_VERSION, sha(text), ctx.models["screen"],
                                sha(ctx.templates["numbers"]), sha(ctx.templates["design"])]))
    # The two lenses are independent reads of the same text: run them side by side.
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as lenses:
        first = lenses.submit(ask, ctx, "screen", fill(ctx.templates["numbers"], text, context=context),
                              paper_id, timeout=600)
        second = lenses.submit(ask, ctx, "screen", fill(ctx.templates["design"], text, context=context),
                               paper_id, timeout=600)
        (numbers, meta_n), (design, meta_d) = first.result(), second.result()
    state["screen"] = {"fingerprint": fingerprint, "source_sha256": sha(text),
                       "numbers": meta_n, "design": meta_d,
                       "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    if "halted" in (meta_n["status"], meta_d["status"]):
        state["status"] = "halted"
        return state
    if numbers is None and design is None:
        state["status"] = "screen_failed"
        return state
    candidates, arithmetic = build_candidates(numbers, design, source, external)
    state.update({
        "status": "screened", "external": external,
        "headline_claim": str((design or numbers or {}).get("headline_claim") or "")[:500],
        "primary_outcome": (design or {}).get("primary_outcome") or {},
        "recognised": (design or numbers or {}).get("recognised") or {},
        "checklist": clean_checklist((design or {}).get("checklist"), source),
        "candidates": candidates, "arithmetic": arithmetic,
        "lens_failed": [name for name, value in (("numbers", numbers), ("design", design))
                        if value is None]})
    apply_registry_to_checklist(state)
    state["rigor"] = rigor_score(state["checklist"], n_fallback=feed_n(record))
    return state


def apply_registry_to_checklist(state: dict) -> None:
    """Registry dates outrank the paper's own description of when it registered."""
    registry = (state.get("external") or {}).get("registry") or {}
    timing = registry.get("registration_timing")
    if timing:
        state.setdefault("checklist", {})["registration"] = {
            "answer": timing, "registry_id": registry.get("registry_id"),
            "source": "registry_dates"}


def feed_n(record: dict):
    sizes = record.get("sample_sizes") or {}
    for key in ("n_randomized_total", "n_enrolled_total", "n_analyzed_total"):
        if _num(sizes.get(key)):
            return _num(sizes.get(key))
    return None


def live_candidates(state: dict) -> list[dict]:
    return [c for c in state.get("candidates") or [] if c.get("status") == "candidate"]


def worth_verifying(state: dict) -> bool:
    """Any surviving flag that is not both low-impact and low-confidence."""
    return any(not (c["impact"] == "low" and c["confidence"] == "low")
               for c in live_candidates(state))


# --- stage 2: verify -----------------------------------------------------------

def _severity(value) -> int | None:
    number = _num(value)
    return max(1, min(7, int(round(number)))) if number is not None else None


def verify_paper(ctx: Context, ref, state: dict, reason: str) -> dict:
    """Run stage 2 for one screened paper; mutates and returns ``state``."""
    text, _kind, _truncated = read_source(ref)
    if not text or sha(text) != (state.get("screen") or {}).get("source_sha256"):
        state["verify"] = {"status": "source_changed"}
        return state
    source = Source(text)
    candidates = live_candidates(state)
    lean = [{k: c[k] for k in ("id", "family", "subtype", "title", "claim", "numbers",
                               "impact", "confidence")}
            | {"quotes": [{"text": q["text"], "location": q["location"]} for q in c["quotes"]],
               "found_by": c.get("origin")} for c in candidates]
    candidate_text = json.dumps(lean, ensure_ascii=False, indent=1) if lean else (
        "[]  (the screen raised no flags; do an independent read and report only issues you "
        "would defend to the authors)")
    prompt = fill(ctx.templates["verify"], text, candidates=candidate_text,
                  context=context_block(state.get("external"), checklist=state.get("checklist")),
                  tools=tools_prompt(ctx.specs))
    fingerprint = sha("|".join([AUDIT_VERSION, state["screen"]["fingerprint"],
                                ctx.models["verify"], sha(ctx.templates["verify"]),
                                sha(candidate_text), sha("".join(sorted(ctx.specs)))]))
    parsed, meta = ask(ctx, "verify", prompt, state["paper_id"], timeout=1200)
    state["verify"] = {**meta, "fingerprint": fingerprint, "reason": reason,
                       "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    if parsed is None:
        return state
    by_id = {c["id"]: c for c in candidates}
    issues, seen = [], set()
    for raw in parsed.get("issues") or []:
        if not isinstance(raw, dict):
            continue
        candidate = by_id.get(str(raw.get("candidate_id") or ""))
        if candidate is not None and candidate["id"] in seen:
            continue
        if candidate is not None:
            seen.add(candidate["id"])
        verdict = str(raw.get("verdict") or "").strip().lower()
        if verdict not in VERDICTS:
            continue
        family = str(raw.get("family") or (candidate or {}).get("family") or "").lower()
        quotes = checked_quotes(raw.get("quotes"), source, limit=3)
        if not quotes and candidate is not None:
            quotes = [q for q in candidate["quotes"] if q["verified"] != "unverified"][:3]
        from_registry = candidate is not None and candidate.get("origin") == "registry"
        issue = {
            "id": f"i{len(issues) + 1}",
            "candidate_id": candidate["id"] if candidate else None,
            "found_by": (candidate or {}).get("origin") or "verifier",
            "verdict": verdict,
            "kind": "debatable" if str(raw.get("kind") or "").lower() == "debatable" else "clear",
            "family": family if family in FAMILIES else "design",
            "subtype": str(raw.get("subtype") or (candidate or {}).get("subtype") or "other")[:60],
            "title": str(raw.get("title") or (candidate or {}).get("title") or "").strip()[:160],
            "explanation": str(raw.get("explanation") or "").strip()[:1200],
            "calculation": str(raw.get("calculation") or "").strip()[:3000],
            "alternative_reading": str(raw.get("alternative_reading") or "").strip()[:800],
            "severity": _severity(raw.get("severity")),
            "direction": str(raw.get("direction") or "neutral").lower()
            if str(raw.get("direction") or "").lower() in ("overstates", "understates") else "neutral",
            "quotes": quotes,
            "would_be_refuted_by": str(raw.get("would_be_refuted_by") or "").strip()[:400],
            "check_request": raw.get("check") if isinstance(raw.get("check"), dict) else None,
        }
        if verdict != "rejected":
            if issue["severity"] is None or not issue["title"] or not issue["explanation"]:
                continue
            if not has_verified_quote(quotes) and not from_registry:
                issue["withheld"] = "no quote found in the paper"
        issues.append(issue)
    for candidate in candidates:  # a candidate the verifier skipped stays an unverified flag
        if candidate["id"] not in seen:
            candidate["verifier_skipped"] = True
    state["issues"] = issues
    state["verify"]["overall"] = str(parsed.get("overall") or "").strip()[:900]
    state["verify"]["recognised"] = parsed.get("recognised") or {}
    corrections = parsed.get("checklist_corrections")
    if isinstance(corrections, dict) and corrections:
        fixed = clean_checklist(corrections, source)
        applied = {k: v for k, v in fixed.items()
                   if not (isinstance(v, dict) and v.get("quote_verified") is False)}
        state["checklist"].update(applied)
        state["verify"]["checklist_corrections"] = sorted(applied)
        apply_registry_to_checklist(state)
    state["rigor"] = {**rigor_score(state["checklist"], n_fallback=(state.get("rigor") or {}).get("n")),
                      "confirmed_by_verifier": True}
    state["status"] = "verified"
    return state


# --- stage 3: scripted checks ----------------------------------------------------

def check_paper(ctx: Context, state: dict) -> int:
    """Run the verifier's requested recomputations; returns how many ran."""
    ran = 0
    for issue in state.get("issues") or []:
        request = issue.get("check_request")
        if not request or issue.get("check") or issue["verdict"] == "rejected":
            continue
        result = run_tool(str(request.get("tool") or ""), request.get("args") or {})
        issue["check"] = result
        ran += 1
    return ran


# --- stage 4: second reader -------------------------------------------------------

def published_candidates(state: dict, min_severity: int) -> list[dict]:
    """Upheld issues that would be shown as findings at or above ``min_severity``."""
    return [i for i in state.get("issues") or []
            if issue_status(i) == "confirmed" and (i.get("severity") or 0) >= min_severity]


def recheck_paper(ctx: Context, ref, state: dict) -> dict:
    todo = [i for i in published_candidates(state, ctx.option("recheck_min_severity"))
            if not i.get("second_opinion")]
    if not todo:
        return state
    text, _kind, _truncated = read_source(ref)
    if not text or sha(text) != (state.get("screen") or {}).get("source_sha256"):
        return state
    points = [{"id": i["id"],
               "where_to_look": [{"location": q["location"], "passage": q["text"]}
                                 for q in i["quotes"] if q["verified"] != "unverified"],
               "question": "Is the following true of this paper? " + i["title"]}
              for i in todo]
    parsed, meta = ask(ctx, "recheck",
                       fill(ctx.templates["recheck"], text,
                            points=json.dumps(points, ensure_ascii=False, indent=1),
                            context=context_block(state.get("external"))),
                       state["paper_id"], timeout=900)
    state["recheck"] = {**meta, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    answers = {str(p.get("id")): p for p in (parsed or {}).get("points") or []
               if isinstance(p, dict)}
    for issue in todo:
        point = answers.get(issue["id"])
        answer = str((point or {}).get("answer") or "").strip().lower()
        if answer in SECOND_OPINIONS:
            issue["second_opinion"] = {
                "answer": answer,
                "what_stands": str(point.get("what_stands") or "").strip()[:600],
                "calculation": str(point.get("calculation") or "").strip()[:2000]}
    return state


# --- final status ----------------------------------------------------------------

def issue_status(issue: dict) -> str:
    """One public status per issue, derived from what checked it.

    ``withheld`` no quote found; ``rejected`` by the verifier;
    ``refuted_by_script`` a recomputation the verifier said would settle the issue
    found the numbers consistent;
    ``judgement_call``; ``disputed`` the second reader disagreed; ``confirmed``.
    """
    if issue.get("verdict") == "rejected":
        return "rejected"
    if issue.get("withheld"):
        return "withheld"
    check = issue.get("check") or {}
    if check.get("status") == "ok" and check.get("verdict") == "consistent" \
            and issue.get("family") == "numeric" \
            and (issue.get("check_request") or {}).get("if_consistent") == "drop":
        return "refuted_by_script"
    if issue.get("verdict") == "judgement_call":
        return "judgement_call"
    if (issue.get("second_opinion") or {}).get("answer") == "does_not_stand":
        return "disputed"
    return "confirmed"


def checked_by(issue: dict) -> dict:
    """What stands behind a confirmed issue, for the status label on the page."""
    check = issue.get("check") or {}
    second = (issue.get("second_opinion") or {}).get("answer")
    return {"screen": issue.get("found_by") not in ("verifier", None),
            "verifier": issue.get("verdict") in ("upheld", "upheld_in_part"),
            "script": check.get("status") == "ok" and check.get("verdict") in TOOL_PROBLEM_VERDICTS,
            "second_reader": second or "not_run"}


# --- selection ---------------------------------------------------------------------

def load_feed(path: Path, *, designs=None, screening_csv: Path | None = None) -> dict[str, dict]:
    """``{base paper id: record}`` from a bundle feed, optionally design-filtered.

    A paper with several ``#arm`` records is audited once (first record wins).
    Records the bundle's own ``trial_screening.csv`` marks excluded are skipped,
    as the dashboard hides them.
    """
    excluded = set()
    if screening_csv and Path(screening_csv).exists():
        with open(screening_csv, newline="", encoding="utf-8", errors="replace") as handle:
            for row in csv.DictReader(handle):
                if (row.get("is_excluded") or "").strip().lower() == "yes":
                    excluded.add(norm_doi(row.get("doi") or ""))
    wanted = {str(d).strip().lower() for d in designs or []}
    out = {}
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            record = json.loads(line)
            key = base_id(record.get("paper_id"))
            if not key or key in out or key in excluded:
                continue
            if record.get("_status") not in (None, "ok"):
                continue
            label = str((record.get("study_design") or {}).get("design_type") or "").strip().lower()
            if wanted and label not in wanted and scientific.design(record) not in wanted:
                continue
            out[key] = record
    return out


def verification_plan(states: dict[str, dict], *, top_rigor: int, control: int,
                      seed: int) -> dict[str, str]:
    """``{paper_id: reason}``: flagged papers, the highest-rigor papers, and a random
    control sample of unflagged papers (so the screen's miss rate can be reported)."""
    plan = {}
    screened = {k: s for k, s in states.items() if s.get("status") in ("screened", "verified")}
    for key, state in screened.items():
        if worth_verifying(state):
            plan[key] = "flagged"
    ranked = sorted(screened, key=lambda k: (-(screened[k].get("rigor") or {}).get("score", 0), k))
    for key in ranked[:top_rigor]:
        plan.setdefault(key, "top_rigor")
    rest = sorted(k for k in screened if k not in plan)
    random.Random(seed).shuffle(rest)
    for key in rest[:control]:
        plan[key] = "control"
    return plan


# --- aggregate ---------------------------------------------------------------------

def public_issue(issue: dict) -> dict:
    out = {k: issue.get(k) for k in ("id", "family", "subtype", "kind", "severity", "direction",
                                     "title", "explanation", "would_be_refuted_by", "found_by")}
    out["status"] = issue_status(issue)
    out["severity_label"] = LADDER.get(issue.get("severity"))
    out["verdict"] = issue.get("verdict")
    out["checked_by"] = checked_by(issue)
    out["quotes"] = [{"text": q["text"], "location": q["location"]}
                     for q in issue.get("quotes") or [] if q.get("verified") != "unverified"]
    check = issue.get("check") or {}
    if check.get("status") == "ok" and check.get("verdict") in TOOL_PROBLEM_VERDICTS:
        out["script"] = {"tool": check["tool"], "verdict": check.get("verdict"),
                         "explanation": check.get("explanation")}
    second = issue.get("second_opinion")
    if second:
        out["second_reader"] = {"answer": second["answer"], "what_stands": second.get("what_stands")}
    return out


def lean_checklist(checklist: dict) -> dict:
    out = {}
    for key, item in (checklist or {}).items():
        if isinstance(item, dict):
            out[key] = "unclear" if item.get("quote_verified") is False else item.get("answer")
        else:
            out[key] = item
    return out


def aggregate(states: dict[str, dict], *, slug: str, models: dict, options: dict | None = None,
              cost: dict | None = None) -> dict:
    """The bundle file: lean per-paper rows, issues with status, and the funnel counts."""
    opts = {**DEFAULTS, **(options or {})}
    papers, funnel, tallies = {}, Counter(), {}
    control_issue_counts, flagged_issue_counts = [], []
    for key in sorted(states):
        state = states[key]
        funnel["papers"] += 1
        if state.get("status") not in ("screened", "verified"):
            funnel["papers_" + str(state.get("status") or "unknown")] += 1
            continue
        funnel["papers_screened"] += 1
        candidates = state.get("candidates") or []
        funnel["flags_raised"] += len(candidates)
        funnel["flags_withheld_no_quote"] += sum(c["status"] == "withheld" for c in candidates)
        issues = [public_issue(i) for i in state.get("issues") or []]
        verified = state.get("status") == "verified"
        if verified:
            funnel["papers_verified"] += 1
            funnel["papers_verified_" + str((state.get("verify") or {}).get("reason"))] += 1
        for issue in issues:
            funnel["issues_" + issue["status"]] += 1
            if issue["status"] == "confirmed":
                if issue["checked_by"]["script"]:
                    funnel["confirmed_with_script"] += 1
                funnel["second_reader_" + issue["checked_by"]["second_reader"]] += 1
        shown = [i for i in issues if i["status"] in ("confirmed", "judgement_call", "disputed")]
        confirmed = [i for i in shown if i["status"] == "confirmed"]
        reason = (state.get("verify") or {}).get("reason")
        if verified and reason == "control":
            control_issue_counts.append(len(confirmed))
        elif verified and reason == "flagged":
            flagged_issue_counts.append(len(confirmed))
        for issue in confirmed:
            slot = tallies.setdefault(issue["family"], {}).setdefault(
                issue["subtype"], {"issues": 0, "papers": set(), "major_papers": set()})
            slot["issues"] += 1
            slot["papers"].add(key)
            if (issue["severity"] or 0) >= 4:
                slot["major_papers"].add(key)
        retraction = (state.get("external") or {}).get("retraction") or []
        papers[key] = {
            "design": state.get("design"), "source": state.get("source"),
            "truncated": bool(state.get("truncated")),
            "stage": "verified" if verified else "screened",
            "verify_reason": reason if verified else None,
            "headline_claim": state.get("headline_claim"),
            "overall": (state.get("verify") or {}).get("overall") if verified else None,
            "primary_outcome": state.get("primary_outcome") or {},
            "rigor": state.get("rigor") or {},
            "checklist": lean_checklist(state.get("checklist")),
            "registry": {k: v for k, v in ((state.get("external") or {}).get("registry") or {}).items()
                         if k in ("registry_id", "registration_timing", "first_submitted",
                                  "study_start", "primary_outcomes")} or None,
            "retraction": retraction,
            "issues": sorted(shown, key=lambda i: (-(i["severity"] or 0), i["id"])),
            "max_severity": max([i["severity"] or 0 for i in confirmed], default=0),
            "unverified_flags": 0 if verified else len(live_candidates(state)),
        }
    best = [k for k, p in papers.items()
            if p["stage"] == "verified" and not p["retraction"]
            and p["max_severity"] <= opts["best_max_severity"]
            and (p["rigor"].get("score") or 0) >= opts["best_min_rigor"]]
    best.sort(key=lambda k: (-papers[k]["rigor"].get("score", 0), k))
    for rank, key in enumerate(best[:opts["best_n"]], 1):
        papers[key]["best_rank"] = rank

    def mean(values):
        return round(sum(values) / len(values), 2) if values else None

    return {
        "version": 1, "audit_version": AUDIT_VERSION, "review": slug,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "models": {k: resolve_model(v) for k, v in models.items()},
        "ladder": [{"n": n, "slug": s} for n, s in LADDER.items()],
        "options": opts,
        "funnel": dict(sorted(funnel.items())),
        "control": {"papers": len(control_issue_counts),
                    "confirmed_issues_per_paper": mean(control_issue_counts),
                    "flagged_papers": len(flagged_issue_counts),
                    "flagged_confirmed_issues_per_paper": mean(flagged_issue_counts)},
        "tallies": {family: {subtype: {"issues": slot["issues"], "papers": len(slot["papers"]),
                                       "major_papers": len(slot["major_papers"])}
                             for subtype, slot in sorted(subtypes.items())}
                    for family, subtypes in sorted(tallies.items())},
        "cost_usd": {k: round(v, 2) for k, v in (cost or {}).items()},
        "best": best[:opts["best_n"]],
        "papers": papers,
    }


# --- state files -------------------------------------------------------------------

def load_state(path: Path) -> dict | None:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def save_state(path: Path, state: dict) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, state, indent=1)


def load_states(out_dir: Path) -> dict[str, dict]:
    states = {}
    for path in sorted((Path(out_dir) / "papers").glob("*.json")):
        state = load_state(path)
        if state and state.get("paper_id"):
            states[state["paper_id"]] = state
    return states


def run_pool(items, work, *, workers: int, label: str) -> Counter:
    """Run ``work(item) -> status`` over ``items``; stops queueing once the run halts."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    counts, started = Counter(), time.monotonic()
    items = list(items)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = [pool.submit(work, item) for item in items]
        for done, future in enumerate(as_completed(futures), 1):
            try:
                counts[str(future.result())] += 1
            except Exception as exc:  # one bad paper must not stop the rest
                counts["error:" + type(exc).__name__] += 1
            if run_halted():
                for other in futures:
                    other.cancel()
            if done % 10 == 0 or done == len(items):
                rate = (time.monotonic() - started) / done
                print(f"  {label}: {done}/{len(items)} | {dict(counts)} | "
                      f"~{rate * (len(items) - done) / 60:.0f} min left", flush=True)
    return counts
