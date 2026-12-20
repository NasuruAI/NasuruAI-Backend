"""Seed the help assistant's topics once. After this the admin owns the wording,
so a later edit is never overwritten by a deploy."""

from django.db import migrations

from apps.guidance.help_content import DEFAULT_TOPICS


def seed(apps, schema_editor):
    HelpTopic = apps.get_model("guidance", "HelpTopic")
    for order, topic in enumerate(DEFAULT_TOPICS):
        HelpTopic.objects.get_or_create(slug=topic["slug"], defaults={**topic, "display_order": order * 10})


class Migration(migrations.Migration):
    dependencies = [("guidance", "0002_help_assistant")]

    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
