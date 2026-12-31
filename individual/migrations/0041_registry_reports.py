import copy
import json

from django.db import migrations
from django.db.models import Q

RIGHT = 180011
ROLES = ('PCT Officer', 'PCT Manager', 'Reports Viewer')
ADMINISTRATOR = 64
MENU_ID = 'ReportMainMenu'
ENTRY_ID = 'individual.registryReportsTab'


def with_registry_reports(config):
    result = copy.deepcopy(config)
    for menu in result.get('menus') or []:
        if menu.get('id') != MENU_ID:
            continue
        entries = menu.setdefault('submenus', [])
        if not any(entry.get('id') == ENTRY_ID for entry in entries):
            last = max((entry.get('position') or 0 for entry in entries), default=0)
            entries.append({'position': last + 1, 'id': ENTRY_ID})
    return result


def add_right(apps, schema_editor):
    Role = apps.get_model('core', 'Role')
    RoleRight = apps.get_model('core', 'RoleRight')
    held = set(RoleRight.objects.filter(right_id=RIGHT, validity_to__isnull=True).values_list('role_id', flat=True))
    RoleRight.objects.bulk_create([
        RoleRight(role=role, right_id=RIGHT, audit_user_id=1)
        for role in Role.objects.filter(Q(name__in=ROLES) | Q(is_system=ADMINISTRATOR), validity_to__isnull=True)
        if role.pk not in held])


def add_menu(apps, schema_editor):
    ModuleConfiguration = apps.get_model('core', 'ModuleConfiguration')
    for row in ModuleConfiguration.objects.filter(module='fe-core', layer='fe'):
        config = json.loads(row.config or '{}')
        updated = with_registry_reports(config)
        if updated != config:
            ModuleConfiguration.objects.filter(pk=row.pk).update(config=json.dumps(updated))


def remove_right(apps, schema_editor):
    apps.get_model('core', 'RoleRight').objects.filter(right_id=RIGHT, validity_to__isnull=True).delete()


class Migration(migrations.Migration):
    dependencies = [
        ('individual', '0040_retire_old_pmt_formula'),
    ]

    operations = [
        migrations.RunPython(add_right, remove_right),
        migrations.RunPython(add_menu, migrations.RunPython.noop),
    ]
