from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import ShopProfileViewSet, ShopReviewViewSet, CityViewSet
from .admin_views import AdminVendorViewSet

router = DefaultRouter(trailing_slash=False)
router.register(r'cities', CityViewSet, basename='city')
router.register(r'shops', ShopProfileViewSet, basename='vendor-shop')
router.register(r'reviews', ShopReviewViewSet, basename='vendor-review')

# Admin "Vendors" screen (URLs end with a slash, like the other admin APIs)
admin_router = DefaultRouter()
admin_router.register(r'admin/vendors', AdminVendorViewSet, basename='admin-vendor')


urlpatterns = [
    path('', include(admin_router.urls)),
    path('', include(router.urls)),
]
