import secrets
import uuid

import django.db.models.deletion
from django.db import migrations, models

import core.models


def give_tables_a_key(apps, schema_editor):
    Table = apps.get_model('core', 'Table')
    for t in Table.objects.filter(qr_key__isnull=True):
        t.qr_key = secrets.token_urlsafe(12)
        t.save(update_fields=['qr_key'])


class Migration(migrations.Migration):
    dependencies = [('core', '0009_terminal_bridge')]

    operations = [
        migrations.AddField(model_name='restaurant', name='order_code', field=models.CharField(blank=True, max_length=16, null=True, unique=True)),
        migrations.AddField(model_name='table', name='qr_epoch', field=models.PositiveIntegerField(default=0)),
        # added empty, filled row by row, then made unique: one default would give every table the same key
        migrations.AddField(model_name='table', name='qr_key', field=models.CharField(max_length=24, null=True)),
        migrations.RunPython(give_tables_a_key, migrations.RunPython.noop),
        migrations.AlterField(model_name='table', name='qr_key', field=models.CharField(default=core.models.new_qr_key, max_length=24, null=True, unique=True)),
        migrations.CreateModel(
            name='WebOrder',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('kind', models.CharField(max_length=8)),
                ('table_code', models.CharField(blank=True, default='', max_length=12)),
                ('name', models.CharField(blank=True, default='', max_length=80)),
                ('phone', models.CharField(blank=True, default='', max_length=30)),
                ('note', models.CharField(blank=True, default='', max_length=300)),
                ('lines', models.JSONField(default=list)),
                ('status', models.CharField(default='pending', max_length=10)),
                ('reason', models.CharField(blank=True, default='', max_length=120)),
                ('order_id', models.UUIDField(blank=True, null=True)),
                ('created_at', models.BigIntegerField()),
                ('answered_at', models.BigIntegerField(blank=True, null=True)),
                ('restaurant', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='web_orders', to='core.restaurant')),
            ],
            options={'indexes': [models.Index(fields=['restaurant', 'status', 'created_at'], name='core_webord_restaur_66e8d7_idx')]},
        ),
    ]
