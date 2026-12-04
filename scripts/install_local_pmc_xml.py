#!/usr/bin/env python3
"""Install publisher JATS XML from a LOCAL PMC open-access mirror into the store.

Europe PMC's REST API is the main source of structured full text during
``download_pdfs.py``, and when it is slow or returning 503s a batch crawls. The
same JATS is often already on disk in a local mirror of NCBI's
``s3://pmc-oa-opendata/`` bucket, laid out per article::

    <mirror>/PMC12/PMC1234/PMC12345678.<version>/PMC12345678.<version>.xml
    <mirror>/PMC12/PMC1234/PMC12345678.<version>/PMC12345678.<version>.metadata.json

This tool READS that mirror (it never writes into it):

1. maps each DOI to a PMCID with NCBI's ID Converter (cached in
   ``data/pmcid_map.csv``; DOIs it has no PMCID for are cached too);
2. for each paper that has no structured text yet, takes the latest mirrored
   version's XML and checks it: the article's DOI must match and it must carry
   a ``<body>`` (scanned or abstract-only records are skipped);
3. copies it into the paper's folder as ``<stem>.xml`` (creating the folder
   under its ``classifications.csv`` article type if needed), with a small
   ``<stem>.local_xml.json`` note of where it came from.

Run it BEFORE ``download_pdfs.py``: the download then sees the structured class
as satisfied and goes to the network only for PDFs. Do not run it while a
download over the same DOIs is in progress. Dry run unless ``--execute``.

    python scripts/install_local_pmc_xml.py --config configs/x.yaml \\
        --only-dois projects/x/data/wave_dois.csv --mirror /path/to/pmc_oa --execute
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import json
import os
import re
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR))

from ber_core import paper_store  # noqa: E402
from ber_core.environment import load_local_env  # noqa: E402
from ber_core.identity import canonical_doi  # noqa: E402
from ber_core.pipeline import load_project  # noqa: E402

load_local_env(BASE_DIR / ".env.local", override=False)

IDCONV_URL = "https://pmc.ncbi.nlm.nih.gov/tools/idconv/api/v1/articles/"
MAP_FIELDS = ("doi", "pmcid", "checked_at")
_STRUCTURED_SUFFIXES = (".xml", ".fulltext.html")


def read_dois(path: Path) -> list[str]:
    if not path.exists():
        raise SystemExit(f"--only-dois file not found: {path}")
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    if rows and rows[0] and rows[0][0].strip().lower() == "doi":
        rows = rows[1:]
    return list(dict.fromkeys(canonical_doi(r[0]) for r in rows if r and r[0].strip()))


def load_map(path: Path) -> dict[str, str]:
    """DOI -> PMCID ('' = checked, none)."""
    if not path.exists():
        return {}
    with open(path, newline="", encoding="utf-8") as f:
        return {canonical_doi(r["doi"]): r.get("pmcid") or "" for r in csv.DictReader(f)}


def save_map(path: Path, mapping: dict[str, str]) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    tmp = path.with_suffix(".csv.tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(MAP_FIELDS)
        for doi in sorted(mapping):
            w.writerow([doi, mapping[doi], stamp])
    os.replace(tmp, path)


def idconv(dois: list[str], batch: int = 100, delay: float = 0.35) -> dict[str, str]:
    """Map DOIs to PMCIDs with NCBI's ID Converter. Unknown DOIs map to ''."""
    import requests
    out: dict[str, str] = {}
    params_base = {"format": "json", "tool": "birds_eye_review"}
    if os.environ.get("EMAIL"):
        params_base["email"] = os.environ["EMAIL"]
    for i in range(0, len(dois), batch):
        chunk = dois[i:i + batch]
        params = dict(params_base, ids=",".join(chunk), idtype="doi")
        for attempt in range(4):
            try:
                r = requests.get(IDCONV_URL, params=params, timeout=60)
                if r.status_code == 200:
                    break
            except requests.RequestException:
                pass
            time.sleep(2 ** attempt)
        else:
            print(f"  idconv batch {i // batch} failed; left for the next run", file=sys.stderr)
            continue
        found = {}
        for rec in (r.json() or {}).get("records") or []:
            doi = canonical_doi(rec.get("doi") or rec.get("requested-id") or "")
            if doi and rec.get("pmcid"):
                found[doi] = rec["pmcid"]
        for doi in chunk:
            out[doi] = found.get(doi, "")
        if (i // batch) % 10 == 0:
            print(f"  idconv {min(i + batch, len(dois))}/{len(dois)}", file=sys.stderr)
        time.sleep(delay)
    return out


def mirror_article(mirror: Path, pmcid: str) -> Path | None:
    """The latest mirrored version's folder for a PMCID, or None."""
    digits = pmcid.upper().removeprefix("PMC")
    shard = mirror / f"PMC{digits[:2]}" / f"PMC{digits[:4]}"
    if not shard.is_dir():
        return None
    versions = []
    for p in shard.glob(f"PMC{digits}.*"):
        tail = p.name.rsplit(".", 1)[-1]
        if p.is_dir() and tail.isdigit():
            versions.append((int(tail), p))
    return max(versions)[1] if versions else None


_DOI_RE = re.compile(rb'<article-id[^>]*pub-id-type="doi"[^>]*>\s*([^<\s]+)\s*</article-id>')


def check_xml(path: Path, doi: str) -> str | None:
    """None if the XML is usable for *doi*, else the reason it is not."""
    data = path.read_bytes()
    m = _DOI_RE.search(data)
    if m:
        found = m.group(1).decode("utf-8", "replace")
        if (canonical_doi(found) or found.lower()) != (canonical_doi(doi) or doi.lower()):
            return f"doi mismatch ({found})"
    if b"<body" not in data:
        return "no body (abstract-only or scanned)"
    return None


def has_structured(folder: Path | None) -> bool:
    return folder is not None and any(
        p.name.endswith(_STRUCTURED_SUFFIXES) for p in folder.iterdir() if p.is_file())


def article_types(data_dir: Path) -> dict[str, str]:
    path = data_dir / "classifications.csv"
    if not path.exists():
        return {}
    with open(path, newline="", encoding="utf-8") as f:
        return {canonical_doi(r["doi"]): (r.get("article_type") or "").strip()
                for r in csv.DictReader(f) if r.get("doi")}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", required=True)
    ap.add_argument("--only-dois", required=True, help="CSV of DOIs (first column)")
    ap.add_argument("--mirror", default=os.environ.get("BER_PMC_OA_MIRROR"),
                    help="local pmc-oa-opendata mirror root (or BER_PMC_OA_MIRROR)")
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--recheck", action="store_true",
                    help="re-ask the ID Converter for DOIs cached with no PMCID")
    args = ap.parse_args(argv)
    if not args.mirror:
        raise SystemExit("--mirror (or BER_PMC_OA_MIRROR) is required")
    mirror = Path(args.mirror)
    if not mirror.is_dir():
        raise SystemExit(f"mirror not found: {mirror}")

    project = load_project(args.config)
    cfg = project.config
    root = paper_store._root(project.project_dir, None, cfg)
    dois = read_dois(Path(args.only_dois))
    index = paper_store.build_index(project.project_dir, config=cfg)
    todo = [d for d in dois if not has_structured(index.get(paper_store.norm_doi(d)))]
    print(f"DOIs: {len(dois)}  already have structured text: {len(dois) - len(todo)}  "
          f"to look up: {len(todo)}", file=sys.stderr)

    map_path = project.data_dir / "pmcid_map.csv"
    mapping = load_map(map_path)
    ask = [d for d in todo if d not in mapping or (args.recheck and not mapping[d])]
    if ask:
        mapping.update(idconv(ask))
        save_map(map_path, mapping)

    types = article_types(project.data_dir)
    counts = {"no_pmcid": 0, "not_in_mirror": 0, "no_xml": 0, "rejected": 0, "installed": 0}
    rejected = []
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # Only a real install needs the store lock; a dry run can measure coverage
    # while a download is still running.
    lock = (paper_store.store_lock(root, exclusive=True, timeout=60) if args.execute
            else contextlib.nullcontext())
    with lock as held:
        if held is False:
            raise SystemExit("paper store is busy (a download or conversion holds it); "
                             "nothing installed, run again when it is free")
        for doi in todo:
            pmcid = mapping.get(doi, "")
            if not pmcid:
                counts["no_pmcid"] += 1
                continue
            art = mirror_article(mirror, pmcid)
            if art is None:
                counts["not_in_mirror"] += 1
                continue
            src = art / f"{art.name}.xml"
            if not src.is_file():
                counts["no_xml"] += 1
                continue
            reason = check_xml(src, doi)
            if reason:
                counts["rejected"] += 1
                rejected.append((doi, pmcid, reason))
                continue
            counts["installed"] += 1
            if not args.execute:
                continue
            folder = paper_store.ensure_paper_dir(project.project_dir, doi, types.get(doi),
                                                  index=index, config=cfg)
            index[paper_store.norm_doi(doi)] = folder
            dest = folder / f"{folder.name}.xml"
            tmp = dest.with_suffix(".xml.part")
            shutil.copyfile(src, tmp)
            os.replace(tmp, dest)
            note = {"source": "local_pmc_oa_mirror", "pmcid": pmcid, "version": art.name,
                    "mirror_path": str(src.relative_to(mirror)), "installed_at": stamp}
            (folder / f"{folder.name}.local_xml.json").write_text(
                json.dumps(note, indent=1) + "\n", encoding="utf-8")

    if args.execute:
        fixed = paper_store.relink_buckets(project.project_dir, config=cfg)
        if fixed:
            print(f"Re-pointed {fixed} bucket link(s)", file=sys.stderr)
    for doi, pmcid, reason in rejected[:15]:
        print(f"  skipped {doi} ({pmcid}): {reason}", file=sys.stderr)
    verb = "installed" if args.execute else "would install"
    print(f"{verb} {counts['installed']}; no PMCID {counts['no_pmcid']}, "
          f"PMCID not in mirror {counts['not_in_mirror']}, mirror has no XML "
          f"{counts['no_xml']}, rejected {counts['rejected']}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
