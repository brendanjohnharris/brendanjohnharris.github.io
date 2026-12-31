#!/usr/bin/env python3
"""Fetch publications from ORCID and enrich with Crossref + OpenAlex.

Writes data/publications.yaml. Intended to run in CI.

The existing data/publications.yaml is the fallback when a service is down:
entries keep their previous details, and no entry is written without a title
and authors.

Code links are pulled automatically from the CV bibliography
(CurriculumVitae/theBibliography.bib): any entry with a `url = {github.com/...}`
flows through to its DOI's `code` field.

Manual overrides live in data/publications_overrides.yaml, keyed by DOI:
  "10.1103/physrevx.14.031021":
    featured: true
    skip: false
    pdf: "https://..."
    news: "https://..."
    add: true   # include although ORCID does not list it
    video: "https://..."
"""
from __future__ import annotations
import os
import re
import sys
import time
import unicodedata
from pathlib import Path
from urllib.parse import quote, urlsplit

import requests
import yaml
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

ORCID = os.environ.get("ORCID_ID", "0000-0003-3412-4186")
CONTACT = os.environ.get("CONTACT_EMAIL", "brendan.harris@sydney.edu.au")
HEADERS = {"User-Agent": f"brendanjohnharris.github.io (mailto:{CONTACT})"}

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "publications.yaml"
OVERRIDES_FILE = ROOT / "data" / "publications_overrides.yaml"
BIB_FILE = ROOT / "CurriculumVitae" / "theBibliography.bib"

SESSION = requests.Session()
SESSION.headers.update(HEADERS)
SESSION.mount("https://", HTTPAdapter(max_retries=Retry(
    total=3, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504),
    respect_retry_after_header=False,  # could stall the build
)))
DOWN: set[str] = set()  # hosts that failed; not tried again in this run


def warn(msg: str) -> None:
    prefix = "::warning::" if os.environ.get("GITHUB_ACTIONS") else "warning: "  # CI shows these on the run page
    print(prefix + msg, file=sys.stderr)


def get_json(url: str, **kwargs) -> dict | None:
    """Returns {} if the service has no record (404), or None if the service is down."""
    host = urlsplit(url).netloc
    if host in DOWN:
        return None
    try:
        r = SESSION.get(url, timeout=15, **kwargs)
        if r.status_code == 404:
            return {}
        r.raise_for_status()
        return r.json() or {}
    except (requests.RequestException, ValueError) as e:
        warn(f"{host} failed, using previous data: {e}")
        DOWN.add(host)
        return None


def parse_bib_code_urls(path: Path) -> dict[str, str]:
    """Returns {lowercase_doi: github_url} from the CV .bib file's `url` field."""
    if not path.exists():
        return {}
    text = path.read_text(errors="ignore")
    out: dict[str, str] = {}
    for entry in re.split(r"(?m)^@", text):
        if not entry.strip():
            continue
        doi_m = re.search(r"doi\s*=\s*\{([^}]+)\}", entry)
        url_m = re.search(r"(?<!eprint)url\s*=\s*\{([^}]+)\}", entry)
        if not (doi_m and url_m):
            continue
        url = url_m.group(1).strip()
        if "github.com" not in url.lower():
            continue
        doi = doi_m.group(1).strip().lower()
        out[doi] = url
    return out


def fetch_orcid_dois(orcid: str) -> list[str]:
    """Returns [] if ORCID is down."""
    data = get_json(f"https://pub.orcid.org/v3.0/{orcid}/works", headers={"Accept": "application/json"}) or {}
    dois: list[str] = []
    seen: set[str] = set()
    for group in data.get("group", []):
        group_dois = [
            eid.get("external-id-value", "").lower().strip()
            for eid in group.get("external-ids", {}).get("external-id", [])
            if eid.get("external-id-type") == "doi"
        ]
        group_dois = [d for d in group_dois if d]
        if not group_dois:
            continue
        # Prefer the journal DOI over a preprint DOI when both are listed in a group.
        primary = next((d for d in group_dois if not d.startswith("10.1101/")), group_dois[0])
        if primary not in seen:
            seen.add(primary)
            dois.append(primary)
    return dois


def crossref_meta(doi: str) -> dict | None:
    data = get_json(f"https://api.crossref.org/works/{quote(doi, safe='/')}")
    return None if data is None else data.get("message", {})


def openalex_meta(doi: str) -> dict | None:
    return get_json(f"https://api.openalex.org/works/doi:{doi}")


def semantic_scholar_meta(doi: str) -> dict | None:
    return get_json(f"https://api.semanticscholar.org/graph/v1/paper/DOI:{doi}", params={"fields": "citationCount"})


def format_authors(crossref: dict, openalex: dict) -> str:
    cr_authors = crossref.get("author") or []
    if cr_authors:
        parts = []
        for a in cr_authors:
            given = a.get("given", "").strip()
            family = a.get("family", "").strip()
            if given and family:
                parts.append(f"{given} {family}")
            elif family:
                parts.append(family)
        return unicodedata.normalize("NFKC", ", ".join(parts))
    oa_authors = openalex.get("authorships") or []
    return ", ".join(a.get("author", {}).get("display_name", "") for a in oa_authors).strip(", ")


def format_venue(crossref: dict, openalex: dict) -> str:
    doi = (openalex.get("doi") or "").lower()
    if "/arxiv." in doi:  # DataCite DOI; no Crossref record
        return "arXiv:" + doi.split("/arxiv.", 1)[1]
    container = crossref.get("container-title") or []
    name = container[0] if container else ""
    volume = crossref.get("volume", "")
    pages, article = crossref.get("page", ""), crossref.get("article-number", "")
    loc = f"pp. {pages}" if pages else f"art. {article}" if article else ""  # most journals now use article numbers
    bits = [b for b in [name, f"vol. {volume}" if volume else "", loc] if b]
    if bits:
        return ", ".join(bits)
    src = openalex.get("primary_location", {}).get("source") or {}
    return src.get("display_name", "") or ""


def is_preprint(crossref: dict, openalex: dict) -> bool:
    if (crossref.get("type") or "").lower() == "posted-content":
        return True
    return (openalex.get("type") or "").lower() == "preprint"


def bibliographic_fields(doi: str, cr: dict, oa: dict) -> dict:
    title_list = cr.get("title") or []
    issued = (cr.get("issued") or {}).get("date-parts") or [[None]]
    date = issued[0] if issued[0] and issued[0][0] else \
        [int(x) for x in (oa.get("publication_date") or "0").split("-")]
    year = date[0] or oa.get("publication_year")
    return {
        "doi": doi,
        "title": (title_list[0] if title_list else oa.get("title") or "").strip(),
        "authors": format_authors(cr, oa),
        "venue": format_venue(cr, oa),
        "year": str(year) if year else "",
        "date": "-".join(f"{x:02d}" for x in (date + [0, 0])[:3]),  # for sorting; Crossref may omit month and day
        "url": f"https://doi.org/{doi}",
        "tag": "preprint" if is_preprint(cr, oa) else "article",
    }


def main() -> int:
    previous = {e["doi"]: e for e in (yaml.safe_load(OUT.read_text()) or [])} if OUT.exists() else {}
    overrides: dict = {}
    if OVERRIDES_FILE.exists():
        overrides = yaml.safe_load(OVERRIDES_FILE.read_text()) or {}

    bib_code = parse_bib_code_urls(BIB_FILE)
    print(f"bib code links: {len(bib_code)} entries", file=sys.stderr)

    print(f"fetching ORCID works for {ORCID} ...", file=sys.stderr)
    dois = fetch_orcid_dois(ORCID) or list(previous)
    dois += [d for d, ov in overrides.items() if (ov or {}).get("add") and d not in dois]  # not (yet) on ORCID
    print(f"  {len(dois)} DOIs", file=sys.stderr)

    entries = []
    for doi in dois:
        ov = overrides.get(doi, {}) or {}
        if ov.get("skip"):
            print(f"  skip {doi}", file=sys.stderr)
            continue
        print(f"  enrich {doi}", file=sys.stderr)
        prev = previous.get(doi, {})
        cr = crossref_meta(doi)
        time.sleep(0.2)
        oa = openalex_meta(doi)
        time.sleep(0.2)
        s2 = semantic_scholar_meta(doi)
        time.sleep(0.5)  # S2 public endpoint is rate-limited

        entry = bibliographic_fields(doi, cr or {}, oa or {})
        incomplete = not (entry["title"] and entry["authors"])
        if prev and (incomplete or cr is None):  # without Crossref, OpenAlex alone gives a poorer venue
            entry = {k: prev[k] for k in entry if k in prev}
        elif incomplete:
            warn(f"no title or authors for {doi}; left out")
            continue

        counts = [int((oa or {}).get("cited_by_count") or 0), int((s2 or {}).get("citationCount") or 0)]
        if oa is None or s2 is None:
            counts.append(prev.get("citations") or 0)
        entry["citations"] = max(counts)
        entry["percentile"] = prev.get("percentile") if oa is None else \
            (oa.get("cited_by_percentile_year") or {}).get("min")
        entry["featured"] = bool(ov.get("featured", False))
        if bib_code.get(doi):
            entry["code"] = bib_code[doi]
        entry.update({k: ov[k] for k in ("code", "pdf", "image", "image_dark", "news", "video") if k in ov})
        entries.append(entry)

    if not entries:
        warn("no publications found; keeping the existing file")
        return 0
    entries.sort(key=lambda e: e.get("date") or e.get("year") or "", reverse=True)

    OUT.write_text(yaml.safe_dump(entries, sort_keys=False, allow_unicode=True))
    print(f"wrote {len(entries)} entries to {OUT}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
