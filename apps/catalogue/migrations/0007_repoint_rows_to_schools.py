"""Re-point intakes, requirements, handoffs and scholarships (step 2 of 4).

Rewrites each foreign key in place, from the catalogue copy to the agency's
programme (or school) that step 1 recorded, after dropping the old foreign-key
constraints. Step 3 (0008) then declares the new targets, which adds the new
constraints. Kept apart because Postgres can't alter a table with row changes
still pending in the same transaction. Irreversible.
"""

from django.db import migrations

COLUMNS = [
    ("catalogue_intake", "programme_id"),
    ("catalogue_requirement", "programme_id"),
    ("catalogue_agencyhandoff_programmes", "programme_id"),
    ("catalogue_scholarship", "institution_id"),
]

REWRITE = [
    *(
        f"""UPDATE {table} t SET programme_id = CAST(SUBSTRING(cp.external_ref FROM 9) AS uuid)
            FROM catalogue_programme cp WHERE t.programme_id = cp.id"""
        for table, column in COLUMNS
        if column == "programme_id"
    ),
    """UPDATE catalogue_scholarship s SET institution_id = CAST(ci.identifiers->>'school_id' AS uuid)
       FROM catalogue_institution ci WHERE s.institution_id = ci.id""",
]


def drop_foreign_keys(schema_editor, columns) -> None:
    connection = schema_editor.connection
    with connection.cursor() as cursor:
        for table, column in columns:
            for name, info in connection.introspection.get_constraints(cursor, table).items():
                if info["foreign_key"] and info["columns"] == [column]:
                    schema_editor.execute(
                        f"ALTER TABLE {schema_editor.quote_name(table)} DROP CONSTRAINT {schema_editor.quote_name(name)}"
                    )


def forwards(apps, schema_editor):
    drop_foreign_keys(schema_editor, COLUMNS)
    for sql in REWRITE:
        schema_editor.execute(sql)


class Migration(migrations.Migration):
    dependencies = [("catalogue", "0006_move_programmes_to_schools")]

    operations = [migrations.RunPython(forwards, elidable=False)]
