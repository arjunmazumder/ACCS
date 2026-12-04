"""Admin "Vendors" screen: every shop with its owner and numbers; create, edit, block and unblock."""
import re
import secrets

from django.contrib.auth.models import Group
from django.db import transaction
from django.db.models import Count, OuterRef, Q, Subquery, Sum
from drf_spectacular.utils import extend_schema
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from lookup.models import Lookup
from orders.models import VendorOrder
from users.models import KYCProfile, User
from users.permissions import IsAdminOrSuperAdmin
from users.utils import send_password_sms
from .models import City, ShopProfile

PHONE_RE = re.compile(r'^01[3-9]\d{8}$')


def clean_phone(value):
    digits = re.sub(r'\D', '', str(value or ''))
    if digits.startswith('880'):
        digits = digits[2:]
    if not PHONE_RE.match(digits):
        raise serializers.ValidationError('Enter a valid Bangladeshi mobile number (01XXXXXXXXX).')
    return digits


class AdminVendorSerializer(serializers.ModelSerializer):
    owner_id = serializers.IntegerField(source='user.id', read_only=True)
    full_name = serializers.CharField(source='user.full_name', required=False, allow_blank=True)
    phone_number = serializers.CharField(source='user.phone_number', required=False)
    is_active = serializers.BooleanField(source='user.is_active', required=False)
    is_approved = serializers.BooleanField(source='user.is_approved', required=False)
    password = serializers.CharField(write_only=True, required=False, allow_blank=True, min_length=6,
                                     help_text='Leave empty to generate one and send it by SMS')
    city_name = serializers.CharField(source='city.name', read_only=True, default=None)
    kyc_status = serializers.CharField(source='user.kyc_profile.status', read_only=True, default=None)
    product_count = serializers.IntegerField(read_only=True)
    live_product_count = serializers.IntegerField(read_only=True)
    pending_product_count = serializers.IntegerField(read_only=True)
    order_count = serializers.IntegerField(read_only=True)
    open_order_count = serializers.IntegerField(read_only=True)
    delivered_sales = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)

    class Meta:
        model = ShopProfile
        fields = ('id', 'shop_name', 'shop_type', 'description', 'shop_address', 'city', 'city_name', 'contact_email',
                  'pathao_store_id', 'is_central', 'is_blocked', 'opening_time', 'closing_time', 'average_rating', 'created_at',
                  'owner_id', 'full_name', 'phone_number', 'is_active', 'is_approved', 'password', 'kyc_status',
                  'product_count', 'live_product_count', 'pending_product_count', 'order_count', 'open_order_count', 'delivered_sales')
        read_only_fields = ('average_rating', 'created_at')

    def validate_phone_number(self, value):
        phone = clean_phone(value)
        owner = self.instance.user if self.instance else None
        if User.objects.filter(phone_number=phone).exclude(pk=getattr(owner, 'pk', None)).exists():
            raise serializers.ValidationError('An account with this number already exists.')
        return phone

    def validate(self, data):
        if not self.instance:
            if not data.get('user', {}).get('phone_number'):
                raise serializers.ValidationError({'phone_number': 'The vendor\'s mobile number is required.'})
            if not data.get('shop_address'):
                raise serializers.ValidationError({'shop_address': 'The pickup address is required.'})
        return data

    @transaction.atomic
    def create(self, validated):
        owner = validated.pop('user', {})
        password = validated.pop('password', '') or ''
        generated = not password
        if generated:
            password = secrets.token_urlsafe(6)[:8]
        shop_type = validated.get('shop_type') or 'RETAILER'
        role = Lookup.objects.filter(name='ROLE', value=shop_type).first() or Lookup.objects.filter(name='ROLE', value='VENDOR').first()
        user = User.objects.create_user(
            phone_number=owner['phone_number'], password=password, full_name=owner.get('full_name') or validated.get('shop_name'),
            role=role, is_approved=owner.get('is_approved', True), is_phone_verified=True, is_active=owner.get('is_active', True),
        )
        user.groups.add(Group.objects.get_or_create(name=(role.value.lower() if role else 'vendor'))[0])
        KYCProfile.objects.get_or_create(user=user, defaults={'status': 'APPROVED' if user.is_approved else 'PENDING'})
        shop = ShopProfile.objects.create(user=user, **validated)
        if generated:
            send_password_sms(user.phone_number, password)
        shop._password_sent = generated
        return shop

    @transaction.atomic
    def update(self, instance, validated):
        owner = validated.pop('user', {})
        password = validated.pop('password', '') or ''
        user = instance.user
        for field in ('full_name', 'phone_number', 'is_active', 'is_approved'):
            if field in owner:
                setattr(user, field, owner[field])
        if password:
            user.set_password(password)
        user.save()
        if 'is_approved' in owner and hasattr(user, 'kyc_profile'):
            user.kyc_profile.status = 'APPROVED' if owner['is_approved'] else 'PENDING'
            user.kyc_profile.save(update_fields=['status'])
        return super().update(instance, validated)


@extend_schema(tags=['Vendors'])
class AdminVendorViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.CreateModelMixin,
                         mixins.UpdateModelMixin, viewsets.GenericViewSet):
    """
    All vendor shops for the admin. Filters: search, status=active|blocked|pending, central=1|0, shop_type.
    Create also makes the owner's login (password sent by SMS when none is given).
    """
    permission_classes = [IsAdminOrSuperAdmin]
    serializer_class = AdminVendorSerializer
    queryset = ShopProfile.objects.all()
    http_method_names = ['get', 'post', 'patch', 'head', 'options']

    def get_queryset(self):
        qs = ShopProfile.objects.select_related('user', 'city', 'user__kyc_profile').annotate(
            product_count=Count('products', distinct=True),
            live_product_count=Count('products', filter=Q(products__approval_status='APPROVED'), distinct=True),
            pending_product_count=Count('products', filter=Q(products__approval_status='PENDING'), distinct=True),
            order_count=Count('vendor_orders', distinct=True),
            open_order_count=Count('vendor_orders', filter=Q(vendor_orders__status__in=['PROCESSING', 'PACKED', 'SHIPPED']), distinct=True),
            # A subquery: summing across the product join above would count each order several times
            delivered_sales=Subquery(
                VendorOrder.objects.filter(vendor_shop=OuterRef('pk'), status='DELIVERED').values('vendor_shop')
                .annotate(t=Sum('subtotal_amount')).values('t')[:1]
            ),
        ).order_by('-is_central', 'shop_name')
        p = self.request.query_params
        if p.get('search'):
            s = p['search'].strip()
            qs = qs.filter(Q(shop_name__icontains=s) | Q(user__phone_number__icontains=s) | Q(user__full_name__icontains=s) | Q(shop_address__icontains=s))
        status_filter = p.get('status')
        if status_filter == 'blocked':
            qs = qs.filter(Q(is_blocked=True) | Q(user__is_active=False))
        elif status_filter == 'pending':
            qs = qs.filter(user__is_approved=False)
        elif status_filter == 'active':
            qs = qs.filter(is_blocked=False, user__is_active=True, user__is_approved=True)
        if p.get('central') in ('1', '0'):
            qs = qs.filter(is_central=p['central'] == '1')
        if p.get('shop_type'):
            qs = qs.filter(shop_type=p['shop_type'])
        return qs

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        shop = serializer.save()
        data = self.get_serializer(self.get_queryset().get(pk=shop.pk)).data
        data['password_sent'] = getattr(shop, '_password_sent', False)
        return Response(data, status=status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        kwargs['partial'] = True
        super().update(request, *args, **kwargs)
        return Response(self.get_serializer(self.get_queryset().get(pk=kwargs['pk'])).data)

    @action(detail=True, methods=['post'], url_path='set-status')
    def set_status(self, request, pk=None):
        """{"blocked": bool} hides the shop and its products; {"active": bool} turns the owner's login on/off."""
        shop = self.get_object()
        if 'blocked' in request.data:
            shop.is_blocked = bool(request.data['blocked'])
            shop.save(update_fields=['is_blocked', 'updated_at'])
        if 'active' in request.data:
            shop.user.is_active = bool(request.data['active'])
            shop.user.save(update_fields=['is_active'])
        return Response(self.get_serializer(self.get_queryset().get(pk=shop.pk)).data)

    @action(detail=False, methods=['get'], url_path='cities')
    def cities(self, request):
        return Response(list(City.objects.order_by('name').values('id', 'name')))
