"""Seed the global default requirement set — the fallback checklist.

A catalogue (e.g. ApplyBoard) school has no hand-authored requirement set, so
without a default, a new application there would never get a checklist. This
command creates one published, generic, school-agnostic template and marks it
``is_default`` so ``resolve_requirement_set`` falls back to it.

Run by hand on the server (deploy only runs ``migrate``):

    python manage.py seed_default_requirements

Idempotent: if a default already exists it is left untouched.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand
from django.db import transaction

from apps.schools.models import (
    RequirementCategory,
    RequirementItem,
    SchoolRequirementSet,
)

# (name, display_order, description)
CATEGORIES = [
    ("Documents & Transcripts", 10, "Core academic and identity documents."),
    ("English Proof", 20, "Evidence your English meets the school's threshold."),
    ("Application Forms", 30, "What you write for the application itself."),
    ("Finances", 40, "Evidence you can fund your studies and stay."),
]

# (category, label, required, priority, evidence, shareable_key, expires_months, help_text)
DEFAULT_REQUIREMENTS = [
    (
        "Documents & Transcripts",
        "International passport (bio-data page)",
        True,
        "high",
        "document",
        "passport",
        None,
        "Must be valid for at least 12 months beyond your intended intake.",
    ),
    (
        "Documents & Transcripts",
        "Secondary school certificate (WAEC/NECO)",
        True,
        "high",
        "document",
        "waec",
        None,
        "Scanned original, plus the online result printout where available.",
    ),
    (
        "Documents & Transcripts",
        "University transcript",
        True,
        "high",
        "document",
        "",
        None,
        "Official transcript covering every completed semester.",
    ),
    (
        "Documents & Transcripts",
        "Degree certificate",
        False,
        "medium",
        "document",
        "degree",
        None,
        "If you have already graduated.",
    ),
    (
        "Documents & Transcripts",
        "CV / resume",
        True,
        "medium",
        "document",
        "cv",
        None,
        "One or two pages, reverse-chronological.",
    ),
    (
        "Documents & Transcripts",
        "Passport photograph",
        True,
        "low",
        "document",
        "passport_photo",
        None,
        "Recent, plain background, meeting standard passport-photo rules.",
    ),
    (
        "English Proof",
        "English test result (IELTS / TOEFL / PTE)",
        True,
        "high",
        "document",
        "english_test",
        24,
        "Most schools accept scores up to 24 months old.",
    ),
    (
        "Application Forms",
        "Statement of purpose",
        True,
        "medium",
        "document",
        "",
        None,
        "Why this course, this school, and your plans after it.",
    ),
    (
        "Application Forms",
        "Reference letters",
        False,
        "medium",
        "document",
        "",
        None,
        "Usually one or two, academic or professional.",
    ),
    (
        "Finances",
        "Proof of funds",
        False,
        "medium",
        "document",
        "proof_of_funds",
        None,
        "Bank statement or sponsorship letter — needed later for the visa too.",
    ),
]

DEFAULT_SET_NAME = "Standard document checklist"

#: The portal questionnaire: answered in the app, not uploaded. Its questions
#: follow ``apps.applications.answers``.
QUESTIONNAIRE_CATEGORY = "Application Forms"
QUESTIONNAIRE_LABEL = "Application questionnaire"
QUESTIONNAIRE_HELP = "A few questions the school asks every applicant. Answer them here."
QUESTIONNAIRE_SPEC: dict = {
    "fields": [
        {
            "key": "highest_qualification",
            "label": "Your highest qualification",
            "type": "select",
            "options": [
                "SSCE / WAEC / NECO",
                "OND",
                "HND",
                "Bachelor's degree",
                "Master's degree",
                "PhD",
            ],
        },
        {"key": "institution", "label": "Where you studied it", "type": "text"},
        {"key": "graduation_year", "label": "Year you finished", "type": "number"},
        {
            "key": "english_test",
            "label": "English test you've taken or booked",
            "type": "select",
            "options": ["IELTS", "TOEFL", "PTE", "Duolingo", "None yet", "Exempt (WAEC English)"],
        },
        {"key": "visa_refusals", "label": "Have you ever been refused a visa?", "type": "boolean"},
        {
            "key": "refusal_details",
            "label": "If yes: which country, and when?",
            "type": "textarea",
            "required": False,
        },
        {
            "key": "study_gap",
            "label": "Explain any gap in your education or work",
            "type": "textarea",
            "required": False,
            "help": "Leave blank if there's none.",
        },
        {"key": "funding", "label": "How will you pay for your studies?", "type": "textarea"},
    ]
}


def add_questionnaire(requirement_set, category) -> bool:
    """Add the questionnaire to a set that lacks it; True if it was added."""
    if requirement_set.items.filter(label=QUESTIONNAIRE_LABEL).exists():
        return False
    RequirementItem.objects.create(
        requirement_set=requirement_set,
        category=category,
        label=QUESTIONNAIRE_LABEL,
        help_text=QUESTIONNAIRE_HELP,
        is_required=True,
        priority="high",
        evidence_type=RequirementItem.Evidence.FORM,
        accepted_file_types=[],
        data_spec=QUESTIONNAIRE_SPEC,
        display_order=0,
    )
    return True


class Command(BaseCommand):
    help = "Seed the global default (fallback) requirement set used when a school has none."

    @transaction.atomic
    def handle(self, *args, **options):
        existing = SchoolRequirementSet.objects.filter(is_default=True).first()
        if existing:
            # Only ever adds the questionnaire, and only to new applications:
            # existing checklists are snapshots and keep what they had.
            category, _ = RequirementCategory.objects.get_or_create(
                name=QUESTIONNAIRE_CATEGORY, defaults={"display_order": 30}
            )
            added = add_questionnaire(existing, category)
            self.stdout.write(
                self.style.WARNING(
                    f"A default requirement set already exists ({existing}); "
                    + ("added the application questionnaire." if added else "left untouched.")
                )
            )
            return

        categories = {}
        for name, order, description in CATEGORIES:
            category, _ = RequirementCategory.objects.update_or_create(
                name=name, defaults={"display_order": order, "description": description}
            )
            categories[name] = category

        requirement_set = SchoolRequirementSet.objects.create(
            name=DEFAULT_SET_NAME,
            is_template=True,
            is_default=True,
            notes="Fallback checklist for schools without their own requirement set.",
        )
        for index, (
            category_name,
            label,
            required,
            priority,
            evidence,
            key,
            expires_months,
            help_text,
        ) in enumerate(DEFAULT_REQUIREMENTS):
            RequirementItem.objects.create(
                requirement_set=requirement_set,
                category=categories[category_name],
                label=label,
                help_text=help_text,
                is_required=required,
                priority=priority,
                evidence_type=evidence,
                accepted_file_types=[".pdf", ".jpg", ".png"] if evidence != "task" else [],
                is_shareable=bool(key),
                shareable_key=key,
                expires_after_months=expires_months,
                display_order=index,
            )
        add_questionnaire(requirement_set, categories[QUESTIONNAIRE_CATEGORY])
        requirement_set.publish()
        self.stdout.write(
            self.style.SUCCESS(
                f"Seeded default requirement set '{DEFAULT_SET_NAME}' "
                f"({requirement_set.items.count()} items published as v{requirement_set.version})."
            )
        )
