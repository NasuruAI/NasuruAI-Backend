"""Make the agency's programmes table the one source of programmes (step 1 of 4).

Study search used to read a copy of the agency's programmes (``external_ref =
"schools:<id>"``) plus a few hand-curated rows. This step, data only:

1. gives every catalogue institution a school: the one it was copied from,
   else a school of the same name in the same country, else (only if a curated
   programme or a scholarship needs it) a new one; the institution's study
   facts (licensed sponsor, DLI number, public) move onto the school;
2. creates an agency programme for each curated row, and points the row at it;
3. copies the study fields (level, subject, language, flags, provenance) from
   every row onto its agency programme;
4. drops copied rows whose agency programme is gone (their intakes and
   requirements go with them; application cards keep their snapshot).

Afterwards every catalogue programme's ``external_ref`` names a live agency
programme, which the next steps use to re-point intakes, requirements,
handoffs, scholarships and application cards. Irreversible.
"""

from django.db import migrations
from django.utils.text import slugify

REF = "schools:"
COUNTRY_NAMES = {
    "CA": "Canada",
    "CH": "Switzerland",
    "DE": "Germany",
    "GB": "United Kingdom",
    "IE": "Ireland",
    "NL": "Netherlands",
    "US": "United States",
}
LANGUAGE_NAMES = {
    "en": "English",
    "de": "German",
    "fr": "French",
    "es": "Spanish",
    "nl": "Dutch",
    "it": "Italian",
}
#: The agency's coarser level for a curated study level.
AGENCY_LEVELS = {
    "foundation": "foundation",
    "vocational": "vocational",
    "diploma": "undergraduate",
    "bachelor": "undergraduate",
    "master": "postgraduate",
    "doctorate": "doctorate",
}

COPY_STUDY_FIELDS = """
UPDATE schools_programme sp SET
    study_level = cp.level,
    subject = cp.subject,
    language = cp.language,
    duration_months = COALESCE(sp.duration_months, cp.duration_months),
    tuition_period = cp.tuition_period,
    url = cp.url,
    post_study_work = cp.post_study_work,
    pgwp_eligible = cp.pgwp_eligible,
    shortage_subject = cp.shortage_subject,
    recommended = cp.recommended,
    training_pay = cp.training_pay,
    source_id = cp.source_id,
    verified_at = cp.verified_at,
    recheck_after = cp.recheck_after
FROM catalogue_programme cp
WHERE cp.external_ref LIKE 'schools:%%'
  AND sp.id::text = SUBSTRING(cp.external_ref FROM 9)
"""

ORPHANS = """
SELECT cp.id FROM catalogue_programme cp
WHERE NOT EXISTS (
    SELECT 1 FROM schools_programme sp WHERE sp.id::text = SUBSTRING(cp.external_ref FROM 9)
) OR cp.external_ref NOT LIKE 'schools:%%'
"""


def _unique_slug(taken: set[str], name: str, limit: int = 200) -> str:
    base = slugify(name)[: limit - 6] or "programme"
    slug, n = base, 1
    while slug in taken:
        n += 1
        slug = f"{base}-{n}"
    taken.add(slug)
    return slug


def forwards(apps, schema_editor):
    from apps.jobs.normalize import normalize_name

    Institution = apps.get_model("catalogue", "Institution")
    CatalogueProgramme = apps.get_model("catalogue", "Programme")
    Scholarship = apps.get_model("catalogue", "Scholarship")
    Country = apps.get_model("schools", "Country")
    School = apps.get_model("schools", "School")
    Programme = apps.get_model("schools", "Programme")

    curated = list(CatalogueProgramme.objects.exclude(external_ref__startswith=REF))
    needed = {p.institution_id for p in curated} | set(
        Scholarship.objects.exclude(institution=None).values_list("institution_id", flat=True)
    )

    # 1. A school for every institution.
    institutions = list(Institution.objects.all())
    own_ids = {(i.identifiers or {}).get("school_id") for i in institutions} - {None}
    own = {str(pk): school for pk, school in School.objects.in_bulk(list(own_ids)).items()}
    countries = {c.iso_code: c for c in Country.objects.all()}
    named: dict[str, dict[str, object]] = {}
    slugs = set(School.objects.values_list("slug", flat=True))

    def by_name(code: str) -> dict:
        if code not in named:
            named[code] = {
                normalize_name(s.name): s
                for s in School.objects.filter(country__iso_code=code, archived_at__isnull=True)
            }
        return named[code]

    changed_schools, changed_institutions = {}, []
    for inst in institutions:
        school = own.get((inst.identifiers or {}).get("school_id") or "")
        if school is None:
            school = by_name(inst.country).get(inst.normalized_name or normalize_name(inst.name))
        if school is None:
            if inst.pk not in needed:
                continue
            country = countries.get(inst.country)
            if country is None:
                country = Country.objects.create(
                    iso_code=inst.country, name=COUNTRY_NAMES.get(inst.country, inst.country)
                )
                countries[inst.country] = country
            school = School.objects.create(
                name=inst.name[:200],
                slug=_unique_slug(slugs, inst.name),
                kind=inst.kind,
                country=country,
                city=inst.city[:100],
                website=inst.website[:200],
            )
            by_name(inst.country)[inst.normalized_name] = school
        dirty = False
        for field in ("is_public", "licensed_student_sponsor"):
            if getattr(inst, field) is not None and getattr(school, field) != getattr(inst, field):
                setattr(school, field, getattr(inst, field))
                dirty = True
        if inst.dli_number and school.dli_number != inst.dli_number:
            school.dli_number = inst.dli_number
            dirty = True
        if dirty:
            changed_schools[school.pk] = school
        if (inst.identifiers or {}).get("school_id") != str(school.pk):
            inst.identifiers = {**(inst.identifiers or {}), "school_id": str(school.pk)}
            changed_institutions.append(inst)
    School.objects.bulk_update(
        list(changed_schools.values()),
        ["is_public", "licensed_student_sponsor", "dli_number"],
        batch_size=1000,
    )
    Institution.objects.bulk_update(changed_institutions, ["identifiers"], batch_size=1000)

    # 2. An agency programme for every curated row.
    school_of = {i.pk: (i.identifiers or {}).get("school_id") for i in institutions}
    taken: dict[str, set[str]] = {}
    for row in curated:
        school_id = school_of[row.institution_id]
        if school_id not in taken:
            taken[school_id] = set(
                Programme.objects.filter(school_id=school_id).values_list("slug", flat=True)
            )
        programme = Programme.objects.create(
            school_id=school_id,
            name=row.name[:200],
            slug=_unique_slug(taken[school_id], row.name),
            level=AGENCY_LEVELS.get(row.level, "undergraduate"),
            duration_months=row.duration_months,
            tuition_amount=row.tuition_amount,
            tuition_currency=row.tuition_currency,
            language_of_instruction=LANGUAGE_NAMES.get(row.language, row.language),
            is_active=row.is_active,
        )
        row.external_ref = f"{REF}{programme.pk}"
    CatalogueProgramme.objects.bulk_update(curated, ["external_ref"], batch_size=1000)

    # 3. The study fields, from every row onto its agency programme.
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(COPY_STUDY_FIELDS)
        # 4. Copies of programmes the agency has since deleted.
        cursor.execute(ORPHANS)
        orphans = [row[0] for row in cursor.fetchall()]
    CatalogueProgramme.objects.filter(pk__in=orphans).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("catalogue", "0005_programme_external_ref"),
        ("schools", "0005_study_fields"),
        ("tracking", "0003_application_source_url_and_more"),
    ]

    operations = [migrations.RunPython(forwards, elidable=False)]
