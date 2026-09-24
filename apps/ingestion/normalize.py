"""Turning each provider's shape into one: countries, text, salary, hashing."""

from __future__ import annotations

import hashlib
import html
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

import nh3

# Names and aliases for the countries that matter to Nasuru AI candidates, plus
# the cities that most often appear alone in a location field. Longest first so
# "New South Wales" never matches before "Wales".
_COUNTRY_TERMS = {
    "GB": [
        "united kingdom",
        "great britain",
        "england",
        "scotland",
        "wales",
        "northern ireland",
        "uk",
        "gb",
        "london",
        "manchester",
        "birmingham",
        "edinburgh",
        "glasgow",
        "leeds",
        "bristol",
        "cambridge",
        "oxford",
    ],
    "DE": [
        "germany",
        "deutschland",
        "berlin",
        "munich",
        "münchen",
        "hamburg",
        "frankfurt",
        "cologne",
        "köln",
        "stuttgart",
        "düsseldorf",
    ],
    "CA": [
        "canada",
        "toronto",
        "vancouver",
        "montreal",
        "montréal",
        "ottawa",
        "calgary",
        "edmonton",
        "waterloo",
    ],
    "IE": ["ireland", "dublin", "cork", "galway", "limerick"],
    "NL": [
        "netherlands",
        "the netherlands",
        "holland",
        "amsterdam",
        "rotterdam",
        "utrecht",
        "eindhoven",
        "the hague",
    ],
    "CH": ["switzerland", "zurich", "zürich", "geneva", "genève", "basel", "lausanne", "bern"],
    "US": [
        "united states",
        "usa",
        "u.s.",
        "us",
        "new york",
        "san francisco",
        "seattle",
        "austin",
        "boston",
        "chicago",
        "los angeles",
        "denver",
        "atlanta",
        "washington, dc",
    ],
    "NG": ["nigeria", "lagos", "abuja", "port harcourt", "ibadan"],
    "GH": ["ghana", "accra", "kumasi"],
    "KE": ["kenya", "nairobi", "mombasa"],
}


def _pattern(term: str) -> re.Pattern:
    # Short codes (US, UK, GB, USA) match only in capitals: "contact us" in a
    # location field is not the United States.
    if len(term.replace(".", "")) <= 3:
        return re.compile(rf"(?<![A-Za-z]){re.escape(term.upper())}(?![A-Za-z])")
    return re.compile(rf"(?<![a-z]){re.escape(term)}(?![a-z])", re.I)


_PATTERNS = sorted(
    ((code, _pattern(term)) for code, terms in _COUNTRY_TERMS.items() for term in terms),
    key=lambda item: -len(item[1].pattern),
)
_REMOTE = re.compile(r"\bremote\b|\bwork from home\b|\banywhere\b", re.I)
_TAGS = re.compile(r"<[^>]+>")
# Whole elements whose text is code, not content.
_CODE_BLOCKS = re.compile(r"<\s*(script|style|noscript|template)\b[^>]*>.*?<\s*/\s*\1\s*>", re.I | re.S)
_SPACES = re.compile(r"[ \t ]+")
_BLANK_LINES = re.compile(r"\n{3,}")


def detect_countries(*texts: str | None) -> list[str]:
    found: set[str] = set()
    for text in texts:
        if not text:
            continue
        for code, pattern in _PATTERNS:
            if pattern.search(text):
                found.add(code)
    return sorted(found)


def looks_remote(*texts: str | None) -> bool | None:
    joined = " ".join(t for t in texts if t)
    return True if _REMOTE.search(joined) else None


def clean_html(raw: str | None) -> str:
    """Provider HTML, sanitised (some boards send it entity-escaped)."""
    if not raw:
        return ""
    if "&lt;" in raw and "<" not in raw:
        raw = html.unescape(raw)
    return nh3.clean(raw)


def html_to_text(raw: str | None) -> str:
    if not raw:
        return ""
    text = raw
    if "&lt;" in text and "<" not in text:
        text = html.unescape(text)
    text = _CODE_BLOCKS.sub(" ", text)
    text = re.sub(r"<\s*(br|/p|/li|/h\d|/div)\s*/?>", "\n", text, flags=re.I)
    text = html.unescape(_TAGS.sub(" ", text))
    lines = [_SPACES.sub(" ", line).strip() for line in text.splitlines()]
    return _BLANK_LINES.sub("\n\n", "\n".join(lines)).strip()


def to_decimal(value) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return amount if amount > 0 else None


def parse_datetime(value) -> datetime | None:
    """ISO strings or epoch milliseconds (Lever), as aware datetimes."""
    from django.utils import timezone
    from django.utils.dateparse import parse_datetime as django_parse

    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        # Lever sends epoch milliseconds.
        return datetime.fromtimestamp(value / 1000, tz=UTC) if value > 1e11 else None
    parsed = django_parse(str(value))
    if parsed is None:
        return None
    return (
        parsed if timezone.is_aware(parsed) else timezone.make_aware(parsed, timezone.get_default_timezone())
    )


@dataclass
class Posting:
    """One posting in the common shape, before storage."""

    external_id: str
    title: str
    company: str
    location_text: str = ""
    countries: list[str] = field(default_factory=list)
    remote: bool | None = None
    employment_type: str = ""
    department: str = ""
    description_html: str = ""
    description_text: str = ""
    apply_url: str = ""
    listing_url: str = ""
    posted_at: datetime | None = None
    salary_min: Decimal | None = None
    salary_max: Decimal | None = None
    salary_currency: str = ""
    salary_period: str = ""
    salary_is_estimate: bool = False

    def content_hash(self) -> str:
        """What counts as "changed": the fields a candidate or a check would
        notice. Timestamps are left out, or every poll would look like an edit."""
        fields = asdict(self)
        fields.pop("posted_at")
        return hashlib.sha256(json.dumps(fields, sort_keys=True, default=str).encode()).hexdigest()
