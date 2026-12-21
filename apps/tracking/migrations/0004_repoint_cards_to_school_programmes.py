"""Re-point programme cards at the agency's programmes (data only).

Rewrites ``programme_id`` in place from the catalogue copy to the agency
programme it was copied from (``external_ref``, made complete by
catalogue 0006), after dropping the old foreign key; 0005 adds the new one.
Kept apart because Postgres can't alter a table with row changes still pending
in the same transaction. Irreversible.
"""

from django.db import migrations


def forwards(apps, schema_editor):
    connection = schema_editor.connection
    with connection.cursor() as cursor:
        constraints = connection.introspection.get_constraints(cursor, "tracking_application")
    for name, info in constraints.items():
        if info["foreign_key"] and info["columns"] == ["programme_id"]:
            schema_editor.execute(
                f"ALTER TABLE tracking_application DROP CONSTRAINT {schema_editor.quote_name(name)}"
            )
    schema_editor.execute(
        """UPDATE tracking_application a SET programme_id = CAST(SUBSTRING(cp.external_ref FROM 9) AS uuid)
           FROM catalogue_programme cp WHERE a.programme_id = cp.id"""
    )


class Migration(migrations.Migration):
    dependencies = [
        ("tracking", "0003_application_source_url_and_more"),
        ("catalogue", "0006_move_programmes_to_schools"),
    ]

    operations = [migrations.RunPython(forwards, elidable=False)]
