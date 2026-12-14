"""Link routes to the extra official pages the grounded Q&A may quote.

A route's guide page is an overview that links out to detail pages — family
reunification, recognition of qualifications, a second authority's version of
the same visa. Those pages hold the answers to the specific questions a
candidate actually asks ("can my spouse work?", "is my degree recognised?"),
but the guide page alone doesn't contain them, so the Q&A could only ever say
"that isn't in the official pages".

This attaches those pages to each route as ``reference_sources``. It is keyed on
(route code, source URL) and only adds links, so re-running is safe. Sources are
matched by URL against what ``seed_sources`` created; a page that isn't seeded
yet is reported and skipped rather than guessed at. Empty pages (not fetched by
the change-watch yet) are linked anyway — ``ask.sources_for`` ignores them until
they have text, and they start contributing the moment they do.

Run after ``seed_sources`` and ``seed_rules``.
"""

from django.core.management.base import BaseCommand

from apps.rules.models import Route
from apps.sources.models import Source

# The EU Commission's page is first: not WAF-protected, so it fetches reliably
# and actually carries the family members' right-to-work answer (the WAF-blocked
# make-it-in-germany page often ingests as only a JavaScript shell).
EU_FAMILY = (
    "https://home-affairs.ec.europa.eu/policies/migration-and-asylum/"
    "eu-immigration-portal/family-member-germany_en"
)
MIIG_FAMILY = "https://www.make-it-in-germany.com/en/visa-residence/family-reunification"
BQ_RECOGNITION = "https://www.bq-portal.de/en/"
AA_BLUE_CARD = "https://www.auswaertiges-amt.de/en/visa-service/blue-card-eu/252628"
BREG_BLUE_CARD = "https://www.bundesregierung.de/breg-en/service/law/eu-blue-card-2228498"
AA_OPPORTUNITY = "https://www.auswaertiges-amt.de/en/visa-service/opportunity-card/2526330"
BREG_OPPORTUNITY = "https://www.bundesregierung.de/breg-en/service/law/opportunity-card-2256498"

# route code -> the URLs of its reference pages.
REFERENCES: dict[str, list[str]] = {
    "de-blue-card": [EU_FAMILY, MIIG_FAMILY, AA_BLUE_CARD, BREG_BLUE_CARD, BQ_RECOGNITION],
    "de-opportunity-card": [EU_FAMILY, MIIG_FAMILY, AA_OPPORTUNITY, BREG_OPPORTUNITY, BQ_RECOGNITION],
    "de-ausbildung": [EU_FAMILY, MIIG_FAMILY, BQ_RECOGNITION],
}


class Command(BaseCommand):
    help = "Attach the detail pages the grounded Q&A may quote to each route (reference_sources)."

    def handle(self, *args, **options):
        by_url = {
            s.url: s for s in Source.objects.filter(url__in={u for urls in REFERENCES.values() for u in urls})
        }
        linked = 0
        for code, urls in REFERENCES.items():
            route = Route.objects.filter(code=code).first()
            if route is None:
                self.stdout.write(self.style.WARNING(f"  route {code} not found — skipping."))
                continue
            sources: list[Source] = []
            missing: list[str] = []
            for url in urls:
                source = by_url.get(url)
                if source is None:
                    missing.append(url)
                else:
                    sources.append(source)
            if missing:
                self.stdout.write(
                    self.style.WARNING(f"  {code}: not seeded yet (run seed_sources): " + ", ".join(missing))
                )
            existing = set(route.reference_sources.values_list("pk", flat=True))
            to_add = [s for s in sources if s.pk not in existing]
            if to_add:
                route.reference_sources.add(*to_add)
                linked += len(to_add)
            self.stdout.write(f"  {code}: {len(to_add)} linked ({route.reference_sources.count()} total).")
        self.stdout.write(self.style.SUCCESS(f"Reference sources: {linked} new link(s)."))
