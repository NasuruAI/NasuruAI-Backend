"""The job search filters (ui/web.md §7.1), shared by the search and by saved
searches, so an alert matches exactly what the search showed.

Most filters are database filters. One is read from the posting in Python:
``language=english`` leaves out jobs whose text asks for German at B2 or above
(the same test the fit score's hard filter uses).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import timedelta

from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone

from apps.rules.models import Route

from . import checks, fit
from .models import Job, JobCheck
from .normalize import normalize_title

LANGUAGES = ("any", "english")
SPONSOR_EVIDENCE = ("any", "confirmed", "register")
MAX_POSTED_WITHIN = 90


@dataclass
class Filters:
    """What a search (or a saved search) asks for. Empty means "don't filter"."""

    q: str = ""
    remote: bool = False
    cities: list[str] = field(default_factory=list)
    route: str = ""
    meets_salary_threshold: bool = False
    language: str = "any"
    posted_within: int | None = None
    sponsor: str = "any"

    def as_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> Filters:
        known = {name: data[name] for name in cls.__dataclass_fields__ if name in data}
        return cls(**known)


def _check_passed(kind: str):
    return Exists(JobCheck.objects.filter(job=OuterRef("pk"), kind=kind, outcome=JobCheck.Outcome.PASS))


def filter_queryset(jobs: QuerySet[Job], filters: Filters, *, now=None) -> QuerySet[Job]:
    """Everything the database can filter. ``q`` is applied by the caller: the
    search ranks by title similarity, a saved search matches titles strictly."""
    now = now or timezone.now()
    if filters.remote:
        jobs = jobs.filter(remote=True)
    if filters.cities:
        places = Q()
        for city in filters.cities:
            places |= Q(location_text__icontains=city.strip())
        jobs = jobs.filter(places)
    if filters.route:
        route = Route.objects.filter(code=filters.route, is_active=True).only("country", "code").first()
        if route is None:
            return jobs.none()
        jobs = jobs.filter(country=route.country)
        # A route whose salary rule the checks track (checks.SALARY_RULES) also
        # needs the job to meet it; other routes narrow only by country.
        if checks.SALARY_RULES.get(route.country, ("",))[0] == route.code:
            jobs = jobs.filter(_check_passed(JobCheck.Check.SALARY_THRESHOLD))
    if filters.meets_salary_threshold:
        jobs = jobs.filter(_check_passed(JobCheck.Check.SALARY_THRESHOLD))
    if filters.posted_within:
        since = now - timedelta(days=filters.posted_within)
        jobs = jobs.filter(Q(posted_at__gte=since) | Q(posted_at__isnull=True, first_seen_at__gte=since))
    if filters.sponsor in ("confirmed", "register"):
        jobs = jobs.filter(_check_passed(JobCheck.Check.CAN_SPONSOR))
        if filters.sponsor == "register":
            # Evidence from an official sponsor register, not "this country
            # needs no licence".
            jobs = jobs.exclude(country__in=list(checks.NO_LICENCE_NEEDED))
    return jobs


def keep(job: Job, filters: Filters) -> bool:
    """The filters read from the posting itself."""
    return not (filters.language == "english" and fit.requires_german(job))


def saved_search_queryset(jobs: QuerySet[Job], filters: Filters, *, now=None) -> QuerySet[Job]:
    """A saved search's jobs, for alerts. The search also ranks close titles
    (trigram); an alert takes only clear title matches, so it never surprises."""
    jobs = filter_queryset(jobs, filters, now=now)
    words = normalize_title(filters.q) if filters.q else ""
    return jobs.filter(normalized_title__icontains=words) if words else jobs
