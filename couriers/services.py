"""
Courier workflow:

1. Hub collection  multi-vendor (CENTRAL_HUB) orders: every vendor's items must reach the hub first;
                   central (platform) stock is already there.
2. Dispatch        create the consignment at Pathao or Steadfast (one or many orders at once).
3. Handover        scan / type the parcels the rider takes; makes a signed handover sheet.
4. Delivery        webhooks or status checks move the order to Delivered / Returned.
5. Payment         record what the courier paid, against the delivered orders it covers.
"""
from decimal import Decimal

from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone

from orders.models import Order, OrderItem, VendorOrder
from products.models import Product
from .models import CourierHandover, CourierPayment, HubEvent
from .providers import COURIERS, CourierError, get_provider

ZERO = Decimal('0.00')


# ---------------- Hub collection ----------------

def pending_hub_vendor_orders():
    """
    Vendor orders with items still to bring to the hub. One the vendor cancelled stays here until the
    admin cancels its items (or collects them), so the customer is never charged for missing items.
    """
    live = OrderItem.objects.filter(vendor_order=OuterRef('pk'), quantity__gt=0)
    return VendorOrder.objects.filter(
        ~Q(status='CANCELLED') | Q(Exists(live)),
        parent_order__fulfillment_type='CENTRAL_HUB', parent_order__status='APPROVED',
        parent_order__courier_consignment_id__isnull=True,
        hub_received_at__isnull=True, vendor_shop__is_central=False,
    ).exclude(status='RETURNED')


def needs_collection_q():
    """Order filter: hub orders still waiting for items from a vendor."""
    pending = pending_hub_vendor_orders().filter(parent_order=OuterRef('pk'))
    return Q(Exists(pending))


def hub_progress(order):
    """Vendors and item units needed / received for a hub order (uses prefetched vendor_orders when present)."""
    if order.fulfillment_type != 'CENTRAL_HUB':
        return None
    vos, needed, collected, cancelled = [], 0, 0, 0
    for v in order.vendor_orders.all():
        if v.vendor_shop.is_central or v.status == 'RETURNED':
            continue
        items = list(v.vendor_order_items.all())
        qty = sum(i.quantity for i in items)
        cancelled += sum(i.cancelled_qty for i in items)
        if v.status == 'CANCELLED' and not qty:
            continue
        vos.append(v)
        needed += qty
        # Marked received before item tracking existed: everything is here
        collected += qty if v.hub_received_at else sum(min(i.collected_qty, i.quantity) for i in items)
    received = [v for v in vos if v.hub_received_at]
    return {
        'needed': len(vos),
        'received': len(received),
        'complete': len(received) == len(vos),
        'pending_shops': [v.vendor_shop.shop_name for v in vos if not v.hub_received_at],
        'items_needed': needed,
        'items_collected': collected,
        'items_cancelled': cancelled,
    }


def _log(item, action, quantity, user, reason='', note=''):
    HubEvent.objects.create(order_item=item, action=action, quantity=quantity, created_by=user, reason=reason, note=note[:255])


def _hub_problem(order):
    if order.fulfillment_type != 'CENTRAL_HUB':
        return 'This order does not go through the hub.'
    if order.courier_consignment_id:
        return f'{order.order_number} is already dispatched.'
    if order.status != 'APPROVED':
        return f'{order.order_number} is {order.get_status_display().lower()}.'
    return None


def _sync_vendor_order(vo):
    """Set a vendor order's received time and status from its items."""
    items = list(vo.vendor_order_items.all())
    if not sum(i.quantity for i in items):
        vo.status, vo.hub_received_at = 'CANCELLED', None
        vo.is_restocked, vo.restocked_at = True, timezone.now()  # nothing left to restock
    else:
        if vo.status == 'CANCELLED' and vo.is_restocked:  # its items were cancelled here and are back
            vo.status, vo.is_restocked, vo.restocked_at = 'PROCESSING', False, None
        if not vo.vendor_shop.is_central:
            if all(i.collected_qty >= i.quantity for i in items):
                vo.hub_received_at = vo.hub_received_at or timezone.now()
                if vo.status in ('PROCESSING', 'CANCELLED'):
                    vo.status = 'PACKED'
            else:
                vo.hub_received_at = None
    vo.save(update_fields=['status', 'hub_received_at', 'is_restocked', 'restocked_at', 'updated_at'])


def _locked_item(item_id):
    item = OrderItem.objects.filter(pk=item_id).first()
    if not item:
        raise CourierError('Item not found.')
    order = Order.objects.select_for_update().get(pk=item.order_id)
    item = OrderItem.objects.select_for_update().get(pk=item_id)
    if not item.vendor_order_id:
        raise CourierError('Approve the order first.')
    return item, order


def _settle_legacy(item):
    """A vendor order marked received before item tracking existed: count its items as collected."""
    if item.vendor_order.hub_received_at:
        item.vendor_order.vendor_order_items.update(collected_qty=F('quantity'))
        item.refresh_from_db()


@transaction.atomic
def set_collected(item_id, quantity, user):
    """Record how many units of an item are at the hub (an absolute count, so it can also be corrected)."""
    item, order = _locked_item(item_id)
    problem = _hub_problem(order)
    if problem:
        raise CourierError(problem)
    vo = item.vendor_order
    if vo.vendor_shop.is_central:
        raise CourierError('Central stock is already at the hub.')
    if vo.is_restocked:
        raise CourierError('These items were cancelled and restocked.')
    if not 0 <= quantity <= item.quantity:
        raise CourierError(f'Enter a number from 0 to {item.quantity}.')
    _settle_legacy(item)
    change = quantity - item.collected_qty
    if change:
        item.collected_qty = quantity
        item.save(update_fields=['collected_qty'])
        _log(item, 'COLLECT' if change > 0 else 'UNDO', abs(change), user)
    _sync_vendor_order(item.vendor_order)
    return order


@transaction.atomic
def save_order_collection(order_id, counts, user):
    """Save the collected counts of several items of one order together: {item_id: units at the hub}."""
    mine = set(OrderItem.objects.filter(order_id=order_id, id__in=counts).values_list('id', flat=True))
    if not counts or mine != set(counts):
        raise CourierError('These items are not in this order.')
    for item_id, quantity in counts.items():
        order = set_collected(item_id, quantity, user)
    return order


def mark_received_at_hub(vendor_order_ids, received=True, user=None):
    """Everything in these vendor orders reached the hub (or undo). Returns how many were updated."""
    count = 0
    vos = VendorOrder.objects.filter(id__in=vendor_order_ids, vendor_shop__is_central=False).select_related('parent_order')
    for vo in vos:
        if _hub_problem(vo.parent_order) or vo.is_restocked:
            continue
        with transaction.atomic():
            for item in vo.vendor_order_items.all():
                set_collected(item.id, item.quantity if received else 0, user)
        count += 1
    return count


def _apply_quantity(order, item, change):
    """Change an item's units and carry it through to the vendor order, order total, coupon, refund and commission."""
    value = item.unit_price * change
    old = order.total_amount - order.discount_amount
    VendorOrder.objects.filter(pk=item.vendor_order_id).update(subtotal_amount=F('subtotal_amount') + value)
    order.total_amount += value
    full_discount = order.discount_amount + order.discount_withheld
    order.discount_amount = min(full_discount, order.total_amount)
    order.discount_withheld = full_discount - order.discount_amount
    if order.payment_method == 'ONLINE' and order.payment_status == 'PAID':
        order.item_refund = max(ZERO, order.item_refund + old - (order.total_amount - order.discount_amount))
    order.save()  # approved: also corrects the vendor's commission for the new quantity


@transaction.atomic
def cancel_item(item_id, quantity, user, reason='OTHER', note='', restock=False):
    """The vendor could not supply these units: take them off the order."""
    item, order = _locked_item(item_id)
    problem = _hub_problem(order)
    if problem:
        raise CourierError(problem)
    if not 1 <= quantity <= item.quantity:
        raise CourierError(f'Enter a number from 1 to {item.quantity}.')
    if item.vendor_order.is_restocked:
        raise CourierError('These items were already cancelled and restocked.')
    _settle_legacy(item)
    item.quantity -= quantity
    item.cancelled_qty += quantity
    item.collected_qty = min(item.collected_qty, item.quantity)
    item.cancel_reason = reason
    if restock and item.product_id:
        item.cancelled_restocked_qty += quantity
        Product.objects.filter(pk=item.product_id).update(stock_quantity=F('stock_quantity') + quantity)
    item.save()
    _apply_quantity(order, item, -quantity)
    _sync_vendor_order(VendorOrder.objects.get(pk=item.vendor_order_id))
    _log(item, 'CANCEL', quantity, user, reason, note)
    if not order.items.filter(quantity__gt=0).exists():
        order.status = 'CANCELLED'
        order.rejection_reason = 'None of the items could be collected.'
        order.is_restocked, order.restocked_at, order.restocked_by = True, timezone.now(), user
        order.save(update_fields=['status', 'rejection_reason', 'is_restocked', 'restocked_at', 'restocked_by', 'updated_at'])
    return order


@transaction.atomic
def restore_item(item_id, user):
    """Undo an item's cancellation: its units are to be collected again."""
    item, order = _locked_item(item_id)
    if not item.cancelled_qty:
        raise CourierError('Nothing is cancelled on this item.')
    # Cancelling the last item closed the order; undoing that reopens it
    if order.status == 'CANCELLED' and not order.items.filter(quantity__gt=0).exists():
        order.status, order.rejection_reason = 'APPROVED', None
        order.is_restocked, order.restocked_at, order.restocked_by = False, None, None
    problem = _hub_problem(order)
    if problem:
        raise CourierError(problem)
    _settle_legacy(item)
    units = item.cancelled_qty
    if item.cancelled_restocked_qty and item.product_id:
        taken = Product.objects.filter(pk=item.product_id, stock_quantity__gte=item.cancelled_restocked_qty).update(
            stock_quantity=F('stock_quantity') - item.cancelled_restocked_qty)
        if not taken:
            raise CourierError('Those units were put back in stock and have since been sold.')
    item.quantity += units
    item.cancelled_qty = item.cancelled_restocked_qty = 0
    item.cancel_reason = ''
    item.save()
    _apply_quantity(order, item, units)
    _sync_vendor_order(VendorOrder.objects.get(pk=item.vendor_order_id))
    _log(item, 'RESTORE', units, user)
    return order


# ---------------- Dispatch ----------------

def pathao_pickup_problem(order):
    """
    Pathao sends its rider to the pickup *store* registered in the merchant panel, not to an address
    we type. A vendor-pickup order with no store ID would fall back to the hub store, so the rider
    would go to the wrong place. Picks up the vendor's store ID if it was added after the order.
    """
    if order.fulfillment_type != 'DIRECT_VENDOR' or order.pathao_store_id:
        return None
    shops = [vo.vendor_shop for vo in order.vendor_orders.all() if vo.vendor_shop_id]
    if not shops:  # vendor orders not split yet: use the shops on the items
        shops = list({i.shop_id: i.shop for i in order.items.select_related('shop') if i.shop_id}.values())
    store_id = next((s.pathao_store_id for s in shops if s.pathao_store_id), None)
    if store_id:
        order.pathao_store_id = store_id
        order.save(update_fields=['pathao_store_id'])
        return None
    name = shops[0].shop_name if shops else 'this vendor'
    return (f'{name} has no Pathao store ID, so the rider would not go to the vendor. '
            'Create a store for them in the Pathao merchant panel and add its ID on the Vendors page.')


def dispatch_check(order, courier=None):
    """Why this order cannot be dispatched yet, or None."""
    if order.status != 'APPROVED':
        return 'Only approved orders can be dispatched.'
    if order.courier_consignment_id:
        return f'Already dispatched to {COURIERS.get(order.courier, "a courier")} ({order.courier_consignment_id}).'
    progress = hub_progress(order)
    if progress and not progress['complete']:
        return 'Collect the items at the hub first: ' + ', '.join(progress['pending_shops'])
    if courier == 'PATHAO':
        return pathao_pickup_problem(order)
    return None


def dispatch_orders(order_ids, courier):
    """Dispatch several orders to one courier. Returns one result per order; failures don't stop the rest."""
    provider = get_provider(courier)
    orders = Order.objects.filter(id__in=order_ids).select_related('buyer').prefetch_related('items', 'vendor_orders__vendor_shop', 'vendor_orders__vendor_order_items')
    found = {o.id: o for o in orders}
    results = []
    for oid in order_ids:
        order = found.get(int(oid)) if str(oid).isdigit() else None
        if not order:
            results.append({'id': oid, 'ok': False, 'error': 'Order not found.'})
            continue
        row = {'id': order.id, 'order_number': order.order_number}
        problem = dispatch_check(order, provider.code)
        if problem:
            results.append({**row, 'ok': False, 'error': problem})
            continue
        try:
            data = provider.dispatch(order)
        except CourierError as exc:
            results.append({**row, 'ok': False, 'error': str(exc)})
            continue
        order.courier = provider.code
        order.courier_consignment_id = data['consignment_id']
        order.courier_tracking_code = data['tracking_code'] or None
        order.courier_status = data['status']
        order.dispatched_at = timezone.now()
        fields = ['courier', 'courier_consignment_id', 'courier_tracking_code', 'courier_status', 'dispatched_at', 'updated_at']
        if data.get('fee'):
            order.courier_fee = Decimal(str(data['fee']))
            fields.append('courier_fee')
        order.save(update_fields=fields)
        order.vendor_orders.filter(status__in=['PENDING', 'PROCESSING']).update(status='PACKED')
        results.append({**row, 'ok': True, 'consignment_id': order.courier_consignment_id, 'tracking_code': order.courier_tracking_code,
                        'simulated': not provider.configured})
    return results


# ---------------- Handover ----------------

def find_parcel(code):
    """An order by its order number, consignment ID or tracking code (what the label QR holds)."""
    code = str(code or '').strip()
    if not code:
        return None
    return (Order.objects.filter(Q(order_number__iexact=code) | Q(courier_consignment_id__iexact=code) | Q(courier_tracking_code__iexact=code))
            .select_related('buyer', 'handover').first())


def handover_check(order, courier):
    if not order.courier_consignment_id:
        return 'Not dispatched yet.'
    if order.courier != courier:
        return f'Dispatched to {COURIERS.get(order.courier, order.courier)}, not {COURIERS.get(courier, courier)}.'
    if order.handover_id:
        return f'Already handed over ({order.handover.reference}).'
    if order.status != 'APPROVED':
        return f'Order is {order.get_status_display().lower()}.'
    return None


@transaction.atomic
def create_handover(courier, order_ids, user, received_by='', note=''):
    orders = list(Order.objects.select_for_update().filter(id__in=order_ids).select_related('handover', 'buyer'))
    if not orders:
        raise CourierError('Scan at least one parcel.')
    problems = [f'{o.order_number}: {p}' for o in orders if (p := handover_check(o, courier))]
    if problems:
        raise CourierError(' '.join(problems))
    handover = CourierHandover.objects.create(courier=courier, received_by=received_by[:120], note=note, created_by=user)
    now = timezone.now()
    Order.objects.filter(id__in=[o.id for o in orders]).update(handover=handover, handed_over_at=now, updated_at=now)
    VendorOrder.objects.filter(parent_order_id__in=[o.id for o in orders], status__in=['PENDING', 'PROCESSING', 'PACKED']).update(status='SHIPPED')
    # The rider has the parcel now; don't keep showing the courier's old "Pickup Pending"
    from .providers import PENDING, normalize_status
    picked = [o.id for o in orders if normalize_status(o.courier_status) == PENDING]
    Order.objects.filter(id__in=picked).update(courier_status='Picked_Up')
    return handover


# ---------------- Payment ----------------

def payment_check(order, courier):
    if order.courier != courier:
        return f'Not a {COURIERS.get(courier, courier)} parcel.'
    if order.courier_payment_id:
        return 'Payment already recorded.'
    if order.status not in ('DELIVERED', 'RETURNED'):
        return 'Not delivered or returned yet.'
    return None


@transaction.atomic
def record_payment(courier, order_ids, amount, user, date=None, method='BANK', reference='', note=''):
    from finance.models import LedgerEntry
    orders = list(Order.objects.select_for_update().filter(id__in=order_ids))
    if not orders:
        raise CourierError('Choose the orders this payment covers.')
    problems = [f'{o.order_number}: {p}' for o in orders if (p := payment_check(o, courier))]
    if problems:
        raise CourierError(' '.join(problems))
    numbers = ', '.join(o.order_number for o in orders)
    date = date or timezone.localdate()
    entry = LedgerEntry.objects.create(
        kind=LedgerEntry.COURIER_REMITTANCE, amount=amount, date=date, method=method, reference=reference,
        note=(note + '\n' if note else '') + f'{COURIERS[courier]} payment for {len(orders)} orders: {numbers}', created_by=user,
    )
    payment = CourierPayment.objects.create(courier=courier, amount=amount, date=date, method=method, reference=reference,
                                            note=note, ledger_entry=entry, created_by=user)
    Order.objects.filter(id__in=[o.id for o in orders]).update(courier_payment=payment)
    return payment


@transaction.atomic
def delete_payment(payment):
    payment.orders.update(courier_payment=None)
    if payment.ledger_entry_id:
        payment.ledger_entry.delete()
    payment.delete()
