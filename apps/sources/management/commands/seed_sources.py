"""Seed the official sources the build plan relies on.

Idempotent: keyed on URL, so re-running updates names and settings without
duplicating anything. URLs drift; a source that stops resolving opens a review
item after three failed daily checks, which is how drift gets noticed.
"""

from django.core.management.base import BaseCommand

from apps.sources.models import Source

K = Source.Kind

SOURCES = [
    # United Kingdom
    (
        "GB",
        "UK Skilled Worker visa",
        "https://www.gov.uk/skilled-worker-visa",
        "UK Home Office",
        K.OFFICIAL_PAGE,
    ),
    ("GB", "UK Graduate visa", "https://www.gov.uk/graduate-visa", "UK Home Office", K.OFFICIAL_PAGE),
    ("GB", "UK Student visa", "https://www.gov.uk/student-visa", "UK Home Office", K.OFFICIAL_PAGE),
    ("GB", "UK Global Talent visa", "https://www.gov.uk/global-talent", "UK Home Office", K.OFFICIAL_PAGE),
    (
        "GB",
        "UK Health and Care Worker visa",
        "https://www.gov.uk/health-care-worker-visa",
        "UK Home Office",
        K.OFFICIAL_PAGE,
    ),
    (
        "GB",
        "Register of licensed sponsors: workers",
        "https://www.gov.uk/government/publications/register-of-licensed-sponsors-workers",
        "UK Home Office",
        K.REGISTRY,
    ),
    # Germany
    (
        "DE",
        "EU Blue Card (Make it in Germany)",
        "https://www.make-it-in-germany.com/en/visa-residence/types/eu-blue-card",
        "Federal Government of Germany",
        K.OFFICIAL_PAGE,
    ),
    (
        "DE",
        "Opportunity Card (Make it in Germany)",
        "https://www.make-it-in-germany.com/en/visa-residence/types/job-search-opportunity-card",
        "Federal Government of Germany",
        K.OFFICIAL_PAGE,
    ),
    (
        "DE",
        "Vocational training / Ausbildung (Make it in Germany)",
        "https://www.make-it-in-germany.com/en/visa-residence/types/vocational-training",
        "Federal Government of Germany",
        K.OFFICIAL_PAGE,
    ),
    # Alternative German government sources (less likely to be blocked by WAF)
    (
        "DE",
        "EU Blue Card (Bundesregierung)",
        "https://www.bundesregierung.de/breg-en/service/law/eu-blue-card-2228498",
        "Bundesregierung (Federal Government of Germany)",
        K.OFFICIAL_PAGE,
    ),
    (
        "DE",
        "EU Blue Card (Auswärtiges Amt)",
        "https://www.auswaertiges-amt.de/en/visa-service/blue-card-eu/252628",
        "Auswärtiges Amt (Federal Foreign Office)",
        K.OFFICIAL_PAGE,
    ),
    (
        "DE",
        "Opportunity Card (Bundesregierung)",
        "https://www.bundesregierung.de/breg-en/service/law/opportunity-card-2256498",
        "Bundesregierung (Federal Government of Germany)",
        K.OFFICIAL_PAGE,
    ),
    (
        "DE",
        "Opportunity Card (Auswärtiges Amt)",
        "https://www.auswaertiges-amt.de/en/visa-service/opportunity-card/2526330",
        "Auswärtiges Amt (Federal Foreign Office)",
        K.OFFICIAL_PAGE,
    ),
    (
        "DE",
        "Residence permits for skilled workers (BAMF)",
        "https://www.bamf.de/EN/Service/ServiceCenter/Glossary/glossary-skilled-workers-node.html",
        "BAMF (Federal Office for Migration and Refugees)",
        K.OFFICIAL_PAGE,
    ),
    (
        "DE",
        "Recognition of foreign qualifications (BQ Portal)",
        "https://www.bq-portal.de/en/",
        "BQ-Portal (Federal Government of Germany)",
        K.OFFICIAL_PAGE,
    ),
    # Detail pages the route guides link out to, used by the grounded Q&A as
    # reference sources (family reunification answers "can my spouse work?").
    (
        "DE",
        "Family reunification (Make it in Germany)",
        "https://www.make-it-in-germany.com/en/visa-residence/family-reunification",
        "Federal Government of Germany",
        K.OFFICIAL_PAGE,
    ),
    # The EU Commission's own page: not WAF-protected, so it fetches reliably
    # (make-it-in-germany needs a browser and is often blocked), and it spells
    # out the family members' right to work — the answer the guide links to.
    (
        "DE",
        "Family reunification to Germany (EU Immigration Portal)",
        "https://home-affairs.ec.europa.eu/policies/migration-and-asylum/eu-immigration-portal/family-member-germany_en",
        "European Commission",
        K.OFFICIAL_PAGE,
    ),
    # Canada
    (
        "CA",
        "Express Entry",
        "https://www.canada.ca/en/immigration-refugees-citizenship/services/immigrate-canada/express-entry.html",
        "IRCC",
        K.OFFICIAL_PAGE,
    ),
    (
        "CA",
        "Comprehensive Ranking System criteria",
        "https://www.canada.ca/en/immigration-refugees-citizenship/services/immigrate-canada/express-entry/check-score/crs-criteria.html",
        "IRCC",
        K.OFFICIAL_PAGE,
    ),
    (
        "CA",
        "Designated learning institutions list",
        "https://www.canada.ca/en/immigration-refugees-citizenship/services/study-canada/study-permit/prepare/designated-learning-institutions-list.html",
        "IRCC",
        K.REGISTRY,
    ),
    # Netherlands
    (
        "NL",
        "IND income requirements",
        "https://ind.nl/en/required-amounts-income-requirements",
        "IND",
        K.OFFICIAL_PAGE,
    ),
    (
        "NL",
        "IND public register of recognised sponsors",
        "https://ind.nl/en/public-register-recognised-sponsors",
        "IND",
        K.REGISTRY,
    ),
    # Ireland
    (
        "IE",
        "Employment permits",
        "https://enterprise.gov.ie/en/what-we-do/workplace-and-skills/employment-permits/",
        "Department of Enterprise, Tourism and Employment",
        K.OFFICIAL_PAGE,
    ),
    # United States
    (
        "US",
        "H-1B specialty occupations",
        "https://www.uscis.gov/working-in-the-united-states/h-1b-specialty-occupations",
        "USCIS",
        K.OFFICIAL_PAGE,
    ),
    (
        "US",
        "US visas",
        "https://travel.state.gov/content/travel/en/us-visas.html",
        "US Department of State",
        K.OFFICIAL_PAGE,
    ),
]


class Command(BaseCommand):
    help = "Create or update the official sources Nasuru AI watches."

    def handle(self, *args, **options):
        created = updated = 0
        for country, name, url, publisher, kind in SOURCES:
            _, was_created = Source.objects.update_or_create(
                url=url, defaults={"name": name, "country": country, "publisher": publisher, "kind": kind}
            )
            created += was_created
            updated += not was_created
        self.stdout.write(self.style.SUCCESS(f"Sources: {created} created, {updated} updated."))
