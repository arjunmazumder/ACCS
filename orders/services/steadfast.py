"""
Steadfast Courier (packzy) API. Without keys in the settings it runs in simulation mode, like Pathao.

Settings: STEADFAST_BASE_URL, STEADFAST_API_KEY, STEADFAST_SECRET_KEY, STEADFAST_WEBHOOK_TOKEN.
Steadfast picks parcels up from the pickup address saved in the merchant account.
"""
import re

import requests
from django.conf import settings


class SteadfastService:
    def __init__(self):
        self.base_url = getattr(settings, 'STEADFAST_BASE_URL', 'https://portal.packzy.com/api/v1').rstrip('/')
        self.api_key = getattr(settings, 'STEADFAST_API_KEY', '')
        self.secret_key = getattr(settings, 'STEADFAST_SECRET_KEY', '')

    def is_configured(self):
        return bool(self.api_key and self.secret_key)

    def _headers(self):
        return {'Api-Key': self.api_key, 'Secret-Key': self.secret_key, 'Content-Type': 'application/json'}

    @staticmethod
    def _phone(phone):
        digits = re.sub(r'\D', '', phone or '')
        return digits[-11:] if len(digits) >= 11 else digits

    def create_order(self, order, cod_amount, note=''):
        if not self.is_configured():
            return {
                'status': 200,
                'message': 'Consignment created (simulated Steadfast)',
                'consignment': {
                    'consignment_id': f'SF-CS-{order.id:06d}',
                    'tracking_code': f'SF{order.id:06d}',
                    'status': 'in_review',
                },
            }
        payload = {
            'invoice': order.order_number,
            'recipient_name': (order.buyer.full_name or 'Customer')[:100],
            'recipient_phone': self._phone(order.contact_phone or order.buyer.phone_number),
            'recipient_address': (order.shipping_address or '')[:250],
            'cod_amount': float(cod_amount),
            'note': note[:250],
        }
        try:
            resp = requests.post(f'{self.base_url}/create_order', json=payload, headers=self._headers(), timeout=20)
            data = resp.json()
        except Exception as exc:  # network or bad JSON
            return {'error': str(exc)}
        if resp.status_code != 200 or str(data.get('status')) != '200' or 'consignment' not in data:
            return {'error': data.get('message') or data.get('errors') or data}
        return data

    def status(self, consignment_id):
        if not self.is_configured() or str(consignment_id).startswith('SF-CS-'):
            return {'status': 200, 'delivery_status': 'in_review'}
        try:
            resp = requests.get(f'{self.base_url}/status_by_cid/{consignment_id}', headers=self._headers(), timeout=15)
            return resp.json()
        except Exception as exc:
            return {'error': str(exc)}
