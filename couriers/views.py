from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db.models import Q, Sum
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from finance.models import FinanceSettings
from finance.reports import OrderMoney, _orders, parse_range
from orders.models import Order, VendorOrder
from users.permissions import IsAdminOrSuperAdmin
from .models import CourierHandover, CourierPayment, HubEvent
from .providers import COURIERS, CourierError, apply_status, get_provider
from .services import (
    cancel_item, create_handover, delete_payment, dispatch_orders, find_parcel, handover_check, hub_progress,
    mark_received_at_hub, payment_check, pending_hub_vendor_orders, record_payment,
    restore_item, save_order_collection, set_collected,
)

ZERO = Decimal('0.00')
ADMIN = [IsAdminOrSuperAdmin]


def _courier(value, required=True):
    code = str(value or '').upper()
    if code in COURIERS:
        return code
    if required:
        raise CourierError('Choose a courier: Pathao or Steadfast.')
    return None


def _ids(value):
    if isinstance(value, (list, tuple)):
        return [int(v) for v in value if str(v).isdigit()]
    return [int(v) for v in str(value or '').split(',') if v.strip().isdigit()]


def stage_of(order):
    if order.status == 'DELIVERED':
        return 'delivered'
    if order.status in ('RETURNED', 'CANCELLED', 'REJECTED'):
        return 'returned'
    if order.handed_over_at:
        return 'in_transit'
    return 'awaiting_handover'


def parcel_row(m):
    """Courier view of one order (m: finance OrderMoney)."""
    o = m.order
    stage = stage_of(o)
    settled = stage in ('delivered', 'returned')
    # Courier pays the cash it collected minus its charges; for a return we owe the return charge
    expected = m.courier_net if settled else ZERO
    if o.courier_payment_id:
        payment = 'paid'
    elif settled:
        payment = 'due'
    else:
        payment = 'pending'
    return {
        'id': o.id,
        'order_number': o.order_number,
        'date': timezone.localtime(o.created_at).date().isoformat(),
        'courier': o.courier,
        'consignment_id': o.courier_consignment_id,
        'tracking_code': o.courier_tracking_code,
        'courier_status': o.courier_status,
        'status': o.status,
        'stage': stage,
        'fulfillment_type': o.fulfillment_type,
        'buyer': (o.buyer.full_name or o.buyer.phone_number) if o.buyer_id else '',
        'phone': o.contact_phone,
        'address': o.shipping_address,
        'payment_method': o.payment_method,
        'to_collect': m.paid_by_customer if (o.payment_method == 'COD' and stage != 'returned') else ZERO,
        'cash_collected': m.cash_collected,
        'courier_fee': m.courier_fee,
        'cod_fee': m.cod_fee,
        'expected': expected,
        'payment': payment,
        'paid_on': o.courier_payment.date.isoformat() if o.courier_payment_id else None,
        'payment_reference': o.courier_payment.reference if o.courier_payment_id else None,
        'dispatched_at': o.dispatched_at,
        'handed_over_at': o.handed_over_at,
        'handover': o.handover.reference if o.handover_id else None,
    }


def _parcels(params):
    qs = Order.objects.filter(courier__isnull=False).select_related('handover', 'courier_payment')
    courier = _courier(params.get('courier'), required=False)
    if courier:
        qs = qs.filter(courier=courier)
    if params.get('search'):
        s = params['search'].strip()
        qs = qs.filter(Q(order_number__icontains=s) | Q(courier_consignment_id__icontains=s) | Q(courier_tracking_code__icontains=s)
                       | Q(contact_phone__icontains=s) | Q(buyer__full_name__icontains=s))
    if params.get('from') or params.get('to'):
        start, end = parse_range(params)
        qs = qs.filter(dispatched_at__date__gte=start, dispatched_at__date__lte=end)
    fees = FinanceSettings.load()
    return [parcel_row(OrderMoney(o, fees)) for o in _orders(qs)]


def _summary(rows):
    def total(key, pred=lambda r: True):
        return sum((r[key] for r in rows if pred(r)), ZERO)
    stages = {s: sum(1 for r in rows if r['stage'] == s) for s in ('awaiting_handover', 'in_transit', 'delivered', 'returned')}
    return {
        'parcels': len(rows),
        **stages,
        'cash_to_collect': total('to_collect', lambda r: r['stage'] in ('awaiting_handover', 'in_transit')),
        'cash_collected': total('cash_collected'),
        'charges': total('courier_fee') + total('cod_fee'),
        'expected': total('expected'),
        'received': total('expected', lambda r: r['payment'] == 'paid'),
        'due': total('expected', lambda r: r['payment'] == 'due'),
        'due_orders': sum(1 for r in rows if r['payment'] == 'due'),
    }


@extend_schema(tags=['Couriers'])
class CourierOverviewView(APIView):
    """Per-courier summary: parcels by stage and money collected / paid / due."""
    permission_classes = ADMIN
    permission_model = Order

    def get(self, request):
        rows = _parcels(request.query_params)
        payments = CourierPayment.objects.all()
        out = {'all': _summary(rows), 'couriers': []}
        for code, name in COURIERS.items():
            mine = [r for r in rows if r['courier'] == code]
            paid = payments.filter(courier=code).aggregate(t=Sum('amount'))['t'] or ZERO
            out['couriers'].append({'code': code, 'name': name, 'configured': get_provider(code).configured,
                                    **_summary(mine), 'payments_total': paid})
        out['hub_pending'] = pending_hub_vendor_orders().values('parent_order').distinct().count()
        out['ready_to_dispatch'] = sum(
            1 for o in Order.objects.filter(status='APPROVED', courier_consignment_id__isnull=True).prefetch_related('vendor_orders__vendor_shop', 'vendor_orders__vendor_order_items')
            if not (p := hub_progress(o)) or p['complete']
        )
        return Response(out)


@extend_schema(tags=['Couriers'])
class CourierParcelsView(APIView):
    """Dispatched orders with their stage and payment state. Filters: courier, stage, payment, search, from, to."""
    permission_classes = ADMIN
    permission_model = Order

    def get(self, request):
        p = request.query_params
        rows = _parcels(p)
        if p.get('stage'):
            rows = [r for r in rows if r['stage'] in p['stage'].split(',')]
        if p.get('payment'):
            rows = [r for r in rows if r['payment'] in p['payment'].split(',')]
        summary = _summary(rows)
        try:
            page, size = max(1, int(p.get('page', 1))), min(500, max(1, int(p.get('page_size', 50))))
        except ValueError:
            page, size = 1, 50
        pages = max(1, -(-len(rows) // size))
        return Response({'meta': {'count': len(rows), 'total_pages': pages, 'current_page': page},
                         'summary': summary, 'data': rows[(page - 1) * size: page * size]})


@extend_schema(tags=['Couriers'])
class DispatchView(APIView):
    """Dispatch one or many orders: {"courier": "PATHAO" | "STEADFAST", "order_ids": [..]}"""
    permission_classes = ADMIN
    permission_model = Order

    def post(self, request):
        try:
            courier = _courier(request.data.get('courier'))
        except CourierError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        ids = _ids(request.data.get('order_ids'))
        if not ids:
            return Response({'detail': 'Choose at least one order.'}, status=status.HTTP_400_BAD_REQUEST)
        results = dispatch_orders(ids, courier)
        ok = sum(1 for r in results if r['ok'])
        return Response({'dispatched': ok, 'failed': len(results) - ok, 'results': results})


@extend_schema(tags=['Couriers'])
class TrackView(APIView):
    """Live status from the courier; also applies it to the order."""
    permission_classes = ADMIN
    permission_model = Order

    def post(self, request, pk):
        order = Order.objects.filter(pk=pk).first()
        if not order or not order.courier_consignment_id:
            return Response({'detail': 'This order has not been dispatched.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            info = get_provider(order.courier or 'PATHAO').track(order)
        except CourierError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_502_BAD_GATEWAY)
        if info.get('status') and not str(order.courier_consignment_id).startswith(('PTH-CS-', 'SF-CS-')):
            apply_status(order, info['status'])
        return Response({'courier': order.courier, 'consignment_id': order.courier_consignment_id, **info})


# ---------------- Hub collection ----------------

def _hub_row(v, reasons):
    shop = v.vendor_shop
    items = []
    for i in v.vendor_order_items.all():
        collected = i.quantity if v.hub_received_at else min(i.collected_qty, i.quantity)
        items.append({
            'id': i.id, 'title': i.product.title if i.product else 'Product', 'unit_price': i.unit_price,
            'ordered': i.quantity + i.cancelled_qty, 'quantity': i.quantity, 'collected': collected,
            'waiting': i.quantity - collected, 'cancelled': i.cancelled_qty,
            'reason': reasons.get(i.cancel_reason, i.cancel_reason),
        })
    t = {k: sum(i[k] for i in items) for k in ('ordered', 'quantity', 'collected', 'waiting', 'cancelled')}
    o = v.parent_order
    if not t['quantity'] and t['cancelled']:
        state = 'cancelled'
    elif v.hub_received_at:
        state = 'collected'
    else:
        state = 'partial' if t['collected'] or t['cancelled'] else 'waiting'
    return {
        'vendor_order_id': v.id, 'vendor_order_number': v.vendor_order_number, 'status': v.status, 'state': state,
        # A fully cancelled order can still be reopened by undoing a cancellation
        'editable': not o.courier_consignment_id and (o.status == 'APPROVED' or (o.status == 'CANCELLED' and state == 'cancelled' and not o.total_amount)),
        'vendor_cancelled': v.status == 'CANCELLED' and t['quantity'] > 0,
        'order_id': o.id, 'order_number': o.order_number, 'order_status': o.status, 'order_date': o.created_at,
        'received_at': v.hub_received_at,
        'shop_id': shop.id, 'shop': shop.shop_name, 'shop_phone': shop.user.phone_number if shop.user_id else '',
        'shop_address': shop.shop_address, 'shop_city': shop.city.name if shop.city_id else '',
        'totals': t, 'cancelled_value': sum((i['cancelled'] * i['unit_price'] for i in items), ZERO), 'items': items,
    }


def _hub_vendor_orders():
    """Every vendor order that goes (or went) through the hub."""
    return (VendorOrder.objects.filter(parent_order__fulfillment_type='CENTRAL_HUB', vendor_shop__is_central=False)
            .select_related('parent_order', 'vendor_shop__user', 'vendor_shop__city')
            .prefetch_related('vendor_order_items__product'))


@extend_schema(tags=['Couriers'])
class HubCollectionView(APIView):
    """
    GET ?view=pending (default) | collected | cancelled, ?shop=, ?search= : vendor orders with their items.
    POST {"vendor_order_ids": [..], "received": true|false}: everything in them reached the hub.
    """
    permission_classes = ADMIN
    permission_model = Order
    LIMIT = 300

    def get(self, request):
        p = request.query_params
        view = p.get('view', 'pending')
        pending = pending_hub_vendor_orders().values('pk')
        if view == 'collected':
            qs = _hub_vendor_orders().filter(hub_received_at__isnull=False).order_by('-hub_received_at')
        elif view == 'cancelled':
            qs = _hub_vendor_orders().filter(vendor_order_items__cancelled_qty__gt=0).distinct().order_by('-updated_at')
        else:
            qs = _hub_vendor_orders().filter(pk__in=pending).order_by('parent_order__created_at')
        if str(p.get('shop', '')).isdigit():
            qs = qs.filter(vendor_shop_id=p['shop'])
        if p.get('search'):
            q = p['search'].strip()
            qs = qs.filter(Q(parent_order__order_number__icontains=q) | Q(vendor_order_number__icontains=q) | Q(vendor_shop__shop_name__icontains=q))
        reasons = dict(HubEvent.REASONS)
        rows = [_hub_row(v, reasons) for v in qs[:self.LIMIT]]
        waiting = [_hub_row(v, reasons) for v in _hub_vendor_orders().filter(pk__in=pending)]
        return Response({
            'count': len(rows), 'data': rows,
            'summary': {
                'vendors': len({r['shop_id'] for r in waiting}), 'orders': len({r['order_id'] for r in waiting}),
                'items': sum(r['totals']['quantity'] for r in waiting),
                'collected': sum(r['totals']['collected'] for r in waiting),
                'waiting': sum(r['totals']['waiting'] for r in waiting),
            },
            'reasons': [{'value': k, 'label': v} for k, v in HubEvent.REASONS],
        })

    def post(self, request):
        ids = _ids(request.data.get('vendor_order_ids'))
        if not ids:
            return Response({'detail': 'Choose the vendor items that reached the hub.'}, status=status.HTTP_400_BAD_REQUEST)
        count = mark_received_at_hub(ids, received=request.data.get('received', True) is not False, user=request.user)
        if not count:
            return Response({'detail': 'These orders can no longer be changed (dispatched or not approved).'}, status=status.HTTP_400_BAD_REQUEST)
        return Response({'updated': count})


@extend_schema(tags=['Couriers'])
class HubItemView(APIView):
    """
    POST one item: {"action": "collect", "quantity": n} (units now at the hub) |
    {"action": "cancel", "quantity": n, "reason", "note", "restock"} | {"action": "restore"}.
    """
    permission_classes = ADMIN
    permission_model = Order

    def post(self, request, pk):
        d = request.data
        action = d.get('action')
        try:
            if action == 'restore':
                order = restore_item(pk, request.user)
            elif action in ('collect', 'cancel'):
                try:
                    quantity = int(d.get('quantity'))
                except (TypeError, ValueError):
                    raise CourierError('Enter a quantity.')
                if action == 'collect':
                    order = set_collected(pk, quantity, request.user)
                else:
                    reason = d.get('reason') if d.get('reason') in dict(HubEvent.REASONS) else 'OTHER'
                    order = cancel_item(pk, quantity, request.user, reason=reason, note=str(d.get('note') or ''), restock=d.get('restock') is True)
            else:
                raise CourierError('Unknown action.')
        except CourierError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({'order_id': order.id, 'order_status': order.status, 'hub': hub_progress(order)})


@extend_schema(tags=['Couriers'])
class HubOrdersView(APIView):
    """
    GET: hub orders not dispatched yet, each with every vendor in it and what came from them. ?search=, ?shop=
    POST {"order_id": 1, "items": [{"id": 5, "quantity": 3}]}: save what reached the hub for one order.
    """
    permission_classes = ADMIN
    permission_model = Order

    def get(self, request):
        p = request.query_params
        qs = Order.objects.filter(fulfillment_type='CENTRAL_HUB', status='APPROVED', courier_consignment_id__isnull=True)
        if str(p.get('shop', '')).isdigit():
            qs = qs.filter(vendor_orders__vendor_shop_id=p['shop']).distinct()
        if p.get('search'):
            q = p['search'].strip()
            qs = qs.filter(Q(order_number__icontains=q) | Q(buyer__full_name__icontains=q) | Q(contact_phone__icontains=q)
                           | Q(vendor_orders__vendor_shop__shop_name__icontains=q)).distinct()
        reasons = dict(HubEvent.REASONS)
        rows = []
        for o in qs.select_related('buyer').prefetch_related(
                'vendor_orders__vendor_shop__user', 'vendor_orders__vendor_shop__city',
                'vendor_orders__vendor_order_items__product').order_by('created_at'):
            progress = hub_progress(o)
            if not progress['needed'] and not progress['items_cancelled']:
                continue  # only central stock: nothing to collect
            vendors = []
            for v in sorted(o.vendor_orders.all(), key=lambda v: (v.vendor_shop.is_central, v.id)):
                if v.status != 'RETURNED':
                    vendors.append({**_hub_row(v, reasons), 'is_central': v.vendor_shop.is_central})
            rows.append({
                'id': o.id, 'order_number': o.order_number, 'created_at': o.created_at,
                'buyer': o.buyer.full_name or o.buyer.phone_number, 'phone': o.contact_phone,
                'total': o.total_amount + o.total_delivery_charge - o.discount_amount,
                'hub': progress, 'vendors': vendors,
            })
        return Response({'data': rows})

    def post(self, request):
        try:
            counts = {int(i['id']): int(i['quantity']) for i in request.data.get('items') or []}
            order_id = int(request.data.get('order_id'))
        except (TypeError, ValueError, KeyError):
            return Response({'detail': 'Enter a quantity for each item.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            order = save_order_collection(order_id, counts, request.user)
        except CourierError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({'order_id': order.id, 'hub': hub_progress(Order.objects.get(pk=order.pk))})


@extend_schema(tags=['Couriers'])
class HubVendorsView(APIView):
    """Per vendor: units ordered, collected, waiting and cancelled, all time."""
    permission_classes = ADMIN
    permission_model = Order

    def get(self, request):
        shops = {}
        pending = set(pending_hub_vendor_orders().values_list('pk', flat=True))
        for v in _hub_vendor_orders():
            r = _hub_row(v, {})
            s = shops.setdefault(r['shop_id'], {
                'shop_id': r['shop_id'], 'shop': r['shop'], 'phone': r['shop_phone'], 'orders': set(), 'ordered': 0,
                'collected': 0, 'waiting': 0, 'cancelled': 0, 'cancelled_value': ZERO, 'last_collected': None})
            s['orders'].add(r['order_id'])
            for k in ('ordered', 'collected', 'cancelled'):
                s[k] += r['totals'][k]
            s['cancelled_value'] += r['cancelled_value']
            if v.id in pending:
                s['waiting'] += r['totals']['waiting']
            if v.hub_received_at and (not s['last_collected'] or v.hub_received_at > s['last_collected']):
                s['last_collected'] = v.hub_received_at
        rows = [{**s, 'orders': len(s['orders']), 'cancel_rate': round(s['cancelled'] * 100 / s['ordered'], 1) if s['ordered'] else 0}
                for s in shops.values()]
        rows.sort(key=lambda s: (-s['waiting'], -s['cancelled'], s['shop']))
        return Response({'data': rows})


@extend_schema(tags=['Couriers'])
class HubHistoryView(APIView):
    """Latest 200 collect / cancel / undo actions. Filters: action, shop, order."""
    permission_classes = ADMIN
    permission_model = Order

    def get(self, request):
        p = request.query_params
        qs = HubEvent.objects.select_related('order_item__product', 'order_item__order', 'order_item__shop', 'created_by')
        if p.get('action'):
            qs = qs.filter(action=p['action'])
        for param, field in (('shop', 'order_item__shop_id'), ('order', 'order_item__order_id')):
            if str(p.get(param, '')).isdigit():
                qs = qs.filter(**{field: p[param]})
        return Response({'data': [{
            'id': e.id, 'action': e.action, 'action_label': e.get_action_display(), 'quantity': e.quantity,
            'reason': e.get_reason_display() if e.reason else '', 'note': e.note, 'created_at': e.created_at,
            'by': (e.created_by.full_name or e.created_by.phone_number) if e.created_by_id else '',
            'title': e.order_item.product.title if e.order_item.product else 'Product',
            'shop': e.order_item.shop.shop_name, 'order_id': e.order_item.order_id, 'order_number': e.order_item.order.order_number,
        } for e in qs[:200]]})


# ---------------- Handover ----------------

def _handover_data(h, with_orders=False):
    data = {'id': h.id, 'reference': h.reference, 'courier': h.courier, 'courier_name': COURIERS.get(h.courier, h.courier),
            'received_by': h.received_by, 'note': h.note, 'created_at': h.created_at,
            'created_by': (h.created_by.full_name or h.created_by.phone_number) if h.created_by_id else None,
            'parcels': h.orders.count()}
    if with_orders:
        fees = FinanceSettings.load()
        data['orders'] = [parcel_row(OrderMoney(o, fees)) for o in _orders(h.orders.select_related('handover', 'courier_payment'))]
        data['cash_to_collect'] = sum((r['to_collect'] for r in data['orders']), ZERO)
    return data


@extend_schema(tags=['Couriers'])
class ScanView(APIView):
    """Check one scanned / typed code before adding it to a handover: ?code=..&courier=.."""
    permission_classes = ADMIN
    permission_model = Order

    def get(self, request):
        order = find_parcel(request.query_params.get('code'))
        if not order:
            return Response({'ok': False, 'error': 'No order with this code.'}, status=status.HTTP_404_NOT_FOUND)
        try:
            courier = _courier(request.query_params.get('courier'))
        except CourierError as exc:
            return Response({'ok': False, 'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        problem = handover_check(order, courier)
        fees = FinanceSettings.load()
        row = parcel_row(OrderMoney(_orders(Order.objects.filter(pk=order.pk).select_related('handover', 'courier_payment')).first(), fees))
        return Response({'ok': problem is None, 'error': problem, 'order': row})


@extend_schema(tags=['Couriers'])
class HandoverListView(APIView):
    """GET list. POST {"courier", "order_ids", "received_by", "note"} records a handover."""
    permission_classes = ADMIN
    permission_model = Order

    def get(self, request):
        qs = CourierHandover.objects.select_related('created_by')
        courier = _courier(request.query_params.get('courier'), required=False)
        if courier:
            qs = qs.filter(courier=courier)
        return Response({'data': [_handover_data(h) for h in qs[:200]]})

    def post(self, request):
        try:
            handover = create_handover(_courier(request.data.get('courier')), _ids(request.data.get('order_ids')), request.user,
                                       received_by=str(request.data.get('received_by') or ''), note=str(request.data.get('note') or ''))
        except CourierError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(_handover_data(handover, with_orders=True), status=status.HTTP_201_CREATED)


@extend_schema(tags=['Couriers'])
class HandoverDetailView(APIView):
    permission_classes = ADMIN
    permission_model = Order

    def get(self, request, pk):
        h = CourierHandover.objects.filter(pk=pk).select_related('created_by').first()
        if not h:
            return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)
        return Response(_handover_data(h, with_orders=True))


# ---------------- Payments ----------------

def _payment_data(p):
    return {'id': p.id, 'courier': p.courier, 'courier_name': COURIERS.get(p.courier, p.courier), 'amount': p.amount, 'date': p.date,
            'method': p.method, 'reference': p.reference, 'note': p.note,
            'orders': list(p.orders.values_list('order_number', flat=True)),
            'created_by': (p.created_by.full_name or p.created_by.phone_number) if p.created_by_id else None, 'created_at': p.created_at}


@extend_schema(tags=['Couriers'])
class PaymentListView(APIView):
    """GET list. POST {"courier", "order_ids", "amount", "date", "method", "reference", "note"}."""
    permission_classes = ADMIN
    permission_model = Order

    def get(self, request):
        qs = CourierPayment.objects.select_related('created_by').prefetch_related('orders')
        courier = _courier(request.query_params.get('courier'), required=False)
        if courier:
            qs = qs.filter(courier=courier)
        return Response({'data': [_payment_data(p) for p in qs[:200]]})

    def post(self, request):
        d = request.data
        try:
            courier = _courier(d.get('courier'))
            amount = Decimal(str(d.get('amount')))
        except CourierError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except (InvalidOperation, TypeError):
            return Response({'amount': ['Enter the amount received.']}, status=status.HTTP_400_BAD_REQUEST)
        if amount < 0:
            return Response({'amount': ['Amount cannot be negative.']}, status=status.HTTP_400_BAD_REQUEST)
        date = None
        if d.get('date'):
            from datetime import date as _date
            try:
                date = _date.fromisoformat(str(d['date']))
            except ValueError:
                return Response({'date': ['Use YYYY-MM-DD.']}, status=status.HTTP_400_BAD_REQUEST)
        try:
            payment = record_payment(courier, _ids(d.get('order_ids')), amount, request.user, date=date,
                                     method=str(d.get('method') or 'BANK')[:20], reference=str(d.get('reference') or '')[:120],
                                     note=str(d.get('note') or ''))
        except CourierError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(_payment_data(payment), status=status.HTTP_201_CREATED)


@extend_schema(tags=['Couriers'])
class PaymentDetailView(APIView):
    permission_classes = ADMIN
    permission_model = Order

    def delete(self, request, pk):
        p = CourierPayment.objects.filter(pk=pk).first()
        if not p:
            return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)
        delete_payment(p)
        return Response(status=status.HTTP_204_NO_CONTENT)


# ---------------- Webhooks ----------------

@extend_schema(tags=['Couriers'])
class SteadfastWebhookView(APIView):
    """Steadfast calls this with delivery updates. Needs STEADFAST_WEBHOOK_TOKEN (sent as a Bearer token)."""
    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def post(self, request):
        import hmac
        token = getattr(settings, 'STEADFAST_WEBHOOK_TOKEN', '')
        sent = (request.headers.get('Authorization') or '').removeprefix('Bearer ').strip()
        if not token or not hmac.compare_digest(sent, token):
            return Response({'status': 'error', 'message': 'Unauthorized'}, status=status.HTTP_401_UNAUTHORIZED)
        d = request.data
        order = None
        if d.get('consignment_id'):
            order = Order.objects.filter(courier='STEADFAST', courier_consignment_id=str(d['consignment_id'])).first()
        if not order and d.get('invoice'):
            order = Order.objects.filter(courier='STEADFAST', order_number=str(d['invoice'])).first()
        if order and (d.get('status') or d.get('delivery_status')):
            apply_status(order, d.get('status') or d.get('delivery_status'), fee=d.get('delivery_charge'))
        return Response({'status': 'success', 'message': 'Webhook received successfully.'})
