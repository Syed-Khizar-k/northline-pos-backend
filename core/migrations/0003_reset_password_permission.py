from django.db import migrations


def grant(apps, schema_editor):
    """Roles that already run the restaurant day to day (managers) may now reset staff passwords."""
    Role = apps.get_model('core', 'Role')
    for role in Role.objects.filter(is_owner=False):
        if 'manageSettings' in role.permissions and 'resetPasswords' not in role.permissions:
            role.permissions = [*role.permissions, 'resetPasswords']
            role.save(update_fields=['permissions'])


class Migration(migrations.Migration):
    dependencies = [('core', '0002_messages_and_password_reset')]
    operations = [migrations.RunPython(grant, migrations.RunPython.noop)]
