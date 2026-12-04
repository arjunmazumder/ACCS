from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from finance.models import FinanceSettings, LedgerEntry
from orders.models import Order, OrderItem
from products.models import Product
from vendors.models import ShopProfile

User = get_user_model()
D = Decimal


class CourierFlowTestCase(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(phone_number='01700009991', password='pw')
        self.buyer = User.objects.create_user(phone_number='01700009992', password='pw', full_name='Karim')
        self.shops = []
        for i, central in enumerate([False, False, True]):
            u = User.objects.create_user(phone_number=f'0170000999{3 + i}', password='pw')
            self.shops.append(ShopProfile.objects.create(user=u, shop_name=f'Shop {i}', shop_address='Dhaka', is_central=central,
                                                         pathao_store_id=None if central else 100 + i))
        self.products = [Product.objects.create(shop=s, title=f'Book {i}', price=D('200'), stock_quantity=20, approval_status='APPROVED')
                         for i, s in enumerate(self.shops)]
        FinanceSettings.objects.create(pk=1, gateway_fee_percent=D('0'), courier_cod_fee_percent=D('1'))
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

    def order(self, product_idx, fulfillment=None):
        o = Order.objects.create(buyer=self.buyer, shipping_address='Mirpur', contact_phone='01700009992',
                                 total_amount=D('200') * len(product_idx), total_delivery_charge=D('60'),
                                 fulfillment_type=fulfillment or ('CENTRAL_HUB' if len(product_idx) > 1 else 'DIRECT_VENDOR'))
        for i in product_idx:
            OrderItem.objects.create(order=o, product=self.products[i], shop=self.shops[i], quantity=1, unit_price=D('200'))
        o.status = 'APPROVED'
        o.save()  # creates the vendor orders
        return o

    def test_checkout_sends_central_stock_through_the_hub(self):
        from orders.services.checkout import place_order
        central = place_order(buyer=self.buyer, lines=[(self.products[2], 1)], shipping_address='x', contact_phone='01700009992')
        single = place_order(buyer=self.buyer, lines=[(self.products[0], 1)], shipping_address='x', contact_phone='01700009992')
        multi = place_order(buyer=self.buyer, lines=[(self.products[0], 1), (self.products[1], 1)], shipping_address='x', contact_phone='01700009992')
        self.assertEqual((central.fulfillment_type, single.fulfillment_type, multi.fulfillment_type),
                         ('CENTRAL_HUB', 'DIRECT_VENDOR', 'CENTRAL_HUB'))

    def test_hub_order_needs_collection_before_dispatch(self):
        o = self.order([0, 1, 2])
        listed = self.client.get('/api/orders/admin/orders/', {'needs_collection': 1}).data
        self.assertEqual([r['order_number'] for r in listed['data']], [o.order_number])
        self.assertEqual(listed['data'][0]['hub'], {'needed': 2, 'received': 0, 'complete': False, 'pending_shops': ['Shop 0', 'Shop 1'],
                                                  'items_needed': 2, 'items_collected': 0, 'items_cancelled': 0})

        res = self.client.post('/api/couriers/dispatch/', {'courier': 'STEADFAST', 'order_ids': [o.id]}, format='json').data
        self.assertFalse(res['results'][0]['ok'])

        hub = self.client.get('/api/couriers/hub/').data
        self.assertEqual(hub['count'], 2)  # the central shop's items are already at the hub
        self.client.post('/api/couriers/hub/', {'vendor_order_ids': [r['vendor_order_id'] for r in hub['data']]}, format='json')
        self.assertEqual(self.client.get('/api/orders/admin/orders/', {'needs_collection': 1}).data['data'], [])

        res = self.client.post('/api/couriers/dispatch/', {'courier': 'STEADFAST', 'order_ids': [o.id]}, format='json').data
        self.assertEqual(res['dispatched'], 1, res)
        o.refresh_from_db()
        self.assertEqual((o.courier, o.courier_consignment_id), ('STEADFAST', f'SF-CS-{o.id:06d}'))

    def item_action(self, item, expect=200, **data):
        res = self.client.post(f'/api/couriers/hub/items/{item.id}/', data, format='json')
        self.assertEqual(res.status_code, expect, res.data)
        return res.data

    def five_item_order(self, **extra):
        Product.objects.update(woner_commission=D('10'))
        o = Order.objects.create(buyer=self.buyer, shipping_address='Mirpur', contact_phone='01700009992', total_amount=D('1200'),
                                 total_delivery_charge=D('60'), fulfillment_type='CENTRAL_HUB', **extra)
        a = OrderItem.objects.create(order=o, product=self.products[0], shop=self.shops[0], quantity=5, unit_price=D('200'))
        b = OrderItem.objects.create(order=o, product=self.products[1], shop=self.shops[1], quantity=1, unit_price=D('200'))
        o = Order.objects.get(pk=o.pk)
        o.status = 'APPROVED'
        o.save()
        a.refresh_from_db()
        b.refresh_from_db()
        return o, a, b

    def dispatch(self, o):
        return self.client.post('/api/couriers/dispatch/', {'courier': 'STEADFAST', 'order_ids': [o.id]}, format='json').data

    def test_collect_three_of_five_and_cancel_the_rest(self):
        from couriers.models import HubEvent
        from couriers.providers import amount_to_collect
        o, a, b = self.five_item_order()
        hub = self.item_action(a, action='collect', quantity=3)['hub']
        self.assertEqual((hub['items_needed'], hub['items_collected'], hub['complete']), (6, 3, False))
        row = [r for r in self.client.get('/api/couriers/hub/').data['data'] if r['shop'] == 'Shop 0'][0]
        self.assertEqual((row['state'], row['totals']['waiting']), ('partial', 2))
        self.assertEqual(self.dispatch(o)['dispatched'], 0)
        self.item_action(a, action='collect', quantity=6, expect=400)

        self.item_action(a, action='cancel', quantity=2, reason='OUT_OF_STOCK')
        o = Order.objects.get(pk=o.pk)
        a = OrderItem.objects.get(pk=a.pk)
        self.assertEqual((a.quantity, a.collected_qty, a.cancelled_qty), (3, 3, 2))
        self.assertEqual((o.total_amount, amount_to_collect(o)), (D('800'), D('860')))
        self.assertEqual(a.vendor_order.subtotal_amount, D('600'))
        self.assertIsNotNone(a.vendor_order.hub_received_at)
        self.assertEqual(a.commission_record.commission_amount, D('60'))
        self.products[0].refresh_from_db()
        self.assertEqual(self.products[0].stock_quantity, 15)  # not put back

        # The other vendor has nothing: the order still ships with what was collected
        self.item_action(b, action='cancel', quantity=1, reason='SHOP_CLOSED', restock=True)
        self.products[1].refresh_from_db()
        self.assertEqual(self.products[1].stock_quantity, 20)
        cancelled = self.client.get('/api/couriers/hub/', {'view': 'cancelled'}).data['data']
        self.assertEqual({r['shop']: r['state'] for r in cancelled}, {'Shop 0': 'collected', 'Shop 1': 'cancelled'})
        vendors = {r['shop']: r for r in self.client.get('/api/couriers/hub/vendors/').data['data']}
        self.assertEqual((vendors['Shop 0']['collected'], vendors['Shop 0']['cancelled'], vendors['Shop 0']['cancel_rate']), (3, 2, 40.0))
        self.assertEqual(len(self.client.get('/api/couriers/hub/history/').data['data']), 3)
        self.assertEqual(self.dispatch(o)['dispatched'], 1)
        self.item_action(a, action='restore', expect=400)  # too late
        self.assertEqual(HubEvent.objects.count(), 3)

    def test_collect_by_order(self):
        o, a, b = self.five_item_order()
        row = self.client.get('/api/couriers/hub/orders/', {'search': o.order_number}).data['data'][0]
        self.assertEqual([v['shop'] for v in row['vendors']], ['Shop 0', 'Shop 1'])

        def save(**counts):
            return self.client.post('/api/couriers/hub/orders/', {'order_id': o.id, 'items': [
                {'id': {'a': a, 'b': b}[k].id, 'quantity': n} for k, n in counts.items()]}, format='json')
        self.assertEqual(save(a=3, b=2).status_code, 400)  # b has only 1: nothing is saved
        a.refresh_from_db()
        self.assertEqual(a.collected_qty, 0)
        hub = save(a=3, b=1).data['hub']
        self.assertEqual((hub['items_collected'], hub['received'], hub['complete']), (4, 1, False))
        self.assertTrue(save(a=5).data['hub']['complete'])
        other = self.order([0, 1])
        res = self.client.post('/api/couriers/hub/orders/', {'order_id': other.id, 'items': [{'id': a.id, 'quantity': 1}]}, format='json')
        self.assertEqual(res.status_code, 400)

    def test_vendor_sees_only_their_own_parcels(self):
        Product.objects.update(woner_commission=D('10'))
        direct, hub = self.order([0]), self.order([0, 1])
        other = self.order([1])
        vendor = APIClient()
        vendor.force_authenticate(self.shops[0].user)
        data = vendor.get('/api/couriers/vendor/').data
        self.assertEqual({r['order_number'] for r in data['data']}, {direct.order_number, hub.order_number})
        self.assertEqual((data['summary']['preparing'], data['summary']['earned']), (2, D('0')))
        self.assertEqual([len(r['items']) for r in data['data']], [1, 1])  # not the other shop's items

        self.client.post('/api/couriers/dispatch/', {'courier': 'STEADFAST', 'order_ids': [direct.id, other.id]}, format='json')
        vo, theirs = direct.vendor_orders.get(), other.vendor_orders.get()
        labels = vendor.get('/api/couriers/vendor/labels/', {'ids': f'{vo.id},{theirs.id},{hub.vendor_orders.first().id}'}).data
        self.assertEqual([x['order_number'] for x in labels], [direct.order_number])
        self.assertEqual(vendor.get(f'/api/couriers/vendor/{theirs.id}/track/').status_code, 404)
        self.assertEqual(vendor.get('/api/couriers/vendor/', {'stage': 'awaiting_handover'}).data['meta']['count'], 1)

        self.client.post(f'/api/orders/admin/orders/{direct.id}/simulate-delivery/')
        LedgerEntry.objects.create(kind=LedgerEntry.VENDOR_PAYOUT, shop=self.shops[0], amount=D('100'))
        LedgerEntry.objects.create(kind=LedgerEntry.VENDOR_PAYOUT, shop=self.shops[1], amount=D('999'))
        s = vendor.get('/api/couriers/vendor/').data['summary']
        self.assertEqual((s['delivered'], s['earned'], s['paid'], s['due'], s['on_the_way']), (1, D('180'), D('100'), D('80'), D('180')))

        buyer = APIClient()
        buyer.force_authenticate(self.buyer)
        self.assertEqual(buyer.get('/api/couriers/vendor/').status_code, 403)
        self.assertEqual(vendor.get('/api/couriers/parcels/').status_code, 403)

    def test_vendor_can_only_pack_or_cancel_before_dispatch(self):
        o = self.order([0])
        vo = o.vendor_orders.get()
        vendor = APIClient()
        vendor.force_authenticate(self.shops[0].user)
        put = lambda s, c=vendor: c.patch(f'/api/orders/vendor/orders/{vo.id}/update-status/', {'status': s}, format='json').status_code
        self.assertEqual([put(s) for s in ('SHIPPED', 'DELIVERED', 'RETURNED', 'PACKED')], [400, 400, 400, 200])
        self.dispatch(o)
        self.assertEqual((put('CANCELLED'), put('PROCESSING')), (400, 400))
        self.assertEqual(put('SHIPPED', self.client), 200)  # admin
        hub = self.order([0, 1])
        vo = hub.vendor_orders.get(vendor_shop=self.shops[0])
        self.client.post('/api/couriers/hub/', {'vendor_order_ids': [vo.id]}, format='json')
        self.assertEqual(put('CANCELLED'), 400)

    def test_vendor_edits_need_approval_again_except_stock(self):
        from django.utils import timezone
        p = self.products[0]
        Product.objects.filter(pk=p.pk).update(description='a\nb', discount_type='FLAT', discount_value=D('5'), discount_end_date=timezone.now())
        vendor = APIClient()
        vendor.force_authenticate(self.shops[0].user)
        url = f'/api/products/products/{p.id}'

        def state(expect, client=vendor, **data):
            Product.objects.filter(pk=p.pk).update(approval_status='APPROVED')
            res = client.patch(url, data, format='multipart')
            self.assertEqual(res.status_code, 200, res.data)
            p.refresh_from_db()
            self.assertEqual((data, p.approval_status), (data, expect))

        p.refresh_from_db()
        same = {'title': p.title, 'author': '', 'description': 'a\r\nb', 'price': '200', 'discount_type': 'FLAT', 'discount_value': '5',
                'discount_end_date': p.discount_end_date.replace(second=0, microsecond=0).isoformat()}
        state('APPROVED', **same, stock_quantity=3, moq=2, is_active='false', low_stock_threshold=1)
        state('PENDING', title='Other')
        state('PENDING', price='150')
        state('PENDING', description='x')
        state('PENDING', discount_value='50')
        state('APPROVED', client=self.client, price='170')
        from products.models import ProductImage
        mine = ProductImage.objects.create(product=p, image='x.jpg')
        Product.objects.filter(pk=p.pk).update(approval_status='APPROVED')
        iurl = '/api/products/product-images/'
        self.assertEqual(vendor.patch(f'{iurl}{mine.id}', {'product': self.products[1].id}, format='multipart').status_code, 403)
        self.assertEqual(vendor.delete(f'{iurl}{mine.id}').status_code, 204)
        p.refresh_from_db()
        self.assertEqual(p.approval_status, 'PENDING')

    def test_vendor_products_always_wait_for_approval(self):
        from django.contrib.auth.models import Permission
        from products.models import Category
        user = self.shops[0].user
        user.user_permissions.add(Permission.objects.get(codename='can_auto_approve_product'))
        vendor = APIClient()
        vendor.force_authenticate(User.objects.get(pk=user.pk))
        res = vendor.post('/api/products/products', {'title': 'New book', 'price': '100', 'stock_quantity': 5, 'approval_status': 'APPROVED',
                                             'category': Category.objects.create(name='C').id}, format='multipart')
        self.assertEqual(res.status_code, 201, res.data)
        product = Product.objects.get(title='New book')
        self.assertEqual(product.approval_status, 'PENDING')
        self.assertEqual(APIClient().get(f'/api/products/products/{product.id}').status_code, 404)

    def test_undo_restores_everything(self):
        from wallets.models import Wallet
        o, a, b = self.five_item_order(discount_amount=D('900'))
        before = Wallet.objects.get(user=self.shops[0].user).balance
        self.item_action(a, action='cancel', quantity=5, restock=True)
        self.item_action(b, action='cancel', quantity=1)
        o.refresh_from_db()
        self.assertEqual((o.status, o.total_amount, o.discount_amount), ('CANCELLED', D('0'), D('0')))
        self.item_action(a, action='restore')
        self.item_action(b, action='restore')
        o.refresh_from_db()
        a = OrderItem.objects.get(pk=a.pk)
        self.assertEqual((o.status, o.total_amount, o.discount_amount, o.is_restocked), ('APPROVED', D('1200'), D('900'), False))
        self.assertEqual((a.quantity, a.cancelled_qty, a.vendor_order.status, a.vendor_order.subtotal_amount), (5, 0, 'PROCESSING', D('1000')))
        self.products[0].refresh_from_db()
        self.assertEqual(self.products[0].stock_quantity, 15)
        self.assertEqual(Wallet.objects.get(user=self.shops[0].user).balance, before)

    def test_cancelled_items_paid_online_are_owed_back(self):
        from finance.reports import build_report
        o, a, b = self.five_item_order(payment_method='ONLINE', payment_status='PAID')
        self.item_action(a, action='cancel', quantity=2)
        report = build_report({})
        self.assertEqual(report['gateway']['totals']['amount'], D('1260'))
        self.assertEqual(report['refunds']['totals']['refund_outstanding'], D('400'))
        self.item_action(a, action='restore')
        self.assertEqual(build_report({})['refunds']['totals']['refund_outstanding'], D('0'))

    def test_vendor_cancelled_items_need_a_decision_before_dispatch(self):
        o, a, b = self.five_item_order()
        a.vendor_order.status = 'CANCELLED'
        a.vendor_order.save()
        self.item_action(b, action='collect', quantity=1)
        self.assertEqual(self.dispatch(o)['dispatched'], 0)
        self.item_action(a, action='cancel', quantity=5)
        self.assertEqual(self.dispatch(o)['dispatched'], 1)

    def test_pathao_needs_the_vendor_store_for_vendor_pickup(self):
        ShopProfile.objects.filter(pk=self.shops[0].pk).update(pathao_store_id=None)
        o = self.order([0])
        res = self.client.post('/api/couriers/dispatch/', {'courier': 'PATHAO', 'order_ids': [o.id]}, format='json').data
        self.assertEqual(res['dispatched'], 0)
        self.assertIn('no Pathao store ID', res['results'][0]['error'])
        # Steadfast picks up from the merchant account address, so it is not blocked
        ShopProfile.objects.filter(pk=self.shops[0].pk).update(pathao_store_id=555)  # added after the order
        res = self.client.post('/api/couriers/dispatch/', {'courier': 'PATHAO', 'order_ids': [o.id]}, format='json').data
        self.assertEqual(res['dispatched'], 1, res)
        o.refresh_from_db()
        self.assertEqual(int(o.pathao_store_id), 555)

    def test_bulk_dispatch_handover_delivery_and_payment(self):
        a, b = self.order([0]), self.order([1])
        res = self.client.post('/api/couriers/dispatch/', {'courier': 'PATHAO', 'order_ids': [a.id, b.id]}, format='json').data
        self.assertEqual(res['dispatched'], 2)
        again = self.client.post('/api/couriers/dispatch/', {'courier': 'STEADFAST', 'order_ids': [a.id]}, format='json').data
        self.assertFalse(again['results'][0]['ok'])

        # Scan by order number / consignment ID, then hand over
        self.assertTrue(self.client.get('/api/couriers/scan/', {'code': a.order_number, 'courier': 'PATHAO'}).data['ok'])
        wrong = self.client.get('/api/couriers/scan/', {'code': a.order_number, 'courier': 'STEADFAST'}).data
        self.assertFalse(wrong['ok'])
        ho = self.client.post('/api/couriers/handovers/', {'courier': 'PATHAO', 'order_ids': [a.id, b.id], 'received_by': 'Rider'}, format='json')
        self.assertEqual(ho.status_code, 201, ho.data)
        self.assertEqual(ho.data['parcels'], 2)
        self.assertEqual(ho.data['cash_to_collect'], D('520.00'))
        dup = self.client.post('/api/couriers/handovers/', {'courier': 'PATHAO', 'order_ids': [a.id]}, format='json')
        self.assertEqual(dup.status_code, 400)

        # Delivered (simulated) -> due; then paid
        self.client.post(f'/api/orders/admin/orders/{a.id}/simulate-delivery/')
        parcels = self.client.get('/api/couriers/parcels/', {'courier': 'PATHAO'}).data
        rows = {r['order_number']: r for r in parcels['data']}
        self.assertEqual(rows[a.order_number]['payment'], 'due')
        self.assertEqual(rows[b.order_number]['payment'], 'pending')
        self.assertEqual(rows[a.order_number]['expected'], D('260.00') - D('80.00') - D('2.60'))  # cash - Pathao fee - 1% COD
        self.assertEqual(parcels['summary']['due'], rows[a.order_number]['expected'])

        not_yet = self.client.post('/api/couriers/payments/', {'courier': 'PATHAO', 'order_ids': [b.id], 'amount': '100'}, format='json')
        self.assertEqual(not_yet.status_code, 400)
        paid = self.client.post('/api/couriers/payments/', {'courier': 'PATHAO', 'order_ids': [a.id], 'amount': '177.40', 'reference': 'INV-1'}, format='json')
        self.assertEqual(paid.status_code, 201, paid.data)
        self.assertEqual(LedgerEntry.objects.get(kind='COURIER_REMITTANCE').amount, D('177.40'))
        rows = {r['order_number']: r for r in self.client.get('/api/couriers/parcels/', {'payment': 'paid'}).data['data']}
        self.assertEqual(list(rows), [a.order_number])

        # Deleting the payment makes the order due again and removes the ledger entry
        self.client.delete(f"/api/couriers/payments/{paid.data['id']}/")
        self.assertFalse(LedgerEntry.objects.exists())
        self.assertEqual(self.client.get('/api/couriers/parcels/', {'payment': 'due'}).data['meta']['count'], 1)

    def test_status_updates(self):
        from couriers.providers import apply_status
        o = self.order([0])
        self.client.post('/api/couriers/dispatch/', {'courier': 'STEADFAST', 'order_ids': [o.id]}, format='json')
        o.refresh_from_db()
        apply_status(o, 'cancelled')  # cancelled before the rider took it: can be dispatched again
        o.refresh_from_db()
        self.assertEqual((o.status, o.courier_consignment_id), ('APPROVED', None))

        self.client.post('/api/couriers/dispatch/', {'courier': 'PATHAO', 'order_ids': [o.id]}, format='json')
        o.refresh_from_db()
        apply_status(o, 'In_Transit')
        o.refresh_from_db()
        self.assertIsNotNone(o.handed_over_at)
        apply_status(o, 'Return')
        o.refresh_from_db()
        self.assertEqual(o.status, 'RETURNED')
        self.assertTrue(all(v.status == 'RETURNED' for v in o.vendor_orders.all()))

    def test_steadfast_webhook_needs_token(self):
        o = self.order([0])
        self.client.post('/api/couriers/dispatch/', {'courier': 'STEADFAST', 'order_ids': [o.id]}, format='json')
        o.refresh_from_db()
        anon = APIClient()
        body = {'consignment_id': o.courier_consignment_id, 'status': 'delivered', 'delivery_charge': 70}
        self.assertEqual(anon.post('/api/couriers/webhooks/steadfast/', body, format='json').status_code, 401)
        with override_settings(STEADFAST_WEBHOOK_TOKEN='tok'):
            self.assertEqual(anon.post('/api/couriers/webhooks/steadfast/', body, format='json', HTTP_AUTHORIZATION='Bearer bad').status_code, 401)
            ok = anon.post('/api/couriers/webhooks/steadfast/', body, format='json', HTTP_AUTHORIZATION='Bearer tok')
        self.assertEqual(ok.status_code, 200)
        o.refresh_from_db()
        self.assertEqual((o.status, o.courier_fee), ('DELIVERED', D('70')))


class AdminVendorTestCase(TestCase):
    def setUp(self):
        from lookup.models import Lookup
        Lookup.objects.get_or_create(name='ROLE', value='RETAILER')
        self.client = APIClient()
        self.client.force_authenticate(User.objects.create_superuser(phone_number='01700008881', password='pw'))

    def test_create_edit_block_vendor(self):
        res = self.client.post('/api/vendors/admin/vendors/', {
            'shop_name': 'Boighor', 'full_name': 'Rahim', 'phone_number': '01712345678', 'shop_address': 'Nilkhet, Dhaka',
            'password': 'secret123', 'pathao_store_id': '123',
        }, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        shop = ShopProfile.objects.get(pk=res.data['id'])
        self.assertTrue(shop.user.check_password('secret123'))
        self.assertTrue(shop.user.groups.filter(name='retailer').exists())
        self.assertFalse(res.data['password_sent'])

        dup = self.client.post('/api/vendors/admin/vendors/', {'shop_name': 'X', 'phone_number': '01712345678', 'shop_address': 'y'}, format='json')
        self.assertEqual(dup.status_code, 400)

        res = self.client.patch(f'/api/vendors/admin/vendors/{shop.id}/', {'is_central': True, 'full_name': 'Rahim Uddin'}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual((res.data['is_central'], res.data['full_name']), (True, 'Rahim Uddin'))

        res = self.client.post(f'/api/vendors/admin/vendors/{shop.id}/set-status/', {'blocked': True, 'active': False}, format='json')
        self.assertEqual((res.data['is_blocked'], res.data['is_active']), (True, False))
        listed = self.client.get('/api/vendors/admin/vendors/', {'status': 'blocked'}).data
        self.assertEqual([v['shop_name'] for v in listed['data']], ['Boighor'])

    def test_generated_password_is_sent(self):
        res = self.client.post('/api/vendors/admin/vendors/', {'shop_name': 'Pathshala', 'phone_number': '01812345678', 'shop_address': 'Bogura'}, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertTrue(res.data['password_sent'])
