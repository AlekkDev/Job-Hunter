# AGENTS.md

Project instructions for AI coding agents. Read this before changing the
project.

## What this project is

JobHunter is a small Python 3.10+ command-line tool that reads public company
ATS feeds, filters postings for a Vienna-based entry-level AI/data candidate,
deduplicates them in SQLite, scores English-friendliness, and writes a Markdown
digest. It can optionally email that digest through user-supplied SMTP
credentials.

The user is based in Vienna, is an EU citizen, is an AI master's student with
Python/SQL/Power BI/Docker skills, speaks fluent English and elementary German,
and wants IT/data/analytics/AI roles including internships and working-student
positions in Vienna or remote from Austria.

## Commands

```powershell
python -m unittest discover -s tests -v
python -m py_compile jobs.py
python jobs.py --db _smoke.sqlite3 --output _smoke-digest.md --no-email -v
python -m pip install -r requirements.txt
```

- Run the offline tests before and after every behavior change.
- The live smoke run uses a temporary DB/output so it does not pollute the real
  `jobs.sqlite3` or `digests/`. It makes real network requests; keep it to one
  run unless investigating.
- Never run tests with real SMTP credentials.

## Architecture

- `jobs.py` — the entire runnable tool. Keep it a single script unless the user
  explicitly asks for a package split.
- `companies.json` — seed config. Active entries must be verified; disabled
  entries carry `todo` explanations.
- `tests/test_jobs.py` — offline `unittest` suite with inline ATS fixtures.
- `README.md` — user-facing setup, ATS notes, scheduling.
- `jobs.sqlite3` and `digests/` — generated runtime state, gitignored.

Important sections in `jobs.py`:

1. Data models and text/date/salary helpers.
2. Filtering and scoring.
3. ATS and public feed adapters (`greenhouse`, `lever`, `personio`, `workable`,
   `smartrecruiters`, `recruitee`, `ashby`, `workday`, `arbeitnow`, `remotive`,
   `jobicy`, `adzuna`, `remoteok`, `weworkremotely`, `himalayas`,
   `workingnomads`, `landingjobs`).
4. HTTP client, config loader, SQLite store.
5. Digest, email, CLI orchestration.

## Invariants (do not regress)

1. **Only supported public ATS and job-board API sources.** No Google, LinkedIn,
   Indeed, karriere.at, headless browsers, Selenium, CAPTCHA solving, login
   walls, or HTML scraping of a feed-disabled Personio tenant.
2. **Never invent or guess an ATS token.** A token is added only after a live
   public endpoint returns that employer's jobs. If unsure, leave the entry
   `"enabled": false` with a `todo`.
3. **One HTTP GET per enabled company per run.** Do not add pagination loops or
   retry storms. SmartRecruiters is capped at one page; log the cap.
4. **At least one second between request starts.** `request_interval_seconds`
   below `1.0` must be rejected.
5. **Real, truthful User-Agent.** Do not impersonate a browser.
6. **First-publication dates only.** Greenhouse `first_published`, Lever
   `createdAt`, Personio `createdAt`, Workable `published_on`/`created_at`,
   SmartRecruiters `releasedDate`, Recruitee `created_at`. Never use
   `updated_at`/`updatedAt`.
7. **One broken feed must not kill the run.** Every fetch/parse is caught at the
   `fetch_company` boundary, logged, and skipped. The digest is still written.
8. **Every seen ID is stored.** Mark all successfully fetched postings, including
   filtered-out ones, after the digest is safely written. Repeat runs show only
   new IDs.
9. **Empty runs are successful.** Print exactly `no new postings today.` Do not
   create or overwrite a digest file when there are no new matches; preserve the
   previous digest. Email may still send an empty summary when configured.
10. **No secrets in tracked files.** SMTP credentials come from
    `JOBHUNTER_*` environment variables. Do not add `.env` or credentials to the
    repo.
11. **No new runtime dependency without explicit user approval.** Runtime is the
    standard library plus `requests`. Tests use stdlib `unittest`.
12. **URLs must open the actual posting.** Prefer the ATS-provided
    `absolute_url`/`hostedUrl`/`careers_url`; construct only documented stable
    patterns (`smartrecruiters`, `personio`). Never output an API URL as the
    application link.

## Scoring contract

Exactly these weights:

- `+3` body looks English (stopword heuristic)
- `+1` ATS language field starts with `en`
- `+1` English requirement/working-language mention
- `-1` German advantageous / "Deutsch von Vorteil"
- `-4` German required / "Deutsch fließend" / "verhandlungssicher"
- `+2` title matches field keywords
- `+2` entry-level / internship / working-student / junior / graduate / trainee title
- `-2` ad requires more than `soft_experience_years` (e.g., `3–4` years when `soft_experience_years: 2`)

Tiers: `>= 4` MUST READ, `0..3` MAYBE, `< 0` DROP.

Location: in-person in Vienna/Wien, or remote with explicit
Austria/EU/Europe/EMEA/DACH scope (rejecting non-Vienna Austrian in-person
cities, USA/Global/Worldwide listings, country-locked remote listings outside
Austria, and non-Vienna ads requiring relocation). A bare "Remote" is not
enough.

Experience limit: `max_experience_years` hard-drops ads whose body requires more
years of experience than configured (`4` in `companies.json`, dropping `5+`
year requirements), while `soft_experience_years` (`2` in `companies.json`)
penalizes `3–4` year roles by `-2` points. Excluded postings are still recorded
as seen.

Title keywords: data, analytics, analyst, BI, ML, machine learning, AI, Python,
engineer, internship, working student, praktikum. Short keywords use word
boundaries.

Seniority exclusion: titles containing any `exclude_title_keywords` entry are
dropped before scoring. Default is `["senior", "sr"]`; matching is
case-insensitive and word-bounded. `[]` disables the exclusion. Excluded
postings are still recorded as seen.

## Config conventions

- Valid JSON only. JSON has no comments; use `"enabled": false` plus `"todo"`.
- One company is one JSON object.
- Enabled companies need a supported `ats` and a non-empty token.
- `exclude_title_keywords` is a JSON array of strings; `[]` disables seniority
  exclusion. Do not silently hard-code extra exclusions.
- Personio tenants on `.jobs.personio.com` need `base_url`; it must be HTTPS and
  an actual Personio host.
- `params` is for documented server-side filters (e.g. SmartRecruiters
  `{"country": "at"}`), not for bypassing the one-request rule.

## Code style

- Keep type hints on public/internal functions where practical.
- Prefer small pure helpers; adapters return normalized `Posting` objects.
- Handle malformed ATS data defensively. A bad item should be skipped, but a
  malformed response should raise a clear `FeedError` and be logged once.
- Do not log credentials, email bodies with secrets, or full SMTP responses.
- Use ASCII in console output where practical; the digest is UTF-8 and may
  contain names with umlauts.
- Keep comments explaining non-obvious API quirks, not restating code.

## Testing expectations

- Every adapter change needs a fixture-based test for IDs, URL, date source,
  location, language, and salary behavior.
- Every scoring change needs exact-weight tests, including German-required and
  German-advantageous cases.
- Every config change needs a loader test.
- Keep tests offline. Mock feeds; do not call live APIs in `unittest`.
- Before finishing: run tests, `py_compile`, and a single live smoke run with
  temp DB/output. Then remove `_smoke*` files.

## Review checklist for agents

- Did I add any guessed token? If yes, revert and disable it.
- Did I accidentally use `updated_at` as a posting date? If yes, fix.
- Does a failure in one company still produce a digest? Verify.
- Does an empty run print `no new postings today.` and preserve an existing
  digest file?
- Is the request interval still at least 1 second?
- Is every displayed URL a human-facing posting URL?
- Did I add a dependency, secret, or scrape path that violates the rules?
- Did I update README/AGENTS when behavior or config changed?

## Git / delivery conventions

- Prefer small, focused commits with imperative messages, e.g.
  `Add Personio XML adapter` or `Fix SmartRecruiters URL construction`.
- Never commit generated databases, digest files, logs, `.venv`, or secrets.
- If a behavior change affects the user, update `README.md` in the same change.
- Report live-feed limitations honestly; do not claim a company is supported
  because a token "looks right".
