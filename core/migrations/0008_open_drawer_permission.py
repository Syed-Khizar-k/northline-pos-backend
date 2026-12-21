from django.db import migrations


def grant(apps, schema_editor):
    """Roles that already run the restaurant day to day (managers) may open the cash drawer without a sale."""
    Role = apps.get_model('core', 'Role')
    for role in Role.objects.filter(is_owner=False):
        if 'manageSettings' in role.permissions and 'openDrawer' not in role.permissions:
            role.permissions = [*role.permissions, 'openDrawer']
            role.save(update_fields=['permissions'])


class Migration(migrations.Migration):
    dependencies = [('core', '0007_connections')]
    operations = [migrations.RunPython(grant, migrations.RunPython.noop)]
