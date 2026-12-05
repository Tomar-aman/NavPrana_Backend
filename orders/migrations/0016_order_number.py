"""Give every order a non-numeric public order number (OD + YYMM + 6 chars)."""

import secrets
from zoneinfo import ZoneInfo

from django.db import migrations, models

ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'
IST = ZoneInfo('Asia/Kolkata')


def backfill(apps, schema_editor):
    Order = apps.get_model('orders', 'Order')
    used = set(Order.objects.exclude(order_number=None).values_list('order_number', flat=True))
    for order in Order.objects.filter(order_number=None).only('pk', 'created_at').iterator():
        stem = f'OD{order.created_at.astimezone(IST):%y%m}'
        while True:
            candidate = stem + ''.join(secrets.choice(ALPHABET) for _ in range(6))
            if candidate not in used:
                break
        used.add(candidate)
        Order.objects.filter(pk=order.pk).update(order_number=candidate)


class Migration(migrations.Migration):

    dependencies = [
        ('orders', '0015_legacy_invoice_help_text'),
    ]

    operations = [
        migrations.AddField(
            model_name='order',
            name='order_number',
            field=models.CharField(max_length=16, null=True, editable=False, verbose_name='order number'),
        ),
        migrations.RunPython(backfill, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='order',
            name='order_number',
            field=models.CharField(
                editable=False, help_text='OD + YYMM + 6 random letters/digits, e.g. OD2612K7Q4XZ',
                max_length=16, unique=True, verbose_name='order number',
            ),
        ),
    ]
