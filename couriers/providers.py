"""
One interface over every courier: dispatch an order, read its status, and apply a status update
(from a webhook or a status check) to the order.
"""
from decimal import Decimal

from django.utils import timezone

COURIERS = {'PATHAO': 'Pathao', 'STEADFAST': 'Steadfast'}


class CourierError(Exception):
    pass


def amount_to_collect(order):
    """Cash the rider collects: everything for unpaid cash-on-delivery orders, nothing if paid online."""
    if order.payment_method == 'COD' and order.payment_status != 'PAID':
        return order.total_amount + order.total_delivery_charge - (order.discount_amount or Decimal('0'))
    return Decimal('0')


class PathaoProvider:
    code = 'PATHAO'

    def __init__(self):
        from orders.services.pathao import PathaoService
        self.api = PathaoService()

    @property
    def configured(self):
        return self.api.is_configured()

    def dispatch(self, order):
        items = list(order.items.all())
        qty = sum(i.quantity for i in items) or 1
        result = self.api.create_consignment(
            order=order, item_quantity=qty, item_weight=max(0.5, qty * 0.5),
            item_description=f'{qty} item(s) — {order.order_number}',
        )
        if 'error' in result:
            raise CourierError(str(result['error']))
        data = result.get('data', {})
        if not data.get('consignment_id'):
            raise CourierError('Pathao did not return a consignment ID.')
        return {
            'consignment_id': str(data['consignment_id']),
            'tracking_code': data.get('tracking_code') or '',
            'status': data.get('order_status') or 'Pickup_Pending',
            'fee': data.get('delivery_fee'),
        }

    def track(self, order):
        result = self.api.track_consignment(order.courier_consignment_id)
        if 'error' in result:
            raise CourierError(str(result['error']))
        data = result.get('data', {})
        return {'status': data.get('order_status'), 'history': data.get('history', []), 'raw': data}


class SteadfastProvider:
    code = 'STEADFAST'

    def __init__(self):
        from orders.services.steadfast import SteadfastService
        self.api = SteadfastService()

    @property
    def configured(self):
        return self.api.is_configured()

    def dispatch(self, order):
        note = 'Pickup from hub' if order.fulfillment_type == 'CENTRAL_HUB' else f'Pickup: {order.pickup_address or ""}'
        result = self.api.create_order(order, amount_to_collect(order), note=note)
        if 'error' in result:
            raise CourierError(str(result['error']))
        c = result['consignment']
        return {
            'consignment_id': str(c['consignment_id']),
            'tracking_code': c.get('tracking_code') or '',
            'status': c.get('status') or 'in_review',
            'fee': None,
        }

    def track(self, order):
        result = self.api.status(order.courier_consignment_id)
        if 'error' in result:
            raise CourierError(str(result['error']))
        status = result.get('delivery_status')
        return {'status': status, 'history': [{'status': status, 'time': ''}] if status else [], 'raw': result}


PROVIDERS = {'PATHAO': PathaoProvider, 'STEADFAST': SteadfastProvider}


def get_provider(code):
    try:
        return PROVIDERS[str(code).upper()]()
    except KeyError:
        raise CourierError(f'Unknown courier "{code}".')


# ---------------- Status updates ----------------

DELIVERED = 'delivered'
RETURNED = 'returned'
CANCELLED = 'cancelled'
IN_TRANSIT = 'in_transit'
PENDING = 'pending'


def normalize_status(raw):
    """Map Pathao / Steadfast status words to one of: delivered, returned, cancelled, in_transit, pending."""
    s = str(raw or '').strip().lower().replace('-', '_').replace(' ', '_')
    s = s.split('.')[-1]  # Pathao events look like "order.delivered"
    if not s or 'approval_pending' in s:
        return PENDING
    if s in ('delivered', 'partial_delivered', 'partial_delivery'):
        return DELIVERED
    if 'return' in s:
        return RETURNED
    if 'cancel' in s:
        return CANCELLED
    if s.startswith('pickup') or s in ('assigned_for_pickup', 'in_review', 'pending', 'order_created', 'unknown'):
        return PENDING
    if any(k in s for k in ('picked', 'transit', 'hub', 'assigned_for_delivery', 'hold', 'delivery_failed', 'out_for_delivery')):
        return IN_TRANSIT
    return PENDING


def apply_status(order, raw_status, fee=None):
    """Update the order (and its vendor orders) from a courier status. Returns the normalized status."""
    norm = normalize_status(raw_status)
    order.courier_status = str(raw_status)[:50]
    fields = ['courier_status', 'updated_at']
    if fee not in (None, ''):
        try:
            order.courier_fee = Decimal(str(fee))
            fields.append('courier_fee')
        except Exception:
            pass
    open_vendor = order.vendor_orders.filter(status__in=['PENDING', 'PROCESSING', 'PACKED', 'SHIPPED'])

    if norm == DELIVERED and order.status not in ('DELIVERED',):
        order.status = 'DELIVERED'
        order.payment_status = 'PAID'
        fields += ['status', 'payment_status']
        open_vendor.update(status='DELIVERED')
    elif norm in (RETURNED, CANCELLED) and order.status == 'APPROVED':
        if norm == CANCELLED and not order.handed_over_at:
            # Cancelled before the rider took it: the parcel is still with us, so it can be dispatched again
            order.courier = None
            order.courier_consignment_id = None
            order.courier_tracking_code = None
            order.dispatched_at = None
            fields += ['courier', 'courier_consignment_id', 'courier_tracking_code', 'dispatched_at']
        else:
            order.status = 'RETURNED'
            fields.append('status')
            open_vendor.update(status='RETURNED')
    elif norm == IN_TRANSIT:
        order.vendor_orders.filter(status__in=['PENDING', 'PROCESSING', 'PACKED']).update(status='SHIPPED')
        if not order.handed_over_at:
            order.handed_over_at = timezone.now()
            fields.append('handed_over_at')
    order.save(update_fields=list(dict.fromkeys(fields)))
    return norm
