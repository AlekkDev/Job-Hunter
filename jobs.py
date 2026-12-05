#!/usr/bin/env python3
"""JobHunter: monitor public company ATS feeds and write a Markdown digest.

The script deliberately uses only public, documented, syndication-style job
feeds.  It does not use headless browsers, search engines, or sites that
forbid automated access.
"""

from __future__ import annotations

import argparse
import hashlib
import html as html_lib
import json
import logging
import os
import re
import smtplib
import sqlite3
import ssl
import sys
import time
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from functools import lru_cache
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import quote, urlencode, urlparse
from zoneinfo import ZoneInfo

try:
    import requests
except ImportError:  # pragma: no cover - exercised only on a broken install
    requests = None  # type: ignore[assignment]

APP_NAME = "JobHunter"
VERSION = "1.0.0"
DEFAULT_USER_AGENT = (
    f"{APP_NAME}/{VERSION} (personal job-search digest; Vienna, Austria)"
)
DEFAULT_CONFIG = Path("companies.json")
DEFAULT_DB = Path("jobs.sqlite3")
DEFAULT_DIGEST_DIR = Path("digests")
try:
    VIENNA = ZoneInfo("Europe/Vienna")
except Exception:  # Windows Python may not ship the IANA tz database.
    # The user runs this in Vienna.  Falling back to the host's local offset
    # keeps the script stdlib-only instead of adding the tzdata package.
    VIENNA = datetime.now().astimezone().tzinfo or timezone.utc
LOG = logging.getLogger("jobhunter")

TITLE_KEYWORDS: tuple[str, ...] = (
    "data",
    "analytics",
    "analyst",
    "bi",
    "ml",
    "machine learning",
    "ai",
    "python",
    "engineer",
    "internship",
    "working student",
    "praktikum",
)

DEFAULT_EXCLUDE_TITLE_KEYWORDS: tuple[str, ...] = ("senior", "sr")

ENTRY_LEVEL_TITLE_KEYWORDS: tuple[str, ...] = (
    "intern",
    "internship",
    "praktikum",
    "praktikant",
    "working student",
    "werkstudent",
    "student",
    "junior",
    "jr",
    "entry level",
    "entry-level",
    "graduate",
    "new grad",
    "trainee",
    "apprentice",
    "apprenticeship",
    "early career",
)

MUST_READ = "MUST READ"
MAYBE = "MAYBE"
DROP = "DROP"

# ---------------------------------------------------------------------------
# Errors and data models
# ---------------------------------------------------------------------------


class ConfigError(ValueError):
    """The configuration file is invalid."""


class FeedError(RuntimeError):
    """A public job feed could not be fetched or parsed."""


@dataclass(frozen=True)
class Settings:
    request_timeout_seconds: float = 20.0
    request_interval_seconds: float = 1.0
    max_age_days: int | None = None
    max_experience_years: int | None = None
    soft_experience_years: int | None = None
    location_scope: str = "vienna_or_eu_remote"
    user_agent: str = DEFAULT_USER_AGENT
    title_keywords: tuple[str, ...] = TITLE_KEYWORDS
    exclude_title_keywords: tuple[str, ...] = DEFAULT_EXCLUDE_TITLE_KEYWORDS


@dataclass(frozen=True)
class Company:
    name: str
    ats: str
    token: str
    enabled: bool = True
    base_url: str = ""
    careers_url: str = ""
    todo: str = ""
    params: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Config:
    settings: Settings
    companies: tuple[Company, ...]

    @property
    def enabled_companies(self) -> tuple[Company, ...]:
        return tuple(company for company in self.companies if company.enabled)


@dataclass(frozen=True)
class Posting:
    company: str
    ats: str
    token: str
    job_id: str
    title: str
    location: str
    url: str
    description: str = ""
    published_at: datetime | None = None
    language: str = ""
    salary: str = ""
    remote: bool = False

    @property
    def published_date(self) -> str:
        if self.published_at is None:
            return "unknown"
        return self.published_at.astimezone(VIENNA).date().isoformat()


@dataclass(frozen=True)
class ScoredPosting:
    posting: Posting
    score: int
    tier: str
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class FetchOutcome:
    company: Company
    postings: tuple[Posting, ...]
    error: str | None = None


@dataclass(frozen=True)
class EmailSettings:
    host: str
    port: int
    security: str
    username: str
    password: str
    sender: str
    recipients: tuple[str, ...]


@dataclass(frozen=True)
class FetchedFeed:
    url: str
    content: bytes
    status_code: int

    def json(self) -> Any:
        try:
            return json.loads(self.content)
        except json.JSONDecodeError as exc:
            raise FeedError(f"invalid JSON from {self.url}: {exc}") from exc

    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# Small text/date helpers
# ---------------------------------------------------------------------------


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", html_lib.unescape(str(value))).strip()


def _normalize_ws(value: str) -> str:
    value = value.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
    value = re.sub(r"[ \t\f\v]+", " ", value)
    value = re.sub(r"\n[ \t]+", "\n", value)
    value = re.sub(r"\n{3,}", "\n\n", value)
    return value.strip()


class _HTMLTextExtractor(HTMLParser):
    """Convert HTML to readable text without relying on a browser engine."""

    _BLOCK_TAGS = {
        "address",
        "article",
        "aside",
        "blockquote",
        "br",
        "dd",
        "div",
        "dl",
        "dt",
        "fieldset",
        "figcaption",
        "figure",
        "footer",
        "form",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "td",
        "th",
        "tr",
        "ul",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "noscript", "template"}:
            self._skip_depth += 1
        elif self._skip_depth == 0 and tag in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript", "template"}:
            if self._skip_depth:
                self._skip_depth -= 1
        elif self._skip_depth == 0 and tag in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._parts.append(data)

    def get_text(self) -> str:
        return "".join(self._parts)


def html_to_text(value: Any) -> str:
    """Turn an HTML fragment (possibly escaped twice) into plain text."""
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)
    # Greenhouse returns "&lt;p&gt;..." rather than "<p>...", so decode one
    # layer before feeding the parser.
    decoded = html_lib.unescape(value)
    parser = _HTMLTextExtractor()
    try:
        parser.feed(decoded)
        parser.close()
    except Exception:
        # HTMLParser is forgiving, but never let a malformed ad kill the run.
        return _normalize_ws(html_lib.unescape(re.sub(r"<[^>]+>", " ", decoded)))
    return _normalize_ws(parser.get_text())


def parse_datetime(value: Any) -> datetime | None:
    """Parse the API's first-published/created date, never updated_at."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, (int, float)):
        timestamp = float(value)
        if timestamp > 10_000_000_000:  # milliseconds
            timestamp /= 1000.0
        result = datetime.fromtimestamp(timestamp, tz=timezone.utc)
    else:
        text = str(value).strip()
        if not text:
            return None
        if re.fullmatch(r"\d{10,13}", text):
            timestamp = float(text)
            if len(text) == 13:
                timestamp /= 1000.0
            result = datetime.fromtimestamp(timestamp, tz=timezone.utc)
        else:
            normalized = text.replace("Z", "+00:00")
            try:
                result = datetime.fromisoformat(normalized)
            except ValueError:
                result = None
                for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%Y/%m/%d"):
                    try:
                        result = datetime.strptime(text, fmt)
                        break
                    except ValueError:
                        continue
                if result is None:
                    try:
                        result = parsedate_to_datetime(text)
                    except (TypeError, ValueError, IndexError):
                        return None
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc)


def format_date(value: datetime) -> str:
    return value.astimezone(VIENNA).date().isoformat()


def normalize_text(value: str) -> str:
    """Case/diacritic-fold a string for robust location matching."""
    text = unicodedata.normalize("NFKD", value.casefold())
    text = "".join(char for char in text if not unicodedata.combining(char))
    return text.replace("ß", "ss")


def _stable_job_id(
    company: Company, raw_id: Any, title: str, location: str, url: str
) -> str:
    if raw_id is not None and str(raw_id).strip():
        return str(raw_id).strip()
    digest = hashlib.sha256(
        "|".join(
            [
                company.ats,
                company.token,
                _clean_text(title),
                _clean_text(location),
                _clean_text(url),
            ]
        ).encode("utf-8")
    ).hexdigest()[:20]
    return f"derived-{digest}"


def normalize_url(value: Any) -> str:
    if value is None:
        return ""
    url = str(value).strip().replace(" ", "%20")
    if url.startswith("//"):
        url = "https:" + url
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    return url


def _language_code(value: Any) -> str:
    if isinstance(value, Mapping):
        for key in ("code", "language", "id"):
            if value.get(key):
                return _clean_text(value.get(key))
        return ""
    return _clean_text(value)


def _dedupe_text(parts: Iterable[str]) -> str:
    cleaned_parts: list[str] = []
    seen: set[str] = set()
    for part in parts:
        cleaned = _clean_text(part)
        key = cleaned.casefold()
        if cleaned and key not in seen:
            seen.add(key)
            cleaned_parts.append(cleaned)
    # ATS location objects often contain both "Vienna" and "Vienna, Austria".
    # Keep the longer form rather than printing the city twice.
    result: list[str] = []
    for part in cleaned_parts:
        folded = part.casefold()
        if any(
            len(other) > len(part) and folded in other.casefold()
            for other in cleaned_parts
            if other is not part
        ):
            continue
        result.append(part)
    return ", ".join(result)


# ---------------------------------------------------------------------------
# Salary helpers
# ---------------------------------------------------------------------------


def _as_number(value: Any) -> float | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _currency_prefix(currency: str) -> str:
    code = str(currency or "").strip().upper()
    return {"EUR": "€", "USD": "$", "GBP": "£"}.get(code, f"{code} " if code else "")


def _period_label(period: Any) -> str:
    text = normalize_text(str(period or ""))
    if any(token in text for token in ("year", "annual", "jahr", "annum")):
        return "year"
    if any(token in text for token in ("month", "monat")):
        return "month"
    if any(token in text for token in ("hour", "stunde")):
        return "hour"
    if any(token in text for token in ("day", "tag")):
        return "day"
    if any(token in text for token in ("week", "woche")):
        return "week"
    return ""


def format_money_range(
    minimum: Any,
    maximum: Any,
    currency: str,
    period: Any = "",
    *,
    cents: bool = False,
) -> str:
    low = _as_number(minimum)
    high = _as_number(maximum)
    if cents:
        low = low / 100.0 if low is not None else None
        high = high / 100.0 if high is not None else None
    if low is None and high is None:
        return ""
    prefix = _currency_prefix(currency)
    low_text = f"{prefix}{low:,.0f}" if low is not None else ""
    high_text = f"{prefix}{high:,.0f}" if high is not None else ""
    if low is not None and high is not None:
        if round(low) == round(high):
            amount = low_text
        else:
            amount = f"{low_text} – {high_text}"
    elif low is not None:
        amount = f"from {low_text}"
    else:
        amount = f"up to {high_text}"
    label = _period_label(period)
    return f"{amount} / {label}" if label else amount


def _greenhouse_salary(ranges: Any) -> str:
    if not isinstance(ranges, list):
        return ""
    for row in ranges:
        if not isinstance(row, Mapping):
            continue
        salary = format_money_range(
            row.get("min_cents"),
            row.get("max_cents"),
            str(row.get("currency_type") or "EUR"),
            row.get("interval") or "year",
            cents=True,
        )
        if salary:
            return salary
    return ""


def _lever_salary(value: Any) -> str:
    if not isinstance(value, Mapping):
        return ""
    return format_money_range(
        value.get("min"),
        value.get("max"),
        str(value.get("currency") or ""),
        value.get("interval") or "",
    )


def _workable_salary(item: Mapping[str, Any]) -> str:
    salary = item.get("salary")
    if isinstance(salary, Mapping):
        result = format_money_range(
            salary.get("from", salary.get("min")),
            salary.get("to", salary.get("max")),
            str(salary.get("currency") or salary.get("currency_code") or ""),
            salary.get("period") or "",
        )
        if result:
            return result
    return format_money_range(
        item.get("salary_from"),
        item.get("salary_to"),
        str(item.get("salary_currency") or ""),
        item.get("salary_period") or "",
    )


def _recruitee_salary(item: Mapping[str, Any]) -> str:
    salary = item.get("salary")
    if isinstance(salary, Mapping):
        return format_money_range(
            salary.get("min"),
            salary.get("max"),
            str(salary.get("currency") or salary.get("currency_code") or ""),
            salary.get("period") or "",
        )
    return format_money_range(
        item.get("min_salary"),
        item.get("max_salary"),
        str(item.get("salary_currency") or ""),
        item.get("salary_period") or "",
    )


def _smartrecruiters_salary(item: Mapping[str, Any]) -> str:
    compensation = item.get("compensation")
    if isinstance(compensation, Mapping):
        return format_money_range(
            compensation.get("minAmount"),
            compensation.get("maxAmount"),
            str(compensation.get("currencyCode") or ""),
            compensation.get("period") or "",
        )
    return ""


_SALARY_PATTERNS = (
    re.compile(
        r"(?i)(?:€|EUR)\s?\d[\d.,]{2,}"
        r"(?:\s*(?:-|–|—|bis|to)\s*(?:€|EUR)?\s?\d[\d.,]{2,})?"
        r"(?:\s*(?:(?:gross|brutto|netto)"
        r"(?:\s+per\s+(?:year|month|hour))?|per\s+year|/year|yearly|annual|"
        r"per\s+month|/month|monthly|per\s+hour|/hour|hourly|"
        r"jährlich|monatlich))?"
    ),
    re.compile(
        r"(?i)\b\d[\d.,]{2,}\s?(?:-|–|—|bis|to)\s?\d[\d.,]{2,}\s?(?:€|EUR)\b"
        r"(?:\s*(?:(?:gross|brutto)"
        r"(?:\s+per\s+(?:year|month|hour))?|per\s+year|/year|yearly|"
        r"per\s+month|/month|monthly|per\s+hour|/hour|hourly))?"
    ),
    re.compile(r"(?i)\b\d[\d.,]{2,}\s?(?:€|EUR)\b"),
)


def extract_salary(text: str) -> str:
    """Pull the first plausible salary range out of an ad body."""
    if not text:
        return ""
    for pattern in _SALARY_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        value = re.sub(r"\s+", " ", match.group(0)).strip(" .,;:")
        if 3 <= len(value) <= 100:
            return value
    return ""


# ---------------------------------------------------------------------------
# Filtering and scoring
# ---------------------------------------------------------------------------

_EN_STOPWORDS = {
    "the",
    "and",
    "to",
    "of",
    "in",
    "you",
    "we",
    "our",
    "is",
    "are",
    "with",
    "for",
    "will",
    "your",
    "as",
    "on",
    "be",
    "this",
    "that",
    "have",
    "from",
    "at",
    "or",
    "an",
    "team",
    "work",
    "role",
    "experience",
    "skills",
    "what",
    "who",
    "about",
    "their",
    "they",
    "it",
    "if",
    "can",
    "more",
    "all",
    "not",
    "but",
    "by",
    "has",
    "was",
    "were",
    "which",
    "when",
    "where",
    "how",
}

_DE_STOPWORDS = {
    "der",
    "die",
    "das",
    "und",
    "mit",
    "für",
    "von",
    "im",
    "den",
    "zu",
    "sich",
    "auf",
    "ist",
    "ein",
    "eine",
    "einen",
    "einem",
    "einer",
    "als",
    "wir",
    "sie",
    "bei",
    "aus",
    "oder",
    "werden",
    "wird",
    "hat",
    "haben",
    "nicht",
    "auch",
    "nach",
    "über",
    "zum",
    "zur",
    "dem",
    "des",
    "können",
    "soll",
    "sowie",
    "sind",
    "sein",
    "ihre",
    "ihren",
    "ihr",
    "uns",
    "unser",
    "unsere",
    "dich",
    "dir",
    "dass",
    "wenn",
    "dann",
    "noch",
    "nur",
    "mehr",
    "sehr",
    "kenntnisse",
    "aufgaben",
    "profil",
    "bieten",
    "erwarten",
    "bereich",
}

_WORD_RE = re.compile(r"[A-Za-zÄÖÜäöüß]+")


def looks_english(text: str) -> bool:
    """A small, intentionally conservative stopword heuristic."""
    if not text:
        return False
    words = [word.casefold() for word in _WORD_RE.findall(text)]
    if len(words) < 12:
        return False
    english = sum(1 for word in words if word in _EN_STOPWORDS)
    german = sum(1 for word in words if word in _DE_STOPWORDS)
    if english >= 4 and english > german * 1.25:
        return True
    if english >= 10 and english >= german:
        return True
    return english >= 3 and german == 0


_EN_REQUIREMENT_RE = re.compile(
    r"(?:\b(?:fluent|fluency|proficient|proficiency|excellent|very\s+good|"
    r"good|business|native|mandatory|required|working\s+language)\b"
    r"[^.\n]{0,80}\benglish\b)"
    r"|(?:\benglish\b[^.\n]{0,80}\b(?:required|mandatory|fluent|fluency|"
    r"proficient|proficiency|working\s+language|business\s+language|skills?)\b)",
    re.IGNORECASE,
)

_DE_ADVANTAGE_RE = re.compile(
    r"(?:\b(?:german|deutsch(?:kenntnisse)?)\b[^.\n]{0,80}"
    r"\b(?:advantage|advantageous|plus|beneficial|desirable|preferred|"
    r"nice\s+to\s+have|von\s+vorteil|vorteil|wünschenswert|wunschenswert)\b)"
    r"|(?:\b(?:von\s+vorteil|wünschenswert|wunschenswert)\b[^.\n]{0,40}"
    r"\b(?:deutsch|german)\b)",
    re.IGNORECASE,
)

_DE_REQUIRED_RE = re.compile(
    r"(?:\b(?:german|deutsch(?:kenntnisse)?)\b[^.\n]{0,80}"
    r"\b(?:required|mandatory|fluent|fluency|proficient|proficiency|native|"
    r"mother\s+tongue|working\s+language|c1|c2|fließend|fliesend|"
    r"verhandlungssicher|zwingend|erforderlich|vorausgesetzt|notwendig|"
    r"mutterprache)\b)"
    r"|(?:\b(?:fließend|fliesend|verhandlungssicher)\b[^.\n]{0,40}"
    r"\b(?:deutsch|german)\b)"
    r"|(?:\bverhandlungssicher\b)",
    re.IGNORECASE,
)

_DE_NEGATED_RE = re.compile(
    r"\b(?:german|deutsch(?:kenntnisse)?)\b[^.\n]{0,50}"
    r"\b(?:not\s+required|nicht\s+erforderlich|keine?\s+deutschkenntnisse)\b",
    re.IGNORECASE,
)

_EN_NEGATED_RE = re.compile(
    r"\benglish\b[^.\n]{0,50}"
    r"\b(?:not\s+required|is\s+not\s+necessary|nicht\s+erforderlich)\b",
    re.IGNORECASE,
)


@lru_cache(maxsize=256)
def _title_pattern(keyword: str) -> re.Pattern[str]:
    escaped = re.escape(keyword.casefold())
    if " " not in keyword and len(keyword) <= 3:
        return re.compile(rf"(?<![a-z0-9]){escaped}(?![a-z0-9])", re.IGNORECASE)
    return re.compile(escaped, re.IGNORECASE)


def title_matches(
    title: str,
    keywords: Sequence[str] = TITLE_KEYWORDS,
) -> bool:
    normalized = re.sub(r"[\s/_-]+", " ", title.casefold())
    return any(
        _title_pattern(keyword).search(normalized)
        for keyword in keywords
        if keyword.strip()
    )


@lru_cache(maxsize=256)
def _exclusion_pattern(keyword: str) -> re.Pattern[str]:
    # Word boundaries keep "senior" from matching "seniority" and "sr" from
    # matching "SRE".  A trailing period is fine: "Sr." still matches "sr".
    escaped = re.escape(keyword.casefold())
    return re.compile(rf"(?<![a-z0-9]){escaped}(?![a-z0-9])", re.IGNORECASE)


def title_excluded(
    title: str,
    keywords: Sequence[str] = DEFAULT_EXCLUDE_TITLE_KEYWORDS,
) -> bool:
    normalized = re.sub(r"[\s/_-]+", " ", title.casefold())
    return any(
        _exclusion_pattern(keyword).search(normalized)
        for keyword in keywords
        if keyword.strip()
    )


_NON_VIENNA_LOCATION_RE = re.compile(
    r"\b(?:usa|u\.s\.a?|united states|us|americas|north america|canada|"
    r"worldwide|global|"
    r"uk|united kingdom|london|ireland|dublin|poland|warsaw|krakow|"
    r"germany|deutschland|berlin|munich|munchen|hamburg|frankfurt|"
    r"france|paris|spain|madrid|barcelona|italy|milan|netherlands|amsterdam|"
    r"switzerland|schweiz|zurich|geneva|sweden|stockholm|portugal|lisbon|"
    r"czech|prague|romania|bucharest|bucuresti|hungary|budapest|belgium|brussels|"
    r"denmark|copenhagen|norway|oslo|finland|helsinki|greece|athens)\b",
    re.IGNORECASE,
)

_RELOCATION_REQUIRED_RE = re.compile(
    r"\b(?:relocation\s+required|must\s+relocate|willing\s+to\s+relocate|"
    r"requires?\s+relocation|relocate\s+to|authorized\s+to\s+work\s+in\s+the\s+u\.?s\.?|"
    r"u\.?s\.?\s+work\s+authorization)\b",
    re.IGNORECASE,
)

_EXPERIENCE_PATTERNS = (
    re.compile(
        r"(?:minimum(?:\s+of)?|at\s+least|min\.?|mindestens|ab)\s+"
        r"(\d{1,2})\+?\s*(?:years?|yrs?|jahre[n]?)\b"
        r"(?:\s+of)?(?:\s+[a-zäöüß-]{1,20}){0,3}\s+"
        r"(?:experience|berufserfahrung|erfahrung|praxis|work|professional|"
        r"hands-on|relevant|industry|commercial)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?<!\d)(\d{1,2})\s*(?:\+|(?:-|–|—|to|bis)\s*\d{1,2})\s*"
        r"(?:years?|yrs?|jahre[n]?)\b"
        r"(?:\s+of)?(?:\s+[a-zäöüß-]{1,20}){0,3}\s+"
        r"(?:experience|berufserfahrung|erfahrung|praxis|hands-on|relevant|"
        r"industry|commercial|professional|working|developing|building|engineering)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?<!\d)(?:(\d{1,2})\s*(?:-|–|—|to|bis)\s*)?(\d{1,2})\s*"
        r"(?:years?|yrs?|jahre[n]?)\s+(?:of\s+)?"
        r"(?:relevant\s+|professional\s+|practical\s+|hands-on\s+|work\s+|"
        r"industry\s+|commercial\s+|proven\s+|solid\s+|strong\s+)?"
        r"(?:experience|berufserfahrung|erfahrung)\b",
        re.IGNORECASE,
    ),
)


def is_entry_level_title(title: str) -> bool:
    normalized = re.sub(r"[\s/_-]+", " ", title.casefold())
    return any(
        _exclusion_pattern(keyword).search(normalized)
        for keyword in ENTRY_LEVEL_TITLE_KEYWORDS
    )


def max_required_experience_years(text: str) -> int | None:
    """Return the highest required years of experience mentioned in an ad."""
    if not text:
        return None
    found: list[int] = []
    for pattern in _EXPERIENCE_PATTERNS:
        for match in pattern.finditer(text):
            raw_years = match.group(1)
            if raw_years is None and match.lastindex and match.lastindex >= 2:
                raw_years = match.group(2)
            if raw_years is None:
                continue
            years = int(raw_years)
            if 1 <= years <= 15:
                found.append(years)
    return max(found) if found else None


def exceeds_max_experience(text: str, max_years: int | None) -> bool:
    if max_years is None:
        return False
    required = max_required_experience_years(text)
    return required is not None and required > max_years


_AUSTRIA_LOCATION_RE = re.compile(
    r"\b(?:vienna|wien|austria|osterreich|oesterreich|niederosterreich|"
    r"lower\s+austria|oberosterreich|upper\s+austria|burgenland|steiermark|"
    r"styria|salzburg|tirol|tyrol|vorarlberg|karnten|carinthia|"
    r"st\.?\s*polten|wiener\s+neustadt|wiener\s+neudorf|baden|modling|"
    r"schwechat|klosterneuburg|tulln|krems|vosendorf|linz|graz|innsbruck|"
    r"klagenfurt|fuschl|elsbethen|wels|villach|bregenz|eisenstadt)\b",
    re.IGNORECASE,
)


def location_qualifies(
    location: str,
    remote: bool = False,
    description: str = "",
    scope: str = "vienna_or_eu_remote",
) -> bool:
    """Vienna/Austria, or remote with an explicit Austria/EU scope."""
    text = normalize_text(location or "")
    if scope == "austria":
        if _AUSTRIA_LOCATION_RE.search(text):
            return True
    elif re.search(r"\b(?:vienna|wien)\b", text):
        return True
    remoteish = remote or any(
        token in text
        for token in ("remote", "home office", "homeoffice", "telecommut")
    )
    if not remoteish:
        return False
    if description and _RELOCATION_REQUIRED_RE.search(description):
        return False
    mentions_austria = any(
        token in text for token in ("austria", "osterreich", "oesterreich")
    )
    if mentions_austria:
        return True
    if _NON_VIENNA_LOCATION_RE.search(text):
        return False
    return bool(re.search(r"\b(?:eu|europe|european|emea|dach)\b", text))


def german_advantage(text: str) -> bool:
    return bool(text and _DE_ADVANTAGE_RE.search(text))


def german_required(text: str) -> bool:
    if not text or _DE_NEGATED_RE.search(text):
        return False
    return bool(_DE_REQUIRED_RE.search(text))


def english_requirement(text: str) -> bool:
    if not text or _EN_NEGATED_RE.search(text):
        return False
    return bool(_EN_REQUIREMENT_RE.search(text))


def score_posting(
    posting: Posting,
    title_keywords: Sequence[str] = TITLE_KEYWORDS,
    soft_experience_years: int | None = None,
) -> tuple[int, str, tuple[str, ...]]:
    body = posting.description or ""
    title_and_body = f"{posting.title}\n{body}"
    score = 0
    reasons: list[str] = []

    if looks_english(body):
        score += 3
        reasons.append("English body")
    if _language_code(posting.language).casefold().startswith("en"):
        score += 1
        reasons.append("ATS language is English")
    if english_requirement(title_and_body):
        score += 1
        reasons.append("English mentioned as a requirement/working language")
    if german_advantage(title_and_body):
        score -= 1
        reasons.append("German advantageous")
    if german_required(title_and_body):
        score -= 4
        reasons.append("German required")
    if title_matches(posting.title, title_keywords):
        score += 2
        reasons.append("Title matches field keywords")
    if is_entry_level_title(posting.title):
        score += 2
        reasons.append("Entry-level / internship / junior role")
    if soft_experience_years is not None and exceeds_max_experience(
        body, soft_experience_years
    ):
        score -= 2
        reasons.append(f"Requires >{soft_experience_years} years experience")

    if score >= 4:
        tier = MUST_READ
    elif score >= 0:
        tier = MAYBE
    else:
        tier = DROP
    return score, tier, tuple(reasons)


# ---------------------------------------------------------------------------
# ATS adapters
# ---------------------------------------------------------------------------


def _greenhouse_location(item: Mapping[str, Any]) -> str:
    parts: list[str] = []
    location = item.get("location")
    if isinstance(location, Mapping):
        parts.append(_clean_text(location.get("name")))
    elif location:
        parts.append(_clean_text(location))
    offices = item.get("offices")
    if isinstance(offices, list):
        for office in offices:
            if isinstance(office, Mapping):
                parts.append(_clean_text(office.get("name")))
    return _dedupe_text(parts)


def _greenhouse_url(company: Company) -> str:
    return (
        "https://boards-api.greenhouse.io/v1/boards/"
        f"{quote(company.token, safe='')}/jobs?content=true"
    )


def _parse_greenhouse(feed: FetchedFeed, company: Company) -> list[Posting]:
    payload = feed.json()
    if not isinstance(payload, Mapping):
        raise FeedError("Greenhouse response is not a JSON object")
    jobs = payload.get("jobs")
    if not isinstance(jobs, list):
        raise FeedError("Greenhouse response has no jobs array")

    postings: list[Posting] = []
    seen_ids: set[str] = set()
    for item in jobs:
        if not isinstance(item, Mapping):
            continue
        title = _clean_text(item.get("title"))
        if not title:
            continue
        raw_id = item.get("id")
        location = _greenhouse_location(item)
        url = normalize_url(item.get("absolute_url")) or (
            f"https://job-boards.greenhouse.io/{company.token}/jobs/{raw_id}"
        )
        description = html_to_text(item.get("content"))
        job_id = _stable_job_id(company, raw_id, title, location, url)
        if job_id in seen_ids:
            continue
        seen_ids.add(job_id)
        postings.append(
            Posting(
                company=company.name,
                ats=company.ats,
                token=company.token,
                job_id=job_id,
                title=title,
                location=location,
                url=url,
                description=description,
                # first_published is authoritative.  Never fall back to updated_at.
                published_at=parse_datetime(item.get("first_published")),
                language=_language_code(item.get("language")),
                salary=_greenhouse_salary(item.get("pay_input_ranges"))
                or extract_salary(description),
                remote="remote" in location.casefold(),
            )
        )
    return postings


def _lever_location(item: Mapping[str, Any]) -> str:
    categories = item.get("categories")
    parts: list[str] = []
    if isinstance(categories, Mapping):
        all_locations = categories.get("allLocations")
        if isinstance(all_locations, list):
            parts.extend(_clean_text(value) for value in all_locations)
        if not parts:
            parts.append(_clean_text(categories.get("location")))
    return _dedupe_text(parts)


def _lever_description(item: Mapping[str, Any]) -> str:
    parts: list[str] = []
    plain = item.get("descriptionPlain")
    if plain:
        parts.append(_normalize_ws(str(plain)))
    else:
        parts.append(html_to_text(item.get("description")))
    additional_plain = item.get("additionalPlain")
    if additional_plain:
        parts.append(_normalize_ws(str(additional_plain)))
    else:
        parts.append(html_to_text(item.get("additional")))
    lists = item.get("lists")
    if isinstance(lists, list):
        for entry in lists:
            if not isinstance(entry, Mapping):
                continue
            parts.append(_clean_text(entry.get("text")))
            parts.append(html_to_text(entry.get("content")))
    return "\n\n".join(part for part in parts if part)


def _lever_url(company: Company) -> str:
    return f"https://api.lever.co/v0/postings/{quote(company.token, safe='')}?mode=json"


def _parse_lever(feed: FetchedFeed, company: Company) -> list[Posting]:
    payload = feed.json()
    if not isinstance(payload, list):
        raise FeedError("Lever response is not a JSON array")

    postings: list[Posting] = []
    seen_ids: set[str] = set()
    for item in payload:
        if not isinstance(item, Mapping):
            continue
        title = _clean_text(item.get("text"))
        if not title:
            continue
        location = _lever_location(item)
        description = _lever_description(item)
        url = normalize_url(item.get("hostedUrl")) or normalize_url(
            item.get("applyUrl")
        )
        if not url:
            continue
        raw_id = item.get("id")
        job_id = _stable_job_id(company, raw_id, title, location, url)
        if job_id in seen_ids:
            continue
        seen_ids.add(job_id)
        workplace = _clean_text(item.get("workplaceType")).casefold()
        postings.append(
            Posting(
                company=company.name,
                ats=company.ats,
                token=company.token,
                job_id=job_id,
                title=title,
                location=location,
                url=url,
                description=description,
                # createdAt is Lever's first-publication timestamp.
                published_at=parse_datetime(item.get("createdAt")),
                language=_language_code(item.get("language")),
                salary=_lever_salary(item.get("salaryRange"))
                or extract_salary(description),
                remote=workplace == "remote" or "remote" in location.casefold(),
            )
        )
    return postings


def _personio_base(company: Company) -> str:
    return (company.base_url or f"https://{company.token}.jobs.personio.de").rstrip("/")


def _personio_url(company: Company) -> str:
    return f"{_personio_base(company)}/xml?language=en"


def _personio_location(position: ET.Element) -> str:
    parts: list[str] = []
    for element in position.findall("office"):
        parts.append(_clean_text(element.text))
    for element in position.findall("./additionalOffices/office"):
        parts.append(_clean_text(element.text))
    return _dedupe_text(parts)


def _personio_description(position: ET.Element) -> str:
    parts: list[str] = []
    for description in position.findall("./jobDescriptions/jobDescription"):
        label = _clean_text(description.findtext("name"))
        value = description.findtext("value") or ""
        if label:
            parts.append(label)
        if value:
            parts.append(html_to_text(value))
    return "\n\n".join(part for part in parts if part)


def _parse_personio(feed: FetchedFeed, company: Company) -> list[Posting]:
    try:
        root = ET.fromstring(feed.content)
    except ET.ParseError as exc:
        raise FeedError(f"invalid Personio XML: {exc}") from exc

    positions = root.findall(".//position")
    if not positions and root.tag != "workzag-jobs":
        raise FeedError(f"unexpected Personio XML root <{root.tag}>")

    base = _personio_base(company)
    postings: list[Posting] = []
    seen_ids: set[str] = set()
    for position in positions:
        title = _clean_text(position.findtext("name"))
        if not title:
            continue
        raw_id = _clean_text(position.findtext("id"))
        location = _personio_location(position)
        url = f"{base}/job/{quote(raw_id, safe='')}" if raw_id else ""
        if not url:
            continue
        description = _personio_description(position)
        job_id = _stable_job_id(company, raw_id, title, location, url)
        if job_id in seen_ids:
            continue
        seen_ids.add(job_id)
        postings.append(
            Posting(
                company=company.name,
                ats=company.ats,
                token=company.token,
                job_id=job_id,
                title=title,
                location=location,
                url=url,
                description=description,
                # Personio calls this createdAt; it is the posting date.
                published_at=parse_datetime(position.findtext("createdAt")),
                language="",
                salary=extract_salary(description),
                remote="remote" in location.casefold(),
            )
        )
    return postings


def _workable_location(item: Mapping[str, Any]) -> str:
    parts: list[str] = []
    locations = item.get("locations")
    if isinstance(locations, list):
        for entry in locations:
            if isinstance(entry, Mapping):
                parts.append(
                    ", ".join(
                        _clean_text(entry.get(key))
                        for key in ("city", "region", "country")
                        if _clean_text(entry.get(key))
                    )
                )
    if not parts:
        parts.extend(_clean_text(item.get(key)) for key in ("city", "state", "country"))
    return _dedupe_text(parts)


def _workable_url(company: Company) -> str:
    return (
        "https://apply.workable.com/api/v1/widget/accounts/"
        f"{quote(company.token, safe='')}?details=true"
    )


def _parse_workable(feed: FetchedFeed, company: Company) -> list[Posting]:
    payload = feed.json()
    if not isinstance(payload, Mapping):
        raise FeedError("Workable response is not a JSON object")
    jobs = payload.get("jobs")
    if not isinstance(jobs, list):
        raise FeedError("Workable response has no jobs array")

    postings: list[Posting] = []
    seen_ids: set[str] = set()
    for item in jobs:
        if not isinstance(item, Mapping):
            continue
        title = _clean_text(item.get("title"))
        if not title:
            continue
        location = _workable_location(item)
        description = "\n\n".join(
            part
            for part in (
                html_to_text(item.get("description")),
                html_to_text(item.get("requirements")),
                html_to_text(item.get("benefits")),
            )
            if part
        )
        url = normalize_url(item.get("url")) or normalize_url(
            item.get("application_url")
        )
        if not url:
            continue
        raw_id = item.get("shortcode") or item.get("code") or item.get("id")
        job_id = _stable_job_id(company, raw_id, title, location, url)
        if job_id in seen_ids:
            continue
        seen_ids.add(job_id)
        postings.append(
            Posting(
                company=company.name,
                ats=company.ats,
                token=company.token,
                job_id=job_id,
                title=title,
                location=location,
                url=url,
                description=description,
                published_at=parse_datetime(
                    item.get("published_on") or item.get("created_at")
                ),
                language=_language_code(item.get("language")),
                salary=_workable_salary(item) or extract_salary(description),
                remote=bool(item.get("telecommuting"))
                or "remote" in location.casefold(),
            )
        )
    return postings


def _smartrecruiters_location(item: Mapping[str, Any]) -> str:
    location = item.get("location")
    if not isinstance(location, Mapping):
        return ""
    full = _clean_text(location.get("fullLocation"))
    if full:
        return re.sub(r"(?:\s*,\s*){2,}", ", ", full).strip(" ,")
    country = _clean_text(location.get("country"))
    country = {
        "at": "Austria",
        "de": "Germany",
        "ch": "Switzerland",
        "gb": "United Kingdom",
        "us": "United States",
    }.get(country.casefold(), country)
    return _dedupe_text([location.get("city"), location.get("region"), country])


def _smartrecruiters_url(company: Company) -> str:
    base = (
        "https://api.smartrecruiters.com/v1/companies/"
        f"{quote(company.token, safe='')}/postings"
    )
    params = {"limit": "100"}
    params.update({str(key): str(value) for key, value in company.params.items()})
    return f"{base}?{urlencode(params)}"


def _smartrecruiters_description(item: Mapping[str, Any]) -> str:
    job_ad = item.get("jobAd")
    if not isinstance(job_ad, Mapping):
        return ""
    sections = job_ad.get("sections")
    if not isinstance(sections, Mapping):
        return ""
    parts: list[str] = []
    for section in sections.values():
        if isinstance(section, Mapping):
            parts.append(html_to_text(section.get("text")))
        elif isinstance(section, str):
            parts.append(html_to_text(section))
    return "\n\n".join(part for part in parts if part)


def _parse_smartrecruiters(feed: FetchedFeed, company: Company) -> list[Posting]:
    payload = feed.json()
    if not isinstance(payload, Mapping):
        raise FeedError("SmartRecruiters response is not a JSON object")
    content = payload.get("content")
    if not isinstance(content, list):
        raise FeedError("SmartRecruiters response has no content array")
    total = payload.get("totalFound")
    if isinstance(total, int) and total > len(content):
        LOG.warning(
            "%s: SmartRecruiters returned %d of %d postings; "
            "only the first page is requested (one request per company per run)",
            company.name,
            len(content),
            total,
        )

    postings: list[Posting] = []
    seen_ids: set[str] = set()
    for item in content:
        if not isinstance(item, Mapping):
            continue
        title = _clean_text(item.get("name"))
        if not title:
            continue
        raw_id = item.get("id")
        location = _smartrecruiters_location(item)
        url = (
            "https://jobs.smartrecruiters.com/"
            f"{quote(company.token, safe='')}/{quote(str(raw_id), safe='')}"
        )
        description = _smartrecruiters_description(item)
        job_id = _stable_job_id(company, raw_id, title, location, url)
        if job_id in seen_ids:
            continue
        seen_ids.add(job_id)
        postings.append(
            Posting(
                company=company.name,
                ats=company.ats,
                token=company.token,
                job_id=job_id,
                title=title,
                location=location,
                url=url,
                description=description,
                # releasedDate is the first-publication date.
                published_at=parse_datetime(item.get("releasedDate")),
                language=_language_code(item.get("language")),
                salary=_smartrecruiters_salary(item) or extract_salary(description),
                remote=(
                    bool(item["location"].get("remote"))
                    if isinstance(item.get("location"), Mapping)
                    else "remote" in location.casefold()
                ),
            )
        )
    return postings


def _recruitee_location(item: Mapping[str, Any]) -> str:
    location = item.get("location")
    parts: list[str] = []
    if isinstance(location, Mapping):
        parts.append(_clean_text(location.get("name")))
    elif location:
        parts.append(_clean_text(location))
    parts.extend(
        _clean_text(item.get(key)) for key in ("city", "country", "country_code")
    )
    return _dedupe_text(parts)


def _recruitee_url(company: Company) -> str:
    return f"https://{company.token}.recruitee.com/api/offers/"


def _parse_recruitee(feed: FetchedFeed, company: Company) -> list[Posting]:
    payload = feed.json()
    if not isinstance(payload, Mapping):
        raise FeedError("Recruitee response is not a JSON object")
    offers = payload.get("offers")
    if not isinstance(offers, list):
        raise FeedError("Recruitee response has no offers array")

    postings: list[Posting] = []
    seen_ids: set[str] = set()
    for item in offers:
        if not isinstance(item, Mapping):
            continue
        title = _clean_text(item.get("title"))
        if not title:
            continue
        location = _recruitee_location(item)
        description = "\n\n".join(
            part
            for part in (
                html_to_text(item.get("description")),
                html_to_text(item.get("requirements")),
            )
            if part
        )
        url = normalize_url(item.get("careers_url"))
        if not url:
            slug = item.get("slug") or item.get("id")
            if slug:
                url = f"https://{company.token}.recruitee.com/o/{quote(str(slug), safe='')}"
        if not url:
            continue
        raw_id = item.get("id")
        job_id = _stable_job_id(company, raw_id, title, location, url)
        if job_id in seen_ids:
            continue
        seen_ids.add(job_id)
        postings.append(
            Posting(
                company=company.name,
                ats=company.ats,
                token=company.token,
                job_id=job_id,
                title=title,
                location=location,
                url=url,
                description=description,
                published_at=parse_datetime(item.get("created_at")),
                language=_language_code(item.get("language")),
                salary=_recruitee_salary(item) or extract_salary(description),
                remote=bool(item.get("remote")) or "remote" in location.casefold(),
            )
        )
    return postings


def _ashby_location(item: Mapping[str, Any]) -> str:
    parts: list[str] = []
    primary = item.get("location")
    if isinstance(primary, Mapping):
        parts.append(_clean_text(primary.get("name") or primary.get("location")))
    elif primary:
        parts.append(_clean_text(primary))
    secondary = item.get("secondaryLocations")
    if isinstance(secondary, list):
        for entry in secondary:
            if isinstance(entry, Mapping):
                parts.append(_clean_text(entry.get("location") or entry.get("name")))
            elif entry:
                parts.append(_clean_text(entry))
    address = item.get("address")
    if isinstance(address, Mapping):
        postal = address.get("postalAddress")
        if isinstance(postal, Mapping):
            parts.append(
                ", ".join(
                    _clean_text(postal.get(key))
                    for key in ("addressLocality", "addressCountry")
                    if _clean_text(postal.get(key))
                )
            )
    return _dedupe_text(parts)


def _ashby_url(company: Company) -> str:
    return (
        "https://api.ashbyhq.com/posting-api/job-board/"
        f"{quote(company.token, safe='')}"
    )


def _parse_ashby(feed: FetchedFeed, company: Company) -> list[Posting]:
    payload = feed.json()
    if not isinstance(payload, Mapping):
        raise FeedError("Ashby response is not a JSON object")
    jobs = payload.get("jobs")
    if not isinstance(jobs, list):
        raise FeedError("Ashby response has no jobs array")

    postings: list[Posting] = []
    seen_ids: set[str] = set()
    for item in jobs:
        if not isinstance(item, Mapping):
            continue
        if item.get("isListed") is False:
            continue
        title = _clean_text(item.get("title"))
        if not title:
            continue
        location = _ashby_location(item)
        url = normalize_url(item.get("jobUrl")) or normalize_url(item.get("applyUrl"))
        if not url:
            continue
        plain = item.get("descriptionPlain")
        if plain:
            description = _normalize_ws(str(plain))
        else:
            description = html_to_text(item.get("descriptionHtml"))
        raw_id = item.get("id")
        job_id = _stable_job_id(company, raw_id, title, location, url)
        if job_id in seen_ids:
            continue
        seen_ids.add(job_id)
        workplace = _clean_text(item.get("workplaceType")).casefold()
        postings.append(
            Posting(
                company=company.name,
                ats=company.ats,
                token=company.token,
                job_id=job_id,
                title=title,
                location=location,
                url=url,
                description=description,
                published_at=parse_datetime(item.get("publishedAt")),
                language=_language_code(item.get("language")),
                salary=extract_salary(description),
                remote=bool(item.get("isRemote"))
                or workplace == "remote"
                or "remote" in location.casefold(),
            )
        )
    return postings


def _workday_split_token(token: str) -> tuple[str, str]:
    tenant, _, site = token.partition("/")
    return tenant, site


def _workday_url(company: Company) -> str:
    tenant, site = _workday_split_token(company.token)
    base = company.base_url.rstrip("/")
    return (
        f"{base}/wday/cxs/{quote(tenant, safe='')}/{quote(site, safe='')}/jobs"
    )


def _workday_body(company: Company) -> Mapping[str, Any]:
    return {
        "appliedFacets": {},
        "limit": 20,
        "offset": 0,
        "searchText": str(company.params.get("searchText", "")),
    }


def _parse_workday_posted_on(
    value: Any, *, now: datetime | None = None
) -> datetime | None:
    text = _clean_text(value).casefold()
    if not text:
        return None
    reference = now or datetime.now(timezone.utc)
    if "today" in text:
        return reference
    if "yesterday" in text:
        return reference - timedelta(days=1)
    if "+" in text:
        return None
    match = re.search(r"\b(\d+)\s+days?\s+ago\b", text)
    if match:
        return reference - timedelta(days=int(match.group(1)))
    return parse_datetime(value)


def _workday_location(item: Mapping[str, Any]) -> str:
    location = _clean_text(item.get("locationsText"))
    external_path = _clean_text(item.get("externalPath"))
    if re.fullmatch(r"\d+\s+locations?", location, re.IGNORECASE) and external_path:
        match = re.match(r"^/job/([^/]+)/", external_path)
        if match:
            hint = re.sub(r"-+", " ", match.group(1)).strip()
            if hint:
                return f"{hint} ({location})"
    return location


def _parse_workday(feed: FetchedFeed, company: Company) -> list[Posting]:
    payload = feed.json()
    if not isinstance(payload, Mapping):
        raise FeedError("Workday response is not a JSON object")
    jobs = payload.get("jobPostings")
    if not isinstance(jobs, list):
        raise FeedError("Workday response has no jobPostings array")
    total = payload.get("total")
    if isinstance(total, int) and total > len(jobs):
        LOG.warning(
            "%s: Workday returned %d of %d postings; "
            "only the first page is requested (one request per company per run)",
            company.name,
            len(jobs),
            total,
        )

    _, site = _workday_split_token(company.token)
    base = company.base_url.rstrip("/")
    postings: list[Posting] = []
    seen_ids: set[str] = set()
    for item in jobs:
        if not isinstance(item, Mapping):
            continue
        title = _clean_text(item.get("title"))
        if not title:
            continue
        external_path = _clean_text(item.get("externalPath"))
        if not external_path:
            continue
        path_suffix = external_path if external_path.startswith("/") else f"/{external_path}"
        url = normalize_url(f"{base}/en-US/{quote(site, safe='')}{path_suffix}")
        if not url:
            continue
        location = _workday_location(item)
        bullets = item.get("bulletFields")
        raw_id = (
            bullets[0]
            if isinstance(bullets, list) and bullets and bullets[0]
            else external_path
        )
        job_id = _stable_job_id(company, raw_id, title, location, url)
        if job_id in seen_ids:
            continue
        seen_ids.add(job_id)
        remote_type = _clean_text(item.get("remoteType")).casefold()
        postings.append(
            Posting(
                company=company.name,
                ats=company.ats,
                token=company.token,
                job_id=job_id,
                title=title,
                location=location,
                url=url,
                description="",
                published_at=_parse_workday_posted_on(item.get("postedOn")),
                language="",
                salary="",
                remote="remote" in remote_type or "remote" in location.casefold(),
            )
        )
    return postings


def _arbeitnow_url(company: Company) -> str:
    base = "https://www.arbeitnow.com/api/job-board-api"
    if company.params:
        return f"{base}?{urlencode(company.params)}"
    return base


def _parse_arbeitnow(feed: FetchedFeed, company: Company) -> list[Posting]:
    payload = feed.json()
    if not isinstance(payload, Mapping):
        raise FeedError("Arbeitnow response is not a JSON object")
    items = payload.get("data")
    if not isinstance(items, list):
        raise FeedError("Arbeitnow response has no data array")

    postings: list[Posting] = []
    seen_ids: set[str] = set()
    for item in items:
        if not isinstance(item, Mapping):
            continue
        title = _clean_text(item.get("title"))
        if not title:
            continue
        employer = _clean_text(item.get("company_name")) or company.name
        location = _clean_text(item.get("location"))
        url = normalize_url(item.get("url"))
        if not url:
            continue
        description = html_to_text(item.get("description"))
        raw_id = item.get("slug")
        job_id = _stable_job_id(company, raw_id, title, location, url)
        if job_id in seen_ids:
            continue
        seen_ids.add(job_id)
        postings.append(
            Posting(
                company=employer,
                ats=company.ats,
                token=company.token,
                job_id=job_id,
                title=title,
                location=location,
                url=url,
                description=description,
                published_at=parse_datetime(item.get("created_at")),
                language="",
                salary=extract_salary(description),
                remote=bool(item.get("remote")) or "remote" in location.casefold(),
            )
        )
    return postings


def _remotive_url(company: Company) -> str:
    base = "https://remotive.com/api/remote-jobs"
    if company.params:
        return f"{base}?{urlencode(company.params)}"
    return base


def _parse_remotive(feed: FetchedFeed, company: Company) -> list[Posting]:
    payload = feed.json()
    if not isinstance(payload, Mapping):
        raise FeedError("Remotive response is not a JSON object")
    jobs = payload.get("jobs")
    if not isinstance(jobs, list):
        raise FeedError("Remotive response has no jobs array")

    postings: list[Posting] = []
    seen_ids: set[str] = set()
    for item in jobs:
        if not isinstance(item, Mapping):
            continue
        title = _clean_text(item.get("title"))
        if not title:
            continue
        employer = _clean_text(item.get("company_name")) or company.name
        location = _clean_text(item.get("candidate_required_location"))
        url = normalize_url(item.get("url"))
        if not url:
            continue
        description = html_to_text(item.get("description"))
        raw_id = item.get("id")
        job_id = _stable_job_id(company, raw_id, title, location, url)
        if job_id in seen_ids:
            continue
        seen_ids.add(job_id)
        postings.append(
            Posting(
                company=employer,
                ats=company.ats,
                token=company.token,
                job_id=job_id,
                title=title,
                location=location,
                url=url,
                description=description,
                published_at=parse_datetime(item.get("publication_date")),
                language="",
                salary=_clean_text(item.get("salary")) or extract_salary(description),
                remote=True,
            )
        )
    return postings


def _jobicy_url(company: Company) -> str:
    base = "https://jobicy.com/api/v2/remote-jobs"
    params = {"count": "50", "geo": "europe"}
    params.update({str(key): str(value) for key, value in company.params.items()})
    return f"{base}?{urlencode(params)}"


def _parse_jobicy(feed: FetchedFeed, company: Company) -> list[Posting]:
    payload = feed.json()
    if not isinstance(payload, Mapping):
        raise FeedError("Jobicy response is not a JSON object")
    jobs = payload.get("jobs")
    if not isinstance(jobs, list):
        raise FeedError("Jobicy response has no jobs array")

    postings: list[Posting] = []
    seen_ids: set[str] = set()
    for item in jobs:
        if not isinstance(item, Mapping):
            continue
        title = _clean_text(item.get("jobTitle"))
        if not title:
            continue
        employer = _clean_text(item.get("companyName")) or company.name
        location = _clean_text(item.get("jobGeo"))
        url = normalize_url(item.get("url"))
        if not url:
            continue
        description = html_to_text(
            item.get("jobDescription") or item.get("jobExcerpt")
        )
        raw_id = item.get("id")
        job_id = _stable_job_id(company, raw_id, title, location, url)
        if job_id in seen_ids:
            continue
        seen_ids.add(job_id)
        salary = format_money_range(
            item.get("salaryMin"),
            item.get("salaryMax"),
            str(item.get("salaryCurrency") or ""),
            item.get("salaryPeriod") or "",
        ) or extract_salary(description)
        postings.append(
            Posting(
                company=employer,
                ats=company.ats,
                token=company.token,
                job_id=job_id,
                title=title,
                location=location,
                url=url,
                description=description,
                published_at=parse_datetime(item.get("pubDate")),
                language="",
                salary=salary,
                remote=True,
            )
        )
    return postings


def _redact_url_secrets(url: str) -> str:
    return re.sub(r"((?:app_key|api_key|key|token)=)[^&]+", r"\1***", url, flags=re.IGNORECASE)


def _adzuna_credentials(
    environ: Mapping[str, str] | None = None,
) -> tuple[str, str] | None:
    env = os.environ if environ is None else environ
    app_id = env.get("JOBHUNTER_ADZUNA_APP_ID", "").strip()
    app_key = env.get("JOBHUNTER_ADZUNA_APP_KEY", "").strip()
    if not app_id or not app_key:
        return None
    return app_id, app_key


def _adzuna_url(company: Company) -> str:
    creds = _adzuna_credentials()
    if creds is None:
        raise FeedError(
            "Adzuna credentials missing (set JOBHUNTER_ADZUNA_APP_ID and JOBHUNTER_ADZUNA_APP_KEY)"
        )
    app_id, app_key = creds
    country_code = company.token.split(".", 1)[0].split(":", 1)[0].casefold()
    country = quote(country_code, safe="")
    base = f"https://api.adzuna.com/v1/api/jobs/{country}/search/1"
    params = {
        "app_id": app_id,
        "app_key": app_key,
        "results_per_page": "50",
        "sort_by": "date",
    }
    params.update({str(key): str(value) for key, value in company.params.items()})
    return f"{base}?{urlencode(params)}"


def _adzuna_location(item: Mapping[str, Any]) -> str:
    location = item.get("location")
    if not isinstance(location, Mapping):
        return _clean_text(location)
    parts: list[str] = []
    display = _clean_text(location.get("display_name"))
    if display:
        parts.append(display)
    area = location.get("area")
    if isinstance(area, list):
        parts.extend(_clean_text(entry) for entry in reversed(area))
    return _dedupe_text(parts)


def _parse_adzuna(feed: FetchedFeed, company: Company) -> list[Posting]:
    payload = feed.json()
    if not isinstance(payload, Mapping):
        raise FeedError("Adzuna response is not a JSON object")
    results = payload.get("results")
    if not isinstance(results, list):
        raise FeedError("Adzuna response has no results array")
    total = payload.get("count")
    if isinstance(total, int) and total > len(results):
        LOG.info(
            "%s: Adzuna returned %d of %d matching postings (page 1 only)",
            company.name,
            len(results),
            total,
        )

    currency = {"at": "EUR", "de": "EUR", "nl": "EUR", "fr": "EUR", "gb": "GBP"}.get(
        company.token.split(".", 1)[0].split(":", 1)[0].casefold(), "EUR"
    )
    postings: list[Posting] = []
    seen_ids: set[str] = set()
    for item in results:
        if not isinstance(item, Mapping):
            continue
        title = _clean_text(item.get("title"))
        if not title:
            continue
        company_obj = item.get("company")
        employer = (
            _clean_text(company_obj.get("display_name"))
            if isinstance(company_obj, Mapping)
            else _clean_text(company_obj)
        ) or company.name
        location = _adzuna_location(item)
        url = normalize_url(item.get("redirect_url"))
        if not url:
            continue
        description = html_to_text(item.get("description"))
        raw_id = item.get("id")
        job_id = _stable_job_id(company, raw_id, title, location, url)
        if job_id in seen_ids:
            continue
        seen_ids.add(job_id)
        salary = format_money_range(
            item.get("salary_min"),
            item.get("salary_max"),
            currency,
            "year",
        ) or extract_salary(description)
        postings.append(
            Posting(
                company=employer,
                ats=company.ats,
                token=company.token,
                job_id=job_id,
                title=title,
                location=location,
                url=url,
                description=description,
                published_at=parse_datetime(item.get("created")),
                language="",
                salary=salary,
                remote="remote" in location.casefold()
                or "remote" in title.casefold(),
            )
        )
    return postings


def _remoteok_url(company: Company) -> str:
    return "https://remoteok.com/api"


def _parse_remoteok(feed: FetchedFeed, company: Company) -> list[Posting]:
    payload = feed.json()
    if not isinstance(payload, list):
        raise FeedError("RemoteOK response is not a JSON array")

    postings: list[Posting] = []
    seen_ids: set[str] = set()
    for item in payload:
        if not isinstance(item, Mapping):
            continue
        title = _clean_text(item.get("position"))
        if not title:
            continue
        employer = _clean_text(item.get("company")) or company.name
        location = _clean_text(item.get("location"))
        url = normalize_url(item.get("url")) or normalize_url(item.get("apply_url"))
        if not url:
            continue
        description = html_to_text(item.get("description"))
        raw_id = item.get("id") or item.get("slug")
        job_id = _stable_job_id(company, raw_id, title, location, url)
        if job_id in seen_ids:
            continue
        seen_ids.add(job_id)
        sal_min = _as_number(item.get("salary_min"))
        sal_max = _as_number(item.get("salary_max"))
        salary = (
            format_money_range(
                sal_min if sal_min and sal_min > 0 else None,
                sal_max if sal_max and sal_max > 0 else None,
                "USD",
                "year",
            )
            or extract_salary(description)
        )
        postings.append(
            Posting(
                company=employer,
                ats=company.ats,
                token=company.token,
                job_id=job_id,
                title=title,
                location=location,
                url=url,
                description=description,
                published_at=parse_datetime(item.get("date") or item.get("epoch")),
                language="",
                salary=salary,
                remote=True,
            )
        )
    return postings


def _weworkremotely_url(company: Company) -> str:
    return "https://weworkremotely.com/remote-jobs.rss"


def _parse_weworkremotely(feed: FetchedFeed, company: Company) -> list[Posting]:
    try:
        root = ET.fromstring(feed.content)
    except ET.ParseError as exc:
        raise FeedError(f"invalid WeWorkRemotely RSS XML: {exc}") from exc

    items = root.findall(".//item")
    postings: list[Posting] = []
    seen_ids: set[str] = set()
    for item in items:
        raw_title = _clean_text(item.findtext("title"))
        if not raw_title:
            continue
        if ": " in raw_title:
            employer, title = raw_title.split(": ", 1)
            employer = employer.strip() or company.name
            title = title.strip()
        else:
            employer, title = company.name, raw_title
        if not title:
            continue
        region = _clean_text(item.findtext("region"))
        country = _clean_text(item.findtext("country"))
        location = _dedupe_text([region, country])
        url = normalize_url(item.findtext("link")) or normalize_url(
            item.findtext("guid")
        )
        if not url:
            continue
        description = html_to_text(item.findtext("description"))
        raw_id = _clean_text(item.findtext("guid")) or url
        job_id = _stable_job_id(company, raw_id, title, location, url)
        if job_id in seen_ids:
            continue
        seen_ids.add(job_id)
        postings.append(
            Posting(
                company=employer,
                ats=company.ats,
                token=company.token,
                job_id=job_id,
                title=title,
                location=location,
                url=url,
                description=description,
                published_at=parse_datetime(item.findtext("pubDate")),
                language="",
                salary=extract_salary(description),
                remote=True,
            )
        )
    return postings


def _himalayas_url(company: Company) -> str:
    base = "https://himalayas.app/jobs/api"
    params = {"limit": "20"}
    params.update({str(key): str(value) for key, value in company.params.items()})
    return f"{base}?{urlencode(params)}"


def _parse_himalayas(feed: FetchedFeed, company: Company) -> list[Posting]:
    payload = feed.json()
    if not isinstance(payload, Mapping):
        raise FeedError("Himalayas response is not a JSON object")
    jobs = payload.get("jobs")
    if not isinstance(jobs, list):
        raise FeedError("Himalayas response has no jobs array")

    postings: list[Posting] = []
    seen_ids: set[str] = set()
    for item in jobs:
        if not isinstance(item, Mapping):
            continue
        title = _clean_text(item.get("title"))
        if not title:
            continue
        employer = _clean_text(item.get("companyName")) or company.name
        restrictions = item.get("locationRestrictions")
        if isinstance(restrictions, list):
            location = _dedupe_text(_clean_text(entry) for entry in restrictions)
        else:
            location = _clean_text(restrictions)
        url = normalize_url(item.get("guid")) or normalize_url(
            item.get("applicationLink")
        )
        if not url:
            continue
        description = html_to_text(item.get("description") or item.get("excerpt"))
        raw_id = item.get("guid") or url
        job_id = _stable_job_id(company, raw_id, title, location, url)
        if job_id in seen_ids:
            continue
        seen_ids.add(job_id)
        salary = format_money_range(
            item.get("minSalary"),
            item.get("maxSalary"),
            str(item.get("currency") or ""),
            item.get("salaryPeriod") or "",
        ) or extract_salary(description)
        postings.append(
            Posting(
                company=employer,
                ats=company.ats,
                token=company.token,
                job_id=job_id,
                title=title,
                location=location,
                url=url,
                description=description,
                published_at=parse_datetime(item.get("pubDate")),
                language="",
                salary=salary,
                remote=True,
            )
        )
    return postings


def _workingnomads_url(company: Company) -> str:
    return "https://www.workingnomads.com/api/exposed_jobs/"


def _parse_workingnomads(feed: FetchedFeed, company: Company) -> list[Posting]:
    payload = feed.json()
    if not isinstance(payload, list):
        raise FeedError("Working Nomads response is not a JSON array")

    postings: list[Posting] = []
    seen_ids: set[str] = set()
    for item in payload:
        if not isinstance(item, Mapping):
            continue
        title = _clean_text(item.get("title"))
        if not title:
            continue
        employer = _clean_text(item.get("company_name")) or company.name
        location = _clean_text(item.get("location"))
        url = normalize_url(item.get("url"))
        if not url:
            continue
        description = html_to_text(item.get("description"))
        job_id = _stable_job_id(company, url, title, location, url)
        if job_id in seen_ids:
            continue
        seen_ids.add(job_id)
        postings.append(
            Posting(
                company=employer,
                ats=company.ats,
                token=company.token,
                job_id=job_id,
                title=title,
                location=location,
                url=url,
                description=description,
                published_at=parse_datetime(item.get("pub_date")),
                language="",
                salary=extract_salary(description),
                remote=True,
            )
        )
    return postings


def _landingjobs_url(company: Company) -> str:
    base = "https://landing.jobs/api/v1/jobs"
    params = {"limit": "50"}
    params.update({str(key): str(value) for key, value in company.params.items()})
    return f"{base}?{urlencode(params)}"


def _landingjobs_location(item: Mapping[str, Any]) -> str:
    parts: list[str] = []
    locations = item.get("locations")
    if isinstance(locations, list):
        for entry in locations:
            if isinstance(entry, Mapping):
                parts.append(
                    ", ".join(
                        _clean_text(entry.get(key))
                        for key in ("city", "country_name", "country_code")
                        if _clean_text(entry.get(key))
                    )
                )
            elif entry:
                parts.append(_clean_text(entry))
    return _dedupe_text(parts)


def _landingjobs_employer(item: Mapping[str, Any], url: str, fallback: str) -> str:
    name = _clean_text(item.get("company_name"))
    if name:
        return name
    match = re.search(r"/at/([^/]+)/", url)
    if match:
        slug = match.group(1).replace("-", " ").strip()
        if slug:
            return slug.title()
    return fallback


def _parse_landingjobs(feed: FetchedFeed, company: Company) -> list[Posting]:
    payload = feed.json()
    if not isinstance(payload, list):
        raise FeedError("Landing.jobs response is not a JSON array")

    postings: list[Posting] = []
    seen_ids: set[str] = set()
    for item in payload:
        if not isinstance(item, Mapping):
            continue
        title = _clean_text(item.get("title"))
        if not title:
            continue
        url = normalize_url(item.get("url"))
        if not url:
            continue
        employer = _landingjobs_employer(item, url, company.name)
        location = _landingjobs_location(item)
        description = "\n\n".join(
            part
            for part in (
                html_to_text(item.get("role_description")),
                html_to_text(item.get("main_requirements")),
                html_to_text(item.get("nice_to_have")),
            )
            if part
        )
        raw_id = item.get("id")
        job_id = _stable_job_id(company, raw_id, title, location, url)
        if job_id in seen_ids:
            continue
        seen_ids.add(job_id)
        salary = format_money_range(
            item.get("gross_salary_low"),
            item.get("gross_salary_high"),
            str(item.get("currency_code") or "EUR"),
            "year",
        ) or extract_salary(description)
        postings.append(
            Posting(
                company=employer,
                ats=company.ats,
                token=company.token,
                job_id=job_id,
                title=title,
                location=location,
                url=url,
                description=description,
                published_at=parse_datetime(
                    item.get("published_at") or item.get("created_at")
                ),
                language="",
                salary=salary,
                remote=bool(item.get("remote")) or "remote" in location.casefold(),
            )
        )
    return postings


@dataclass(frozen=True)
class ATSAdapter:
    build_url: Callable[[Company], str]
    parse: Callable[[FetchedFeed, Company], list[Posting]]
    build_body: Callable[[Company], Mapping[str, Any] | None] | None = None


ADAPTERS: dict[str, ATSAdapter] = {
    "greenhouse": ATSAdapter(_greenhouse_url, _parse_greenhouse),
    "lever": ATSAdapter(_lever_url, _parse_lever),
    "personio": ATSAdapter(_personio_url, _parse_personio),
    "workable": ATSAdapter(_workable_url, _parse_workable),
    "smartrecruiters": ATSAdapter(_smartrecruiters_url, _parse_smartrecruiters),
    "recruitee": ATSAdapter(_recruitee_url, _parse_recruitee),
    "ashby": ATSAdapter(_ashby_url, _parse_ashby),
    "workday": ATSAdapter(_workday_url, _parse_workday, _workday_body),
    "arbeitnow": ATSAdapter(_arbeitnow_url, _parse_arbeitnow),
    "remotive": ATSAdapter(_remotive_url, _parse_remotive),
    "jobicy": ATSAdapter(_jobicy_url, _parse_jobicy),
    "adzuna": ATSAdapter(_adzuna_url, _parse_adzuna),
    "remoteok": ATSAdapter(_remoteok_url, _parse_remoteok),
    "weworkremotely": ATSAdapter(_weworkremotely_url, _parse_weworkremotely),
    "himalayas": ATSAdapter(_himalayas_url, _parse_himalayas),
    "workingnomads": ATSAdapter(_workingnomads_url, _parse_workingnomads),
    "landingjobs": ATSAdapter(_landingjobs_url, _parse_landingjobs),
}


# ---------------------------------------------------------------------------
# HTTP, configuration, storage
# ---------------------------------------------------------------------------


class RateLimiter:
    """Enforce at least ``interval`` seconds between request starts."""

    def __init__(self, interval_seconds: float) -> None:
        self.interval_seconds = max(0.0, float(interval_seconds))
        self._last_request_at: float | None = None

    def wait(self) -> None:
        if self._last_request_at is not None:
            elapsed = time.monotonic() - self._last_request_at
            delay = self.interval_seconds - elapsed
            if delay > 0:
                time.sleep(delay)
        self._last_request_at = time.monotonic()


class HttpClient:
    def __init__(self, settings: Settings) -> None:
        if requests is None:
            raise ConfigError(
                "The requests package is missing. "
                "Install it with: python -m pip install -r requirements.txt"
            )
        self._settings = settings
        self._rate_limiter = RateLimiter(settings.request_interval_seconds)
        self._session = requests.Session()
        self._session.headers.update(
            {
                "User-Agent": settings.user_agent,
                "Accept": "application/json, application/xml, text/xml, */*",
            }
        )
        self._session.max_redirects = 5

    def get(self, url: str) -> FetchedFeed:
        self._rate_limiter.wait()
        safe_url = _redact_url_secrets(url)
        try:
            response = self._session.get(
                url,
                timeout=self._settings.request_timeout_seconds,
            )
        except requests.RequestException as exc:
            raise FeedError(f"request failed for {safe_url}: {exc}") from exc
        if response.status_code >= 400:
            raise FeedError(f"HTTP {response.status_code} from {safe_url}")
        return FetchedFeed(
            url=safe_url,
            content=response.content,
            status_code=response.status_code,
        )

    def post_json(self, url: str, payload: Mapping[str, Any]) -> FetchedFeed:
        self._rate_limiter.wait()
        safe_url = _redact_url_secrets(url)
        try:
            response = self._session.post(
                url,
                json=dict(payload),
                headers={"Content-Type": "application/json"},
                timeout=self._settings.request_timeout_seconds,
            )
        except requests.RequestException as exc:
            raise FeedError(f"request failed for {safe_url}: {exc}") from exc
        if response.status_code >= 400:
            raise FeedError(f"HTTP {response.status_code} from {safe_url}")
        return FetchedFeed(
            url=safe_url,
            content=response.content,
            status_code=response.status_code,
        )


def fetch_company(client: HttpClient, company: Company) -> FetchOutcome:
    """Fetch and parse one company.  Never let one broken feed stop the run."""
    if company.ats == "adzuna" and _adzuna_credentials() is None:
        LOG.info(
            "%s: skipped (set JOBHUNTER_ADZUNA_APP_ID and "
            "JOBHUNTER_ADZUNA_APP_KEY from developer.adzuna.com to enable)",
            company.name,
        )
        return FetchOutcome(company=company, postings=())
    adapter = ADAPTERS[company.ats]
    try:
        url = adapter.build_url(company)
        body = adapter.build_body(company) if adapter.build_body else None
        feed = client.post_json(url, body) if body is not None else client.get(url)
        postings = adapter.parse(feed, company)
        return FetchOutcome(company=company, postings=tuple(postings))
    except Exception as exc:  # noqa: BLE001 - boundary intentionally broad
        LOG.error("Feed failed for %s (%s): %s", company.name, company.ats, exc)
        LOG.debug("Traceback for %s", company.name, exc_info=True)
        return FetchOutcome(
            company=company,
            postings=(),
            error=f"{type(exc).__name__}: {exc}",
        )


def _validate_company_base_url(company: Company) -> None:
    if company.ats == "personio":
        if not company.base_url:
            return
        parsed = urlparse(company.base_url)
        host = (parsed.hostname or "").casefold()
        if parsed.scheme != "https" or not (
            host.endswith(".jobs.personio.de") or host.endswith(".jobs.personio.com")
        ):
            raise ConfigError(
                f"{company.name}: base_url must be an HTTPS Personio host, "
                f"got {company.base_url!r}"
            )
    elif company.ats == "workday":
        if not company.base_url:
            raise ConfigError(
                f"{company.name}: workday companies require base_url "
                "(e.g. https://tenant.wd3.myworkdayjobs.com)"
            )
        parsed = urlparse(company.base_url)
        host = (parsed.hostname or "").casefold()
        if parsed.scheme != "https" or not host.endswith(".myworkdayjobs.com"):
            raise ConfigError(
                f"{company.name}: base_url must be an HTTPS *.myworkdayjobs.com host, "
                f"got {company.base_url!r}"
            )


def load_config(path: Path) -> Config:
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError as exc:
        raise ConfigError(f"config file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"invalid JSON in {path}: {exc}") from exc

    if not isinstance(raw, Mapping):
        raise ConfigError("companies.json must contain a JSON object")
    raw_companies = raw.get("companies")
    if not isinstance(raw_companies, list):
        raise ConfigError("companies.json must contain a 'companies' array")

    raw_settings = raw.get("settings") or {}
    if not isinstance(raw_settings, Mapping):
        raise ConfigError("'settings' must be an object")
    try:
        interval = float(raw_settings.get("request_interval_seconds", 1.0))
        timeout = float(raw_settings.get("request_timeout_seconds", 20.0))
    except (TypeError, ValueError) as exc:
        raise ConfigError("request timing settings must be numbers") from exc
    if interval < 1.0:
        raise ConfigError("request_interval_seconds must be at least 1.0 second")
    if timeout <= 0:
        raise ConfigError("request_timeout_seconds must be positive")
    max_age_raw = raw_settings.get("max_age_days")
    max_age_days: int | None
    if max_age_raw in (None, ""):
        max_age_days = None
    else:
        try:
            max_age_days = int(max_age_raw)
        except (TypeError, ValueError) as exc:
            raise ConfigError("max_age_days must be an integer or null") from exc
        if max_age_days <= 0:
            raise ConfigError("max_age_days must be positive")
    max_exp_raw = raw_settings.get("max_experience_years")
    max_experience_years: int | None
    if max_exp_raw in (None, ""):
        max_experience_years = None
    else:
        try:
            max_experience_years = int(max_exp_raw)
        except (TypeError, ValueError) as exc:
            raise ConfigError("max_experience_years must be an integer or null") from exc
        if max_experience_years < 0:
            raise ConfigError("max_experience_years must be non-negative")
    soft_exp_raw = raw_settings.get("soft_experience_years")
    soft_experience_years: int | None
    if soft_exp_raw in (None, ""):
        soft_experience_years = None
    else:
        try:
            soft_experience_years = int(soft_exp_raw)
        except (TypeError, ValueError) as exc:
            raise ConfigError(
                "soft_experience_years must be an integer or null"
            ) from exc
        if soft_experience_years < 0:
            raise ConfigError("soft_experience_years must be non-negative")
    location_scope = (
        _clean_text(raw_settings.get("location_scope")).casefold()
        or "vienna_or_eu_remote"
    )
    if location_scope not in {"vienna_or_eu_remote", "austria"}:
        raise ConfigError(
            "location_scope must be 'vienna_or_eu_remote' or 'austria'"
        )
    user_agent = _clean_text(raw_settings.get("user_agent")) or DEFAULT_USER_AGENT
    raw_title_keywords = raw_settings.get("title_keywords")
    if raw_title_keywords is None:
        title_keywords = TITLE_KEYWORDS
    elif not isinstance(raw_title_keywords, list) or any(
        not isinstance(item, str) for item in raw_title_keywords
    ):
        raise ConfigError("title_keywords must be an array of strings")
    else:
        title_keywords = tuple(
            keyword for item in raw_title_keywords if (keyword := _clean_text(item))
        )
        if not title_keywords:
            raise ConfigError("title_keywords must contain at least one keyword")
    raw_exclude = raw_settings.get("exclude_title_keywords")
    if raw_exclude is None:
        exclude_title_keywords = DEFAULT_EXCLUDE_TITLE_KEYWORDS
    elif not isinstance(raw_exclude, list) or any(
        not isinstance(item, str) for item in raw_exclude
    ):
        raise ConfigError("exclude_title_keywords must be an array of strings")
    else:
        exclude_title_keywords = tuple(
            keyword for item in raw_exclude if (keyword := _clean_text(item))
        )

    companies: list[Company] = []
    active_keys: set[tuple[str, str]] = set()
    for index, entry in enumerate(raw_companies):
        if not isinstance(entry, Mapping):
            raise ConfigError(f"company entry #{index + 1} must be an object")
        name = _clean_text(entry.get("name"))
        if not name:
            raise ConfigError(f"company entry #{index + 1} is missing 'name'")
        ats = _clean_text(entry.get("ats") or "unknown").casefold()
        token = _clean_text(entry.get("token"))
        raw_enabled = entry.get("enabled", True)
        if not isinstance(raw_enabled, bool):
            raise ConfigError(f"{name}: 'enabled' must be true or false")
        enabled = raw_enabled
        base_url = _clean_text(entry.get("base_url")).rstrip("/")
        careers_url = _clean_text(entry.get("careers_url"))
        todo = _clean_text(entry.get("todo") or entry.get("note"))
        raw_params = entry.get("params") or {}
        if not isinstance(raw_params, Mapping):
            raise ConfigError(f"{name}: 'params' must be an object")
        params = {str(key): str(value) for key, value in raw_params.items()}

        if enabled:
            if ats not in ADAPTERS:
                raise ConfigError(
                    f"{name}: unsupported ATS {ats!r}. "
                    f"Supported: {', '.join(sorted(ADAPTERS))}"
                )
            if not token:
                raise ConfigError(f"{name}: enabled companies need a token")
            if ats == "workday":
                if not re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", token):
                    raise ConfigError(
                        f"{name}: workday token must be 'tenant/site', got {token!r}"
                    )
            elif not re.fullmatch(r"[A-Za-z0-9._-]+", token):
                raise ConfigError(f"{name}: invalid token {token!r}")
            key = (ats, token)
            if key in active_keys:
                raise ConfigError(f"{name}: duplicate {ats} token {token!r}")
            active_keys.add(key)
            if ats in {"personio", "workday"}:
                _validate_company_base_url(
                    Company(
                        name=name,
                        ats=ats,
                        token=token,
                        enabled=enabled,
                        base_url=base_url,
                    )
                )

        companies.append(
            Company(
                name=name,
                ats=ats,
                token=token,
                enabled=enabled,
                base_url=base_url,
                careers_url=careers_url,
                todo=todo,
                params=params,
            )
        )

    if not any(company.enabled for company in companies):
        raise ConfigError("companies.json has no enabled companies")

    return Config(
        settings=Settings(
            request_timeout_seconds=timeout,
            request_interval_seconds=interval,
            max_age_days=max_age_days,
            max_experience_years=max_experience_years,
            soft_experience_years=soft_experience_years,
            location_scope=location_scope,
            user_agent=user_agent,
            title_keywords=title_keywords,
            exclude_title_keywords=exclude_title_keywords,
        ),
        companies=tuple(companies),
    )


class SeenStore:
    """SQLite-backed set of every posting ID ever fetched."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._connection: sqlite3.Connection | None = None

    def __enter__(self) -> "SeenStore":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(self.path)
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS seen_postings (
                ats TEXT NOT NULL,
                token TEXT NOT NULL,
                job_id TEXT NOT NULL,
                company TEXT NOT NULL,
                first_seen_at TEXT NOT NULL,
                published_at TEXT,
                title TEXT NOT NULL,
                url TEXT NOT NULL,
                PRIMARY KEY (ats, token, job_id)
            )
            """
        )
        self._connection.commit()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._connection is not None:
            self._connection.close()
            self._connection = None

    @property
    def connection(self) -> sqlite3.Connection:
        if self._connection is None:
            raise RuntimeError("SeenStore is not open")
        return self._connection

    def seen_ids(self, company: Company) -> set[str]:
        rows = self.connection.execute(
            "SELECT job_id FROM seen_postings WHERE ats = ? AND token = ?",
            (company.ats, company.token),
        )
        return {str(row[0]) for row in rows}

    def mark_seen(self, postings: Sequence[Posting]) -> None:
        if not postings:
            return
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.connection.executemany(
            """
            INSERT OR IGNORE INTO seen_postings
                (ats, token, job_id, company, first_seen_at, published_at, title, url)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    posting.ats,
                    posting.token,
                    posting.job_id,
                    posting.company,
                    now,
                    posting.published_at.isoformat() if posting.published_at else None,
                    posting.title,
                    posting.url,
                )
                for posting in postings
            ],
        )
        self.connection.commit()


# ---------------------------------------------------------------------------
# Digest and email
# ---------------------------------------------------------------------------


def _escape_markdown(text: str) -> str:
    return (
        str(text)
        .replace("\\", "\\\\")
        .replace("[", "\\[")
        .replace("]", "\\]")
        .replace("*", "\\*")
        .replace("_", "\\_")
        .replace("`", "\\`")
    )


def _tier_sort_key(item: ScoredPosting) -> tuple[Any, ...]:
    rank = 0 if item.tier == MUST_READ else 1
    published = (
        item.posting.published_at.timestamp() if item.posting.published_at else 0
    )
    return (
        rank,
        -item.score,
        -published,
        item.posting.company.casefold(),
        item.posting.title.casefold(),
    )


def build_digest(scored: Sequence[ScoredPosting], digest_date: date) -> str:
    must_read = sorted(
        (item for item in scored if item.tier == MUST_READ), key=_tier_sort_key
    )
    maybe = sorted((item for item in scored if item.tier == MAYBE), key=_tier_sort_key)

    lines: list[str] = [
        f"# Job digest — {digest_date.isoformat()}",
        "",
        f"**{len(must_read)} MUST READ · {len(maybe)} MAYBE**",
        "",
    ]
    if not scored:
        lines.extend(["no new postings today.", ""])

    for heading, items in ((MUST_READ, must_read), (MAYBE, maybe)):
        lines.extend([f"## {heading}", ""])
        if not items:
            lines.extend(["_None._", ""])
            continue
        for item in items:
            posting = item.posting
            lines.append(
                f"### [{_escape_markdown(posting.title)}](<{posting.url}>) — "
                f"{_escape_markdown(posting.company)}"
            )
            lines.append("")
            lines.append(f"- **Company:** {_escape_markdown(posting.company)}")
            lines.append(
                f"- **Location:** {_escape_markdown(posting.location or 'not stated')}"
            )
            if posting.salary:
                lines.append(f"- **Salary:** {_escape_markdown(posting.salary)}")
            lines.append(f"- **First published:** {posting.published_date}")
            lines.append(f"- **Score:** {item.score} ({item.tier})")
            lines.append(f"- **Apply:** <{posting.url}>")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def write_digest(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    try:
        temporary.write_text(content, encoding="utf-8", newline="\n")
        temporary.replace(path)
    finally:
        if temporary.exists():
            temporary.unlink(missing_ok=True)


VIENNA_JOB_BOARDS: tuple[tuple[str, str, str], ...] = (
    (
        "DEVjobs.at",
        "https://devjobs.at/",
        "Austria's top IT/developer job board with a dedicated English-only filter",
    ),
    (
        "WeAreDevelopers",
        "https://www.wearedevelopers.com/en/jobs",
        "Vienna-headquartered developer platform with English engineering & data roles",
    ),
    (
        "AI Austria",
        "https://aiaustria.com/",
        "Austrian AI & data science community job board",
    ),
    (
        "AustrianStartups",
        "https://austrianstartups.com/",
        "Austrian startup ecosystem & opportunities hub",
    ),
    (
        "StartupMap",
        "https://startupmap.one/",
        "Interactive map of funded Vienna/European startups hiring directly",
    ),
    (
        "Wellfound",
        "https://wellfound.com/",
        "Tech startups in Vienna & EU-remote with salary/equity info",
    ),
    (
        "Ceeve",
        "https://ceeve.ai/",
        "Aggregates Vienna startup & scale-up engineering boards",
    ),
    (
        "karriere.at",
        "https://www.karriere.at/",
        "Austria's largest job board (search 'English' + IT/Data/Junior in Wien)",
    ),
    (
        "EnglishJobSearch.at",
        "https://englishjobsearch.at/",
        "Dedicated English-speaking jobs in Austria",
    ),
    (
        "willhaben Jobs",
        "https://www.willhaben.at/jobs",
        "High local Vienna volume for junior/working-student/IT support roles",
    ),
    (
        "StepStone.at",
        "https://www.stepstone.at/",
        "Large Vienna corporates and IT consultancies",
    ),
    (
        "EURAXESS Austria",
        "https://euraxess.ec.europa.eu/",
        "English-language AI/data/research jobs at Austrian universities & institutes",
    ),
)


def build_watchlist(config: Config, generated_date: date) -> str:
    """Render a Markdown checklist of Vienna job boards and company career pages."""
    manual = [
        company
        for company in config.companies
        if not company.enabled and company.careers_url
    ]
    tracked = [company for company in config.companies if company.enabled]

    lines: list[str] = [
        "# Vienna Startups, Career Pages & Job Boards Watchlist",
        "",
        f"_Last generated from `companies.json` on {generated_date.isoformat()}._",
        "",
        "## How to update this list",
        "",
        "1. Add, edit, or toggle any company in `companies.json` (set `\"enabled\": false` with a `\"careers_url\"` for manual career pages, or `\"enabled\": true` once a public ATS feed is verified).",
        "2. Regenerate this file anytime with:",
        "",
        "```powershell",
        "python jobs.py --write-watchlist vienna-startups.md",
        "```",
        "",
        "## 1. Vienna & Austria Job Boards (check directly)",
        "",
        "| Board | URL | Best for |",
        "| --- | --- | --- |",
    ]
    for name, url, note in VIENNA_JOB_BOARDS:
        lines.append(f"| {_escape_markdown(name)} | <{url}> | {_escape_markdown(note)} |")

    lines.extend(
        [
            "",
            f"## 2. Manual Career Pages to Check ({len(manual)} companies & institutes)",
            "",
            "These employers use custom portals (no public ATS feed), so check their career pages directly:",
            "",
            "| Company | Career Page | Notes |",
            "| --- | --- | --- |",
        ]
    )
    for company in manual:
        note = company.todo.replace("TODO verify: ", "").strip()
        lines.append(
            f"| {_escape_markdown(company.name)} | <{company.careers_url}> | {_escape_markdown(note)} |"
        )

    lines.extend(
        [
            "",
            f"## 3. Auto-Tracked by JobHunter ({len(tracked)} active feeds)",
            "",
            "JobHunter checks these automatically every run (links included for quick browsing):",
            "",
            "| Source | Feed Type | Career Page / Portal |",
            "| --- | --- | --- |",
        ]
    )
    for company in tracked:
        url_cell = f"<{company.careers_url}>" if company.careers_url else "_n/a_"
        lines.append(
            f"| {_escape_markdown(company.name)} | `{company.ats}` | {url_cell} |"
        )

    return "\n".join(lines).rstrip() + "\n"


def save_digest(path: Path, content: str, has_new_postings: bool) -> bool:
    """Write a digest only when the run found something new.

    An empty run must not replace an existing digest with an empty file.  The
    caller still builds/emails the empty digest if email is configured.
    """
    if not has_new_postings:
        return False
    write_digest(path, content)
    return True


def email_settings_from_env(
    environ: Mapping[str, str] | None = None,
) -> EmailSettings | None:
    env = os.environ if environ is None else environ
    recipients_raw = env.get("JOBHUNTER_EMAIL_TO", "").strip()
    if not recipients_raw:
        return None
    recipients = tuple(
        part.strip() for part in recipients_raw.split(",") if part.strip()
    )
    if not recipients:
        return None
    host = env.get("JOBHUNTER_SMTP_HOST", "").strip()
    if not host:
        raise ConfigError(
            "JOBHUNTER_EMAIL_TO is set but JOBHUNTER_SMTP_HOST is missing"
        )
    security = env.get("JOBHUNTER_SMTP_SECURITY", "starttls").strip().casefold()
    if security not in {"starttls", "ssl", "none"}:
        raise ConfigError("JOBHUNTER_SMTP_SECURITY must be one of: starttls, ssl, none")
    default_port = {"starttls": 587, "ssl": 465, "none": 25}[security]
    try:
        port = int(env.get("JOBHUNTER_SMTP_PORT", str(default_port)))
    except ValueError as exc:
        raise ConfigError("JOBHUNTER_SMTP_PORT must be an integer") from exc
    username = env.get("JOBHUNTER_SMTP_USER", "").strip()
    password = env.get("JOBHUNTER_SMTP_PASSWORD", "")
    sender = env.get("JOBHUNTER_EMAIL_FROM", "").strip() or username
    if not sender:
        raise ConfigError(
            "set JOBHUNTER_EMAIL_FROM or JOBHUNTER_SMTP_USER to choose the sender"
        )
    return EmailSettings(
        host=host,
        port=port,
        security=security,
        username=username,
        password=password,
        sender=sender,
        recipients=recipients,
    )


def digest_subject(digest_date: date, scored: Sequence[ScoredPosting]) -> str:
    must_read = sum(1 for item in scored if item.tier == MUST_READ)
    maybe = sum(1 for item in scored if item.tier == MAYBE)
    if not scored:
        return f"Job digest {digest_date.isoformat()}: no new postings today"
    return f"Job digest {digest_date.isoformat()}: {must_read} MUST READ, {maybe} MAYBE"


def send_digest_email(
    settings: EmailSettings,
    subject: str,
    body: str,
) -> None:
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = settings.sender
    message["To"] = ", ".join(settings.recipients)
    message.set_content(body, subtype="plain", charset="utf-8")

    if settings.security == "ssl":
        smtp: smtplib.SMTP = smtplib.SMTP_SSL(
            settings.host,
            settings.port,
            timeout=30,
            context=ssl.create_default_context(),
        )
    else:
        smtp = smtplib.SMTP(settings.host, settings.port, timeout=30)
    try:
        if settings.security == "starttls":
            smtp.ehlo()
            smtp.starttls(context=ssl.create_default_context())
            smtp.ehlo()
        if settings.username:
            smtp.login(settings.username, settings.password)
        smtp.send_message(message)
    finally:
        try:
            smtp.quit()
        except (smtplib.SMTPException, OSError):
            smtp.close()


# ---------------------------------------------------------------------------
# Run orchestration
# ---------------------------------------------------------------------------


def _too_old(posting: Posting, max_age_days: int | None, now: datetime) -> bool:
    if not max_age_days or posting.published_at is None:
        return False
    return (now - posting.published_at).days > max_age_days


def collect_matches(
    companies: Sequence[Company],
    client: HttpClient,
    store: SeenStore,
    settings: Settings,
) -> tuple[list[ScoredPosting], list[Posting], list[FetchOutcome]]:
    scored: list[ScoredPosting] = []
    fetched_all: list[Posting] = []
    failures: list[FetchOutcome] = []
    now = datetime.now(timezone.utc)

    for company in companies:
        outcome = fetch_company(client, company)
        if outcome.error:
            failures.append(outcome)
            continue
        LOG.info(
            "%s: fetched %d postings from %s",
            company.name,
            len(outcome.postings),
            company.ats,
        )
        fetched_all.extend(outcome.postings)
        seen = store.seen_ids(company)
        for posting in outcome.postings:
            if posting.job_id in seen:
                continue
            seen.add(posting.job_id)
            if _too_old(posting, settings.max_age_days, now):
                continue
            if not location_qualifies(
                posting.location,
                posting.remote,
                posting.description,
                settings.location_scope,
            ):
                continue
            if not title_matches(posting.title, settings.title_keywords):
                continue
            if title_excluded(posting.title, settings.exclude_title_keywords):
                continue
            if exceeds_max_experience(
                posting.description, settings.max_experience_years
            ):
                continue
            score, tier, reasons = score_posting(
                posting,
                settings.title_keywords,
                settings.soft_experience_years,
            )
            if tier == DROP:
                continue
            scored.append(
                ScoredPosting(
                    posting=posting,
                    score=score,
                    tier=tier,
                    reasons=reasons,
                )
            )
            LOG.debug(
                "MATCH score=%d tier=%s title=%r company=%s reasons=%s",
                score,
                tier,
                posting.title,
                posting.company,
                "; ".join(reasons),
            )
    return scored, fetched_all, failures


def _print_result(scored: Sequence[ScoredPosting]) -> None:
    if not scored:
        print("no new postings today.")
        return
    for item in sorted(scored, key=_tier_sort_key):
        posting = item.posting
        print(
            f"{item.score:>3}  {item.tier:<9}  {posting.title} - "
            f"{posting.company} ({posting.location or 'location n/a'})"
        )


def run(args: argparse.Namespace) -> int:
    config = load_config(Path(args.config))
    if args.write_watchlist:
        watchlist_path = Path(args.write_watchlist)
        content = build_watchlist(config, datetime.now(VIENNA).date())
        write_digest(watchlist_path, content)
        print(f"Watchlist written: {watchlist_path}")
        return 0
    settings = config.settings
    companies = config.enabled_companies

    email_settings: EmailSettings | None = None
    if not args.no_email:
        try:
            email_settings = email_settings_from_env()
        except ConfigError as exc:
            if args.email:
                raise
            LOG.warning("Email disabled: %s", exc)
        if email_settings is None and args.email:
            raise ConfigError(
                "Email requested but not configured. Set JOBHUNTER_EMAIL_TO, "
                "JOBHUNTER_SMTP_HOST, and JOBHUNTER_EMAIL_FROM "
                "(or JOBHUNTER_SMTP_USER)."
            )

    digest_date = datetime.now(VIENNA).date()
    output_path = (
        Path(args.output)
        if args.output
        else DEFAULT_DIGEST_DIR / f"job-digest-{digest_date.isoformat()}.md"
    )

    client = HttpClient(settings)
    with SeenStore(Path(args.db)) as store:
        scored, fetched_all, failures = collect_matches(
            companies, client, store, settings
        )
        digest = build_digest(scored, digest_date)
        digest_written = save_digest(output_path, digest, bool(scored))
        store.mark_seen(fetched_all)

    _print_result(scored)
    print(
        f"\nFetched {len(companies)} companies "
        f"({len(failures)} failed), {len(fetched_all)} postings; "
        f"{sum(1 for item in scored if item.tier == MUST_READ)} MUST READ, "
        f"{sum(1 for item in scored if item.tier == MAYBE)} MAYBE."
    )
    if digest_written:
        print(f"Digest: {output_path}")
    elif output_path.exists():
        print(f"Digest unchanged (no new postings): {output_path}")
    else:
        print("No digest file written (no new postings).")

    email_failed = False
    if email_settings is not None:
        subject = digest_subject(digest_date, scored)
        try:
            send_digest_email(email_settings, subject, digest)
            LOG.info("Email sent to %s", ", ".join(email_settings.recipients))
        except Exception as exc:  # noqa: BLE001 - digest already written
            email_failed = True
            LOG.error("Email failed: %s", exc)

    if failures:
        LOG.warning(
            "%d company feed(s) failed: %s",
            len(failures),
            ", ".join(outcome.company.name for outcome in failures),
        )
    if len(failures) == len(companies):
        LOG.error("All company feeds failed; digest contains no postings.")
        return 1
    if email_failed and args.email:
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="jobs.py",
        description="Monitor public ATS job feeds and write a Markdown digest.",
    )
    parser.add_argument(
        "--config",
        default=str(DEFAULT_CONFIG),
        help="path to companies.json (default: companies.json)",
    )
    parser.add_argument(
        "--db",
        default=str(DEFAULT_DB),
        help="path to the SQLite seen-jobs database (default: jobs.sqlite3)",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="digest path (default: digests/job-digest-YYYY-MM-DD.md)",
    )
    parser.add_argument(
        "--write-watchlist",
        default=None,
        metavar="PATH",
        help="generate/update a Markdown career-page watchlist from companies.json and exit",
    )
    email_group = parser.add_mutually_exclusive_group()
    email_group.add_argument(
        "--email",
        action="store_true",
        help="require email delivery; fail if SMTP variables are missing",
    )
    email_group.add_argument(
        "--no-email",
        action="store_true",
        help="write the digest but never send email",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="count",
        default=0,
        help="increase log verbosity (-v or -vv)",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"{APP_NAME} {VERSION}",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    args = build_parser().parse_args(argv)
    level = logging.DEBUG if args.verbose >= 2 else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(levelname)s %(message)s",
        stream=sys.stderr,
    )
    try:
        return run(args)
    except ConfigError as exc:
        LOG.error("%s", exc)
        return 2
    except KeyboardInterrupt:
        LOG.error("Interrupted.")
        return 130
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        LOG.exception("Fatal error: %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
