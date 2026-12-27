#!/usr/bin/env python3
"""Keyword-API discovery for the jobs bridge.

Queries keyless public job APIs (Himalayas, Remotive) by skillset
keyword and writes the surviving leads to results/discovery.json.

These are LEADS, not listings: every entry carries
source_type="keyword-api-lead" and requires_employer_verification=true.
Nothing here may be treated as a verified posting until the employer's
own posting has been opened and checked in the curation pass, exactly
like an aggregator find in a manual scan.

The same pre-filter as the ATS gatherer applies (config/rules.json):
role-family title match, geography match, the credential flag (never
a silent drop), and the shared lowercase(company)|lowercase(title)
dedupe_key. Leads whose dedupe_key already appears in
results/candidates.json (the posting is already gathered from the
employer's own ATS feed) are dropped and counted. The salary-floor
assessment also runs, but as annotation only: each lead records
comp_range and salary_gate_would_drop (the outcome it would get as
an ATS candidate); salary never drops a lead.

Only sources that answer anonymous, keyless clients in practice are
wired in; boards that challenge or block anonymous API access are
noted in the README and left out.

Stdlib only. An error on one source or keyword is recorded in that
source's entry instead of crashing the run.
"""

import json
import sys
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gather_jobs import (  # noqa: E402
    RESULTS_DIR,
    RULES_PATH,
    apply_prefilter,
    assess_salary,
    enrich,
    http_get_json,
    strip_html,
    utc_now_iso,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DISCOVERY_PATH = REPO_ROOT / "config" / "discovery.json"
CANDIDATES_PATH = RESULTS_DIR / "candidates.json"

# A discovery lead is only useful if the job can plausibly be worked
# from the US; both keyword APIs are global remote boards.
US_ELIGIBLE_TERMS = (
    "united states",
    "usa",
    "u.s.",
    "worldwide",
    "global",
    "americas",
    "north america",
    "anywhere",
)


def us_eligible(location_text: str) -> bool:
    if not location_text:
        return True  # no stated restriction; curation judges
    lowered = location_text.lower()
    return any(term in lowered for term in US_ELIGIBLE_TERMS)


def base_lead(api_source: str) -> dict:
    return {
        "company": None,
        "title": None,
        "location": None,
        "remote": True,
        "url": None,
        "ats_source": api_source,
        "req_id": None,
        "posted_date": None,
        "comp_min": None,
        "comp_max": None,
        "comp_text": None,
        "family_guess": None,
        "geo_match": None,
        "credential_flag": False,
        "dedupe_key": None,
        "_description": "",
        "_external_path": None,
    }


def fetch_himalayas_keyword(keyword: str, cfg: dict) -> list:
    out = []
    page = 1
    max_pages = cfg.get("himalayas_max_pages_per_keyword", 3)
    while page <= max_pages:
        url = (
            "https://himalayas.app/jobs/api/search?q="
            + urllib.parse.quote(keyword)
            + f"&page={page}"
        )
        payload = http_get_json(url)
        jobs = payload.get("jobs") or []
        if not jobs:
            break
        for job in jobs:
            lead = base_lead("himalayas")
            lead["company"] = job.get("companyName")
            lead["title"] = job.get("title")
            restrictions = job.get("locationRestrictions") or []
            if isinstance(restrictions, list):
                loc = ", ".join(str(r) for r in restrictions)
            else:
                loc = str(restrictions)
            lead["location"] = f"Remote ({loc})" if loc else "Remote"
            lead["_location_restrictions"] = loc
            lead["url"] = job.get("applicationLink") or job.get("guid")
            lead["req_id"] = job.get("guid")
            pub = job.get("pubDate")
            if isinstance(pub, (int, float)):
                lead["posted_date"] = datetime.fromtimestamp(
                    pub, tz=timezone.utc
                ).strftime("%Y-%m-%dT%H:%M:%SZ")
            if job.get("minSalary") and job.get("maxSalary"):
                lead["comp_min"] = job.get("minSalary")
                lead["comp_max"] = job.get("maxSalary")
                lead["comp_text"] = (
                    f"${job['minSalary']:,} - ${job['maxSalary']:,}"
                )
            lead["_description"] = strip_html(job.get("description") or "")
            out.append(lead)
        total = payload.get("totalCount") or 0
        if page * 20 >= total:
            break
        page += 1
        time.sleep(0.5)
    return out


def fetch_himalayas(cfg: dict) -> list:
    out = []
    for keyword in cfg.get("keywords", []):
        out.extend(fetch_himalayas_keyword(keyword, cfg))
    return out


def fetch_remotive(cfg: dict) -> list:
    # Remotive's ?search= parameter does not actually keyword-filter
    # (a keyword search returned unrelated postings in testing), so
    # discovery pulls one category feed once and lets the title
    # family filter do the work. The pull is one cheap request and
    # stays correct if a matching role ever posts there.
    url = (
        "https://remotive.com/api/remote-jobs?category=project-management"
        f"&limit={cfg.get('remotive_category_limit', 100)}"
    )
    payload = http_get_json(url)
    out = []
    for job in payload.get("jobs") or []:
        lead = base_lead("remotive")
        lead["company"] = job.get("company_name")
        lead["title"] = job.get("title")
        loc = job.get("candidate_required_location") or ""
        lead["location"] = f"Remote ({loc})" if loc else "Remote"
        lead["_location_restrictions"] = loc
        lead["url"] = job.get("url")
        lead["req_id"] = str(job["id"]) if job.get("id") is not None else None
        lead["posted_date"] = job.get("publication_date")
        if job.get("salary"):
            lead["comp_text"] = str(job["salary"])
        lead["_description"] = strip_html(job.get("description") or "")
        out.append(lead)
    time.sleep(1)  # Remotive asks API consumers to go gently
    return out


FETCHERS = {
    "himalayas": fetch_himalayas,
    "remotive": fetch_remotive,
}


def public_lead(lead: dict, api_source: str) -> dict:
    out = {
        "company": lead["company"],
        "title": lead["title"],
        "location": lead["location"],
        "remote": lead["remote"],
        "url": lead["url"],
        "source_type": "keyword-api-lead",
        "requires_employer_verification": True,
        "discovery_source": api_source,
        "ats_source": lead["ats_source"],
        "req_id": lead["req_id"],
        "posted_date": lead["posted_date"],
        "comp_min": lead["comp_min"],
        "comp_max": lead["comp_max"],
        "comp_text": lead["comp_text"],
        # Salary-floor assessment, annotation only: a lead is never
        # dropped on salary. salary_gate_would_drop records the
        # outcome the posting would get as an ATS candidate, for
        # curation triage.
        "comp_range": lead.get("comp_range"),
        "comp_unverified": bool(lead.get("comp_unverified")),
        "salary_gate_would_drop": lead.get("salary_gate_would_drop"),
        "family_guess": lead["family_guess"],
        "geo_match": lead["geo_match"],
        "credential_flag": lead["credential_flag"],
        "dedupe_key": lead["dedupe_key"],
    }
    if lead.get("detail_error"):
        out["detail_error"] = lead["detail_error"]
    return out


def main() -> int:
    with open(DISCOVERY_PATH, "r", encoding="utf-8") as fh:
        cfg = json.load(fh)
    with open(RULES_PATH, "r", encoding="utf-8") as fh:
        rules = json.load(fh)

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    fetched_at = utc_now_iso()

    gathered_keys = set()
    if CANDIDATES_PATH.exists():
        try:
            with open(CANDIDATES_PATH, "r", encoding="utf-8") as fh:
                gathered = json.load(fh)
            gathered_keys = {
                c.get("dedupe_key") for c in gathered.get("candidates", [])
            }
        except Exception:
            gathered_keys = set()

    source_entries = []
    all_leads = []
    seen_keys = set()
    totals = {
        "raw": 0,
        "after_family_filter": 0,
        "kept": 0,
        "salary_would_drop_below_minimum": 0,
    }

    for api_source in cfg.get("sources", []):
        fetcher = FETCHERS.get(api_source)
        entry = {
            "source": api_source,
            "source_type": "keyword-api-lead",
            "fetched_at": fetched_at,
            "error": None,
            "filter_stats": None,
        }
        if fetcher is None:
            entry["error"] = f"no fetcher implemented for {api_source}"
            source_entries.append(entry)
            continue
        try:
            raw_all = fetcher(cfg)
            # US-eligibility gate (discovery only): both boards are
            # global; a lead restricted away from the US is noise.
            eligible = []
            dropped_non_us = 0
            for lead in raw_all:
                if us_eligible(lead.get("_location_restrictions") or ""):
                    eligible.append(lead)
                else:
                    dropped_non_us += 1
            kept, stats = apply_prefilter(eligible, rules)
            stats["raw_before_us_gate"] = len(raw_all)
            stats["dropped_non_us_restricted"] = dropped_non_us
            # Enrich, then dedupe within discovery and against the
            # ATS-gathered candidates.
            final = []
            dupes = 0
            already_gathered = 0
            would_drop = 0
            for lead in kept:
                enrich(lead, {"source": api_source}, rules)
                key = lead["dedupe_key"]
                if key in gathered_keys:
                    already_gathered += 1
                    continue
                if key in seen_keys:
                    dupes += 1
                    continue
                seen_keys.add(key)
                # Salary assessment is annotation-only for leads: the
                # would-be outcome is recorded, never enforced.
                lead["salary_gate_would_drop"] = assess_salary(lead, rules)
                if lead["salary_gate_would_drop"] == "below_minimum_salary":
                    would_drop += 1
                final.append(public_lead(lead, api_source))
            stats["kept"] = len(final)
            stats["dropped_duplicate_leads"] = dupes
            stats["dropped_already_on_watchlist"] = already_gathered
            stats["salary_would_drop_below_minimum"] = would_drop
            entry["filter_stats"] = stats
            totals["raw"] += stats["raw"]
            totals["after_family_filter"] += stats["after_family_filter"]
            totals["kept"] += len(final)
            totals["salary_would_drop_below_minimum"] += would_drop
            all_leads.extend(final)
        except Exception as exc:  # keep the run going for other sources
            entry["error"] = f"{type(exc).__name__}: {exc}"
        source_entries.append(entry)
        print(
            f"{api_source}: stats={entry['filter_stats']}, "
            f"error={entry['error']}"
        )

    all_leads.sort(
        key=lambda c: (
            rules["families_priority_order"].index(c["family_guess"])
            if c["family_guess"] in rules["families_priority_order"]
            else 99,
            (c["company"] or "").lower(),
            (c["title"] or "").lower(),
        )
    )

    out = {
        "fetched_at": fetched_at,
        "source_type": "keyword-api-lead",
        "requires_employer_verification": True,
        "note": (
            "Discovery leads from keyless keyword APIs. A lead is NOT a "
            "verified listing: the employer's own posting must be opened "
            "and verified before anything is acted on."
        ),
        "sources": source_entries,
        "filter_stats": totals,
        "leads": all_leads,
    }
    (RESULTS_DIR / "discovery.json").write_text(
        json.dumps(out, indent=2), encoding="utf-8"
    )
    print(f"total: {totals['kept']} leads kept from {totals['raw']} raw")
    return 0


if __name__ == "__main__":
    sys.exit(main())
