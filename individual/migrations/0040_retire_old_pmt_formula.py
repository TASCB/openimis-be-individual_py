from django.db import migrations


def retire(apps, schema_editor):
    formulas = apps.get_model('individual', 'PmtGlobalFormula').objects.filter(is_active=True)
    old = [row.pk for row in formulas if not (row.formula or {}).get('indicators')]
    formulas.filter(pk__in=old).update(is_active=False)


class Migration(migrations.Migration):
    dependencies = [
        ('individual', '0039_pmt_three_decimals'),
    ]

    operations = [migrations.RunPython(retire, migrations.RunPython.noop)]
