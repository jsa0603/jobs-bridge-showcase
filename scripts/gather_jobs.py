#!/usr/bin/env python3
"""ATS job-posting gatherer.

Polls the employer ATS feeds listed in config/sources.json (the
Greenhouse public boards API, the Ashby posting API, and the Workday
CXS jobs endpoint), applies the pre-filter in config/rules.json, and
writes the surviving candidates to results/candidates.json.

Design split: this script only gathers and pre-filters. Fit scoring,
shortlist selection, and everything a human or an AI reviewer does
with the output happen later, in a separate curation pass. The point
of the split is cost and trust: deterministic code does the volume
work through public APIs, and the model spends its effort only where
judgment matters.

Pre-filter, in order:
  1. Family guess: the title must match a keyword from one of the
     role families; families are tried in priority order and the
     first match wins. No family match, no candidate.
  2. Geography: the location text must match one of the configured
     geographies (also in priority order; the first match is recorded
     as geo_match). A posting with no location text at all is kept
     and marked geo_match="unknown" so curation can judge it.

Detail fetch: for candidates that survive, the posting's own page or
feed entry is fetched where the ATS supports it, to obtain the
description text. The description is used for exactly two things:
  - credential_flag: regexes in config/rules.json look for a
    certification requirement stated flatly in the posting (a
    "certification required" and equivalents). Flagged for the human
    reviewer, never dropped; a mere "preferred" mention does not
    flag.
  - verbatim salary capture: if the ATS feed or the posting text
    states a salary range, it is captured as-is. Unposted salary
    stays null. Figures are never estimated.

Salary floor (post-enrichment): the sample rules carry a single
rules carry a single optional minimum_salary. When a candidate
carries a usable stated salary range whose top end is below that
minimum, it is dropped and counted. Ambiguous comp (hourly,
equity-inclusive, unparseable, unclearly labeled) is never a drop:
the candidate is kept, marked comp_unverified. Discovery leads get
the same assessment as an annotation only (see discover_jobs.py).

Each candidate carries a dedupe_key of
lowercase(company)|lowercase(title), plus the ATS requisition ID so
title variants of the same posting can be caught downstream.

Outputs (under results/):
  - candidates.json   fetched_at (UTC), per-source status and
                      filter_stats, totals, and the candidate list.

Stdlib only. An error on one source is recorded in that source's
entry instead of crashing the whole run.
"""

import html
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SOURCES_PATH = REPO_ROOT / "config" / "sources.json"
RULES_PATH = REPO_ROOT / "config" / "rules.json"
RESULTS_DIR = REPO_ROOT / "results"

USER_AGENT = "jobs-bridge/1.0 (personal job-search gatherer)"
# Workday throttles unfamiliar clients (HTTP 429, seen from GitHub
# Actions runners while the same code worked from a residential
# IP), so Workday requests carry a browser user agent and are
# retried with backoff.
WORKDAY_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)
WORKDAY_PAGE_SIZE = 20
WORKDAY_MAX_POSTINGS = 1000
WORKDAY_RETRY_DELAYS = [3, 8, 20]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def http_get_json(url: str):
    req = urllib.request.Request(
        url, method="GET", headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def http_post_json(url: str, payload: dict):
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def workday_request(url: str, payload: dict = None):
    """Workday CXS request with browser UA and 429/5xx backoff retries."""
    headers = {
        "User-Agent": WORKDAY_USER_AGENT,
        "Accept": "application/json",
    }
    data = None
    method = "GET"
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
        method = "POST"
    last_exc = None
    for attempt in range(len(WORKDAY_RETRY_DELAYS) + 1):
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code not in (429, 500, 502, 503, 504):
                raise
            if attempt < len(WORKDAY_RETRY_DELAYS):
                time.sleep(WORKDAY_RETRY_DELAYS[attempt])
    raise last_exc


def strip_html(text: str) -> str:
    if not text:
        return ""
    text = html.unescape(text)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


# ---------------------------------------------------------------------------
# Source fetchers. Each returns a list of raw candidate dicts with the
# common fields filled where the feed provides them; description text is
# filled by fetch_detail() for survivors of the pre-filter.
# ---------------------------------------------------------------------------

def base_candidate(source_cfg: dict) -> dict:
    return {
        "company": source_cfg["company"],
        "title": None,
        "location": None,
        "remote": False,
        "url": None,
        "ats_source": source_cfg["source"],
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


def fetch_greenhouse(source_cfg: dict) -> list:
    board = source_cfg["board"]
    payload = http_get_json(
        f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs"
    )
    out = []
    for job in payload.get("jobs") or []:
        cand = base_candidate(source_cfg)
        cand["title"] = job.get("title")
        loc = job.get("location") or {}
        cand["location"] = loc.get("name")
        cand["remote"] = "remote" in (cand["location"] or "").lower()
        cand["url"] = job.get("absolute_url")
        # Consumers key on Workday-style req IDs; for Greenhouse the
        # requisition_id is the employer's own req number when present,
        # else the numeric Greenhouse job id is the stable identifier.
        cand["req_id"] = job.get("requisition_id") or (
            str(job["id"]) if job.get("id") is not None else None
        )
        cand["greenhouse_job_id"] = job.get("id")
        cand["posted_date"] = job.get("first_published") or job.get("updated_at")
        out.append(cand)
    return out


def greenhouse_detail(source_cfg: dict, cand: dict) -> str:
    job_id = cand.get("greenhouse_job_id")
    if job_id is None:
        return ""
    payload = http_get_json(
        f"https://boards-api.greenhouse.io/v1/boards/{source_cfg['board']}/jobs/{job_id}"
    )
    return strip_html(payload.get("content") or "")


def fetch_ashby(source_cfg: dict) -> list:
    board = source_cfg["board"]
    payload = http_get_json(
        f"https://api.ashbyhq.com/posting-api/job-board/{board}"
    )
    out = []
    for job in payload.get("jobs") or []:
        if job.get("isListed") is False:
            continue
        cand = base_candidate(source_cfg)
        cand["title"] = job.get("title")
        cand["location"] = job.get("location")
        cand["remote"] = bool(job.get("isRemote")) or (
            "remote" in (cand["location"] or "").lower()
        )
        cand["url"] = job.get("jobUrl") or job.get("applyUrl")
        cand["req_id"] = job.get("id")
        cand["posted_date"] = job.get("publishedAt")
        cand["_description"] = job.get("descriptionPlain") or strip_html(
            job.get("descriptionHtml") or ""
        )
        comp = job.get("compensation") or {}
        # Ashby only includes compensation when the employer publishes
        # it; capture any stated summary verbatim.
        summary = comp.get("compensationTierSummary") or comp.get(
            "scrapeableCompensationSalarySummary"
        )
        if summary:
            cand["comp_text"] = str(summary)
        out.append(cand)
    return out


def fetch_workday(source_cfg: dict) -> list:
    host = source_cfg["host"]
    tenant = source_cfg["tenant"]
    site = source_cfg["site"]
    base = f"https://{host}/wday/cxs/{tenant}/{site}"
    out = []
    offset = 0
    total = None
    while total is None or offset < min(total, WORKDAY_MAX_POSTINGS):
        if offset:
            time.sleep(0.5)
        payload = workday_request(
            base + "/jobs",
            {
                "appliedFacets": {},
                "limit": WORKDAY_PAGE_SIZE,
                "offset": offset,
                "searchText": "",
            },
        )
        if total is None:
            total = payload.get("total") or 0
        postings = payload.get("jobPostings") or []
        if not postings:
            break
        for posting in postings:
            cand = base_candidate(source_cfg)
            cand["title"] = posting.get("title")
            cand["location"] = posting.get("locationsText")
            cand["remote"] = "remote" in (cand["location"] or "").lower()
            cand["_external_path"] = posting.get("externalPath")
            if cand["_external_path"]:
                cand["url"] = f"https://{host}{cand['_external_path']}"
            bullets = posting.get("bulletFields") or []
            # bulletFields[0] is the requisition ID on most tenants
            # (formats vary, e.g. 123456WD or R10234); a later bullet
            # is usually the posted-date text.
            if bullets:
                cand["req_id"] = bullets[0]
            for bullet in bullets[1:]:
                if isinstance(bullet, str) and bullet.lower().startswith("posted"):
                    cand["_posted_text"] = bullet
            out.append(cand)
        offset += len(postings)
    return out


def workday_detail(source_cfg: dict, cand: dict) -> str:
    if not cand.get("_external_path"):
        return ""
    host = source_cfg["host"]
    url = (
        f"https://{host}/wday/cxs/{source_cfg['tenant']}/{source_cfg['site']}"
        + cand["_external_path"]
    )
    payload = workday_request(url)
    info = payload.get("jobPostingInfo") or {}
    if info.get("jobReqId"):
        cand["req_id"] = info["jobReqId"]
    if info.get("startDate"):
        cand["posted_date"] = info["startDate"]
    return strip_html(info.get("jobDescription") or "")


FETCHERS = {
    "greenhouse": fetch_greenhouse,
    "ashby": fetch_ashby,
    "workday": fetch_workday,
}

DETAIL_FETCHERS = {
    "greenhouse": greenhouse_detail,
    "workday": workday_detail,
}


# ---------------------------------------------------------------------------
# Pre-filter and enrichment.
# ---------------------------------------------------------------------------

SALARY_RANGE_RE = re.compile(
    r"salary range[^$\d]{0,60}\$\s?([\d,]+)\s*(?:-|–|—|to)\s*\$\s?([\d,]+)",
    re.IGNORECASE,
)
GENERIC_RANGE_RE = re.compile(
    r"\$\s?([\d,]{5,})\s*(?:-|–|—|to)\s*\$\s?([\d,]{5,})"
)


def parse_money(value: str):
    try:
        return int(value.replace(",", ""))
    except (TypeError, ValueError):
        return None


def extract_salary(text: str, cand: dict) -> None:
    """Capture a verbatim salary range from posting text, if stated."""
    if not text:
        return
    match = SALARY_RANGE_RE.search(text) or GENERIC_RANGE_RE.search(text)
    if not match:
        return
    low, high = parse_money(match.group(1)), parse_money(match.group(2))
    if low is None or high is None or low < 30000 or high <= low:
        return
    cand["comp_min"] = low
    cand["comp_max"] = high
    cand["comp_text"] = match.group(0)


# ---------------------------------------------------------------------------
# Salary floor. assess_salary() evaluates one candidate (or discovery
# lead) and annotates it in place:
#   comp_range      parsed range dict, or None when nothing usable posted
#   comp_unverified True when comp was present but ambiguous (hourly,
#                   equity-inclusive, unparseable, unclearly labeled)
# It returns a drop reason ("below_minimum_salary") or None. Callers
# decide whether a drop reason removes the entry (ATS candidates) or
# is only recorded as an annotation (discovery leads, via
# salary_gate_would_drop). The floor is a single optional value,
# rules["minimum_salary"]; with no minimum configured, nothing is
# ever dropped on salary.
# ---------------------------------------------------------------------------

SINGLE_SALARY_RE = re.compile(
    r"salary[^$\d]{0,60}\$\s?([\d,]{5,})", re.IGNORECASE
)
EQUITY_INCLUSION_RE = re.compile(
    r"(includ\w+|inclusive of|comprised of|consist\w+ of)"
    r"[^.\n]{0,50}equity"
    r"|range[^.\n]{0,40}includ\w+[^.\n]{0,30}equity",
    re.IGNORECASE,
)
HOURLY_MARKER_RE = re.compile(r"per hour|/hr\b|hourly", re.IGNORECASE)
HOURLY_CONVERSION_RE = re.compile(
    r"2,?080|annuali[sz]ed|annual equivalent|equivalent to \$", re.IGNORECASE
)


def parse_comp_figures(text: str):
    """Supplementary salary parse for the floor assessment.

    Unlike extract_salary (verbatim capture during enrichment), this
    also accepts an equal low/high pair and a single quoted salary
    figure, which counts as both low and high. Returns (low, high,
    matched_text) or None.
    """
    if not text:
        return None
    match = SALARY_RANGE_RE.search(text) or GENERIC_RANGE_RE.search(text)
    if match:
        low, high = parse_money(match.group(1)), parse_money(match.group(2))
        if low is not None and high is not None and low >= 1000 and high >= low:
            return low, high, match.group(0)
        return None
    match = SINGLE_SALARY_RE.search(text)
    if match:
        value = parse_money(match.group(1))
        if value is not None and value >= 30000:
            return value, value, match.group(0)
    return None


def comp_context(cand: dict, matched_text: str) -> str:
    """Text window around the comp figures, for label detection."""
    parts = []
    if cand.get("comp_text"):
        parts.append(cand["comp_text"])
    description = cand.get("_description") or ""
    if matched_text and matched_text in description:
        idx = description.index(matched_text)
        parts.append(
            description[max(0, idx - 300): idx + len(matched_text) + 300]
        )
    elif description:
        found = re.search(r"\$\s?[\d,]{4,}", description)
        if found:
            parts.append(
                description[max(0, found.start() - 300): found.start() + 300]
            )
    return " ".join(parts)


def found_period(window: str, high: int) -> str:
    lowered = window.lower()
    if "per week" in lowered or "weekly" in lowered:
        return "week"
    if "per month" in lowered or "monthly" in lowered:
        return "month"
    if HOURLY_MARKER_RE.search(window) or high < 30000:
        return "hour"
    return "year"


def assess_salary(cand: dict, rules: dict):
    """Apply the minimum-salary check. Returns a drop reason or None."""
    cand["comp_range"] = None
    cand["comp_unverified"] = False
    minimum = rules.get("minimum_salary")

    low, high = cand.get("comp_min"), cand.get("comp_max")
    matched_text = cand.get("comp_text")
    if low is None or high is None:
        parsed = parse_comp_figures(cand.get("_description") or "") or \
            parse_comp_figures(cand.get("comp_text") or "")
        if parsed is None:
            if cand.get("comp_text"):
                # Comp was stated but never parsed into figures.
                cand["comp_unverified"] = True
            return None
        low, high, matched_text = parsed
        cand["comp_min"], cand["comp_max"] = low, high
        if not cand.get("comp_text"):
            cand["comp_text"] = matched_text

    window = comp_context(cand, matched_text)

    if high < 30000:
        # Not a plausible annual salary: hourly (or weekly/monthly)
        # figures. Convert only when the posting itself frames the
        # rate as a full-time salary equivalent; otherwise keep the
        # entry, marked unverified, figures as found.
        description = cand.get("_description") or ""
        if HOURLY_CONVERSION_RE.search(description):
            low, high = low * 2080, high * 2080
            cand["comp_min"], cand["comp_max"] = low, high
        else:
            cand["comp_unverified"] = True
            cand["comp_range"] = {
                "low": low,
                "high": high,
                "currency": "USD",
                "period": found_period(window, high),
                "kind": "unverified",
                "text": matched_text,
            }
            return None

    if EQUITY_INCLUSION_RE.search(window):
        cand["comp_unverified"] = True
        cand["comp_range"] = {
            "low": low,
            "high": high,
            "currency": "USD",
            "period": "year",
            "kind": "unverified",
            "text": matched_text,
        }
        return None

    cand["comp_range"] = {
        "low": low,
        "high": high,
        "currency": "USD",
        "period": "year",
        "kind": "stated",
        "text": matched_text,
    }
    if minimum is not None and high < minimum:
        return "below_minimum_salary"
    return None


def apply_salary_floor(candidates: list, rules: dict):
    """Drop candidates whose stated range tops out below the floor.

    Returns (kept, stats).
    """
    kept = []
    stats = {"dropped_below_minimum_salary": 0}
    for cand in candidates:
        reason = assess_salary(cand, rules)
        if reason == "below_minimum_salary":
            stats["dropped_below_minimum_salary"] += 1
        else:
            kept.append(cand)
    return kept, stats




def keyword_in_title(keyword: str, lowered_title: str) -> bool:
    keyword = keyword.lower()
    # Short all-letter keywords are acronyms: require word
    # boundaries so an acronym does not match inside a longer word.
    if keyword.isalpha() and len(keyword) <= 4:
        return re.search(rf"\b{re.escape(keyword)}\b", lowered_title) is not None
    return keyword in lowered_title


def guess_family(title: str, rules: dict):
    lowered = (title or "").lower()
    for family in rules["families_priority_order"]:
        for keyword in rules["family_title_keywords"].get(family, []):
            if keyword_in_title(keyword, lowered):
                return family
    return None


def guess_geo(location: str, rules: dict):
    lowered = (location or "").lower()
    if not lowered.strip():
        return "unknown"
    for geo in rules["geographies_priority_order"]:
        for term in rules["geography_location_terms"].get(geo, []):
            if term.lower() in lowered:
                return geo
    return None


def apply_prefilter(candidates: list, rules: dict):
    """Returns (kept, stats). Every removal stage is counted."""
    stats = {"raw": len(candidates)}

    family_kept = []
    for cand in candidates:
        cand["family_guess"] = guess_family(cand["title"], rules)
        if cand["family_guess"]:
            family_kept.append(cand)
    stats["after_family_filter"] = len(family_kept)

    geo_kept = []
    for cand in family_kept:
        cand["geo_match"] = guess_geo(cand["location"], rules)
        if cand["geo_match"]:
            geo_kept.append(cand)
    stats["kept"] = len(geo_kept)
    return geo_kept, stats


def enrich(cand: dict, source_cfg: dict, rules: dict) -> None:
    """Fill description-driven fields (credential_flag, verbatim comp)."""
    description = cand.get("_description") or ""
    detail_fn = DETAIL_FETCHERS.get(source_cfg["source"])
    if not description and detail_fn is not None:
        try:
            description = detail_fn(source_cfg, cand)
        except Exception as exc:  # detail is best-effort; keep candidate
            cand["detail_error"] = f"{type(exc).__name__}: {exc}"
            description = ""
    cand["_description"] = description

    if description:
        for pattern in rules.get("credential_flag_patterns", []):
            if re.search(pattern, description, re.IGNORECASE):
                cand["credential_flag"] = True
                break
        if cand["comp_min"] is None:
            extract_salary(description, cand)
    if cand.get("comp_text") and cand["comp_min"] is None:
        extract_salary(cand["comp_text"], cand)

    cand["title"] = (cand["title"] or "").strip()
    cand["dedupe_key"] = (
        f"{(cand['company'] or '').strip().lower()}|"
        f"{(cand['title'] or '').strip().lower()}"
    )


def public_candidate(cand: dict, include_salary_assessment: bool = False) -> dict:
    out = {
        "company": cand["company"],
        "title": cand["title"],
        "location": cand["location"],
        "remote": cand["remote"],
        "url": cand["url"],
        "ats_source": cand["ats_source"],
        "req_id": cand["req_id"],
        "posted_date": cand["posted_date"],
        "comp_min": cand["comp_min"],
        "comp_max": cand["comp_max"],
        "comp_text": cand["comp_text"],
        "family_guess": cand["family_guess"],
        "geo_match": cand["geo_match"],
        "credential_flag": cand["credential_flag"],
        "dedupe_key": cand["dedupe_key"],
    }
    # The salary-assessment annotation fields are included only when
    # the caller asks for them.
    if include_salary_assessment:
        out["comp_range"] = cand.get("comp_range")
        out["comp_unverified"] = bool(cand.get("comp_unverified"))
    if cand.get("detail_error"):
        out["detail_error"] = cand["detail_error"]
    return out


def main() -> int:
    with open(SOURCES_PATH, "r", encoding="utf-8") as fh:
        sources = json.load(fh)
    with open(RULES_PATH, "r", encoding="utf-8") as fh:
        rules = json.load(fh)

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    fetched_at = utc_now_iso()

    source_entries = []
    all_candidates = []
    totals = {
        "raw": 0,
        "after_family_filter": 0,
        "kept": 0,
        "dropped_below_minimum_salary": 0,
    }

    for source_cfg in sources:
        entry = {
            "company": source_cfg["company"],
            "source": source_cfg["source"],
            "board": source_cfg.get("board") or source_cfg.get("site"),
            "status": source_cfg.get("status", "configured"),
            "fetched_at": fetched_at,
            "error": None,
            "filter_stats": None,
        }
        if source_cfg.get("note"):
            entry["note"] = source_cfg["note"]
        try:
            raw = FETCHERS[source_cfg["source"]](source_cfg)
            kept, stats = apply_prefilter(raw, rules)
            for cand in kept:
                enrich(cand, source_cfg, rules)
            kept, floor_stats = apply_salary_floor(kept, rules)
            stats.update(floor_stats)
            stats["kept"] = len(kept)
            entry["filter_stats"] = stats
            totals["raw"] += stats["raw"]
            totals["after_family_filter"] += stats["after_family_filter"]
            totals["kept"] += stats["kept"]
            totals["dropped_below_minimum_salary"] += \
                stats["dropped_below_minimum_salary"]
            all_candidates.extend(
                public_candidate(c, include_salary_assessment=True) for c in kept
            )
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            entry["error"] = f"HTTP {exc.code}: {detail}"
        except Exception as exc:  # keep the run going for other sources
            entry["error"] = f"{type(exc).__name__}: {exc}"
        source_entries.append(entry)
        print(
            f"{entry['company']}: stats={entry['filter_stats']}, "
            f"error={entry['error']}"
        )

    all_candidates.sort(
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
        "sources": source_entries,
        "filter_stats": totals,
        "candidates": all_candidates,
    }
    (RESULTS_DIR / "candidates.json").write_text(
        json.dumps(out, indent=2), encoding="utf-8"
    )
    print(f"total: {totals['kept']} candidates kept from {totals['raw']} raw")
    return 0


if __name__ == "__main__":
    sys.exit(main())
