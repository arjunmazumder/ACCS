"""
Courier dashboard for vendors: where their own parcels are and what they have earned.

A vendor only sees vendor orders of their shop. Cash the courier pays the platform, courier charges and
other vendors' items are never included. Vendors do not dispatch: the platform's courier accounts do.
"""
from decimal import Decimal

from django.db.models import Sum
from drf_spectacular.utils import extend_schema
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from finance.models import LedgerEntry
from orders.models import VendorOrder
from .providers import COURIERS, CourierError, amount_to_collect, get_provider

ZERO = Decimal('0.00')
STAGES = ('preparing', 'at_hub', 'awaiting_handover', 'in_transit', 'delivered', 'returned')


class IsShopOwner(permissions.BasePermission):
    message = 'Only vendors with a shop can see this.'

    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated and hasattr(request.user, 'vendor_shop_profile'))


def vendor_stage(v):
    o = v.parent_order
    if v.status in ('CANCELLED', 'RETURNED') or o.status in ('CANCELLED', 'RETURNED', 'REJECTED'):
        return 'returned'
    if o.status == 'DELIVERED':
        return 'delivered'
    if o.handed_over_at:
        return 'in_transit'
    if o.courier_consignment_id:
        return 'awaiting_handover'
    return 'at_hub' if v.hub_received_at or v.vendor_shop.is_central else 'preparing'


def _shop_orders(shop):
    return (VendorOrder.objects.filter(vendor_shop=shop).select_related('vendor_shop', 'parent_order__buyer')
            .prefetch_related('vendor_order_items__product', 'vendor_order_items__commission_record').order_by('-created_at'))


def vendor_row(v):
    o = v.parent_order
    items = list(v.vendor_order_items.all())
    sales = sum((i.quantity * i.unit_price for i in items), ZERO)
    commission = sum((i.commission_record.commission_amount for i in items if hasattr(i, 'commission_record')), ZERO)
    direct = o.fulfillment_type == 'DIRECT_VENDOR'
    return {
        'id': v.id, 'vendor_order_number': v.vendor_order_number, 'order_number': o.order_number, 'date': o.created_at,
        'stage': vendor_stage(v), 'status': v.status, 'route': 'PICKUP' if direct else 'HUB',
        'courier': o.courier, 'consignment_id': o.courier_consignment_id, 'tracking_code': o.courier_tracking_code,
        'courier_status': o.courier_status, 'dispatched_at': o.dispatched_at, 'handed_over_at': o.handed_over_at,
        'hub_received_at': v.hub_received_at, 'buyer': o.buyer.full_name or '',
        'items': [{'title': i.product.title if i.product else 'Product', 'quantity': i.quantity, 'cancelled': i.cancelled_qty} for i in items],
        'sales': sales, 'commission': commission, 'earning': sales - commission,
        # The parcel label goes on parcels the courier picks up at the vendor
        'can_print_label': direct and bool(o.courier_consignment_id) and o.status == 'APPROVED',
    }


@extend_schema(tags=['Couriers'])
class VendorCourierView(APIView):
    """The logged-in vendor's parcels. Filters: stage, courier, search, page, page_size."""
    permission_classes = [IsShopOwner]

    def get(self, request):
        shop = request.user.vendor_shop_profile
        p = request.query_params
        everything = [vendor_row(v) for v in _shop_orders(shop)]
        stages = {s: sum(1 for r in everything if r['stage'] == s) for s in STAGES}
        delivered = [r for r in everything if r['stage'] == 'delivered']
        earned = sum((r['earning'] for r in delivered), ZERO)
        payouts = LedgerEntry.objects.filter(kind=LedgerEntry.VENDOR_PAYOUT, shop=shop)
        paid = payouts.aggregate(t=Sum('amount'))['t'] or ZERO

        rows = everything
        if p.get('stage') in STAGES:
            rows = [r for r in rows if r['stage'] == p['stage']]
        if p.get('courier') in COURIERS:
            rows = [r for r in rows if r['courier'] == p['courier']]
        if p.get('search'):
            q = p['search'].strip().lower()
            rows = [r for r in rows if any(q in str(r[k] or '').lower() for k in (
                'order_number', 'vendor_order_number', 'consignment_id', 'tracking_code', 'buyer'))]
        try:
            page, size = max(1, int(p.get('page', 1))), min(100, max(1, int(p.get('page_size', 25))))
        except ValueError:
            page, size = 1, 25
        return Response({
            'meta': {'count': len(rows), 'total_pages': max(1, -(-len(rows) // size)), 'current_page': page},
            'summary': {
                **stages, 'parcels': len(everything),
                'sales': sum((r['sales'] for r in delivered), ZERO),
                'commission': sum((r['commission'] for r in delivered), ZERO),
                'earned': earned, 'paid': paid, 'due': earned - paid,
                'on_the_way': sum((r['earning'] for r in everything if r['stage'] not in ('delivered', 'returned')), ZERO),
            },
            'payouts': [{'id': e.id, 'date': e.date, 'amount': e.amount, 'method': e.get_method_display(), 'reference': e.reference}
                        for e in payouts[:20]],
            'data': rows[(page - 1) * size: page * size],
        })


@extend_schema(tags=['Couriers'])
class VendorTrackView(APIView):
    """Live courier status of one of the vendor's own parcels (read only)."""
    permission_classes = [IsShopOwner]

    def get(self, request, pk):
        v = _shop_orders(request.user.vendor_shop_profile).filter(pk=pk).first()
        if not v or not v.parent_order.courier_consignment_id:
            return Response({'detail': 'This parcel has not been sent yet.'}, status=status.HTTP_404_NOT_FOUND)
        o = v.parent_order
        try:
            info = get_provider(o.courier or 'PATHAO').track(o)
        except CourierError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_502_BAD_GATEWAY)
        return Response({'order_status': info.get('status'), 'history': info.get('history', [])})


@extend_schema(tags=['Couriers'])
class VendorLabelsView(APIView):
    """Label details for the vendor's own pickup parcels: ?ids=1,2 (vendor order ids)."""
    permission_classes = [IsShopOwner]

    def get(self, request):
        ids = [int(i) for i in str(request.query_params.get('ids', '')).split(',') if i.strip().isdigit()]
        out = []
        for v in _shop_orders(request.user.vendor_shop_profile).filter(id__in=ids):
            o = v.parent_order
            if not vendor_row(v)['can_print_label']:
                continue
            out.append({
                'id': v.id, 'order_number': o.order_number, 'courier': o.courier,
                'courier_consignment_id': o.courier_consignment_id, 'courier_tracking_code': o.courier_tracking_code,
                'fulfillment_type': o.fulfillment_type, 'buyer_name': o.buyer.full_name, 'contact_phone': o.contact_phone,
                'shipping_address': o.shipping_address, 'pickup_address': o.pickup_address,
                'payment_method': o.payment_method, 'payment_status': o.payment_status, 'grand_total': amount_to_collect(o),
                'items': [{'quantity': i.quantity} for i in v.vendor_order_items.all()],
            })
        return Response(out)
