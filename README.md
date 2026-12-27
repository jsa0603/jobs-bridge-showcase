# Jobs Bridge

A job-search engine built on a simple split: deterministic scripts do
the gathering, and an AI model is reserved for the judgment calls.
GitHub Actions runs two small Python programs on a daily schedule.
They poll public applicant-tracking-system (ATS) feeds and keyless
keyword APIs, pre-filter everything against a rules file, and commit
the survivors as JSON. The model never browses a job board. It reads
one structured file and spends its effort on curation: verifying
postings against the employer's own page, judging fit, and writing.

The sample configuration in `config/` runs one search: mid-level
operations and business analyst roles at a small watchlist of
employers, in two metro areas plus remote. Every part of that search
(the employers, the title keywords, the locations, the salary
floor) is data in the config files, not code.

No credentials are needed and none live in this repo. Every feed used
here is a public, anonymous API.

> The companies, keyword sets, and locations in `config/` are
> invented samples that show the shape of the system. The code is
> the real thing; the configuration is a stand-in, because the live
> configuration is personal.

## Why it is built this way

The naive way to automate a job search is to point an AI agent at job
boards and let it browse. That is slow, expensive in model tokens,
and unreliable: pages change, sessions expire, and the model burns
its budget reading listings a five-line filter would have rejected.
Replacing agent browsing with script-first gathering removes the
bulk of that routine fetching from the model's workload, and the
data gets fresher and more accurate at the same time.

So the rule here is: if a machine can decide it, a script decides it;
the model only sees what survives.

## The two passes

### 1. Watchlist gather (`scripts/gather_jobs.py`)

For each employer in `config/sources.json`, fetch its live postings
from its own ATS:

- Greenhouse public boards API
  (`boards-api.greenhouse.io/v1/boards/<slug>/jobs`)
- Ashby posting API (`api.ashbyhq.com/posting-api/job-board/<slug>`)
- Workday CXS jobs endpoint
  (`POST https://<host>/wday/cxs/<tenant>/<site>/jobs`)

Every posting then runs the pre-filter in `config/rules.json`:

1. **Role-family match.** The title must match a keyword from one of
   the configured role families (operations analysis and business
   analysis in the sample). Families are tried in priority order;
   the first match wins. No match, no candidate.
2. **Geography match.** The location text must match one of the
   configured locations, also in priority order. A posting with no
   location text is kept and marked `geo_match: "unknown"` for a
   human to judge, rather than silently dropped.

Survivors are enriched from the posting's own text, where the ATS
provides it:

- **Credential flag.** Regex patterns look for a certification
  requirement stated flatly in the posting. A hit sets
  `credential_flag: true`. It is a flag for the reviewer, never a
  silent drop, and a mere "preferred" mention does not set it.
- **Verbatim salary capture.** If the employer publishes a salary
  range, it is captured exactly as stated. Unposted salary stays
  `null`. Figures are never estimated.

### 2. The salary floor

After enrichment, a candidate with a usable stated salary range is
checked against a single optional floor, `minimum_salary` in the
rules file. If the top of the posted range is below the floor, the
posting cannot pay what the search requires, and it is dropped and
counted (`dropped_below_minimum_salary`). That is the whole rule: one
number, one comparison.

Two safety properties matter more than the floor itself:

- **Ambiguous salary is never a drop.** Hourly figures, equity-
  inclusive ranges, and ranges whose labeling is unclear are kept
  and marked `comp_unverified`. The script only drops a posting on
  salary when it is confident about what the numbers mean.
- **Every drop is counted.** `filter_stats` records how many
  postings each stage removed and why, per source and in total, so
  every run is auditable after the fact.

### 3. Keyword discovery (`scripts/discover_jobs.py`)

The watchlist only sees employers someone already knows about, so a
second pass searches keyless public job APIs by skillset keyword
(the sample uses operations and business analyst titles) and writes
survivors to `results/discovery.json`.

Discovery output is **leads, not listings**. Every entry carries
`source_type: "keyword-api-lead"` and
`requires_employer_verification: true`. The same rules file applies,
plus a US-eligibility gate, plus deduplication against the watchlist
results: a posting already gathered from the employer's own ATS feed
is dropped and counted. The salary assessment runs as annotation
only (`salary_gate_would_drop` records the outcome a lead would get
as a watchlist candidate); salary never drops a lead. When discovery
surfaces an employer with a real Greenhouse or Ashby board, that
employer can be promoted onto the watchlist, so the watchlist grows
out of discovery instead of going stale.

Sources are chosen by one test: they must answer anonymous, keyless
clients in practice. Himalayas is the productive keyword source.
Remotive's search parameter does not actually keyword-filter, so it
is pulled once through a category feed and the title filter does the
selection. Boards that challenge or block anonymous API access were
evaluated and left out.

## Output

Results are committed back to `results/` by the workflow (the files
are gitignored in this showcase copy; results generate on the first
run). Each candidate carries company, title, location, remote flag,
posting URL, ATS source and requisition ID, posted date when
available, salary range or null, family guess, geography match, the
credential flag, and a `dedupe_key` of
`lowercase(company)|lowercase(title)`, so the same posting found
twice, by two passes or under a title variant, collapses to one.

## Run your own copy

1. Fork or clone the repo.
2. Replace the sample configuration with your own:
   - `config/sources.json`: one entry per employer. Greenhouse and
     Ashby entries need a `board` slug; Workday entries need `host`,
     `tenant`, and `site`.
   - `config/rules.json`: an optional minimum salary, role-family
     keywords, location terms, and flag patterns.
   - `config/discovery.json`: your skillset keywords.
3. Run it locally (stdlib-only Python 3, no dependencies, no API
   keys): `python3 scripts/gather_jobs.py`, then
   `python3 scripts/discover_jobs.py`.
4. Or let the included GitHub Actions workflow run it daily and
   commit the results back.

One operational note: Workday throttles some datacenter IP ranges
with HTTP 429. The gatherer retries with backoff and records the
error against that source rather than failing the run, so a blocked
source shows up in the output as a named gap, never as silence.

## How this was built

I designed this system and direct its development: the concepts, the
rules, the quality bar, and the decision about what ships are mine.
Implementation is done with Muse, Meta's AI agent, working under my
direction. Output is verified against primary sources, in this case
the employers' own postings, not against the model's confidence. The
design loop throughout was the same: start from a real annoyance in
the search, turn it into a rule a script can enforce, and tighten
the rule by watching what the first live runs actually kept and
dropped.
