"""Declare the new targets (step 3 of 4): adds the foreign keys to the agency's
programmes and schools that step 2 rewrote the rows for."""

import django.db.models.deletion
from django.db import migrations, models


def add_foreign_keys(app_label, fields):
    """``AlterField`` only re-adds a foreign key it dropped itself; the old ones
    were dropped by hand before the rows were rewritten, so add the new ones."""

    def forwards(apps, schema_editor):
        for model_name, field_name in fields:
            model = apps.get_model(app_label, model_name)
            field = model._meta.get_field(field_name)
            if field.many_to_many:
                model = field.remote_field.through
                field = model._meta.get_field("programme")
            schema_editor.execute(
                schema_editor._create_fk_sql(model, field, "_fk_%(to_table)s_%(to_column)s")
            )

    return forwards


class Migration(migrations.Migration):
    dependencies = [
        ("catalogue", "0007_repoint_rows_to_schools"),
        ("schools", "0005_study_fields"),
    ]

    operations = [
        migrations.AlterField(
            model_name="scholarship",
            name="institution",
            field=models.ForeignKey(
                blank=True,
                help_text="For a university's own award.",
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="scholarships",
                to="schools.school",
            ),
        ),
        migrations.AlterField(
            model_name="requirement",
            name="programme",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="entry_requirements",
                to="schools.programme",
            ),
        ),
        migrations.AlterField(
            model_name="intake",
            name="programme",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="study_intakes",
                to="schools.programme",
            ),
        ),
        migrations.AlterField(
            model_name="agencyhandoff",
            name="programmes",
            field=models.ManyToManyField(blank=True, related_name="+", to="schools.programme"),
        ),
        migrations.RunPython(
            add_foreign_keys(
                "catalogue",
                [
                    ("scholarship", "institution"),
                    ("requirement", "programme"),
                    ("intake", "programme"),
                    ("agencyhandoff", "programmes"),
                ],
            ),
            elidable=False,
        ),
    ]
