"""A browsable map of a review's studies, clustered by the treatment they test.

Three steps, all cached under ``projects/<slug>/trial_map/`` so a later refresh
keeps the same map and only files what is new:

1. ``taxonomy``  One model call reads every distinct treatment-arm name and
                 proposes domains (broad kinds of treatment) and clusters
                 (specific treatments). Written once; never regenerated unless
                 asked, so cluster ids and positions stay stable across releases.
2. ``assign``    Treatment names are filed into those clusters in batches. Only
                 names not already filed are sent.
3. ``layout``    Deterministic, no model: each cluster is a disc of dots laid out
                 as a sunflower spiral, oldest study at the centre, so the disc
                 grows outward as years are added. Clusters are packed inside
                 their domain and domains are packed on the canvas.

``build_map`` joins the three into ``data/trial_map.json`` for the bundle.
"""
from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone

from ber_core import scientific
from ber_core.evidence import norm_doi

CONTROL_ARM_TYPES = {"control", "placebo", "sham", "usual_care", "active_comparator",
                     "waitlist", "unexposed", "healthy_control", "historical_control",
                     "pre_treatment", "comparator"}
NOT_A_CLUSTER = ("control", "unclear")
GOLDEN_ANGLE = math.pi * (3.0 - math.sqrt(5.0))
DOT_SPACING = 9.0          # centre-to-centre distance between neighbouring dots
CLUSTER_GAP = 30.0         # room for a two-line label under each disc
DOMAIN_GAP = 62.0          # room for the domain's name above its circle
CANVAS_STRETCH = 1.7       # domains spread wider than tall, to suit a page
MARGIN = 56.0
_ID = re.compile(r"[^a-z0-9]+")


def clean_id(value) -> str:
    return _ID.sub("-", str(value or "").strip().lower()).strip("-")[:60]


def base_id(paper_id) -> str:
    return norm_doi(str(paper_id or "").split("#")[0])


# --- what each study tests ---------------------------------------------------

def treatment_names(record: dict) -> list[str]:
    """Distinct names of a record's treatment arms (canonical name where known)."""
    names = []
    for arm in (record.get("study_design") or {}).get("arms") or []:
        if not isinstance(arm, dict):
            continue
        if str(arm.get("type") or "").strip().lower() in CONTROL_ARM_TYPES:
            continue
        name = str(arm.get("intervention_canonical") or arm.get("intervention_name") or "").strip()
        if name and name not in names:
            names.append(name)
    return names


def studies_from_feed(records) -> dict[str, dict]:
    """``{paper id: study}``; several ``#arm`` records of one paper are merged."""
    studies: dict[str, dict] = {}
    for record in records:
        key = base_id(record.get("paper_id"))
        if not key:
            continue
        study = studies.setdefault(key, {"names": [], "record": record})
        for name in treatment_names(record):
            if name not in study["names"]:
                study["names"].append(name)
    return studies


def name_counts(studies: dict[str, dict]) -> Counter:
    return Counter(name for study in studies.values() for name in study["names"])


# --- taxonomy ------------------------------------------------------------------

def clean_taxonomy(raw: dict) -> dict:
    """Validate a model-proposed taxonomy; ids are slugged and made unique."""
    domains, used = [], set()
    for domain in (raw or {}).get("domains") or []:
        if not isinstance(domain, dict) or not str(domain.get("label") or "").strip():
            continue
        clusters = []
        for cluster in domain.get("clusters") or []:
            if not isinstance(cluster, dict) or not str(cluster.get("label") or "").strip():
                continue
            cid = clean_id(cluster.get("id") or cluster["label"])
            if not cid or cid in used or cid in NOT_A_CLUSTER:
                continue
            used.add(cid)
            clusters.append({"id": cid, "label": str(cluster["label"]).strip()[:60],
                             "description": str(cluster.get("description") or "").strip()[:240]})
        if clusters:
            domains.append({"id": clean_id(domain.get("id") or domain["label"]),
                            "label": str(domain["label"]).strip()[:60],
                            "description": str(domain.get("description") or "").strip()[:240],
                            "clusters": clusters})
    if not domains:
        raise ValueError("Taxonomy has no usable domains")
    return {"domains": domains}


def cluster_index(taxonomy: dict) -> dict[str, dict]:
    return {c["id"]: {**c, "domain": d["id"]} for d in taxonomy["domains"] for c in d["clusters"]}


def clusters_prompt(taxonomy: dict) -> str:
    lines = []
    for domain in taxonomy["domains"]:
        lines.append(f"## {domain['label']}")
        lines += [f"{c['id']}: {c['label']} - {c['description']}" for c in domain["clusters"]]
    return "\n".join(lines)


def clean_assignments(raw: dict, numbered: dict[str, str], valid: set[str]) -> dict[str, str]:
    """``{name: cluster id | 'control' | 'unclear'}`` for the answers that are usable."""
    out = {}
    for number, cluster in ((raw or {}).get("assignments") or {}).items():
        name = numbered.get(str(number))
        cluster = clean_id(cluster)
        if name and (cluster in valid or cluster in NOT_A_CLUSTER):
            out[name] = cluster
    return out


def study_clusters(names: list[str], assignments: dict[str, str]) -> list[str]:
    """A study's clusters, most-used first (ties keep arm order); controls dropped."""
    counts = Counter(assignments.get(n) for n in names)
    ordered = []
    for name in names:
        cluster = assignments.get(name)
        if cluster and cluster not in NOT_A_CLUSTER and cluster not in ordered:
            ordered.append(cluster)
    return sorted(ordered, key=lambda c: -counts[c])


# --- layout --------------------------------------------------------------------

def spiral(count: int, spacing: float = DOT_SPACING) -> list[tuple[float, float]]:
    """Sunflower positions for ``count`` dots; index 0 is the centre."""
    scale = spacing * 0.62
    return [(scale * math.sqrt(i + 0.5) * math.cos(i * GOLDEN_ANGLE),
             scale * math.sqrt(i + 0.5) * math.sin(i * GOLDEN_ANGLE)) for i in range(count)]


def disc_radius(count: int, spacing: float = DOT_SPACING) -> float:
    return spacing * 0.62 * math.sqrt(max(count, 1) + 0.5) + spacing * 0.6


def pack(radii: list[float], gap: float, stretch: float = 1.0) -> list[tuple[float, float]]:
    """Greedy circle packing: each circle goes to the free spot nearest the centre.

    Input order is the placement order (give the largest first). Deterministic.
    ``stretch`` > 1 counts horizontal distance for less, so the packing grows
    wider than tall.
    """
    placed: list[tuple[float, float, float]] = []
    for radius in radii:
        if not placed:
            placed.append((0.0, 0.0, radius))
            continue
        best = None
        for (px, py, pr) in placed:
            reach = pr + radius + gap
            for step in range(48):
                angle = step * (2 * math.pi / 48)
                x, y = px + reach * math.cos(angle), py + reach * math.sin(angle)
                if any(math.hypot(x - qx, y - qy) < qr + radius + gap - 1e-6
                       for (qx, qy, qr) in placed):
                    continue
                score = math.hypot(x / stretch, y)
                if best is None or score < best[0] - 1e-9:
                    best = (score, x, y)
        placed.append((best[1], best[2], radius))
    return [(x, y) for x, y, _ in placed]


def enclosing(points: list[tuple[float, float]], radii: list[float]) -> tuple[float, float, float]:
    """A circle (cx, cy, r) covering all the given circles (centroid-based, not minimal)."""
    weight = sum(r * r for r in radii) or 1.0
    cx = sum(x * r * r for (x, _), r in zip(points, radii)) / weight
    cy = sum(y * r * r for (_, y), r in zip(points, radii)) / weight
    return cx, cy, max(math.hypot(x - cx, y - cy) + r for (x, y), r in zip(points, radii))


def layout(taxonomy: dict, members: dict[str, list[str]]) -> dict:
    """Positions for every cluster and study. ``members[cluster]`` is ordered oldest first."""
    domains = []
    for domain in taxonomy["domains"]:
        clusters = [c for c in domain["clusters"] if members.get(c["id"])]
        clusters.sort(key=lambda c: (-len(members[c["id"]]), c["id"]))
        if not clusters:
            continue
        radii = [disc_radius(len(members[c["id"]])) for c in clusters]
        centres = pack(radii, CLUSTER_GAP)
        cx, cy, radius = enclosing(centres, radii)
        domains.append({"domain": domain, "clusters": clusters, "radii": radii,
                        "centres": [(x - cx, y - cy) for x, y in centres], "radius": radius})
    domains.sort(key=lambda d: (-d["radius"], d["domain"]["id"]))
    domain_centres = pack([d["radius"] for d in domains], DOMAIN_GAP, CANVAS_STRETCH)
    out_domains, out_clusters, positions = [], [], {}
    for entry, (dx, dy) in zip(domains, domain_centres):
        out_domains.append({"id": entry["domain"]["id"], "label": entry["domain"]["label"],
                            "description": entry["domain"]["description"],
                            "x": dx, "y": dy, "r": entry["radius"]})
        for cluster, (cx, cy), radius in zip(entry["clusters"], entry["centres"], entry["radii"]):
            ids = members[cluster["id"]]
            out_clusters.append({"id": cluster["id"], "label": cluster["label"],
                                 "description": cluster["description"],
                                 "domain": entry["domain"]["id"],
                                 "x": dx + cx, "y": dy + cy, "r": radius, "n": len(ids)})
            for paper_id, (sx, sy) in zip(ids, spiral(len(ids))):
                positions[paper_id] = (dx + cx + sx, dy + cy + sy)
    # Shift into a positive viewBox with a margin.
    xs = [d["x"] - d["r"] for d in out_domains] or [0.0]
    ys = [d["y"] - d["r"] for d in out_domains] or [0.0]
    ox, oy = min(xs) - MARGIN, min(ys) - MARGIN
    for item in out_domains + out_clusters:
        item["x"], item["y"], item["r"] = (round(item["x"] - ox, 1), round(item["y"] - oy, 1),
                                           round(item["r"], 1))
    positions = {k: (round(x - ox, 1), round(y - oy, 1)) for k, (x, y) in positions.items()}
    width = max((d["x"] + d["r"] for d in out_domains), default=0) + MARGIN
    height = max((d["y"] + d["r"] for d in out_domains), default=0) + MARGIN
    return {"width": round(width, 1), "height": round(height, 1), "domains": out_domains,
            "clusters": out_clusters, "positions": positions}


# --- the bundle file -----------------------------------------------------------

def _year(record: dict):
    try:
        year = int(str(record.get("year") or "")[:4])
    except ValueError:
        return None
    return year if 1900 < year < 2100 else None


def _n(record: dict):
    sizes = record.get("sample_sizes") or {}
    for key in ("n_randomized_total", "n_enrolled_total", "n_analyzed_total"):
        try:
            value = float(sizes.get(key))
        except (TypeError, ValueError):
            continue
        if value > 0:
            return int(value)
    return None


def build_map(studies: dict[str, dict], taxonomy: dict, assignments: dict[str, str],
              *, slug: str) -> dict:
    """Join studies, taxonomy and assignments into the positioned map."""
    index = cluster_index(taxonomy)
    members, rows, unplaced = defaultdict(list), {}, []
    for key, study in studies.items():
        clusters = [c for c in study_clusters(study["names"], assignments) if c in index]
        record = study["record"]
        row = {"id": key, "title": str(record.get("title") or "")[:300],
               "year": _year(record), "n": _n(record), "design": scientific.design(record),
               "treatments": study["names"][:6], "clusters": clusters}
        if not clusters:
            unplaced.append(row)
            continue
        rows[key] = row
        members[clusters[0]].append(key)
    for cluster, ids in members.items():  # oldest at the centre; stable for ties
        ids.sort(key=lambda k: (rows[k]["year"] or 9999, k))
    placed = layout(taxonomy, members)
    for key, (x, y) in placed["positions"].items():
        rows[key].update(x=x, y=y, cluster=rows[key]["clusters"][0],
                         domain=index[rows[key]["clusters"][0]]["domain"])
    return {"version": 1, "review": slug,
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "width": placed["width"], "height": placed["height"],
            "domains": placed["domains"], "clusters": placed["clusters"],
            "studies": [rows[k] for k in sorted(rows)],
            "unplaced": sorted(r["id"] for r in unplaced)}


def numbered_names(names: list[str]) -> tuple[dict[str, str], str]:
    numbered = {str(i): name for i, name in enumerate(names, 1)}
    return numbered, "\n".join(f"{i}. {name}" for i, name in numbered.items())


def names_block(counts: Counter) -> str:
    return "\n".join(f"{name}  ({count})" for name, count in counts.most_common())


def dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, indent=1)
