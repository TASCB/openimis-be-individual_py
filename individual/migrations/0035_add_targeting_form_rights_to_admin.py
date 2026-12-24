from django.db import migrations

RIGHTS = [180008, 180009, 180010]


def add_rights(apps, schema_editor):
    Role = apps.get_model('core', 'Role')
    RoleRight = apps.get_model('core', 'RoleRight')
    role = Role.objects.get(is_system=64, validity_to__isnull=True)
    held = set(RoleRight.objects.filter(
        role=role, right_id__in=RIGHTS, validity_to__isnull=True).values_list('right_id', flat=True))
    RoleRight.objects.bulk_create(
        [RoleRight(role=role, right_id=right, audit_user_id=1) for right in RIGHTS if right not in held])


def remove_rights(apps, schema_editor):
    apps.get_model('core', 'RoleRight').objects.filter(
        role__is_system=64, right_id__in=RIGHTS, validity_to__isnull=True).delete()


class Migration(migrations.Migration):
    dependencies = [
        ('individual', '0034_targeting_form'),
    ]

    operations = [
        migrations.RunPython(add_rights, remove_rights),
    ]
