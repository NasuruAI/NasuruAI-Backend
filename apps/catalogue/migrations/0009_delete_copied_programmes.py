"""Drop the copy (step 4 of 4): the catalogue's own programmes and
institutions. Study search reads the agency's tables from here on."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("catalogue", "0008_point_at_school_programmes"),
        ("tracking", "0005_point_cards_at_school_programmes"),
    ]

    operations = [
        migrations.DeleteModel(name="Programme"),
        migrations.DeleteModel(name="Institution"),
    ]
