"""Prevalence-review records: vocabulary, normalisation and validation.

A prevalence review asks "what proportion of a defined group has outcome X at
time T after exposure E?" rather than "does intervention A beat B?". Its unit of
data is therefore an ESTIMATE — one group x one outcome x one time point — not a
trial. The record shape is the JSON schema in
``prompts/extract_pass2_prevalence.txt``; this module is the code-side half of
that contract:

* the fixed enumerations the prompt offers (``test_prevalence.py`` pins that the
  two stay in step);
* the per-review vocabularies read from the config's ``prevalence:`` block, and
  the placeholder values they fill in the prompt template;
* time normalisation (every time point to days / months);
* ``validate_record`` — mechanical checks on one extraction. It never edits a
  record and never decides inclusion; it returns issues for a reviewer or a
  stronger model to act on.
"""
from __future__ import annotations

import math
import re

from ber_core import quote_verification

# --- Fixed enumerations (mirrored in prompts/extract_pass2_prevalence.txt) -----

INELIGIBLE_REASONS = (
    "selected_symptomatic_sample", "no_eligible_time_point",
    "no_counts_or_percentages", "review_or_meta_analysis", "modelling_only",
    "not_about_exposure", "other",
)
GROUP_ROLES = ("exposed", "comparator")
ACUTE_SEVERITIES = (
    "community_not_hospitalised", "hospitalised", "intensive_care", "mixed",
    "asymptomatic", "not_applicable", "unclear",
)
SUBGROUP_STRATIFIERS = (
    "none", "acute_severity", "vaccination_status", "variant_era", "age_band",
    "sex", "pathogen", "other",
)
DEFINITION_CLASSES = (
    "single_symptom_report", "symptom_scale_threshold", "any_symptom_count",
    "composite_case_definition", "clinician_diagnosis_or_code",
    "self_rated_recovery", "functional_status", "objective_test", "other",
)
#: How symptoms that pre-dated the exposure were treated. The largest single
#: reason two "fatigue at 6 months" figures differ, after the control group.
BASELINE_HANDLING = (
    "counted_regardless", "new_onset_only", "new_or_worsened",
    "attributed_to_exposure_by_participant", "not_stated",
)
#: Older cohorts report percentages over everyone enrolled, counting dropouts
#: as recovered; newer ones over those assessed at the visit.
DENOMINATOR_BASES = ("assessed_at_time_point", "all_enrolled", "all_invited",
                     "not_stated")
VARIANT_ERAS = ("pre_delta", "delta", "pre_omicron", "omicron", "mixed",
                "not_applicable", "unclear")
VALUE_OPERATORS = ("=", "<", ">")
#: ``duration_at_least`` is the proportion whose symptoms LASTED at least t (the
#: "LC28 / LC84" of app studies), not the proportion with symptoms at t. The two
#: must never share a curve.
ESTIMANDS = (
    "point_prevalence", "period_prevalence", "cumulative_incidence",
    "incidence_rate", "duration_at_least",
)
TIME_UNITS = ("days", "weeks", "months", "years")
TIME_ZEROS = (
    "infection_or_positive_test", "symptom_onset", "hospital_admission",
    "hospital_discharge", "recovery_from_acute_illness", "end_of_treatment",
    "enrolment", "matched_index_date", "not_applicable", "unclear",
)
PERCENT_TYPES = ("crude", "weighted", "adjusted", "modelled", "unclear")
VALUE_SOURCES = ("verbatim", "calculated", "inferred")
#: A risk difference is always in percentage points (an excess burden per 100
#: persons is one already; the prompt has per-1,000 figures divided by 10).
CONTRAST_MEASURES = (
    "risk_difference", "rate_difference", "risk_ratio", "prevalence_ratio",
    "odds_ratio", "hazard_ratio", "incidence_rate_ratio",
    "attributable_fraction", "other",
)

#: Enumerations a test checks against the prompt template, by schema field.
PROMPT_ENUMS = {
    "ineligible_reason": INELIGIBLE_REASONS,
    "role": GROUP_ROLES,
    "variant_era": VARIANT_ERAS,
    "acute_severity": ACUTE_SEVERITIES,
    "subgroup_stratifier": SUBGROUP_STRATIFIERS,
    "definition_class": DEFINITION_CLASSES,
    "baseline_handling": BASELINE_HANDLING,
    "denominator_basis": DENOMINATOR_BASES,
    "estimand": ESTIMANDS,
    "unit": TIME_UNITS,
    "time_zero": TIME_ZEROS,
    "percent_type": PERCENT_TYPES,
    "value_source": VALUE_SOURCES,
    "measure": CONTRAST_MEASURES,
}

DEFAULT_MIN_FOLLOW_UP_DAYS = 28
#: Rule 5's soft cap on entries per paper. A few large cohort papers otherwise
#: produce several hundred (one gold paper: 658), which is where cost goes.
DEFAULT_MAX_ENTRIES = 250
#: Rule 5's "in scope" sentence when the config gives no ``outcome_scope``.
DEFAULT_OUTCOME_SCOPE = (
    "every outcome the paper reports as a count or percentage of people.")

DAYS_PER_YEAR = 365.25
DAYS_PER_MONTH = DAYS_PER_YEAR / 12
_UNIT_DAYS = {"days": 1.0, "weeks": 7.0, "months": DAYS_PER_MONTH,
              "years": DAYS_PER_YEAR}

#: |stated percent - numerator/denominator| above this is a mismatch, in
#: percentage points. Papers round to 0 or 1 decimals, so 0.5 is the largest
#: honest rounding gap; the margin covers a rounded numerator.
PERCENT_TOLERANCE = 0.6


# --- Config vocabulary ------------------------------------------------------------

def vocabulary(config: dict) -> dict:
    """The review's ``prevalence:`` block, with defaults for the optional keys.

    Raises ``ValueError`` when a list the prompt offers as an answer set is
    missing or empty: an empty vocabulary makes the model invent labels that
    nothing downstream accepts.
    """
    block = (config or {}).get("prevalence") or {}
    out = {
        "min_follow_up_days": int(block.get("min_follow_up_days",
                                            DEFAULT_MIN_FOLLOW_UP_DAYS)),
        "max_entries": int(block.get("max_entries", DEFAULT_MAX_ENTRIES)),
        "outcome_scope": " ".join(str(block.get("outcome_scope")
                                      or DEFAULT_OUTCOME_SCOPE).split()),
        "exposure_categories": [str(x) for x in block.get("exposure_categories") or []],
        "comparator_types": [str(x) for x in block.get("comparator_types") or []],
        "outcome_domains": [str(x) for x in block.get("outcome_domains") or []],
        "priority_domains": [str(x) for x in block.get("priority_domains") or []],
        "subgroup_stratifiers": [str(x) for x in block.get("subgroup_stratifiers")
                                 or [s for s in SUBGROUP_STRATIFIERS
                                     if s not in ("none", "other")]],
    }
    for key in ("exposure_categories", "comparator_types", "outcome_domains"):
        if not out[key]:
            raise ValueError(f"config prevalence.{key} must be a non-empty list")
    if not out["priority_domains"]:
        out["priority_domains"] = list(out["outcome_domains"])
    unknown = [d for d in out["priority_domains"] if d not in out["outcome_domains"]]
    if unknown:
        raise ValueError(f"prevalence.priority_domains not in outcome_domains: {unknown}")
    bad = [s for s in out["subgroup_stratifiers"] if s not in SUBGROUP_STRATIFIERS]
    if bad:
        raise ValueError(f"prevalence.subgroup_stratifiers not recognised: {bad}")
    return out


#: Config-level placeholders of ``extract_pass2_prevalence.txt``. They are
#: filled by ``.replace()`` before the per-paper ``.format()``, so one left
#: unfilled raises KeyError at extraction time (``test_format_note.py``).
PLACEHOLDERS = (
    "{topic_name}", "{topic_description}", "{min_follow_up_days}",
    "{max_entries}", "{outcome_scope}", "{exposure_categories_str}", "{comparator_types_str}",
    "{prevalence_outcome_domains_str}", "{priority_domains_str}",
    "{subgroup_stratifiers_str}",
)


def prompt_placeholders(config: dict) -> dict[str, str]:
    """``{placeholder}`` -> text for ``extract_pass2_prevalence.txt``."""
    vocab = vocabulary(config)
    topic = (config or {}).get("topic") or {}
    description = " ".join(str(topic.get("description") or "").split())
    return {
        "{topic_name}": str(topic.get("name") or "the condition"),
        "{topic_description}": description or str(topic.get("name") or ""),
        "{min_follow_up_days}": str(vocab["min_follow_up_days"]),
        "{max_entries}": str(vocab["max_entries"]),
        "{outcome_scope}": vocab["outcome_scope"],
        "{exposure_categories_str}": " | ".join(vocab["exposure_categories"]),
        "{comparator_types_str}": " | ".join(vocab["comparator_types"]),
        "{prevalence_outcome_domains_str}": " | ".join(vocab["outcome_domains"]),
        "{priority_domains_str}": ", ".join(vocab["priority_domains"]),
        "{subgroup_stratifiers_str}": ", ".join(vocab["subgroup_stratifiers"]),
    }


def fill_prompt(template: str, config: dict) -> str:
    """Fill the config-level placeholders, leaving the per-paper ones."""
    for placeholder, value in prompt_placeholders(config).items():
        template = template.replace(placeholder, value)
    return template


# --- Normalisation ----------------------------------------------------------------

def _number(value) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
    try:
        out = float(str(value).strip().rstrip("%"))
    except ValueError:
        return None
    return out if math.isfinite(out) else None


def nominal_time_in_days(time_point: dict | None) -> float | None:
    """The NAMED time point ("6 months") in days, or None when unusable."""
    if not isinstance(time_point, dict):
        return None
    value = _number(time_point.get("value"))
    factor = _UNIT_DAYS.get(str(time_point.get("unit") or "").strip().lower())
    if value is None or factor is None or value < 0:
        return None
    return value * factor


def time_in_days(time_point: dict | None) -> float | None:
    """When the outcome was measured, in days after ``time_zero``.

    The stated median/mean follow-up (``actual_days``) when the paper gives
    one, else the named visit: a "2 year" visit at a median of 685 days is 685.
    """
    if not isinstance(time_point, dict):
        return None
    actual = _number(time_point.get("actual_days"))
    days = actual if actual is not None and actual > 0 else nominal_time_in_days(time_point)
    if days is None:
        return None
    # Visits counted from study entry or discharge, where the paper says how
    # long after the exposure that was: without it a "12-month visit" of a study
    # that began a year after onset would plot at 12 months, not 24.
    offset = _number(time_point.get("offset_days"))
    return days + offset if offset is not None and offset > 0 else days


def time_in_months(time_point: dict | None) -> float | None:
    days = time_in_days(time_point)
    return None if days is None else days / DAYS_PER_MONTH


def proportion(estimate: dict) -> float | None:
    """The estimate as a proportion in [0, 1]: the stated percent when there is
    one (it may be weighted or adjusted), else numerator / denominator."""
    percent = _number(estimate.get("percent"))
    if percent is not None:
        return percent / 100.0
    k, n = _number(estimate.get("numerator")), _number(estimate.get("denominator"))
    if k is None or not n:
        return None
    return k / n


def wilson_interval(k: float, n: float, z: float = 1.959963984540054) -> tuple[float, float]:
    """Wilson score interval for k events in n, as proportions."""
    if n <= 0 or k < 0 or k > n:
        raise ValueError("need 0 <= k <= n and n > 0")
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    # The bounds are exactly 0 and 1 at the extremes; the arithmetic lands a
    # rounding error away.
    low = 0.0 if k == 0 else max(0.0, centre - half)
    high = 1.0 if k == n else min(1.0, centre + half)
    return low, high


# --- Validation -------------------------------------------------------------------

def _issue(path: str, code: str, severity: str, detail: str = "") -> dict:
    return {"path": path, "code": code, "severity": severity, "detail": detail}


def _enum(value, allowed, path, issues, *, nullable=False) -> None:
    if value is None or value == "null":
        if not nullable:
            issues.append(_issue(path, "missing_value", "error"))
        return
    if value not in allowed:
        issues.append(_issue(path, "unknown_label", "error", repr(value)))


# Decimal marks seen in publisher text: full stop, comma, middle dot, bullet.
_DECIMAL_MARKS = ".,\u00b7\u2022\u2219"
_DIGITS = re.compile(r"\d+(?:[" + _DECIMAL_MARKS + r"]\d+)?")
_NUMBER_WORDS = {w: float(i) for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve".split())}


def _number_in_quote(quote: str, candidates) -> bool:
    """Whether any candidate value is written in the quote, to the precision the
    quote uses (so 12.7 matches "12·7%" and 13 matches "13.0")."""
    found = []
    for token in _DIGITS.findall(quote or ""):
        try:
            found.append(float(re.sub("[" + _DECIMAL_MARKS + "]", ".", token)))
        except ValueError:
            continue
    # Thousands separators: "1,733" was read as 1.733 above; add the joined form.
    for token in re.findall(r"\d{1,3}(?:[,\u00a0\u2009 ]\d{3})+", quote or ""):
        found.append(float(re.sub(r"\D", "", token)))
    # Small counts are often spelled out ("three patients had a stroke").
    found.extend(_NUMBER_WORDS[w] for w in re.findall(r"[a-z]+", (quote or "").lower())
                 if w in _NUMBER_WORDS)
    for value in candidates:
        number = _number(value)
        if number is None:
            continue
        # Tokens are read unsigned: papers write negatives with a hyphen, an en
        # dash or U+2212, and the same marks also join ranges ("0.55-1.20").
        if any(abs(abs(number) - f) <= 0.051 for f in found):
            return True
    return False


def _check_time(time_point, path, issues, min_days) -> None:
    if not isinstance(time_point, dict):
        issues.append(_issue(path, "time_missing", "error"))
        return
    _enum(time_point.get("unit"), TIME_UNITS, f"{path}.unit", issues)
    _enum(time_point.get("time_zero"), TIME_ZEROS, f"{path}.time_zero", issues)
    days = time_in_days(time_point)
    if days is None:
        issues.append(_issue(path, "time_missing", "error"))
    elif days < min_days:
        issues.append(_issue(path, "time_below_minimum", "error",
                             f"{days:.0f} days < {min_days}"))


def _check_quote(entry, path, issues, full_text, candidates, alt_text=None) -> None:
    quote = entry.get("quote")
    if not quote or not str(quote).strip():
        issues.append(_issue(path, "quote_missing", "error"))
        return
    if not _number_in_quote(str(quote), candidates):
        # A value the extractor calculated ("100 minus the 'no symptoms' row")
        # is quoted by its inputs, so its own digits need not appear.
        derived = entry.get("value_source") in ("calculated", "inferred")
        issues.append(_issue(path, "number_not_in_quote",
                             "info" if derived else "warning"))
    if full_text is not None:
        status = quote_verification.verify_quote(str(quote), full_text)["status"]
        if status == "absent" and alt_text:
            # A span that is contiguous in a rendered table sits either side of
            # cell tags in the markup; try the plain-text rendering as well.
            status = quote_verification.verify_quote(str(quote), alt_text)["status"]
        if status == "absent":
            issues.append(_issue(path, "quote_not_found", "error"))
        elif status == "fuzzy":
            issues.append(_issue(path, "quote_fuzzy", "info"))


def _check_confidence(entry, path, issues) -> None:
    confidence = _number(entry.get("confidence"))
    if confidence is None or not 0 <= confidence <= 1:
        issues.append(_issue(path, "confidence_missing", "error"))
    elif confidence < 0.9 and not entry.get("confidence_note"):
        issues.append(_issue(path, "confidence_note_missing", "warning"))


#: A percentage the quote gives only as a bound in words or symbols ("over 50%",
#: "at least 30%", "<10%"). Recorded with value_operator "=" it would pool as
#: an exact value.
_BOUND_BEFORE = re.compile(
    r"(?:\b(?:over|more than|greater than|above|at least|in excess of|upwards of|"
    r"less than|fewer than|under|below)\s+|[<>\u2264\u2265]\s*)"
    r"(\d+(?:\.\d+)?)\s*%", re.IGNORECASE)
#: Words naming one kind of symptom: "any ocular symptom" is not any_symptom.
_ONE_KIND = re.compile(
    r"\b(?:ocular|eye|visual|vision|auditory|hearing|ear|otolog\w*|respiratory|pulmonary|"
    r"neurolog\w*|neuropsych\w*|psychiatric|psycholog\w*|mental|stress\w*|emotional|"
    r"behaviou?ral|cognitive|cardi\w*|gastro\w*|digestive|skin|dermat\w*|musculoskeletal|"
    r"joint|rheumat\w*|articular|sleep|olfactory|smell|taste)\b", re.IGNORECASE)
#: An exposed group whose label says it mixes people with and without the
#: exposure ("COVID-19 and non-COVID-19 pooled"). Pooling several infections or
#: eras of one exposure is fine, so a bare "pooled" or "all participants" is not.
_POOLED_GROUP = re.compile(
    r"\band non-?(?:covid|infected|cases|exposed)\b|"
    r"\b(?:infected|exposed|cases) and (?:un|non-?)(?:infected|exposed|cases)\b|"
    r"\bpositive and (?:negative|untested|not tested)\b|\bwith and without (?:covid|infection)\b|"
    r"\bcases and controls\b|\b(?:any|all|regardless of) (?:covid|infection)[- ]status\b|"
    r"\bregardless of (?:covid|infection)\b", re.IGNORECASE)
#: Markup in quotes copied from XML/HTML tables: "<br>61%" is not "> 61%".
_TAGS = re.compile(r"<[^<>]{0,200}>")


def _check_labels(est: dict, path: str, issues: list, group: dict | None,
                  has_comparator: bool, percent, censored: bool) -> None:
    """Labelling checks a quote or label can settle mechanically."""
    if percent is not None and not censored:
        quote = _TAGS.sub(" ", str(est.get("quote") or ""))
        quote = quote.replace("&lt;", "<").replace("&gt;", ">")
        for m in _BOUND_BEFORE.finditer(quote):
            if abs(float(m.group(1)) - percent) < 0.051:
                issues.append(_issue(f"{path}.value_operator", "value_stated_as_bound", "error",
                                     m.group(0).strip()))
                break
    if est.get("outcome_domain") == "any_symptom":
        m = _ONE_KIND.search(str(est.get("outcome_label") or ""))
        if m:
            issues.append(_issue(f"{path}.outcome_domain", "any_symptom_names_one_kind",
                                 "warning", m.group(0)))
    if (group is not None and group.get("role") == "exposed" and has_comparator
            and _POOLED_GROUP.search(str(group.get("label") or ""))):
        issues.append(_issue(f"{path}.group_id", "group_may_pool_unexposed", "warning",
                             str(group.get("label"))[:80]))


def validate_record(record: dict, config: dict, full_text: str | None = None,
                    alt_text: str | None = None) -> list[dict]:
    """Mechanical checks on one prevalence extraction.

    Returns a list of ``{path, code, severity, detail}``; severity is ``error``
    (the entry cannot be used as it stands), ``warning`` (usable, needs a look)
    or ``info``. With *full_text*, quotes are verified against the source.
    """
    vocab = vocabulary(config)
    issues: list[dict] = []

    eligibility = record.get("eligibility") or {}
    eligible = eligibility.get("reports_prevalence")
    if not isinstance(eligible, bool):
        issues.append(_issue("eligibility.reports_prevalence", "missing_value", "error"))
    if eligible is False:
        _enum(eligibility.get("ineligible_reason"), INELIGIBLE_REASONS,
              "eligibility.ineligible_reason", issues)
        if record.get("estimates") or record.get("contrasts"):
            issues.append(_issue("estimates", "estimates_on_ineligible_paper", "error"))

    groups: dict[str, dict] = {}
    for i, group in enumerate(record.get("groups") or []):
        path = f"groups[{i}]"
        gid = group.get("group_id")
        if not gid or gid in groups:
            issues.append(_issue(path, "group_id_missing_or_duplicate", "error", repr(gid)))
        else:
            groups[gid] = group
        _enum(group.get("role"), GROUP_ROLES, f"{path}.role", issues)
        _enum(group.get("exposure"), vocab["exposure_categories"], f"{path}.exposure", issues)
        _enum(group.get("acute_severity"), ACUTE_SEVERITIES, f"{path}.acute_severity", issues)
        _enum(group.get("variant_era"), VARIANT_ERAS, f"{path}.variant_era", issues,
              nullable=True)
        if group.get("role") == "comparator":
            _enum(group.get("comparator_type"), vocab["comparator_types"],
                  f"{path}.comparator_type", issues)
    for i, group in enumerate(record.get("groups") or []):
        parent = group.get("subset_of_group_id")
        if parent is not None and (parent not in groups or parent == group.get("group_id")):
            issues.append(_issue(f"groups[{i}].subset_of_group_id", "unknown_group",
                                 "error", repr(parent)))
    if eligible and not groups:
        issues.append(_issue("groups", "no_groups", "error"))

    has_comparator = any(g.get("role") == "comparator" for g in groups.values())
    seen_ids: set[str] = set()
    for i, est in enumerate(record.get("estimates") or []):
        path = f"estimates[{i}]"
        eid = est.get("estimate_id")
        if not eid or eid in seen_ids:
            issues.append(_issue(path, "estimate_id_missing_or_duplicate", "error", repr(eid)))
        seen_ids.add(eid)
        group = groups.get(est.get("group_id"))
        if group is None:
            issues.append(_issue(f"{path}.group_id", "unknown_group", "error",
                                 repr(est.get("group_id"))))
        _enum(est.get("outcome_domain"), vocab["outcome_domains"], f"{path}.outcome_domain", issues)
        _enum(est.get("definition_class"), DEFINITION_CLASSES, f"{path}.definition_class", issues)
        _enum(est.get("estimand"), ESTIMANDS, f"{path}.estimand", issues)
        _enum(est.get("subgroup_stratifier"), SUBGROUP_STRATIFIERS,
              f"{path}.subgroup_stratifier", issues)
        _enum(est.get("value_source"), VALUE_SOURCES, f"{path}.value_source", issues)
        _enum(est.get("baseline_handling"), BASELINE_HANDLING,
              f"{path}.baseline_handling", issues)
        _enum(est.get("value_operator"), VALUE_OPERATORS, f"{path}.value_operator",
              issues, nullable=True)
        censored = est.get("value_operator") in ("<", ">")
        if not isinstance(est.get("conditional_on_outcome"), bool):
            issues.append(_issue(f"{path}.conditional_on_outcome", "missing_value", "error"))
        if est.get("subgroup_stratifier") not in (None, "none") and not est.get("subgroup_label"):
            issues.append(_issue(path, "subgroup_label_missing", "error"))
        _check_time(est.get("time_point"), f"{path}.time_point", issues,
                    vocab["min_follow_up_days"])

        k, n = _number(est.get("numerator")), _number(est.get("denominator"))
        percent = _number(est.get("percent"))
        rate = _number(est.get("rate_value"))
        if est.get("estimand") == "incidence_rate":
            if rate is None:
                issues.append(_issue(path, "no_value", "error", "incidence_rate without rate_value"))
        elif percent is None and (k is None or not n):
            issues.append(_issue(path, "no_value", "error"))
        if percent is not None:
            _enum(est.get("percent_type"), PERCENT_TYPES, f"{path}.percent_type", issues)
            if not 0 <= percent <= 100:
                issues.append(_issue(path, "percent_out_of_range", "error", str(percent)))
        if n is not None:
            _enum(est.get("denominator_basis"), DENOMINATOR_BASES,
                  f"{path}.denominator_basis", issues)
        if k is not None and n is not None:
            if n <= 0 or k < 0 or k > n:
                issues.append(_issue(path, "numerator_exceeds_denominator", "error",
                                     f"{k:g}/{n:g}"))
            elif (percent is not None and not censored
                  and est.get("percent_type") in (None, "crude")):
                gap = abs(percent - 100.0 * k / n)
                if gap > PERCENT_TOLERANCE:
                    # Papers print typos. An extractor that copied one faithfully
                    # says so (rule 12: confidence <= 0.5 plus a note); that is
                    # still routed to a reviewer, but it is not a broken record.
                    acknowledged = ((_number(est.get("confidence")) or 1.0) <= 0.5
                                    and bool(est.get("confidence_note")))
                    issues.append(_issue(path, "percent_mismatch",
                                         "warning" if acknowledged else "error",
                                         f"stated {percent:g}% vs {k:g}/{n:g} = {100 * k / n:.1f}%"))
        if n is not None and group is not None:
            enrolled = _number(group.get("n_enrolled"))
            if enrolled is not None and n > enrolled and est.get("subgroup_stratifier") in (None, "none"):
                issues.append(_issue(path, "denominator_exceeds_enrolled", "warning",
                                     f"{n:g} > {enrolled:g}"))
        lo, hi = _number(est.get("ci_low")), _number(est.get("ci_high"))
        point = percent if percent is not None else rate
        if lo is not None and hi is not None and point is not None and not lo <= point <= hi:
            issues.append(_issue(path, "interval_excludes_point", "error",
                                 f"{point:g} not in [{lo:g}, {hi:g}]"))
        _check_quote(est, path, issues, full_text, (percent, k, rate), alt_text)
        _check_confidence(est, path, issues)
        _check_labels(est, path, issues, group, has_comparator, percent, censored)

    for i, con in enumerate(record.get("contrasts") or []):
        path = f"contrasts[{i}]"
        for field in ("exposed_group_id", "comparator_group_id"):
            if con.get(field) not in groups:
                issues.append(_issue(f"{path}.{field}", "unknown_group", "error",
                                     repr(con.get(field))))
        if con.get("exposed_group_id") == con.get("comparator_group_id"):
            # A risk factor inside one cohort (sex, age, severity as predictors)
            # is not a between-group contrast; rule 10 excludes it.
            issues.append(_issue(path, "contrast_within_one_group", "error"))
        _enum(con.get("measure"), CONTRAST_MEASURES, f"{path}.measure", issues)
        _enum(con.get("outcome_domain"), vocab["outcome_domains"], f"{path}.outcome_domain", issues)
        _check_time(con.get("time_point"), f"{path}.time_point", issues,
                    vocab["min_follow_up_days"])
        value = _number(con.get("value"))
        if value is None:
            issues.append(_issue(path, "no_value", "error"))
        lo, hi = _number(con.get("ci_low")), _number(con.get("ci_high"))
        if None not in (value, lo, hi) and not lo <= value <= hi:
            issues.append(_issue(path, "interval_excludes_point", "error",
                                 f"{value:g} not in [{lo:g}, {hi:g}]"))
        candidates = [value]
        if value is not None and con.get("measure") == "risk_difference":
            # Stored in percentage points; papers also print it per 1,000 or
            # per 10,000 persons (rule 10 has the extractor rescale).
            candidates += [value * 10, value * 100]
        _check_quote(con, path, issues, full_text, candidates, alt_text)
        _check_confidence(con, path, issues)

    return issues


# --- Merging the batches of one paper ---------------------------------------------

#: Sections whose presence marks a response as a prevalence extraction.
CORE_SECTIONS = ("eligibility", "groups", "estimates", "contrasts")


def _group_key(group: dict) -> tuple:
    label = " ".join(str(group.get("label") or "").lower().split())
    return (group.get("role"), group.get("exposure"), label)


def _entry_key(entry: dict, kind: str) -> tuple:
    tp = entry.get("time_point") or {}
    ids = ((entry.get("group_id"),) if kind == "estimates" else
           (entry.get("exposed_group_id"), entry.get("comparator_group_id"),
            entry.get("measure"), entry.get("adjusted")))
    value = ((entry.get("percent"), entry.get("numerator"), entry.get("rate_value"))
             if kind == "estimates" else (entry.get("value"),))
    return (*ids, " ".join(str(entry.get("outcome_label") or "").lower().split()),
            entry.get("subgroup_stratifier"), entry.get("subgroup_label"),
            tp.get("value"), tp.get("unit"), *value)


def merge_records(base: dict, incoming: dict, source: str = "") -> dict:
    """Fold a later source section's extraction into the first one, in place.

    A long paper (or its supplement) is extracted in several calls. Later calls
    are shown the groups so far and asked to reuse their ids, but a model can
    still redefine a group, so groups are matched on (role, exposure, label)
    before anything is renumbered. Entries get fresh ids; an entry identical to
    one already present is dropped, never overwritten.
    """
    groups = [g for g in (base.get("groups") or []) if isinstance(g, dict)]
    by_id = {g.get("group_id"): g for g in groups}
    by_key = {_group_key(g): g.get("group_id") for g in groups}
    remap: dict = {}
    for group in incoming.get("groups") or []:
        if not isinstance(group, dict):
            continue
        gid = group.get("group_id")
        same = by_id.get(gid)
        if same is not None and _group_key(same) == _group_key(group):
            remap[gid] = gid
        elif _group_key(group) in by_key:
            remap[gid] = by_key[_group_key(group)]
        else:
            n = len(groups) + 1
            while f"G{n}" in by_id:
                n += 1
            new_id = f"G{n}"
            added = {**group, "group_id": new_id}
            groups.append(added)
            by_id[new_id] = added
            by_key[_group_key(added)] = new_id
            remap[gid] = new_id
    for group in groups:
        parent = group.get("subset_of_group_id")
        if parent in remap and group.get("group_id") not in (base.get("groups") or []):
            group["subset_of_group_id"] = remap[parent]
    base["groups"] = groups

    for kind, prefix, id_field, group_fields in (
            ("estimates", "E", "estimate_id", ("group_id",)),
            ("contrasts", "C", "contrast_id", ("exposed_group_id", "comparator_group_id"))):
        entries = [e for e in (base.get(kind) or []) if isinstance(e, dict)]
        seen = {_entry_key(e, kind) for e in entries}
        used = {e.get(id_field) for e in entries}
        for entry in incoming.get(kind) or []:
            if not isinstance(entry, dict):
                continue
            entry = dict(entry)
            for field in group_fields:
                entry[field] = remap.get(entry.get(field), entry.get(field))
            key = _entry_key(entry, kind)
            if key in seen:
                continue
            n = len(entries) + 1
            while f"{prefix}{n}" in used:
                n += 1
            entry[id_field] = f"{prefix}{n}"
            if source:
                entry["_source"] = source
            entries.append(entry)
            seen.add(key)
            used.add(entry[id_field])
        base[kind] = entries

    for flag in ("figure_only_data", "supplement_referenced_for_estimates"):
        base[flag] = bool(base.get(flag)) or bool(incoming.get(flag))
    for field in ("tables_cited_but_absent", "source_conflicts"):
        merged = list(base.get(field) or [])
        merged += [x for x in (incoming.get(field) or []) if x not in merged]
        base[field] = merged
    note = (incoming.get("extractor_notes") or "").strip()
    if note:
        prior = (base.get("extractor_notes") or "").strip()
        base["extractor_notes"] = f"{prior}\n[{source or 'later section'}] {note}".strip()
    eligibility = base.get("eligibility") or {}
    if (incoming.get("eligibility") or {}).get("reports_prevalence") is True and (
            incoming.get("estimates") or incoming.get("contrasts")):
        # A supplement can hold the only usable numbers of a paper whose main
        # text gave none.
        eligibility.update(reports_prevalence=True, ineligible_reason=None)
    base["eligibility"] = eligibility
    return base
