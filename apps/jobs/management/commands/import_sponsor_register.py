"""Import an official sponsor register from the publisher's CSV.

    python manage.py import_sponsor_register --register uk_workers --file register.csv \\
        --source-url https://www.gov.uk/government/publications/register-of-licensed-sponsors-workers

The UK file has one row per organisation and route; rows are merged so each
organisation (per town) is one entry with all its routes. The register is
replaced atomically, and every open job in its country is re-verified.
"""

import csv

from django.core.management.base import BaseCommand, CommandError

from apps.jobs import services
from apps.jobs.models import SponsorRegisterEntry
from apps.sources.models import Source

#: Column names in each publisher's file.
DEFAULT_COLUMNS = {
    "uk_workers": {
        "name": "Organisation Name",
        "town": "Town/City",
        "rating": "Type & Rating",
        "route": "Route",
    },
    "nl_ind": {"name": "Organisation", "town": "", "rating": "", "route": ""},
    "ca_lmia": {"name": "Employer", "town": "Address", "rating": "", "route": "Program Stream"},
    "us_lca": {"name": "EMPLOYER_NAME", "town": "EMPLOYER_CITY", "rating": "", "route": "VISA_CLASS"},
}
PUBLISHERS = {
    "uk_workers": "UK Home Office",
    "nl_ind": "IND",
    "ca_lmia": "ESDC",
    "us_lca": "US Department of Labor",
}


class Command(BaseCommand):
    help = "Replace one sponsor register from the publisher's CSV and re-verify the jobs it covers."

    def add_arguments(self, parser):
        parser.add_argument("--register", required=True, choices=SponsorRegisterEntry.Register.values)
        parser.add_argument("--file", required=True)
        parser.add_argument("--source-url", required=True, help="Where the file was published.")
        parser.add_argument("--name-column")
        parser.add_argument("--town-column")
        parser.add_argument("--rating-column")
        parser.add_argument("--route-column")
        parser.add_argument("--encoding", default="utf-8-sig")

    def handle(self, *args, **options):
        register = options["register"]
        columns = dict(DEFAULT_COLUMNS[register])
        for key in ("name", "town", "rating", "route"):
            if options[f"{key}_column"] is not None:
                columns[key] = options[f"{key}_column"]
        try:
            with open(options["file"], newline="", encoding=options["encoding"]) as handle:
                reader = csv.DictReader(handle)
                if columns["name"] not in (reader.fieldnames or []):
                    raise CommandError(f"No {columns['name']!r} column; the file has {reader.fieldnames}.")
                rows = self._merge(reader, columns)
        except OSError as exc:
            raise CommandError(f"Can't read {options['file']}: {exc}") from exc
        if not rows:
            raise CommandError("The file has no rows; refusing to empty the register.")

        country = next(code for code, reg in SponsorRegisterEntry.FOR_COUNTRY.items() if reg == register)
        source, _ = Source.objects.get_or_create(
            url=options["source_url"],
            defaults={
                "name": SponsorRegisterEntry.Register(register).label,
                "publisher": PUBLISHERS[register],
                "country": country,
                "kind": Source.Kind.REGISTRY,
            },
        )
        result = services.import_register(register, rows, source)
        self.stdout.write(
            self.style.SUCCESS(
                f"{result['imported']} organisations imported ({result['replaced']} replaced); "
                f"{result['requeued']} jobs queued for re-checking."
            )
        )

    @staticmethod
    def _merge(reader, columns) -> list[dict]:
        merged: dict[tuple, dict] = {}
        for raw in reader:
            name = (raw.get(columns["name"]) or "").strip()
            if not name:
                continue
            town = (raw.get(columns["town"]) or "").strip() if columns["town"] else ""
            entry = merged.setdefault(
                (name.lower(), town.lower()),
                {"organisation_name": name, "town": town, "rating": "", "routes": []},
            )
            rating = (raw.get(columns["rating"]) or "").strip() if columns["rating"] else ""
            if rating and not entry["rating"]:
                entry["rating"] = rating
            route = (raw.get(columns["route"]) or "").strip() if columns["route"] else ""
            if route and route not in entry["routes"]:
                entry["routes"].append(route)
        return list(merged.values())
