# JobHunter

A small, single-file Python tool that monitors public company ATS feeds for
Vienna / Austria / EU-remote jobs, filters them against your profile, scores how
likely the role is to work in English, and writes a Markdown digest. It can also
email the digest through your own SMTP account.

The tool deliberately **does not** scrape Google, LinkedIn, Indeed,
karriere.at, or any site whose terms forbid automated access. It uses only
public, documented, syndication-style job-board endpoints, with one request per
company per run and at least one second between requests.

## Quick start

```powershell
python -m pip install -r requirements.txt
python jobs.py
```

Requirements: Python 3.10+ and `requests`. The only runtime dependency is
`requests`; everything else is the Python standard library. On Windows, Python
usually has no IANA time-zone database, so the script falls back to the host's
local time zone (correct for a machine in Vienna).

The default digest is written to:

```text
digests/job-digest-YYYY-MM-DD.md
```

The console also prints every match with its score, for example:

```text
  6  MUST READ  Intern, Engineering - Bitpanda (Vienna, Austria)
  3  MAYBE      Pricing Analyst (m/f/d) - Sportradar (Vienna, Austria)
```

If there are no new matching postings, it prints exactly:

```text
no new postings today.
```

It also leaves any existing digest file untouched. An empty run never creates an
empty digest or replaces an older one. If email is configured, it still sends
the empty daily summary; the file is simply preserved.

Useful options:

```powershell
python jobs.py --config companies.json --db jobs.sqlite3
python events_jobs.py
python jobs.py --output digest.md
python jobs.py --write-watchlist vienna-startups.md
python jobs.py --no-email
python jobs.py --email -v
python jobs.py --version
```

`--email` means "require email delivery and fail if it is not configured".
Without either flag, email is sent only when the environment variables below are
set.

## One-line company addition

Add one JSON object to `companies.json`:

```json
{"name": "Acme", "ats": "greenhouse", "token": "acme", "enabled": true}
```

Then verify it before leaving it enabled:

1. Open the public board, usually
   `https://boards.greenhouse.io/acme`, and confirm the company is there.
2. Open the API URL shown in the table below and confirm it returns that
   company's jobs.
3. Only then commit the entry.

Do **not** guess a token. An invalid token is worse than a disabled entry: it
looks successful but silently returns zero jobs. The seed file marks unverified
employers with `"enabled": false` and a `todo` explaining why. JSON has no
comment syntax, so `enabled: false` is the config's comment mechanism; the
loader skips those entries entirely.

Active entries were checked against their live public feeds on **2026-12-02**.

## Supported public feeds

| `ats` value | Public endpoint used | Notes |
| --- | --- | --- |
| `greenhouse` | `https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true` | `first_published` is the posting date. Full HTML body is included. |
| `lever` | `https://api.lever.co/v0/postings/{token}?mode=json` | `createdAt` is the posting date. Salary range is parsed when present. |
| `personio` | `https://{token}.jobs.personio.de/xml?language=en` | XML, parsed with `xml.etree.ElementTree`. Some tenants are on `.jobs.personio.com`; set `base_url`. If `/xml` is 404, the tenant disabled the XML feed. Do not fall back to HTML scraping. |
| `workable` | `https://apply.workable.com/api/v1/widget/accounts/{token}?details=true` | Full descriptions are included. |
| `smartrecruiters` | `https://api.smartrecruiters.com/v1/companies/{token}/postings?limit=100` | The list endpoint has no full description, so body-based scoring is weaker. `language.code` is used. Only the first page is requested to honor the one-request rule. |
| `recruitee` | `https://{token}.recruitee.com/api/offers/` | Full descriptions are included. |
| `ashby` | `https://api.ashbyhq.com/posting-api/job-board/{token}` | Official public JSON board API. `publishedAt` is the posting date. Full descriptions are included. |
| `workday` | `POST {base_url}/wday/cxs/{tenant}/{site}/jobs` | Uses `token` as `tenant/site` and requires `base_url` on `*.myworkdayjobs.com`. Pass `{"searchText": "Vienna"}` via `params`. Like SmartRecruiters, the list endpoint omits full descriptions, so jobs typically score `MAYBE`. |
| `arbeitnow` | `https://www.arbeitnow.com/api/job-board-api` | Free public DACH/Austria tech job-board API (no key required). Full descriptions included. |
| `remotive` | `https://remotive.com/api/remote-jobs` | Free public remote tech job-board API (no key required). Full descriptions included. |
| `jobicy` | `https://jobicy.com/api/v2/remote-jobs` | Free public remote job-board API (defaults to `geo=europe`, `count=50`). Full descriptions included. |
| `adzuna` | `https://api.adzuna.com/v1/api/jobs/{token}/search/1` | Official free Adzuna REST API (`token` is country code, e.g. `at`). Requires free `JOBHUNTER_ADZUNA_APP_ID` and `JOBHUNTER_ADZUNA_APP_KEY` env vars from `developer.adzuna.com`; skipped cleanly if unset. |
| `remoteok` | `https://remoteok.com/api` | Free public remote tech job-board JSON API (no key required). |
| `weworkremotely` | `https://weworkremotely.com/remote-jobs.rss` | Free official WeWorkRemotely RSS/XML feed (no key required). |
| `himalayas` | `https://himalayas.app/jobs/api` | Free public remote tech job-board JSON API (no key required). |
| `workingnomads` | `https://www.workingnomads.com/api/exposed_jobs/` | Free public remote job-board JSON API (no key required). |
| `landingjobs` | `https://landing.jobs/api/v1/jobs` | Free public European tech job-board JSON API (no key required). |

There is no pagination and no retry loop: exactly one HTTP GET per enabled
company per run. If a board has more postings than one page, the tool logs a
warning and checks that page only. This is intentional; add server-side filters
via `params` if a SmartRecruiters board is too large. Example:

```json
{
  "name": "Nagarro",
  "ats": "smartrecruiters",
  "token": "Nagarro1",
  "params": {"country": "at"},
  "enabled": true
}
```

## Configuration reference

Top-level `settings`:

| Key | Default | Meaning |
| --- | --- | --- |
| `request_timeout_seconds` | `20` | Per-request timeout. |
| `request_interval_seconds` | `1.0` | Minimum gap between request starts. Values below `1.0` are rejected. |
| `max_age_days` | `null` | Optional age filter. `null` keeps every unseen matching posting. |
| `max_experience_years` | `null` | Hard cap on required years of experience mentioned in the ad body. `companies.json` sets `4` to hard-drop `5+` year roles. |
| `soft_experience_years` | `null` | Soft threshold: ads requiring more than this many years (up to `max_experience_years`) get `-2` points instead of being dropped. `companies.json` sets `2` so `3–4` year roles still appear lower in `MAYBE`. |
| `location_scope` | `"vienna_or_eu_remote"` | `"vienna_or_eu_remote"` (Vienna in-person or EU/Austria remote) or `"austria"` (all of Austria / Vienna & nearby cities, plus EU remote; used by `companies-events.json`). |
| `title_keywords` | built-in IT/AI list | Keywords a job title must match. `companies.json` configures a broad IT/software/data/AI list. |
| `exclude_title_keywords` | `["senior", "sr"]` | Drop any title containing one of these words, case-insensitively. `companies.json` excludes senior, staff, principal, lead, head, director, VP, C-level/CEO/CTO, manager, and architect titles. Set `[]` to disable. |
| `user_agent` | built in | Real, truthful User-Agent. Override only with another truthful value. |

Company fields:

| Key | Required | Meaning |
| --- | --- | --- |
| `name` | yes | Display name in the digest. |
| `ats` | for enabled entries | One of the six values above. |
| `token` | for enabled entries | The public board token. Case-sensitive for SmartRecruiters. |
| `enabled` | no, default `true` | Set `false` to comment an entry out. |
| `base_url` | Personio only | Use for tenants on `.jobs.personio.com`. Must be an HTTPS Personio host. |
| `params` | no | Extra query parameters, e.g. SmartRecruiters `{"country": "at"}`. |
| `careers_url` | no | Human-facing careers URL for disabled/TODO entries. |
| `todo` | no | Explanation for a disabled entry. |

## Filters and scoring

Location passes exclusively when it is **in-person in Vienna/Wien** or **remote
with an explicit Austria, EU, Europe, EMEA, or DACH scope** (rejecting non-Vienna
Austrian cities for in-person roles, USA/Global/Worldwide listings, country-locked
remote listings outside Austria, and non-Vienna ads requiring relocation). A bare
"Remote" is also rejected.

Title must contain one of the requested keywords:

```text
data, analytics, analyst, BI, ML, machine learning, AI, Python, engineer,
internship, working student, praktikum
```

Short keywords (`AI`, `BI`, `ML`) use word boundaries so "Retail" does not match
"AI" and "HTML" does not match "ML".

Seniority exclusion is applied after the title keyword filter and before
scoring. By default, titles containing `senior` or `sr` are dropped. Matching is
case-insensitive and uses word boundaries, so "Senior Data Engineer" and
"Sr. Data Analyst" are dropped, while "Seniority Analyst" and "SRE" are not.
Configure it with:

```json
"settings": {
  "exclude_title_keywords": ["senior", "sr", "lead", "principal"]
}
```

Set `"exclude_title_keywords": []` to keep senior roles again. Excluded postings
are still marked as seen, so they will not reappear if you later remove the
exclusion.

The score is exactly the requested weighting:

| Weight | Signal |
| ---: | --- |
| +3 | Ad body looks English (English vs. German stopword heuristic). |
| +1 | ATS language field is `en` / starts with `en`. |
| +1 | Ad mentions English as a requirement or working language. |
| -1 | "German advantageous" / "Deutsch von Vorteil". |
| -4 | "German required" / "Deutsch fließend" / "verhandlungssicher". |
| +2 | Title matches the field keywords. |
| +2 | Entry-level, internship, working-student, junior, graduate, or trainee title. |

Tiers: `score >= 4` is **MUST READ**, `0..3` is **MAYBE**, below `0` is
**dropped**. The digest prints the score and tier. Reasons are recorded
internally and are visible with `-vv` (debug logging).

Posting dates use only:

- Greenhouse `first_published`
- Lever `createdAt`
- Personio `createdAt`
- Workable `published_on` / `created_at`
- SmartRecruiters `releasedDate`
- Recruitee `created_at`

`updated_at` / `updatedAt` is never used, because an edit would make an old job
look new.

## Email setup

Email is optional and uses your own SMTP server; there are no API keys or paid
services. Set these environment variables:

| Variable | Required | Notes |
| --- | --- | --- |
| `JOBHUNTER_EMAIL_TO` | yes for email | One or more comma-separated recipients. |
| `JOBHUNTER_SMTP_HOST` | yes | SMTP hostname. |
| `JOBHUNTER_SMTP_PORT` | no | Defaults: 587 STARTTLS, 465 SSL, 25 plain. |
| `JOBHUNTER_SMTP_SECURITY` | no | `starttls` (default), `ssl`, or `none`. |
| `JOBHUNTER_SMTP_USER` | usually | SMTP username. |
| `JOBHUNTER_SMTP_PASSWORD` | usually | SMTP password. Prefer a task-specific app password. |
| `JOBHUNTER_EMAIL_FROM` | usually | Sender address; falls back to the SMTP user. |

PowerShell example (current session only):

```powershell
$env:JOBHUNTER_EMAIL_TO = "you@example.com"
$env:JOBHUNTER_SMTP_HOST = "smtp.example.com"
$env:JOBHUNTER_SMTP_PORT = "587"
$env:JOBHUNTER_SMTP_SECURITY = "starttls"
$env:JOBHUNTER_SMTP_USER = "you@example.com"
$env:JOBHUNTER_SMTP_PASSWORD = "app-password"
$env:JOBHUNTER_EMAIL_FROM = "you@example.com"
python jobs.py
```

Bash example:

```bash
export JOBHUNTER_EMAIL_TO="you@example.com"
export JOBHUNTER_SMTP_HOST="smtp.example.com"
export JOBHUNTER_SMTP_USER="you@example.com"
export JOBHUNTER_SMTP_PASSWORD="app-password"
export JOBHUNTER_EMAIL_FROM="you@example.com"
python jobs.py
```

Secrets belong in environment variables or your OS credential store, never in
`companies.json`. The digest and SQLite DB contain job data only.

## Scheduling

### Linux / macOS cron

```cron
0 8 * * * cd /home/alek/job-hunter && /home/alek/job-hunter/.venv/bin/python jobs.py >> jobhunter.log 2>&1
```

Use absolute paths. Cron's environment is minimal, so either export the SMTP
variables in a wrapper script or put them in the crontab.

### Windows Task Scheduler

1. Create a Basic Task, trigger Daily at 08:00.
2. Action: **Start a program**.
3. Program/script: `C:\Path\To\JobHunter\.venv\Scripts\python.exe`.
4. Add arguments: `jobs.py`.
5. Start in: `C:\Path\To\JobHunter`.
6. Set the SMTP environment variables as user environment variables (or use a
   small wrapper `.bat` that sets them before calling Python).
7. In the task's settings, enable "Run whether user is logged on or not" if
   appropriate, and set "Start in" correctly; a missing working directory is
   the most common cause of "config file not found".

The digest file is only replaced when at least one new matching posting exists.
An empty run leaves the previous file unchanged, while email (if enabled) still
sends the empty summary. If email fails after a digest is written, the failure is
logged and the run continues. If every enabled feed fails, the process exits with
code 1 so a scheduler can alert you.

## Deduplication

`jobs.sqlite3` stores every posting ID fetched from every company, not only the
ones that matched. On a repeat run, those IDs are skipped. The first run
therefore shows the current matching backlog; later runs show only newly
appeared postings. Delete `jobs.sqlite3` to intentionally re-baseline.

The DB key is `(ats, token, job_id)`. Filtered-out postings are marked seen too,
so changing filters does not resurrect old jobs. This is deliberate: the
requirement is "seen", not "included".

## Seed status

`companies.json` has 75 entries: **45 enabled feeds verified live** (36
companies + 9 public job-board APIs) and 30 disabled TODO entries. The disabled
entries use custom portals, SuccessFactors, Talentlyft, Rexx, or an
academic/international-organisation portal without a confirmed public feed.

Enabled and verified:

- **Vienna / Austria offices:** Bitpanda, GoStudent, Refurbed, PlanRadar,
  Ketryx, Bitmovin, Wolt (Greenhouse); Sentry (Ashby); Prewave, Anyline, SQUER,
  ready2order, willhaben, hokify (Personio); Adverity (Workable); Sportradar,
  Frequentis, Nagarro, Bosch Austria, Devoteam Austria, Eurofins Austria,
  Red Bull (SmartRecruiters); Dedalus, Salesforce, Baxter, Red Hat (Workday).
- **EU / EMEA / Austria-remote tech companies:** GitLab, Canonical, Datadog,
  Elastic (Greenhouse); Linear, PostHog, Supabase, Synthesia, Cohere, Resend
  (Ashby).
- **Public job-board APIs:** Adzuna Vienna IT (free API key), Arbeitnow
  (DACH/Austria), Remotive, Jobicy Europe, RemoteOK, WeWorkRemotely, Himalayas,
  Working Nomads, Landing.jobs.

Deliberately disabled examples:

- Dynatrace: custom/SuccessFactors portal; no supported public feed confirmed.
- Greentube: Rexx Systems at `careers.greentube.com`.
- TourRadar: Talentlyft at `tourradar.talentlyft.com`.
- Complexity Science Hub: Personio tenant, but its XML feed currently returns
  HTTP 404. The careers page is still public; the XML feed being disabled means
  this tool cannot read it under its rules.
- AIT, ISTA, CeMM, IIASA, UNIDO, IAEA, TU Wien: custom academic/institutional
  portals.
- Large corporates and consultancies: custom, Workday, or SuccessFactors.

If you confirm a new supported feed, fill in `token` and set
`"enabled": true`. If you find an unverified entry, leave it disabled.

## Development

```powershell
python -m unittest discover -s tests -v
python -m py_compile jobs.py
python jobs.py --db _smoke.sqlite3 --output _smoke-digest.md --no-email -v
```

The tests are fully offline and mock every feed. See `AGENTS.md` for the
project invariants and review checklist.

## Limitations and honest notes

- SmartRecruiters' list endpoint does not include full ad bodies, so those jobs
  usually score lower than Greenhouse/Personio jobs even when the ad is in
  English. This is a source limitation, not a bug.
- The English detector is a heuristic, not a language classifier. It is tuned to
  be conservative; false negatives are preferable to false MUST READ labels.
- Salary is shown only when the ATS provides structured compensation or the ad
  body contains a recognizable `€`/`EUR` range.
- A missing first-published date is shown as `unknown`; `updated_at` is never
  substituted.
- The tool does not bypass logins, CAPTCHAs, robots restrictions, or
  geo-blocks.
