from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ('individual', '0037_targeting_form_opening'),
    ]

    operations = [
        migrations.RunSQL(
            f"""CREATE INDEX IF NOT EXISTS idx_individual_{column}
                ON individual_individual ({column}) WHERE NOT "isDeleted";""",
            f"DROP INDEX IF EXISTS idx_individual_{column};",
        )
        for column in ("first_name", "last_name")
    ]
