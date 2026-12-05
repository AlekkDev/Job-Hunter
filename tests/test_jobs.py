"""Offline unit tests for JobHunter.

Run with:  python -m unittest discover -s tests -v
No network access is required.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch

import jobs
import events_jobs


def make_posting(**overrides: object) -> jobs.Posting:
    values: dict[str, object] = {
        "company": "Example",
        "ats": "greenhouse",
        "token": "example",
        "job_id": "1",
        "title": "Data Engineer",
        "location": "Vienna, Austria",
        "url": "https://example.test/jobs/1",
        "description": "",
        "published_at": datetime(2026, 1, 2, tzinfo=timezone.utc),
        "language": "",
        "salary": "",
        "remote": False,
    }
    values.update(overrides)
    return jobs.Posting(**values)  # type: ignore[arg-type]


def make_feed(
    payload: object, url: str = "https://example.test/feed"
) -> jobs.FetchedFeed:
    return jobs.FetchedFeed(
        url=url, content=json.dumps(payload).encode("utf-8"), status_code=200
    )


def make_company(**overrides: object) -> jobs.Company:
    values: dict[str, object] = {
        "name": "Example",
        "ats": "greenhouse",
        "token": "example",
    }
    values.update(overrides)
    return jobs.Company(**values)  # type: ignore[arg-type]


class ConfigTests(unittest.TestCase):
    def test_loads_active_and_skips_disabled_todo_entries(self) -> None:
        payload = {
            "settings": {"request_interval_seconds": 1.5},
            "companies": [
                {
                    "name": "Active",
                    "ats": "greenhouse",
                    "token": "active",
                    "enabled": True,
                },
                {
                    "name": "Custom portal",
                    "ats": "unknown",
                    "token": "",
                    "enabled": False,
                    "todo": "TODO verify",
                },
            ],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "companies.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            config = jobs.load_config(path)
        self.assertEqual(len(config.companies), 2)
        self.assertEqual(
            [company.name for company in config.enabled_companies], ["Active"]
        )
        self.assertEqual(config.settings.request_interval_seconds, 1.5)
        self.assertEqual(config.settings.exclude_title_keywords, ("senior", "sr"))

    def test_can_disable_seniority_exclusion(self) -> None:
        payload = {
            "settings": {"exclude_title_keywords": []},
            "companies": [
                {"name": "A", "ats": "greenhouse", "token": "a", "enabled": True}
            ],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "companies.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            config = jobs.load_config(path)
        self.assertEqual(config.settings.exclude_title_keywords, ())

    def test_rejects_guessed_unsupported_active_ats(self) -> None:
        payload = {
            "companies": [
                {"name": "Bad", "ats": "successfactors", "token": "x", "enabled": True}
            ]
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "companies.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(jobs.ConfigError):
                jobs.load_config(path)

    def test_enforces_one_request_per_second(self) -> None:
        payload = {
            "settings": {"request_interval_seconds": 0.5},
            "companies": [
                {"name": "A", "ats": "greenhouse", "token": "a", "enabled": True}
            ],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "companies.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(jobs.ConfigError):
                jobs.load_config(path)

    def test_loads_custom_title_keywords_and_workday_company(self) -> None:
        payload = {
            "settings": {"title_keywords": ["developer", "it"]},
            "companies": [
                {
                    "name": "Example WD",
                    "ats": "workday",
                    "token": "example/External",
                    "base_url": "https://example.wd3.myworkdayjobs.com",
                    "params": {"searchText": "Vienna"},
                    "enabled": True,
                }
            ],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "companies.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            config = jobs.load_config(path)
        self.assertEqual(config.settings.title_keywords, ("developer", "it"))
        self.assertEqual(config.enabled_companies[0].ats, "workday")

    def test_rejects_invalid_workday_config(self) -> None:
        bad_host = {
            "companies": [
                {
                    "name": "Bad WD",
                    "ats": "workday",
                    "token": "example/External",
                    "base_url": "https://example.com",
                    "enabled": True,
                }
            ]
        }
        bad_token = {
            "companies": [
                {
                    "name": "Bad WD",
                    "ats": "workday",
                    "token": "noslash",
                    "base_url": "https://example.wd3.myworkdayjobs.com",
                    "enabled": True,
                }
            ]
        }
        with tempfile.TemporaryDirectory() as directory:
            for payload in (bad_host, bad_token):
                path = Path(directory) / "companies.json"
                path.write_text(json.dumps(payload), encoding="utf-8")
                with self.assertRaises(jobs.ConfigError):
                    jobs.load_config(path)

    def test_seed_companies_json_is_valid(self) -> None:
        config = jobs.load_config(Path("companies.json"))
        self.assertGreaterEqual(len(config.enabled_companies), 30)
        self.assertIn("developer", config.settings.title_keywords)
        self.assertIn("ceo", config.settings.exclude_title_keywords)
        self.assertEqual(config.settings.max_experience_years, 4)
        self.assertEqual(config.settings.soft_experience_years, 2)
        self.assertEqual(config.settings.location_scope, "vienna_or_eu_remote")

    def test_events_companies_json_is_valid(self) -> None:
        config = jobs.load_config(Path("companies-events.json"))
        self.assertGreaterEqual(len(config.enabled_companies), 10)
        self.assertIn("event", config.settings.title_keywords)
        self.assertEqual(config.settings.location_scope, "austria")
        self.assertTrue(
            jobs.title_excluded(
                "IT Project Manager", config.settings.exclude_title_keywords
            )
        )
        self.assertTrue(
            jobs.title_excluded(
                "Software Engineer", config.settings.exclude_title_keywords
            )
        )
        self.assertFalse(
            jobs.title_excluded(
                "Event Manager", config.settings.exclude_title_keywords
            )
        )

    def test_events_jobs_entrypoint_injects_defaults(self) -> None:
        argv = events_jobs.build_argv(["--no-email", "-v"])
        self.assertIn("--config", argv)
        self.assertIn("companies-events.json", argv)
        self.assertIn("--db", argv)
        self.assertIn("events.sqlite3", argv)
        self.assertIn("--output", argv)
        self.assertTrue(any("events-digest-" in part for part in argv))
        self.assertEqual(argv[-2:], ["--no-email", "-v"])

        override = events_jobs.build_argv(["--output", "custom.md"])
        self.assertEqual(override.count("--output"), 1)
        self.assertIn("custom.md", override)


class MatchingTests(unittest.TestCase):
    def test_title_matching_uses_word_boundaries_for_short_keywords(self) -> None:
        self.assertTrue(jobs.title_matches("Senior AI Engineer"))
        self.assertTrue(jobs.title_matches("BI Analyst"))
        self.assertTrue(jobs.title_matches("Machine-Learning Engineer"))
        self.assertFalse(jobs.title_matches("Retail Assistant"))
        self.assertFalse(jobs.title_matches("HTML Developer"))

    def test_seniority_exclusion(self) -> None:
        self.assertTrue(jobs.title_excluded("Senior Data Engineer"))
        self.assertTrue(jobs.title_excluded("Sr. Data Analyst"))
        self.assertTrue(jobs.title_excluded("SENIOR ENGINEER"))
        self.assertFalse(jobs.title_excluded("Seniority Analyst"))
        self.assertFalse(jobs.title_excluded("SRE"))
        self.assertFalse(jobs.title_excluded("Data Engineer"))
        self.assertFalse(jobs.title_excluded("Senior Data Engineer", ()))

        strict = (
            "senior",
            "sr",
            "staff",
            "principal",
            "lead",
            "head",
            "director",
            "vp",
            "chief",
            "ceo",
            "cto",
            "manager",
            "architect",
        )
        for excluded in (
            "Staff Software Engineer",
            "Principal Data Scientist",
            "Engineering Manager",
            "Head of IT",
            "Chief Technology Officer",
            "CEO",
            "CTO",
            "VP of Engineering",
            "Director of Analytics",
            "Tech Lead",
            "Solutions Architect",
        ):
            self.assertTrue(jobs.title_excluded(excluded, strict), excluded)
        for allowed in (
            "Junior Software Developer",
            "IT Support Specialist",
            "Working Student Python",
            "SRE",
            "Master Thesis Data Science",
        ):
            self.assertFalse(jobs.title_excluded(allowed, strict), allowed)

    def test_custom_broad_title_keywords(self) -> None:
        broad = ("developer", "software", "it", "qa", "devops")
        self.assertTrue(jobs.title_matches("Junior Software Developer", broad))
        self.assertTrue(jobs.title_matches("IT Support Engineer", broad))
        self.assertTrue(jobs.title_matches("QA Automation", broad))
        self.assertFalse(jobs.title_matches("Digital Marketing Specialist", broad))

    def test_location_filter(self) -> None:
        self.assertTrue(jobs.location_qualifies("Vienna, Austria"))
        self.assertTrue(jobs.location_qualifies("Wien"))
        self.assertTrue(jobs.location_qualifies("Remote - Europe"))
        self.assertTrue(jobs.location_qualifies("Remote, Austria"))
        self.assertTrue(jobs.location_qualifies("Remote (EMEA)"))
        self.assertTrue(
            jobs.location_qualifies("Remote Ireland; Remote, Austria; Remote, Germany")
        )
        # No non-Vienna in-person Austria, no US/Global/Worldwide, no relocation
        self.assertFalse(jobs.location_qualifies("Salzburg, Austria"))
        self.assertFalse(jobs.location_qualifies("Linz, Oberösterreich, Austria"))
        self.assertFalse(jobs.location_qualifies("Worldwide", remote=True))
        self.assertFalse(jobs.location_qualifies("Remote, Global", remote=True))
        self.assertFalse(jobs.location_qualifies("Europe, USA", remote=True))
        self.assertFalse(jobs.location_qualifies("Remote, Poland, EMEA", remote=True))
        self.assertFalse(jobs.location_qualifies("Europe, Dublin, Ireland", remote=True))
        self.assertFalse(
            jobs.location_qualifies(
                "Remote - Europe",
                remote=True,
                description="Relocation required to our Berlin office.",
            )
        )
        self.assertFalse(jobs.location_qualifies("Remote"))
        self.assertFalse(jobs.location_qualifies("Remote - US"))
        self.assertFalse(jobs.location_qualifies("Berlin, Germany"))
        self.assertFalse(jobs.location_qualifies("Wiener Neustadt"))

        # Austria-wide scope includes Vienna, nearby Lower Austria, and Austrian cities
        self.assertTrue(
            jobs.location_qualifies("Wiener Neustadt", scope="austria")
        )
        self.assertTrue(
            jobs.location_qualifies("St. Pölten, Niederösterreich", scope="austria")
        )
        self.assertTrue(
            jobs.location_qualifies("Salzburg, Austria", scope="austria")
        )
        self.assertFalse(
            jobs.location_qualifies("Berlin, Germany", scope="austria")
        )

    def test_experience_years_filter(self) -> None:
        self.assertTrue(
            jobs.exceeds_max_experience("3+ years of Python experience required.", 2)
        )
        self.assertTrue(
            jobs.exceeds_max_experience("We require 3-5 years of relevant experience.", 2)
        )
        self.assertTrue(
            jobs.exceeds_max_experience("At least 4 years of software engineering experience.", 2)
        )
        self.assertTrue(
            jobs.exceeds_max_experience("Mindestens 3 Jahre Berufserfahrung in IT.", 2)
        )
        self.assertFalse(
            jobs.exceeds_max_experience("1-3 years of experience in data analytics.", 2)
        )
        self.assertFalse(
            jobs.exceeds_max_experience("2+ years of experience with SQL.", 2)
        )
        self.assertFalse(
            jobs.exceeds_max_experience("Founded 15 years ago, 3-year Bachelor degree.", 2)
        )
        self.assertFalse(
            jobs.exceeds_max_experience("5+ years of experience.", None)
        )

    def test_entry_level_and_internship_titles_get_higher_score(self) -> None:
        english = (
            "We are looking for an engineer to join our team. "
            "You will work with Python and SQL. This role is part of our "
            "analytics team and you will build data pipelines."
        )
        regular = make_posting(title="Data Engineer", description=english, language="en")
        intern = make_posting(title="Data Engineer Intern", description=english, language="en")
        junior = make_posting(title="Junior Software Developer", description=english, language="en")
        regular_score, _, _ = jobs.score_posting(regular)
        intern_score, _, intern_reasons = jobs.score_posting(intern)
        junior_score, _, _ = jobs.score_posting(junior, ("developer",))
        self.assertEqual(intern_score, regular_score + 2)
        self.assertEqual(junior_score, regular_score + 2)
        self.assertIn("Entry-level / internship / junior role", intern_reasons)
        self.assertFalse(jobs.is_entry_level_title("International Markets Analyst"))

        mid = make_posting(
            title="Data Engineer",
            description=english + " 3+ years of software engineering experience.",
            language="en",
        )
        mid_score, _, mid_reasons = jobs.score_posting(mid, soft_experience_years=2)
        self.assertEqual(mid_score, regular_score - 2)
        self.assertIn("Requires >2 years experience", mid_reasons)

    def test_english_body_heuristic(self) -> None:
        english = (
            "We are looking for a data engineer to join our team. "
            "You will work with Python and SQL, and this role is part of "
            "our analytics team. You will build data pipelines."
        )
        german = (
            "Wir suchen einen Data Engineer für unser Team. "
            "Sie arbeiten mit Python und SQL. Die Stelle ist Teil unseres "
            "Analytics-Teams und Sie bauen Datenpipelines."
        )
        self.assertTrue(jobs.looks_english(english))
        self.assertFalse(jobs.looks_english(german))

    def test_scoring_weights_and_tiers(self) -> None:
        english = (
            "We are looking for a data engineer to join our team. "
            "You will work with Python and SQL. This role is part of our "
            "analytics team and you will build data pipelines. "
            "Fluent English is required for this role."
        )
        posting = make_posting(description=english, language="en")
        score, tier, reasons = jobs.score_posting(posting)
        self.assertEqual(score, 7)
        self.assertEqual(tier, jobs.MUST_READ)
        self.assertIn("English body", reasons)
        self.assertIn("ATS language is English", reasons)
        self.assertIn("English mentioned as a requirement/working language", reasons)

        maybe = make_posting(
            description=(
                "Wir suchen einen Data Engineer für unser Team. "
                "Sie arbeiten mit Python und SQL. Die Stelle ist Teil unseres "
                "Analytics-Teams. Deutsch von Vorteil."
            )
        )
        score, tier, _ = jobs.score_posting(maybe)
        self.assertEqual(score, 1)
        self.assertEqual(tier, jobs.MAYBE)

        dropped = make_posting(
            description=(
                "Wir suchen einen Data Engineer für unser Team. "
                "Sie arbeiten mit Python und SQL. Deutsch fließend."
            )
        )
        score, tier, _ = jobs.score_posting(dropped)
        self.assertEqual(score, -2)
        self.assertEqual(tier, jobs.DROP)

    def test_negated_language_requirement_is_not_counted(self) -> None:
        self.assertFalse(jobs.english_requirement("English is not required."))
        self.assertFalse(jobs.german_required("German is not required."))
        self.assertFalse(jobs.german_advantage("German is not required."))
        self.assertTrue(jobs.english_requirement("Fluent English required."))
        self.assertTrue(jobs.german_required("Deutsch verhandlungssicher."))

    def test_location_deduplication_keeps_the_specific_form(self) -> None:
        self.assertEqual(
            jobs._dedupe_text(["Vienna", "Vienna, Austria", "Vienna"]),
            "Vienna, Austria",
        )


class CollectionTests(unittest.TestCase):
    def test_senior_titles_are_excluded_before_scoring(self) -> None:
        payload = {
            "jobs": [
                {
                    "id": 1,
                    "title": "Senior Data Engineer",
                    "location": {"name": "Vienna, Austria"},
                    "absolute_url": "https://example.test/jobs/1",
                    "content": (
                        "We are a data team. You will work with Python and SQL. "
                        "This role is part of our analytics team."
                    ),
                    "first_published": "2026-01-01T00:00:00Z",
                    "language": "en",
                },
                {
                    "id": 2,
                    "title": "Data Engineer",
                    "location": {"name": "Vienna, Austria"},
                    "absolute_url": "https://example.test/jobs/2",
                    "content": (
                        "We are a data team. You will work with Python and SQL. "
                        "This role is part of our analytics team."
                    ),
                    "first_published": "2026-01-01T00:00:00Z",
                    "language": "en",
                },
            ]
        }

        class FakeClient:
            def get(self, url: str) -> jobs.FetchedFeed:
                return make_feed(payload, url)

        with tempfile.TemporaryDirectory() as directory:
            with jobs.SeenStore(Path(directory) / "jobs.sqlite3") as store:
                scored, fetched, failures = jobs.collect_matches(
                    [make_company()],
                    FakeClient(),
                    store,
                    jobs.Settings(),
                )

        self.assertEqual(failures, [])
        self.assertEqual(len(fetched), 2)
        self.assertEqual([item.posting.title for item in scored], ["Data Engineer"])


class AdapterTests(unittest.TestCase):
    def test_greenhouse_uses_first_published_not_updated_at(self) -> None:
        payload = {
            "jobs": [
                {
                    "id": 1001,
                    "title": "Data Engineer",
                    "location": {"name": "Vienna, Austria"},
                    "absolute_url": "https://job-boards.eu.greenhouse.io/example/jobs/1001",
                    "content": (
                        "&lt;p&gt;We are a data team. You will work with Python "
                        "and SQL. Fluent English is required.&lt;/p&gt;"
                    ),
                    "first_published": "2025-01-02T08:00:00Z",
                    "updated_at": "2026-12-01T08:00:00Z",
                    "language": "en",
                    "pay_input_ranges": [
                        {
                            "min_cents": 6000000,
                            "max_cents": 8000000,
                            "currency_type": "EUR",
                            "interval": "year",
                        }
                    ],
                }
            ]
        }
        postings = jobs._parse_greenhouse(make_feed(payload), make_company())
        self.assertEqual(len(postings), 1)
        posting = postings[0]
        self.assertEqual(posting.published_date, "2025-01-02")
        self.assertEqual(posting.location, "Vienna, Austria")
        self.assertEqual(posting.language, "en")
        self.assertIn("€60,000", posting.salary)
        self.assertEqual(
            posting.url,
            "https://job-boards.eu.greenhouse.io/example/jobs/1001",
        )
        self.assertTrue(jobs.looks_english(posting.description))

    def test_greenhouse_does_not_substitute_updated_at(self) -> None:
        payload = {
            "jobs": [
                {
                    "id": 1002,
                    "title": "Data Analyst",
                    "location": {"name": "Vienna, Austria"},
                    "absolute_url": "https://job-boards.eu.greenhouse.io/example/jobs/1002",
                    "content": "<p>English body.</p>",
                    "updated_at": "2026-12-01T08:00:00Z",
                }
            ]
        }
        postings = jobs._parse_greenhouse(make_feed(payload), make_company())
        self.assertEqual(len(postings), 1)
        self.assertIsNone(postings[0].published_at)

    def test_lever_parses_created_at_and_lists(self) -> None:
        payload = [
            {
                "id": "abc",
                "text": "Working Student Data Analytics",
                "categories": {"allLocations": ["Vienna, Austria"]},
                "hostedUrl": "https://jobs.lever.co/example/abc",
                "descriptionPlain": (
                    "We are a data team. You will work with Python and SQL. "
                    "This role is part of our analytics team."
                ),
                "lists": [
                    {
                        "text": "Requirements",
                        "content": "<li>Fluent English</li>",
                    }
                ],
                "createdAt": 1735804800000,
                "updatedAt": 1767225600000,
            }
        ]
        postings = jobs._parse_lever(make_feed(payload), make_company(ats="lever"))
        self.assertEqual(len(postings), 1)
        self.assertEqual(postings[0].published_at.year, 2025)
        self.assertEqual(postings[0].url, "https://jobs.lever.co/example/abc")
        self.assertIn("Fluent English", postings[0].description)

    def test_personio_parses_xml_and_builds_application_url(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <workzag-jobs>
          <position>
            <id>123</id>
            <office>Vienna</office>
            <additionalOffices><office>Austria</office></additionalOffices>
            <name>Data Analyst</name>
            <jobDescriptions>
              <jobDescription>
                <name>What you will do</name>
                <value><![CDATA[<p>We are an analytics team. You will work with SQL and Python. English is required.</p>]]></value>
              </jobDescription>
            </jobDescriptions>
            <createdAt>2025-02-03T10:00:00+00:00</createdAt>
          </position>
        </workzag-jobs>
        """
        feed = jobs.FetchedFeed(
            url="https://example.jobs.personio.com/xml",
            content=xml.encode("utf-8"),
            status_code=200,
        )
        company = make_company(
            ats="personio",
            token="example",
            base_url="https://example.jobs.personio.com",
        )
        postings = jobs._parse_personio(feed, company)
        self.assertEqual(len(postings), 1)
        self.assertEqual(postings[0].location, "Vienna, Austria")
        self.assertEqual(postings[0].url, "https://example.jobs.personio.com/job/123")
        self.assertEqual(postings[0].published_date, "2025-02-03")

    def test_smartrecruiters_parses_language_location_and_url(self) -> None:
        payload = {
            "totalFound": 1,
            "content": [
                {
                    "id": "744000000000001",
                    "name": "Data Analyst",
                    "location": {
                        "city": "Vienna",
                        "region": "",
                        "country": "at",
                        "fullLocation": "Vienna, , Austria",
                        "remote": False,
                    },
                    "releasedDate": "2025-03-04T12:00:00.000Z",
                    "language": {"code": "en"},
                }
            ],
        }
        postings = jobs._parse_smartrecruiters(
            make_feed(payload), make_company(ats="smartrecruiters", token="Example")
        )
        self.assertEqual(len(postings), 1)
        posting = postings[0]
        self.assertEqual(posting.published_date, "2025-03-04")
        self.assertEqual(posting.language, "en")
        self.assertEqual(posting.location, "Vienna, Austria")
        self.assertEqual(
            posting.url,
            "https://jobs.smartrecruiters.com/Example/744000000000001",
        )

    def test_workable_and_recruitee_parse(self) -> None:
        workable = {
            "jobs": [
                {
                    "title": "Data Engineer",
                    "shortcode": "ABC123",
                    "url": "https://apply.workable.com/j/ABC123",
                    "published_on": "2025-04-05",
                    "city": "Vienna",
                    "country": "Austria",
                    "description": "<p>We are a data team. Fluent English is required.</p>",
                    "telecommuting": False,
                }
            ]
        }
        postings = jobs._parse_workable(
            make_feed(workable), make_company(ats="workable", token="example")
        )
        self.assertEqual(len(postings), 1)
        self.assertEqual(postings[0].published_date, "2025-04-05")

        recruitee = {
            "offers": [
                {
                    "id": 55,
                    "title": "Data Engineer",
                    "location": "Vienna, Austria",
                    "careers_url": "https://example.recruitee.com/o/data-engineer",
                    "created_at": "2025-05-06T12:00:00Z",
                    "description": "<p>We are a data team. Fluent English is required.</p>",
                }
            ]
        }
        postings = jobs._parse_recruitee(
            make_feed(recruitee), make_company(ats="recruitee", token="example")
        )
        self.assertEqual(len(postings), 1)
        self.assertEqual(postings[0].published_date, "2025-05-06")

    def test_ashby_parses_locations_published_at_and_skips_unlisted(self) -> None:
        payload = {
            "jobs": [
                {
                    "id": "ash-1",
                    "title": "Software Engineer",
                    "location": "Vienna, Austria",
                    "secondaryLocations": [{"location": "Remote (EMEA)"}],
                    "isListed": True,
                    "isRemote": True,
                    "publishedAt": "2026-09-22T18:21:27Z",
                    "jobUrl": "https://jobs.ashbyhq.com/example/ash-1",
                    "descriptionPlain": "We are looking for a software engineer. Salary €65,000.",
                },
                {
                    "id": "ash-2",
                    "title": "Hidden Role",
                    "location": "Vienna, Austria",
                    "isListed": False,
                    "jobUrl": "https://jobs.ashbyhq.com/example/ash-2",
                },
            ]
        }
        postings = jobs._parse_ashby(
            make_feed(payload), make_company(ats="ashby", token="example")
        )
        self.assertEqual(len(postings), 1)
        posting = postings[0]
        self.assertEqual(posting.job_id, "ash-1")
        self.assertEqual(posting.location, "Vienna, Austria, Remote (EMEA)")
        self.assertEqual(posting.published_date, "2026-09-22")
        self.assertTrue(posting.remote)
        self.assertEqual(posting.salary, "€65,000")
        self.assertEqual(posting.url, "https://jobs.ashbyhq.com/example/ash-1")

    def test_workday_parses_postings_and_uses_post_json(self) -> None:
        payload = {
            "total": 1,
            "jobPostings": [
                {
                    "title": "Junior Cloud Engineer",
                    "locationsText": "2 Locations",
                    "externalPath": "/job/Vienna---Office/Junior-Cloud-Engineer_JR123",
                    "postedOn": "Posted 3 Days Ago",
                    "bulletFields": ["JR123"],
                }
            ],
        }
        company = make_company(
            name="Example WD",
            ats="workday",
            token="example/External",
            base_url="https://example.wd3.myworkdayjobs.com",
            params={"searchText": "Vienna"},
        )
        calls: list[tuple[str, object]] = []

        class FakePostClient:
            def post_json(self, url: str, body: object) -> jobs.FetchedFeed:
                calls.append((url, body))
                return make_feed(payload, url)

        outcome = jobs.fetch_company(FakePostClient(), company)
        self.assertIsNone(outcome.error)
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            calls[0][0],
            "https://example.wd3.myworkdayjobs.com/wday/cxs/example/External/jobs",
        )
        self.assertEqual(len(outcome.postings), 1)
        posting = outcome.postings[0]
        self.assertEqual(posting.job_id, "JR123")
        self.assertIn("Vienna", posting.location)
        self.assertTrue(jobs.location_qualifies(posting.location))
        self.assertEqual(
            posting.url,
            "https://example.wd3.myworkdayjobs.com/en-US/External/job/Vienna---Office/Junior-Cloud-Engineer_JR123",
        )
        self.assertIsNotNone(posting.published_at)
        self.assertIsNone(jobs._parse_workday_posted_on("Posted 30+ Days Ago"))

    def test_aggregators_arbeitnow_remotive_and_jobicy_parse(self) -> None:
        arbeitnow = {
            "data": [
                {
                    "slug": "python-dev-vienna-1",
                    "company_name": "Vienna Tech GmbH",
                    "title": "Python Developer",
                    "description": "<p>We are a tech team in Vienna. Fluent English is required.</p>",
                    "remote": True,
                    "url": "https://www.arbeitnow.com/jobs/companies/vienna-tech/python-dev-vienna-1",
                    "location": "Vienna, Austria",
                    "created_at": 1735804800,
                }
            ]
        }
        an_postings = jobs._parse_arbeitnow(
            make_feed(arbeitnow), make_company(ats="arbeitnow", token="arbeitnow")
        )
        self.assertEqual(len(an_postings), 1)
        self.assertEqual(an_postings[0].company, "Vienna Tech GmbH")
        self.assertEqual(an_postings[0].published_at.year, 2025)

        remotive = {
            "jobs": [
                {
                    "id": 991,
                    "url": "https://remotive.com/remote-jobs/software-dev/backend-991",
                    "title": "Backend Developer",
                    "company_name": "RemoteCo",
                    "publication_date": "2026-11-10T10:00:00",
                    "candidate_required_location": "Worldwide",
                    "salary": "$70,000 - $90,000",
                    "description": "<p>We are building APIs in Python.</p>",
                }
            ]
        }
        rem_postings = jobs._parse_remotive(
            make_feed(remotive), make_company(ats="remotive", token="remotive")
        )
        self.assertEqual(len(rem_postings), 1)
        self.assertEqual(rem_postings[0].company, "RemoteCo")
        self.assertTrue(rem_postings[0].remote)
        self.assertFalse(
            jobs.location_qualifies(rem_postings[0].location, rem_postings[0].remote)
        )
        self.assertEqual(rem_postings[0].salary, "$70,000 - $90,000")

        jobicy = {
            "jobs": [
                {
                    "id": 442,
                    "url": "https://jobicy.com/jobs/442-devops-engineer",
                    "jobTitle": "DevOps Engineer",
                    "companyName": "EuroCloud",
                    "jobGeo": "Europe",
                    "pubDate": "2026-12-01T09:00:00+00:00",
                    "jobDescription": "<p>Join our European platform team.</p>",
                    "salaryMin": 55000,
                    "salaryMax": 70000,
                    "salaryCurrency": "EUR",
                    "salaryPeriod": "yearly",
                }
            ]
        }
        jobicy_postings = jobs._parse_jobicy(
            make_feed(jobicy), make_company(ats="jobicy", token="jobicy-europe")
        )
        self.assertEqual(len(jobicy_postings), 1)
        self.assertEqual(jobicy_postings[0].company, "EuroCloud")
        self.assertEqual(jobicy_postings[0].published_date, "2026-12-01")
        self.assertIn("€55,000", jobicy_postings[0].salary)

    def test_adzuna_parses_results_and_skips_when_credentials_missing(self) -> None:
        payload = {
            "count": 120,
            "results": [
                {
                    "id": "998877",
                    "title": "Junior Python Developer",
                    "description": "We are looking for a developer in Vienna. Fluent English required.",
                    "created": "2026-12-01T12:00:00Z",
                    "redirect_url": "https://www.adzuna.at/details/998877",
                    "company": {"display_name": "Vienna Labs GmbH"},
                    "location": {
                        "display_name": "Wien, Österreich",
                        "area": ["Österreich", "Wien"],
                    },
                    "salary_min": 45000,
                    "salary_max": 55000,
                }
            ],
        }
        company = make_company(
            name="Adzuna Vienna IT",
            ats="adzuna",
            token="at",
            params={"where": "Vienna", "category": "it-jobs"},
        )
        postings = jobs._parse_adzuna(make_feed(payload), company)
        self.assertEqual(len(postings), 1)
        posting = postings[0]
        self.assertEqual(posting.company, "Vienna Labs GmbH")
        self.assertEqual(posting.published_date, "2026-12-01")
        self.assertEqual(posting.url, "https://www.adzuna.at/details/998877")
        self.assertIn("€45,000", posting.salary)
        self.assertTrue(jobs.location_qualifies(posting.location))

        with patch.dict("os.environ", {}, clear=True):
            outcome = jobs.fetch_company(object(), company)  # type: ignore[arg-type]
        self.assertIsNone(outcome.error)
        self.assertEqual(outcome.postings, ())

        with patch.dict(
            "os.environ",
            {"JOBHUNTER_ADZUNA_APP_ID": "id123", "JOBHUNTER_ADZUNA_APP_KEY": "secret999"},
            clear=True,
        ):
            url = jobs._adzuna_url(company)
            tagged_url = jobs._adzuna_url(
                make_company(name="Adzuna Events", ats="adzuna", token="at.event-wien")
            )
        self.assertIn("api.adzuna.com/v1/api/jobs/at/search/1", url)
        self.assertIn("api.adzuna.com/v1/api/jobs/at/search/1", tagged_url)
        self.assertIn("where=Vienna", url)
        self.assertNotIn("secret999", jobs._redact_url_secrets(url))

    def test_free_remote_apis_parse(self) -> None:
        remoteok = [
            {"legal": "Notice"},
            {
                "id": "1138413",
                "company": "EuroTech",
                "position": "Junior Python Engineer",
                "location": "Europe",
                "date": "2026-12-01T19:00:56+00:00",
                "url": "https://remoteok.com/remote-jobs/1138413",
                "description": "<p>We are hiring in Europe. Fluent English required.</p>",
                "salary_min": 50000,
                "salary_max": 70000,
            },
        ]
        rok = jobs._parse_remoteok(
            make_feed(remoteok), make_company(ats="remoteok", token="remoteok")
        )
        self.assertEqual(len(rok), 1)
        self.assertEqual(rok[0].company, "EuroTech")
        self.assertEqual(rok[0].published_date, "2026-12-01")
        self.assertIn("$50,000", rok[0].salary)

        wwr_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><item>
          <title>Acme EU: Junior Data Analyst</title>
          <region>Europe Only</region>
          <description><![CDATA[<p>Remote in Europe. English required.</p>]]></description>
          <pubDate>Wed, 02 Dec 2026 19:40:48 +0000</pubDate>
          <guid>https://weworkremotely.com/remote-jobs/acme-eu-junior-data-analyst</guid>
          <link>https://weworkremotely.com/remote-jobs/acme-eu-junior-data-analyst</link>
        </item></channel></rss>"""
        wwr = jobs._parse_weworkremotely(
            jobs.FetchedFeed(
                url="https://weworkremotely.com/remote-jobs.rss",
                content=wwr_xml.encode("utf-8"),
                status_code=200,
            ),
            make_company(ats="weworkremotely", token="weworkremotely"),
        )
        self.assertEqual(len(wwr), 1)
        self.assertEqual(wwr[0].company, "Acme EU")
        self.assertEqual(wwr[0].title, "Junior Data Analyst")
        self.assertEqual(wwr[0].published_date, "2026-12-02")
        self.assertTrue(jobs.location_qualifies(wwr[0].location, wwr[0].remote))

        himalayas = {
            "jobs": [
                {
                    "guid": "https://himalayas.app/companies/foo/jobs/bar",
                    "title": "Backend Developer",
                    "companyName": "Foo",
                    "locationRestrictions": ["Europe"],
                    "pubDate": 1796238249,
                    "description": "<p>Remote EU role.</p>",
                    "minSalary": 55000,
                    "maxSalary": 65000,
                    "currency": "EUR",
                    "salaryPeriod": "annual",
                }
            ]
        }
        him = jobs._parse_himalayas(
            make_feed(himalayas), make_company(ats="himalayas", token="himalayas")
        )
        self.assertEqual(len(him), 1)
        self.assertEqual(him[0].company, "Foo")
        self.assertEqual(him[0].location, "Europe")
        self.assertIn("€55,000", him[0].salary)

        wn = [
            {
                "url": "https://www.workingnomads.com/job/go/2065530/",
                "title": "Python Developer",
                "company_name": "NomadCo",
                "location": "Europe",
                "pub_date": "2026-12-02T04:29:27-05:00",
                "description": "<p>Build APIs.</p>",
            }
        ]
        wn_postings = jobs._parse_workingnomads(
            make_feed(wn), make_company(ats="workingnomads", token="workingnomads")
        )
        self.assertEqual(len(wn_postings), 1)
        self.assertEqual(wn_postings[0].company, "NomadCo")
        self.assertEqual(wn_postings[0].published_date, "2026-12-02")

        lj = [
            {
                "id": 19066,
                "title": "Junior Java Developer",
                "url": "https://landing.jobs/at/euro-soft/junior-java-developer",
                "published_at": "2026-11-20T09:38:38Z",
                "remote": True,
                "locations": [{"city": "Vienna", "country_name": "Austria"}],
                "role_description": "<p>Join our Vienna team.</p>",
                "gross_salary_low": 48000,
                "gross_salary_high": 58000,
                "currency_code": "EUR",
            }
        ]
        lj_postings = jobs._parse_landingjobs(
            make_feed(lj), make_company(ats="landingjobs", token="landingjobs")
        )
        self.assertEqual(len(lj_postings), 1)
        self.assertEqual(lj_postings[0].company, "Euro Soft")
        self.assertEqual(lj_postings[0].location, "Vienna, Austria")
        self.assertEqual(lj_postings[0].published_date, "2026-11-20")
        self.assertIn("€48,000", lj_postings[0].salary)


class StorageAndDigestTests(unittest.TestCase):
    def test_seen_store_remembers_ids(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "jobs.sqlite3"
            posting = make_posting()
            with jobs.SeenStore(path) as store:
                self.assertEqual(store.seen_ids(make_company()), set())
                store.mark_seen([posting])
                self.assertEqual(store.seen_ids(make_company()), {"1"})
                store.mark_seen([posting])
                self.assertEqual(store.seen_ids(make_company()), {"1"})

    def test_digest_contains_required_sections_and_fields(self) -> None:
        posting = make_posting(salary="€60,000")
        scored = [jobs.ScoredPosting(posting=posting, score=6, tier=jobs.MUST_READ)]
        digest = jobs.build_digest(scored, date(2026, 12, 2))
        self.assertIn("# Job digest — 2026-12-02", digest)
        self.assertIn("## MUST READ", digest)
        self.assertIn("## MAYBE", digest)
        self.assertIn("Data Engineer", digest)
        self.assertIn("Vienna, Austria", digest)
        self.assertIn("€60,000", digest)
        self.assertIn("2026-01-02", digest)
        self.assertIn("**Score:** 6 (MUST READ)", digest)
        self.assertIn("<https://example.test/jobs/1>", digest)

    def test_empty_digest_says_no_new_postings(self) -> None:
        digest = jobs.build_digest([], date(2026, 12, 2))
        self.assertIn("no new postings today.", digest)
        self.assertIn("## MUST READ", digest)
        self.assertIn("## MAYBE", digest)

    def test_empty_run_does_not_overwrite_existing_digest(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "digest.md"
            path.write_text("old digest\n", encoding="utf-8")
            written = jobs.save_digest(path, "empty run\n", False)
            self.assertFalse(written)
            self.assertEqual(path.read_text(encoding="utf-8"), "old digest\n")

            written = jobs.save_digest(path, "new digest\n", True)
            self.assertTrue(written)
            self.assertEqual(path.read_text(encoding="utf-8"), "new digest\n")

    def test_empty_run_does_not_create_a_digest_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "digest.md"
            written = jobs.save_digest(path, "empty run\n", False)
            self.assertFalse(written)
            self.assertFalse(path.exists())

    def test_build_watchlist_includes_boards_manual_and_tracked(self) -> None:
        config = jobs.load_config(Path("companies.json"))
        content = jobs.build_watchlist(config, date(2026, 12, 2))
        self.assertIn("DEVjobs.at", content)
        self.assertIn("Manual Career Pages to Check", content)
        self.assertIn("Auto-Tracked by JobHunter", content)
        self.assertIn("Byrd", content)
        self.assertIn("Fonio.ai", content)
        self.assertIn("python jobs.py --write-watchlist vienna-startups.md", content)


class SafetyAndUtilityTests(unittest.TestCase):
    def test_one_broken_feed_returns_an_error_instead_of_raising(self) -> None:
        class BrokenClient:
            def get(self, url: str) -> jobs.FetchedFeed:
                raise jobs.FeedError("boom")

        with self.assertLogs("jobhunter", level="ERROR"):
            outcome = jobs.fetch_company(BrokenClient(), make_company())
        self.assertEqual(outcome.postings, ())
        self.assertIn("boom", outcome.error or "")

    def test_email_settings_are_optional_but_validated(self) -> None:
        self.assertIsNone(jobs.email_settings_from_env({}))
        with self.assertRaises(jobs.ConfigError):
            jobs.email_settings_from_env({"JOBHUNTER_EMAIL_TO": "me@example.com"})
        settings = jobs.email_settings_from_env(
            {
                "JOBHUNTER_EMAIL_TO": "me@example.com",
                "JOBHUNTER_SMTP_HOST": "smtp.example.com",
                "JOBHUNTER_EMAIL_FROM": "jobs@example.com",
            }
        )
        assert settings is not None
        self.assertEqual(settings.port, 587)
        self.assertEqual(settings.recipients, ("me@example.com",))

    def test_rate_limiter_waits_between_requests(self) -> None:
        with patch("jobs.time.monotonic", side_effect=[100.0, 100.2, 101.1]):
            with patch("jobs.time.sleep") as sleeper:
                limiter = jobs.RateLimiter(1.0)
                limiter.wait()
                limiter.wait()
        sleeper.assert_called_once()
        self.assertAlmostEqual(sleeper.call_args.args[0], 0.8, places=3)

    def test_salary_extraction(self) -> None:
        self.assertEqual(
            jobs.extract_salary("Salary: € 60.000 - 80.000 gross per year."),
            "€ 60.000 - 80.000 gross per year",
        )
        self.assertEqual(jobs.extract_salary("No compensation listed."), "")


if __name__ == "__main__":
    unittest.main()
