"""Seed the help assistant's topics once. After this the admin owns the wording,
so a later edit is never overwritten by a deploy."""

from django.db import migrations

from apps.guidance.help_content import seed_topics


def seed(apps, schema_editor):
    seed_topics(apps.get_model("guidance", "HelpTopic"))


class Migration(migrations.Migration):
    dependencies = [("guidance", "0002_help_assistant")]

    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
