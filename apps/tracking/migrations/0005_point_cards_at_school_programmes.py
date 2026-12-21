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
        ("schools", "0005_study_fields"),
        ("tracking", "0004_repoint_cards_to_school_programmes"),
    ]

    operations = [
        migrations.AlterField(
            model_name="application",
            name="programme",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to="schools.programme",
            ),
        ),
        migrations.RunPython(add_foreign_keys("tracking", [("application", "programme")]), elidable=False),
    ]
