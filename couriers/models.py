from django.conf import settings
from django.db import models
from django.utils import timezone

COURIER_CHOICES = (
    ('PATHAO', 'Pathao'),
    ('STEADFAST', 'Steadfast'),
)


class CourierHandover(models.Model):
    """One trip of parcels handed to a courier's rider; its orders point here (Order.handover)."""
    courier = models.CharField(max_length=20, choices=COURIER_CHOICES)
    reference = models.CharField(max_length=30, unique=True, blank=True)
    received_by = models.CharField(max_length=120, blank=True, help_text="Courier rider's name / phone")
    note = models.TextField(blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('-created_at',)

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if not self.reference:
            self.reference = f"HO-{timezone.localdate():%Y%m%d}-{self.id:04d}"
            super().save(update_fields=['reference'])

    def __str__(self):
        return self.reference or f'Handover {self.pk}'


class HubEvent(models.Model):
    """History of hub collection: who collected, cancelled or undid how many of which item, and when."""
    ACTIONS = (('COLLECT', 'Collected'), ('UNDO', 'Collection undone'), ('CANCEL', 'Cancelled'), ('RESTORE', 'Cancellation undone'))
    REASONS = (
        ('OUT_OF_STOCK', 'Out of stock'), ('DAMAGED', 'Damaged / poor quality'), ('SHOP_CLOSED', 'Shop closed'),
        ('VENDOR_REFUSED', 'Vendor refused'), ('CUSTOMER', 'Customer asked'), ('OTHER', 'Other'),
    )
    order_item = models.ForeignKey('orders.OrderItem', on_delete=models.CASCADE, related_name='hub_events')
    action = models.CharField(max_length=10, choices=ACTIONS, db_index=True)
    quantity = models.PositiveIntegerField()
    reason = models.CharField(max_length=30, choices=REASONS, blank=True)
    note = models.CharField(max_length=255, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('-created_at', '-id')

    def __str__(self):
        return f'{self.get_action_display()} {self.quantity} of item {self.order_item_id}'


class CourierPayment(models.Model):
    """Money a courier paid out for delivered orders; its orders point here (Order.courier_payment)."""
    courier = models.CharField(max_length=20, choices=COURIER_CHOICES)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    date = models.DateField(default=timezone.localdate)
    method = models.CharField(max_length=20, default='BANK')
    reference = models.CharField(max_length=120, blank=True, help_text="Courier invoice / payment ID")
    note = models.TextField(blank=True)
    ledger_entry = models.OneToOneField('finance.LedgerEntry', on_delete=models.SET_NULL, null=True, blank=True, related_name='courier_payment')
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('-date', '-id')

    def __str__(self):
        return f'{self.get_courier_display()} ৳{self.amount} on {self.date}'
