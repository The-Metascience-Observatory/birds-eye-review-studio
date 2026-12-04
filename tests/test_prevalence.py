"""Prevalence-review schema: prompt/code agreement, normalisation, validation."""
import copy
import json
from pathlib import Path

import pytest

from ber_core import prevalence as pv

PROMPT = Path(__file__).resolve().parents[1] / "prompts" / "extract_pass2_prevalence.txt"

CONFIG = {
    "topic": {"name": "Post-infection symptoms",
              "description": "Symptoms at least 4 weeks\n after an acute infection."},
    "prevalence": {
        "min_follow_up_days": 28,
        "outcome_scope": "symptoms people\n report.",
        "exposure_categories": ["covid_19", "influenza", "none"],
        "comparator_types": ["uninfected_population", "other_infection"],
        "outcome_domains": ["any_symptom", "fatigue", "other"],
        "priority_domains": ["any_symptom", "fatigue"],
    },
}

TEXT = ("At 6 months, fatigue was reported by 127 of 1000 participants (12.7%) "
        "in the infected group and by 87 of 1000 (8.7%) in the control group. "
        "The adjusted risk difference was 4.0 percentage points (95% CI 1.2 to 6.8).")


def _time(value=6, unit="months", actual_days=None, offset_days=None):
    return {"value": value, "unit": unit, "actual_days": actual_days,
            "offset_days": offset_days, "window_low": None, "window_high": None,
            "time_zero": "infection_or_positive_test", "label": "6 months"}


def _record():
    def estimate(eid, gid, k, pct, quote):
        return {
            "estimate_id": eid, "group_id": gid, "subgroup_stratifier": "none",
            "subgroup_label": None, "outcome_label": "Fatigue",
            "outcome_domain": "fatigue", "definition_class": "single_symptom_report",
            "definition_detail": None, "baseline_handling": "counted_regardless",
            "estimand": "point_prevalence", "time_point": _time(),
            "numerator": k, "denominator": 1000,
            "denominator_basis": "assessed_at_time_point",
            "conditional_on_outcome": False, "percent": pct,
            "percent_type": "crude", "value_operator": "=",
            "ci_low": None, "ci_high": None,
            "ci_level": 95, "rate_value": None, "rate_unit": None,
            "value_source": "verbatim", "quote": quote, "location": "Results",
            "confidence": 0.97, "confidence_note": None,
        }
    return {
        "paper_id": "10.1/x",
        "eligibility": {"reports_prevalence": True, "ineligible_reason": None, "note": None},
        "groups": [
            {"group_id": "G1", "role": "exposed", "exposure": "covid_19",
             "acute_severity": "mixed", "comparator_type": None, "n_enrolled": 1000},
            {"group_id": "G2", "role": "comparator", "exposure": "none",
             "acute_severity": "not_applicable",
             "comparator_type": "uninfected_population", "n_enrolled": 1000},
        ],
        "estimates": [
            estimate("E1", "G1", 127, 12.7,
                     "fatigue was reported by 127 of 1000 participants (12.7%)"),
            estimate("E2", "G2", 87, 8.7, "by 87 of 1000 (8.7%) in the control group"),
        ],
        "contrasts": [{
            "contrast_id": "C1", "exposed_group_id": "G1", "comparator_group_id": "G2",
            "outcome_label": "Fatigue", "outcome_domain": "fatigue",
            "time_point": _time(), "measure": "risk_difference", "value": 4.0,
            "ci_low": 1.2, "ci_high": 6.8, "adjusted": True,
            "quote": "The adjusted risk difference was 4.0 percentage points (95% CI 1.2 to 6.8)",
            "location": "Results", "confidence": 0.95, "confidence_note": None,
        }],
    }


def _codes(issues, severity="error"):
    return sorted(i["code"] for i in issues if i["severity"] == severity)


# --- prompt <-> code ---------------------------------------------------------------

def test_every_code_enum_value_is_offered_by_the_prompt():
    text = PROMPT.read_text(encoding="utf-8")
    for field, values in pv.PROMPT_ENUMS.items():
        for value in values:
            assert value in text, f"{field}: {value!r} is not in the prompt template"


def test_filled_prompt_formats_and_its_schema_example_is_json():
    raw = PROMPT.read_text(encoding="utf-8")
    filled = pv.fill_prompt(raw, CONFIG)
    # Every config-level placeholder is gone; only the per-paper ones remain,
    # so the pass-2 .format() call cannot raise KeyError.
    rendered = filled.format(full_text="TEXT", paper_id="10.1/x", format_note="")
    assert "{" + "topic_description" + "}" not in rendered
    assert "Symptoms at least 4 weeks after an acute infection." in rendered
    assert "In scope: symptoms people report. At whole-group level" in rendered
    schema = rendered[rendered.index("exactly this structure:"):]
    example = json.loads(schema[schema.index("{"):])
    assert example["paper_id"] == "10.1/x"
    assert set(example) >= {"eligibility", "study", "groups", "estimates",
                            "contrasts", "risk_of_bias"}
    assert example["groups"][0]["exposure"] == "covid_19 | influenza | none"


def test_the_placeholder_list_matches_what_gets_filled():
    assert set(pv.prompt_placeholders(CONFIG)) == set(pv.PLACEHOLDERS)
    raw = PROMPT.read_text(encoding="utf-8")
    for placeholder in pv.PLACEHOLDERS:
        assert placeholder in raw, f"{placeholder} is listed but not used by the prompt"


def test_vocabulary_rejects_an_empty_answer_set():
    cfg = copy.deepcopy(CONFIG)
    cfg["prevalence"]["outcome_domains"] = []
    with pytest.raises(ValueError, match="outcome_domains"):
        pv.vocabulary(cfg)
    cfg = copy.deepcopy(CONFIG)
    cfg["prevalence"]["priority_domains"] = ["cough"]
    with pytest.raises(ValueError, match="priority_domains"):
        pv.vocabulary(cfg)


# --- normalisation -----------------------------------------------------------------

def test_time_normalisation():
    assert pv.time_in_days(_time(12, "weeks")) == 84
    assert pv.time_in_months(_time(1, "years")) == pytest.approx(12)
    assert pv.time_in_months(_time(6, "months")) == pytest.approx(6)
    assert pv.time_in_months(_time(185, "days")) == pytest.approx(185 / 30.4375)
    assert pv.time_in_days(_time(None)) is None
    assert pv.time_in_days(_time(6, "visits")) is None
    assert pv.time_in_days(None) is None


def test_a_stated_median_follow_up_beats_the_visit_name():
    two_years = _time(2, "years", actual_days=685)
    assert pv.nominal_time_in_days(two_years) == pytest.approx(730.5)
    assert pv.time_in_days(two_years) == 685
    assert pv.time_in_months(two_years) == pytest.approx(22.5, abs=0.01)


def test_a_stated_gap_between_exposure_and_study_entry_is_added():
    # A "12-month visit" of a study that began a median 358 days after onset.
    visit = _time(12, "months", offset_days=358)
    assert pv.time_in_days(visit) == pytest.approx(365.25 + 358)
    assert pv.nominal_time_in_days(visit) == pytest.approx(365.25)


def test_proportion_prefers_the_stated_percent():
    assert pv.proportion({"percent": 12.7, "numerator": 1, "denominator": 2}) == pytest.approx(0.127)
    assert pv.proportion({"percent": None, "numerator": 3, "denominator": 12}) == 0.25
    assert pv.proportion({"percent": None, "numerator": 3, "denominator": None}) is None


def test_wilson_interval_matches_the_closed_form():
    lo, hi = pv.wilson_interval(10, 100)
    assert lo == pytest.approx(0.05522, abs=1e-4)
    assert hi == pytest.approx(0.17437, abs=1e-4)
    assert pv.wilson_interval(0, 50)[0] == 0.0
    with pytest.raises(ValueError):
        pv.wilson_interval(5, 0)


# --- validation --------------------------------------------------------------------

def test_a_consistent_record_has_no_errors_or_warnings():
    issues = pv.validate_record(_record(), CONFIG, TEXT)
    assert issues == []


def test_percent_must_match_the_counts():
    record = _record()
    record["estimates"][0]["percent"] = 21.7
    record["estimates"][0]["quote"] = "fatigue was reported by 127 of 1000 participants"
    assert "percent_mismatch" in _codes(pv.validate_record(record, CONFIG, TEXT))
    # A typo copied faithfully and flagged is a warning, not a broken record.
    record["estimates"][0].update(confidence=0.5, confidence_note="paper prints 21.7%")
    issues = pv.validate_record(record, CONFIG, TEXT)
    assert "percent_mismatch" not in _codes(issues)
    assert "percent_mismatch" in _codes(issues, "warning")
    record["estimates"][0].update(confidence=0.97, confidence_note=None)
    # A weighted percentage is not expected to equal the raw ratio.
    record["estimates"][0]["percent_type"] = "weighted"
    assert "percent_mismatch" not in _codes(pv.validate_record(record, CONFIG, TEXT))


def test_structural_errors_are_reported():
    record = _record()
    record["estimates"][0]["group_id"] = "G9"
    record["estimates"][1]["time_point"] = _time(2, "weeks")
    record["estimates"][1]["outcome_domain"] = "tiredness"
    record["groups"][1]["comparator_type"] = "friends"
    codes = _codes(pv.validate_record(record, CONFIG, TEXT))
    assert codes.count("unknown_label") == 2
    assert "unknown_group" in codes
    assert "time_below_minimum" in codes


def test_quotes_are_checked_against_the_source():
    record = _record()
    record["estimates"][0]["quote"] = "Fatigue affected 127 of 1000 people, a completely invented sentence."
    record["contrasts"][0]["quote"] = "The adjusted risk difference was significant"
    issues = pv.validate_record(record, CONFIG, TEXT)
    assert "quote_not_found" in _codes(issues)
    assert "number_not_in_quote" in _codes(issues, "warning")
    # A calculated value is quoted by its inputs: note it, do not warn.
    record["contrasts"][0]["value_source"] = "calculated"
    issues = pv.validate_record(record, CONFIG, TEXT)
    assert "number_not_in_quote" not in _codes(issues, "warning")
    assert "number_not_in_quote" in _codes(issues, "info")
    # Without source text the quote cannot be verified, only its presence.
    assert "quote_not_found" not in _codes(pv.validate_record(record, CONFIG))


def test_a_risk_difference_may_be_quoted_per_10000():
    record = _record()
    record["contrasts"][0].update(value=1.085, ci_low=None, ci_high=None,
                                  quote="risk difference 108.5 per 10 000 persons at 6 months")
    issues = pv.validate_record(record, CONFIG)
    assert "number_not_in_quote" not in _codes(issues, "warning")


def test_a_risk_factor_inside_one_group_is_not_a_contrast():
    record = _record()
    record["contrasts"][0]["comparator_group_id"] = "G1"
    assert "contrast_within_one_group" in _codes(pv.validate_record(record, CONFIG, TEXT))


def test_groups_can_nest_but_only_inside_a_known_group():
    record = _record()
    record["groups"][1]["subset_of_group_id"] = "G1"
    assert pv.validate_record(record, CONFIG, TEXT) == []
    record["groups"][1]["subset_of_group_id"] = "G7"
    assert "unknown_group" in _codes(pv.validate_record(record, CONFIG, TEXT))


def test_a_censored_cell_is_not_a_percent_mismatch():
    record = _record()
    est = record["estimates"][1]
    # "<10 (<2%)": the count and the percent are bounds, so they need not agree.
    est.update(numerator=10, denominator=1000, percent=2.0, value_operator="<",
               quote="fewer than 10 of 1000 (<2%) in the control group")
    issues = pv.validate_record(record, CONFIG, TEXT)
    assert "percent_mismatch" not in _codes(issues)
    est["value_operator"] = "="
    assert "percent_mismatch" in _codes(pv.validate_record(record, CONFIG, TEXT))


def test_new_schema_labels_are_validated():
    record = _record()
    del record["estimates"][0]["conditional_on_outcome"]
    assert "missing_value" in _codes(pv.validate_record(record, CONFIG, TEXT))
    record = _record()
    record["estimates"][0]["estimand"] = "duration_at_least"
    record["groups"][0]["variant_era"] = "pre_omicron"
    record["groups"][1]["variant_era"] = "wild_type"
    assert _codes(pv.validate_record(record, CONFIG, TEXT)) == ["unknown_label"]
    record = _record()
    record["estimates"][0]["baseline_handling"] = "new"
    record["estimates"][1]["denominator_basis"] = None
    codes = _codes(pv.validate_record(record, CONFIG, TEXT))
    assert "unknown_label" in codes and "missing_value" in codes


def test_numbers_in_quotes_tolerate_typography():
    assert pv._number_in_quote("fatigue 12·7% (n=1,733)", (12.7,))
    assert pv._number_in_quote("fatigue 12·7% (n=1,733)", (1733,))
    assert pv._number_in_quote("13.0% reported fatigue", (13,))
    assert not pv._number_in_quote("fatigue was common", (12.7,))
    assert pv._number_in_quote("a difference of \u22120.29 per 100", (-0.29,))
    assert pv._number_in_quote("three participants had a stroke", (3,))
    assert pv._number_in_quote("persistent symptoms in 27\u20222% (24\u20227-29\u20227)", (27.2,))


def test_ineligible_papers_carry_a_reason_and_no_estimates():
    record = _record()
    record["eligibility"] = {"reports_prevalence": False, "ineligible_reason": None}
    codes = _codes(pv.validate_record(record, CONFIG, TEXT))
    assert "estimates_on_ineligible_paper" in codes
    assert "missing_value" in codes
    record["eligibility"]["ineligible_reason"] = "selected_symptomatic_sample"
    record["estimates"], record["contrasts"] = [], []
    assert pv.validate_record(record, CONFIG, TEXT) == []


def test_low_confidence_needs_a_note_and_intervals_must_bracket():
    record = _record()
    record["estimates"][0]["confidence"] = 0.6
    record["estimates"][1]["ci_low"], record["estimates"][1]["ci_high"] = 9.0, 11.0
    issues = pv.validate_record(record, CONFIG, TEXT)
    assert "confidence_note_missing" in _codes(issues, "warning")
    assert "interval_excludes_point" in _codes(issues)


# --- merging source sections ---------------------------------------------------------

def test_a_later_section_reuses_groups_and_adds_only_new_entries():
    base = _record()
    later = _record()
    # The model renumbered the groups and repeated one estimate.
    later["groups"][0]["group_id"], later["groups"][1]["group_id"] = "G5", "G6"
    later["groups"].append({"group_id": "G7", "role": "comparator", "exposure": "influenza",
                            "label": "flu", "comparator_type": "other_infection",
                            "acute_severity": "mixed"})
    later["estimates"][0]["group_id"] = "G5"
    later["estimates"][1].update(group_id="G7", outcome_label="Fatigue", percent=6.0,
                                 numerator=60)
    later["contrasts"] = []
    later["source_conflicts"] = ["text says 12.7%, table says 12.9%"]
    merged = pv.merge_records(base, later, "supp.docx")
    assert [g["group_id"] for g in merged["groups"]] == ["G1", "G2", "G3"]
    assert [e["estimate_id"] for e in merged["estimates"]] == ["E1", "E2", "E3"]
    assert merged["estimates"][2]["group_id"] == "G3"
    assert merged["estimates"][2]["_source"] == "supp.docx"
    assert len(merged["contrasts"]) == 1
    assert merged["source_conflicts"] == ["text says 12.7%, table says 12.9%"]
    assert not [i for i in pv.validate_record(merged, CONFIG, TEXT) if i["code"] == "unknown_group"]


def test_a_supplement_with_numbers_makes_the_paper_eligible():
    base = {"eligibility": {"reports_prevalence": False,
                            "ineligible_reason": "no_counts_or_percentages"},
            "groups": [], "estimates": [], "contrasts": []}
    merged = pv.merge_records(base, _record(), "supp.xlsx")
    assert merged["eligibility"]["reports_prevalence"] is True
    assert len(merged["estimates"]) == 2


def test_pass2_accepts_a_prevalence_response_and_fills_its_prompt():
    import importlib.util
    path = Path(__file__).resolve().parents[1] / "steps" / "extract_pass2.py"
    spec = importlib.util.spec_from_file_location("extract_pass2_prev", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    response = json.dumps(_record())
    assert mod._parse_extraction(response, "10.1/x") is None   # a trial run rejects it
    mod._DESIGN_TYPE = "prevalence"
    assert mod._parse_extraction(response, "10.1/x")["groups"][0]["group_id"] == "G1"
    system, user = mod._load_prompt_parts("prevalence", CONFIG, field_flags={"all_outcomes": False})
    prompt = user.format(full_text="T", paper_id="10.1/x", format_note="")
    assert "covid_19 | influenza | none" in prompt
    assert "EXTRACTION SCOPE" not in prompt   # trial block switches do not apply
    assert "prevalence review" in system


# --- run order -----------------------------------------------------------------------

def test_a_prevalence_review_has_its_own_run_order(tmp_path):
    from ber_core import pipeline, projects
    cfg = {"topic": {"name": "Prev Test"}, "review_type": "prevalence"}
    project = projects.Project(slug="prev_test", config_path=tmp_path / "c.yaml",
                               config=cfg, project_dir=tmp_path / "prev_test")
    ids = [s.id for s in pipeline.canonical_steps(project)]
    assert ids == ["1_search", "2_fetch_abstracts", "3_screen_prevalence",
                   "9_pass2_prevalence", "prevalence_verify",
                   "prevalence_link_cohorts", "prevalence_synthesis"]
    run = [s.id for s in pipeline.execution_steps(project, pipeline.canonical_steps(project))]
    # Acquisition, supplement conversion and staging come before pass 2; no pass 1.
    assert run.index("convert_supplements") < run.index("stage_prevalence") \
        < run.index("9_pass2_prevalence")
    assert "8_extract_pass1" not in run and "3_classify_quick" not in run
    with pytest.raises(ValueError):
        pipeline.review_type({"review_type": "diagnostic"})


def test_a_bound_in_words_recorded_as_exact_is_an_error():
    record = _record()
    est = record["estimates"][0]
    est.update(numerator=None, percent=50.0, value_source="verbatim",
               quote="over 50% of the participants experienced problems with breathing")
    assert "value_stated_as_bound" in _codes(pv.validate_record(record, CONFIG))
    est["value_operator"] = ">"
    assert "value_stated_as_bound" not in _codes(pv.validate_record(record, CONFIG))
    # Table markup is not a bound; an escaped "&gt;" is.
    est.update(value_operator="=", quote="Fatigue<br>50% (17)</td><td>39%")
    assert "value_stated_as_bound" not in _codes(pv.validate_record(record, CONFIG))
    est["quote"] = "Fatigue</td><td>&gt;50%</td>"
    assert "value_stated_as_bound" in _codes(pv.validate_record(record, CONFIG))
    # "follow-up to 14%" is not "up to 14%".
    est.update(percent=14.0, quote="decreased from 25.8% at 1-year follow-up to 14.0% at 2 years")
    assert "value_stated_as_bound" not in _codes(pv.validate_record(record, CONFIG))
    # A different number after the bound word is not this estimate's bound.
    est.update(value_operator="=", percent=34.0,
               quote="over 50% had any symptom and 34% had fatigue")
    assert "value_stated_as_bound" not in _codes(pv.validate_record(record, CONFIG))


def test_any_symptom_limited_to_one_kind_and_pooled_groups_are_flagged():
    record = _record()
    est = record["estimates"][0]
    est.update(outcome_domain="any_symptom", outcome_label="At least one ocular symptom")
    assert "any_symptom_names_one_kind" in _codes(pv.validate_record(record, CONFIG), "warning")
    est["outcome_label"] = "Any symptom"
    assert "any_symptom_names_one_kind" not in _codes(pv.validate_record(record, CONFIG), "warning")
    record["groups"][0]["label"] = "All participants (COVID-19 and non-COVID-19 pooled)"
    assert "group_may_pool_unexposed" in _codes(pv.validate_record(record, CONFIG), "warning")
    # Pooling several infections of the one exposure is fine.
    record["groups"][0]["label"] = "First and repeat Omicron infections (pooled)"
    assert "group_may_pool_unexposed" not in _codes(pv.validate_record(record, CONFIG), "warning")
    record["groups"][0]["label"] = "All participants (COVID-19 and non-COVID-19 pooled)"
    # Without a comparison group, "all participants" is just the cohort.
    record["groups"] = record["groups"][:1]
    record["estimates"] = record["estimates"][:1]
    record["contrasts"] = []
    assert "group_may_pool_unexposed" not in _codes(pv.validate_record(record, CONFIG), "warning")
