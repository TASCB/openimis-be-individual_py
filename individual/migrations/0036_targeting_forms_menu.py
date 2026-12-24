import copy
import json

from django.db import migrations

MENU_ID = 'SocialProtectionMainMenu'
ENTRY_ID = 'individual.targetingForms'


def with_targeting_forms(config):
    result = copy.deepcopy(config)
    for menu in result.get('menus') or []:
        if menu.get('id') != MENU_ID:
            continue
        entries = menu.setdefault('submenus', [])
        if not any(entry.get('id') == ENTRY_ID for entry in entries):
            last = max((entry.get('position') or 0 for entry in entries), default=0)
            entries.append({'position': last + 1, 'id': ENTRY_ID})
    return result


def forwards(apps, schema_editor):
    ModuleConfiguration = apps.get_model('core', 'ModuleConfiguration')
    for row in ModuleConfiguration.objects.filter(module='fe-core', layer='fe'):
        config = json.loads(row.config or '{}')
        updated = with_targeting_forms(config)
        if updated != config:
            ModuleConfiguration.objects.filter(pk=row.pk).update(config=json.dumps(updated))


class Migration(migrations.Migration):
    dependencies = [
        ('individual', '0035_add_targeting_form_rights_to_admin'),
    ]

    operations = [
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
