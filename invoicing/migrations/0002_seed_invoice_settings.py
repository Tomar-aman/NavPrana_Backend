"""
Create the seller row and mark the go-live moment.

``auto_issue_from`` is set to the time this migration runs: website orders
placed before it keep their legacy INV-100… invoice, orders placed after it
get GST invoices in the new series automatically.
"""

from django.conf import settings
from django.db import migrations
from django.utils import timezone


def seed(apps, schema_editor):
    InvoiceSettings = apps.get_model('invoicing', 'InvoiceSettings')
    if InvoiceSettings.objects.filter(pk=1).exists():
        return
    seller = getattr(settings, 'SELLER_DETAILS', {}) or {}
    InvoiceSettings.objects.create(
        pk=1,
        legal_name=seller.get('legal_name', 'NavPrana Organics'),
        trade_name=seller.get('trade_name', 'NavPrana'),
        gstin=seller.get('gstin', ''),
        address=seller.get('address', ''),
        state_code=seller.get('state_code', '23'),
        email=seller.get('email', ''),
        phone=seller.get('phone', ''),
        auto_issue_from=timezone.now(),
    )


class Migration(migrations.Migration):

    dependencies = [
        ('invoicing', '0001_initial'),
    ]

    operations = [
        migrations.RunPython(seed, migrations.RunPython.noop),
    ]
