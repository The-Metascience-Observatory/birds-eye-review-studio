"""Full-text design check (steps/check_prevalence_design.py) and the staging filter."""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

STEPS = Path(__file__).resolve().parents[1] / "steps"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, STEPS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def cd():
    return _load("check_prevalence_design")


@pytest.fixture(scope="module")
def sp():
    return _load("stage_prevalence")


TEXT = ("We enrolled 312 adults with PCR-confirmed SARS-CoV-2 infection and 298 "
        "test-negative controls recruited from the same testing centres. Both groups "
        "completed the same symptom questionnaire at 3, 6 and 12 months.")
QUOTE = "312 adults with PCR-confirmed SARS-CoV-2 infection and 298 test-negative controls"


def _answer(**over):
    base = {"has_comparison_group": True, "comparison_type": "test_negative",
            "same_instrument_both_groups": True, "follow_up": "prospective",
            "n_exposed": "312", "n_comparison": 298, "quote": QUOTE, "note": ""}
    base.update(over)
    return base


def test_quote_match_ignores_case_spacing_and_punctuation(cd):
    assert cd.quote_found("312 adults with PCR–confirmed  sars-cov-2 INFECTION", TEXT)
    assert not cd.quote_found("a matched group of uninfected healthcare workers", TEXT)
    assert not cd.quote_found("controls", TEXT)  # too short to prove anything


def test_verified_comparison_group(cd):
    v = cd.accept(_answer(), TEXT)
    assert v["has_comparison_group"] is True and v["comparison_type"] == "test_negative"
    assert v["n_exposed"] == 312 and v["n_comparison"] == 298
    assert v["same_instrument_both_groups"] is True
    assert cd.is_prospective_controlled(v)


def test_yes_without_a_findable_quote_is_unverified(cd):
    for quote in (None, "", "Controls were matched uninfected community members."):
        v = cd.accept(_answer(quote=quote), TEXT)
        assert v["has_comparison_group"] == "unverified"
        assert not cd.is_prospective_controlled(v)


def test_self_comparison_and_none_are_not_groups(cd):
    v = cd.accept(_answer(comparison_type="pre_infection_self"), TEXT)
    assert v["has_comparison_group"] is False and v["comparison_type"] == "pre_infection_self"
    assert v["n_comparison"] is None
    v = cd.accept(_answer(has_comparison_group=False, comparison_type="none", quote=None), TEXT)
    assert v["has_comparison_group"] is False and not cd.is_prospective_controlled(v)


def test_controlled_but_not_prospective_is_not_staged(cd):
    v = cd.accept(_answer(follow_up="retrospective_records"), TEXT)
    assert v["has_comparison_group"] is True and not cd.is_prospective_controlled(v)


def test_malformed_answers_are_retried(cd):
    assert cd.accept(None, TEXT) is None
    assert cd.accept(_answer(has_comparison_group="yes"), TEXT) is None
    assert cd.accept(_answer(comparison_type="healthy"), TEXT) is None
    assert cd.accept(_answer(follow_up="longitudinal"), TEXT) is None


def test_main_checks_resumes_and_writes(cd, tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    folders = {}
    for doi in ("10.1/a", "10.1/b", "10.1/c"):
        folders[doi] = tmp_path / doi.replace("/", "--")
    calls = []

    def fake_call(prompt, model, label, **kw):
        calls.append(label)
        assert "=== START OF PAPER TEXT" in prompt
        if "10.1/b" in label:
            return {"oops": True}, 0.0
        return _answer(), 0.0

    project = type("P", (), {"config": {"topic": {"name": "t"}}, "data_dir": data,
                             "project_dir": tmp_path, "slug": "t"})()
    monkeypatch.setattr(cd, "use_screening_provider", lambda provider=None: None)
    monkeypatch.setattr(cd, "load_project", lambda path: project)
    monkeypatch.setattr(cd, "_stage_module", lambda: type("S", (), {
        "wanted_dois": staticmethod(lambda d: set(folders))})())
    monkeypatch.setattr(cd.paper_store, "build_index",
                        lambda *a, **k: {cd.paper_store.norm_doi(d): f for d, f in folders.items()
                                         if d != "10.1/c"})
    monkeypatch.setattr(cd, "paper_text", lambda folder, max_chars=0: (TEXT, "md"))
    monkeypatch.setattr(cd, "call_json", fake_call)
    monkeypatch.setattr(cd, "load_prompt_template", lambda name, slug=None: (
        "{topic_name} {paper_id} {title} {source}\n=== START OF PAPER TEXT\n{text}"))

    assert cd.main(["--config", "x.yaml", "--workers", "1"]) == 0
    store = json.loads((data / "prevalence_design_check.json").read_text(encoding="utf-8"))
    assert set(store) == {"10.1/a"}                      # b malformed, c not downloaded
    assert store["10.1/a"]["text_source"] == "md" and store["10.1/a"]["model"]
    assert (data / "prevalence_design_check.csv").exists()

    calls.clear()
    assert cd.main(["--config", "x.yaml", "--workers", "1"]) == 0
    assert calls == ["design 10.1/b"]                    # only the failed one is re-asked


def test_only_dois_missing_file_is_an_error(cd, tmp_path):
    with pytest.raises(SystemExit):
        cd._read_dois(tmp_path / "nope.csv")


# --- staging filter ---------------------------------------------------------------

def test_stage_filter_setting(sp):
    assert sp.stage_filter({}) == "all"
    assert sp.stage_filter({"prevalence": {"stage_filter": "prospective_controlled"}}) \
        == "prospective_controlled"
    with pytest.raises(SystemExit):
        sp.stage_filter({"prevalence": {"stage_filter": "controlled"}})


def test_filter_verdicts(sp):
    exposures = {"10.1/covid": "covid_19", "10.1/flu": "influenza", "10.1/new": "covid_19",
                 "10.1/unc": "covid_19", "10.1/retro": "covid_19", "10.1/forced": "covid_19"}
    good = {"has_comparison_group": True, "follow_up": "prospective"}
    checks = {"10.1/covid": good,
              "10.1/unc": {"has_comparison_group": "unverified", "follow_up": "prospective"},
              "10.1/retro": {"has_comparison_group": True, "follow_up": "retrospective_records"},
              "10.1/forced": {"has_comparison_group": False, "follow_up": "unclear"}}
    forced = {"10.1/forced"}
    verdict = lambda d: sp.filter_verdict(d, exposures, checks, forced)  # noqa: E731
    assert verdict("10.1/covid") == "prospective_controlled"
    assert verdict("10.1/flu") == "other_infection"       # kept whatever its design
    assert verdict("10.1/new") == "waiting"               # no design check yet
    assert verdict("10.1/unc") == "set_aside"             # unquoted "yes" is not a yes
    assert verdict("10.1/retro") == "set_aside"
    assert verdict("10.1/forced") == "forced"


def test_corrupt_design_check_file_is_not_read_as_empty(sp, tmp_path):
    (tmp_path / "prevalence_design_check.json").write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(SystemExit):
        sp._design_checks(tmp_path)
    (tmp_path / "prevalence_design_check.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        sp._design_checks(tmp_path)
