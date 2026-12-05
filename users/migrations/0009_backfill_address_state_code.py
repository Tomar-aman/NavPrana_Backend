from django.db import migrations


def backfill(apps, schema_editor):
    from invoicing.gst import state_code_from_name

    UserAddress = apps.get_model('users', 'UserAddress')
    for address in UserAddress.objects.filter(state_code='').only('pk', 'state').iterator():
        code = state_code_from_name(address.state)
        if code:
            UserAddress.objects.filter(pk=address.pk).update(state_code=code)


class Migration(migrations.Migration):

    dependencies = [
        ('users', '0008_useraddress_state_code'),
    ]

    operations = [
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
