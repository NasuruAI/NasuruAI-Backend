"""Seed validation standards for the common document types.

Automatic upload validation checks a file against a per-type
:class:`~apps.applications.models.DocumentStandard`. For a type with no standard
yet, the first upload derives one with a single model call; this command
pre-seeds the types on the default checklist (see
``seed_default_requirements``) with hand-written signatures, so the common path
never calls the model at all.

Run by hand on the server (deploy only runs ``migrate``):

    python manage.py seed_document_standards

Idempotent: each standard is created or updated in place by its key. Keys match
``apps.applications.validation.type_key`` — a requirement's ``shareable_key``
when it has one, else a slug of its label. Free-form types (statement of
purpose, reference letters) are seeded with an empty signature on purpose: they
cannot be keyword-checked without false rejections, so they go to a human
untouched.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand

from apps.applications.models import DocumentStandard

# key -> (label, strong, supporting, min_supporting, reject_hint)
STANDARDS: dict[str, tuple[str, list[str], list[str], int, str]] = {
    "passport": (
        "International passport",
        ["passport no", "passport number"],
        [
            "passport",
            "nationality",
            "date of birth",
            "place of birth",
            "surname",
            "given names",
            "date of expiry",
            "authority",
        ],
        3,
        "This does not look like your international passport. Please upload a clear scan of the bio-data page.",
    ),
    "waec": (
        "Secondary school certificate (WAEC/NECO)",
        ["west african examinations council", "waec", "neco", "national examinations council"],
        ["examination", "certificate", "candidate", "subject", "grade", "credit", "english language"],
        3,
        "This does not look like a WAEC/NECO result. Please upload your secondary-school result or certificate.",
    ),
    "university-transcript": (
        "University transcript",
        ["academic transcript", "statement of results"],
        ["transcript", "course", "credit", "grade", "semester", "gpa", "cgpa", "matriculation"],
        3,
        "This does not look like an academic transcript. Please upload your official university transcript.",
    ),
    "degree": (
        "Degree certificate",
        [],
        ["bachelor", "master", "degree", "university", "awarded", "conferred", "faculty", "honours"],
        2,
        "This does not look like a degree certificate. Please upload your graduation or degree certificate.",
    ),
    "cv": (
        "CV / resume",
        ["curriculum vitae"],
        ["resume", "experience", "education", "skills", "employment", "references", "profile"],
        3,
        "This does not look like a CV. Please upload your CV or resume.",
    ),
    "english_test": (
        "English test result (IELTS / TOEFL / PTE)",
        ["ielts", "toefl", "pearson test of english", "pte academic"],
        ["listening", "reading", "writing", "speaking", "band score", "test report form"],
        2,
        "This does not look like an English test result. Please upload your IELTS, TOEFL or PTE report.",
    ),
    "proof_of_funds": (
        "Proof of funds",
        ["bank statement", "statement of account"],
        ["account number", "balance", "available balance", "deposit", "sponsor", "sponsorship"],
        2,
        "This does not look like proof of funds. Please upload a recent bank statement or a sponsorship letter.",
    ),
    # Free-form types: no reliable keyword signature, so a human reviews them.
    "statement-of-purpose": ("Statement of purpose", [], [], 1, ""),
    "reference-letters": ("Reference letters", [], [], 1, ""),
}


class Command(BaseCommand):
    help = "Seed validation standards for the common (default checklist) document types."

    def handle(self, *args, **options):
        created = updated = 0
        for key, (label, strong, supporting, min_supporting, reject_hint) in STANDARDS.items():
            _, was_created = DocumentStandard.objects.update_or_create(
                key=key,
                defaults={
                    "label": label,
                    "strong_keywords": strong,
                    "supporting_keywords": supporting,
                    "min_supporting": min_supporting,
                    "reject_hint": reject_hint,
                    "source": DocumentStandard.Source.SEED,
                },
            )
            created += int(was_created)
            updated += int(not was_created)
        self.stdout.write(
            self.style.SUCCESS(f"Seeded document standards: {created} created, {updated} updated.")
        )
