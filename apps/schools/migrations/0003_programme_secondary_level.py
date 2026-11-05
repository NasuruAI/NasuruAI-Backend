from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("schools", "0002_alter_school_logo"),
    ]

    operations = [
        migrations.AlterField(
            model_name="programme",
            name="level",
            field=models.CharField(
                choices=[
                    ("foundation", "Foundation / pathway"),
                    ("undergraduate", "Undergraduate"),
                    ("postgraduate", "Postgraduate"),
                    ("doctorate", "Doctorate"),
                    ("secondary", "Secondary school"),
                    ("language", "Language course"),
                ],
                default="undergraduate",
                max_length=20,
            ),
        ),
    ]
