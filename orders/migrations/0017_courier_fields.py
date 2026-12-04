import django.db.models.deletion
from django.db import migrations, models


def mark_pathao(apps, schema_editor):
    # Everything dispatched so far went to Pathao
    Order = apps.get_model('orders', 'Order')
    Order.objects.filter(courier_consignment_id__isnull=False).exclude(courier_consignment_id='').update(courier='PATHAO')


class Migration(migrations.Migration):

    dependencies = [
        ('orders', '0016_order_coupon_order_coupon_code_order_customer_note_and_more'),
        ('couriers', '0001_initial'),
    ]

    operations = [
        migrations.RenameField('order', 'pathao_consignment_id', 'courier_consignment_id'),
        migrations.RenameField('order', 'pathao_tracking_code', 'courier_tracking_code'),
        migrations.RenameField('order', 'pathao_order_status', 'courier_status'),
        migrations.RenameField('order', 'pathao_delivery_fee', 'courier_fee'),
        migrations.AddField('order', 'courier', models.CharField(blank=True, choices=[('PATHAO', 'Pathao'), ('STEADFAST', 'Steadfast')], db_index=True, max_length=20, null=True)),
        migrations.AddField('order', 'dispatched_at', models.DateTimeField(blank=True, null=True)),
        migrations.AddField('order', 'handover', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='orders', to='couriers.courierhandover')),
        migrations.AddField('order', 'handed_over_at', models.DateTimeField(blank=True, null=True)),
        migrations.AddField('order', 'courier_payment', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='orders', to='couriers.courierpayment')),
        migrations.AddField('vendororder', 'hub_received_at', models.DateTimeField(blank=True, null=True)),
        migrations.RunPython(mark_pathao, migrations.RunPython.noop),
    ]
