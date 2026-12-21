"""Make schools and programmes, in the agency's one programmes table, for study tests."""

from datetime import timedelta

from django.utils import timezone
from django.utils.text import slugify

from apps.schools.models import Country, Programme, School

COUNTRY_NAMES = {
    "GB": "United Kingdom",
    "DE": "Germany",
    "CA": "Canada",
    "US": "United States",
    "IE": "Ireland",
}
AGENCY_LEVELS = {"master": "postgraduate", "doctorate": "doctorate", "foundation": "foundation"}
LANGUAGE_NAMES = {"en": "English", "de": "German", "fr": "French"}


def make_school(name: str, country: str = "GB", **extra) -> School:
    found = Country.objects.filter(iso_code=country).first() or Country.objects.create(
        iso_code=country, name=COUNTRY_NAMES.get(country, country)
    )
    slug = slugify(name)
    if School.objects.filter(slug=slug).exists():
        slug = f"{slug}-{School.objects.count()}"
    return School.objects.create(name=name, slug=slug, country=found, **extra)


def make_programme(school: School, name: str, *, level: str = "master", source=None, **extra) -> Programme:
    language = extra.pop("language", "en")
    fields = {
        "study_level": level,
        "level": AGENCY_LEVELS.get(level, "undergraduate"),
        "language_of_instruction": LANGUAGE_NAMES.get(language, language),
        "tuition_currency": "",
    }
    if source is not None:
        fields |= {"source": source, "verified_at": timezone.now()}
        fields["recheck_after"] = fields["verified_at"] + timedelta(days=source.freshness_days)
    return Programme.objects.create(school=school, name=name, **{**fields, **extra})
