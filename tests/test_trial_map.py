"""Treatment map: what a study tests, taxonomy hygiene, and a layout that never overlaps."""
from __future__ import annotations

import json
import math

import pytest

from ber_core import trial_map as tm


def _record(pid, year, *arms, n=40):
    return {"paper_id": pid, "year": year, "title": "T " + pid,
            "sample_sizes": {"n_randomized_total": n},
            "study_design": {"design_type": "RCT", "arms": [
                {"type": kind, "intervention_name": name, **({"intervention_canonical": canon} if canon else {})}
                for kind, name, canon in arms]}}


TAXONOMY = {"domains": [
    {"id": "Oxygen", "label": "Oxygen therapies", "description": "d", "clusters": [
        {"id": "Hyperbaric Oxygen!", "label": "Hyperbaric oxygen", "description": "c"},
        {"id": "other-oxygen", "label": "Other oxygen therapies", "description": "c"}]},
    {"id": "rehab", "label": "Rehabilitation", "description": "d", "clusters": [
        {"id": "pulmonary-rehab", "label": "Pulmonary rehabilitation", "description": "c"},
        {"id": "control", "label": "Controls", "description": "not allowed"},
        {"id": "pulmonary-rehab", "label": "Duplicate id", "description": "dropped"}]},
    {"id": "empty", "label": "", "clusters": []}]}


def test_treatment_names_skip_controls_and_prefer_canonical_names():
    record = _record("10.1/a", 2022, ("intervention", "HBOT 2.4 ATA", "Hyperbaric Oxygen Therapy"),
                     ("sham", "Sham HBOT", None), ("intervention", "HBOT 2.4 ATA", "Hyperbaric Oxygen Therapy"),
                     ("usual_care", "Usual care", None), ("intervention", "Breathing exercises", None))
    assert tm.treatment_names(record) == ["Hyperbaric Oxygen Therapy", "Breathing exercises"]


def test_arm_records_of_one_paper_are_merged():
    studies = tm.studies_from_feed([
        _record("10.1/A#arm1", 2022, ("intervention", "X", None)),
        _record("10.1/a#arm2", 2022, ("intervention", "Y", None))])
    assert list(studies) == ["10.1/a"] and studies["10.1/a"]["names"] == ["X", "Y"]


def test_taxonomy_ids_are_slugged_unique_and_never_reserved():
    taxonomy = tm.clean_taxonomy(TAXONOMY)
    ids = [c["id"] for d in taxonomy["domains"] for c in d["clusters"]]
    assert ids == ["hyperbaric-oxygen", "other-oxygen", "pulmonary-rehab"]
    assert [d["id"] for d in taxonomy["domains"]] == ["oxygen", "rehab"]
    with pytest.raises(ValueError):
        tm.clean_taxonomy({"domains": [{"label": "x", "clusters": []}]})


def test_assignments_keep_only_known_clusters_and_the_two_sentinels():
    numbered = {"1": "HBOT", "2": "Placebo", "3": "Mystery", "4": "Made up"}
    raw = {"assignments": {"1": "Hyperbaric-Oxygen", "2": "control", "3": "unclear",
                           "4": "not-a-cluster", "9": "other-oxygen"}}
    assert tm.clean_assignments(raw, numbered, {"hyperbaric-oxygen", "other-oxygen"}) == {
        "HBOT": "hyperbaric-oxygen", "Placebo": "control", "Mystery": "unclear"}


def test_a_study_sits_in_its_most_used_cluster():
    assignments = {"A": "x", "B": "y", "C": "y", "P": "control"}
    assert tm.study_clusters(["A", "B", "C", "P"], assignments) == ["y", "x"]
    assert tm.study_clusters(["P"], assignments) == []


def test_packing_never_overlaps_and_is_deterministic():
    radii = [60, 45, 45, 30, 30, 30, 18, 18, 12, 12, 12, 9]
    centres = tm.pack(radii, gap=10)
    assert centres == tm.pack(radii, gap=10)
    for i in range(len(radii)):
        for j in range(i):
            distance = math.dist(centres[i], centres[j])
            assert distance >= radii[i] + radii[j] + 10 - 1e-6


def test_spiral_dots_keep_their_spacing_and_stay_inside_the_disc():
    points = tm.spiral(200)
    assert min(math.dist(points[i], points[j]) for i in range(200) for j in range(i)) > tm.DOT_SPACING * 0.5
    assert max(math.hypot(x, y) for x, y in points) < tm.disc_radius(200)


def test_build_map_places_oldest_study_at_the_cluster_centre():
    records = [_record(f"10.1/h{i}", 2020 + i, ("intervention", "HBOT", None)) for i in range(5)]
    records += [_record("10.1/p1", 2023, ("intervention", "PR", None)),
                _record("10.1/none", 2023, ("placebo", "Placebo", None)),
                _record("10.1/odd", 2023, ("intervention", "Unfiled thing", None))]
    taxonomy = tm.clean_taxonomy(TAXONOMY)
    assignments = {"HBOT": "hyperbaric-oxygen", "PR": "pulmonary-rehab"}
    result = tm.build_map(tm.studies_from_feed(records), taxonomy, assignments, slug="t")
    assert result["unplaced"] == ["10.1/none", "10.1/odd"]
    clusters = {c["id"]: c for c in result["clusters"]}
    assert set(clusters) == {"hyperbaric-oxygen", "pulmonary-rehab"}  # empty clusters are not drawn
    studies = {s["id"]: s for s in result["studies"]}
    hub = clusters["hyperbaric-oxygen"]
    by_distance = sorted((math.dist((s["x"], s["y"]), (hub["x"], hub["y"])), s["year"])
                         for s in studies.values() if s["cluster"] == "hyperbaric-oxygen")
    assert [year for _, year in by_distance] == [2020, 2021, 2022, 2023, 2024]
    for study in studies.values():
        cluster = clusters[study["cluster"]]
        assert math.dist((study["x"], study["y"]), (cluster["x"], cluster["y"])) <= cluster["r"]
        assert 0 <= study["x"] <= result["width"] and 0 <= study["y"] <= result["height"]
    assert studies["10.1/p1"]["domain"] == "rehab" and studies["10.1/p1"]["n"] == 40
    json.dumps(result)
