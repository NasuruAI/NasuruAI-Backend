"""What makes two employers, or two postings, the same."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from urllib.parse import urlsplit

# Legal-form and filler words that differ between a register and a job board
# ("ACME UK LIMITED" on the register, "Acme" on Greenhouse).
_LEGAL = {
    "ltd",
    "limited",
    "plc",
    "llp",
    "lp",
    "inc",
    "incorporated",
    "corp",
    "corporation",
    "co",
    "company",
    "llc",
    "gmbh",
    "ag",
    "se",
    "kg",
    "ug",
    "bv",
    "nv",
    "sarl",
    "sa",
    "sas",
    "pty",
    "ulc",
    "the",
    "uk",
    "group",
    "holdings",
}
# German postings mark gender-inclusive titles; they add nothing to identity.
_TITLE_NOISE = re.compile(r"\((?:m|w|f|d|x)(?:\s*/\s*(?:m|w|f|d|x))+\)|\bm/w/d\b|\bm/f/d\b|\bf/m/d\b", re.I)
_NON_WORD = re.compile(r"[^a-z0-9]+")


def _ascii(value: str) -> str:
    return unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")


def normalize_name(name: str) -> str:
    words = _NON_WORD.sub(" ", _ascii(name).lower().replace("&", " and ")).split()
    kept = [word for word in words if word not in _LEGAL]
    return " ".join(kept or words)[:200]


def normalize_title(title: str) -> str:
    cleaned = _TITLE_NOISE.sub(" ", title)
    return " ".join(_NON_WORD.sub(" ", _ascii(cleaned).lower()).split())[:300]


def domain_of(url: str | None) -> str:
    if not url:
        return ""
    host = urlsplit(url if "://" in url else f"https://{url}").hostname or ""
    return host.lower().removeprefix("www.")


def same_organisation(domain_a: str, domain_b: str) -> bool:
    """acme.com and careers.acme.com are the same organisation; acme.com and
    acme-jobs.biz are not."""
    if not domain_a or not domain_b:
        return False
    return domain_a == domain_b or domain_a.endswith("." + domain_b) or domain_b.endswith("." + domain_a)


def canonical_key(employer_name: str, country: str, title: str, city: str = "") -> str:
    parts = [normalize_name(employer_name), country.upper(), normalize_title(title), normalize_title(city)]
    return hashlib.sha1("|".join(parts).encode(), usedforsecurity=False).hexdigest()  # a dedupe key
